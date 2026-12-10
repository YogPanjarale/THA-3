"""Planner / Orchestrator agent.

Keeps a task graph (tasks with dependencies), picks the next ready task, and RE-PLANS when something happens:
new or changed customer requirements, missing information, tool failures, conflicting evidence, QA rejection,
supervisor feedback, failed execution. The LLM drafts plans; code validates them and enforces guardrails
(e.g. QA before execution, sensitive cases go to a human).
"""
from .. import config, events, llm
from .common import TASK_AGENT, TASK_NODE, evidence_brief, j, persist

REMEDY = {"delay", "not_received", "damaged", "address_change", "reschedule", "refund_request"}
POLICY_INTENTS = REMEDY | {"cod_issue", "general_question", "partner_complaint"}

SYSTEM = """You are the Planner of a multi-agent logistics support desk. Build the remaining task plan for this
support case as a small dependency graph. Task types (and the agent that runs them):
- find_order (investigator): identify the customer's shipment from AWB / phone / account
- investigate (investigator): gather evidence with tools (tracking, partner app, proof of delivery, disruptions, history); put the specific question in "goal"
- retrieve_policy (policy): retrieve the policy sections that apply (RAG); put the question in "goal"
- propose_resolution (resolution): decide concrete actions (refund/voucher/reship/reattempt/address change/...) within policy
- qa_review (qa): check the proposal against policy, evidence and approval limits
- execute_actions (executor): carry out approved actions
- reply_customer (communicator): write the final grounded reply to the customer
- ask_customer (communicator): ask the customer for missing information (put the question in "goal")
- escalate_human (supervisor): hand the case to a human (sensitive or unsupported cases)
Rules: only plan what is still needed — completed tasks are listed and must not be repeated unless their inputs
changed. Information-only requests need no propose_resolution. Any propose_resolution must be followed by
qa_review, then execute_actions. End with reply_customer (or ask_customer / escalate_human). Max 7 tasks.
Return JSON: {"reasoning": "1-2 sentences", "tasks": [{"ref": "a", "type": "...", "goal": "...", "depends_on": ["ref or existing task id"]}]}"""


def _next_id(plan):
    return f"t{len(plan) + 1}"


def _done(plan, type_=None):
    return [t for t in plan if t["status"] == "done" and (type_ is None or t["type"] == type_)]


def _supersede_pending(plan):
    for t in plan:
        if t["status"] in ("pending", "running"):
            t["status"] = "superseded"


def _append(plan, specs, round_no):
    """specs: [{ref, type, goal, depends_on}] → appended tasks with real ids. Unknown refs dropped."""
    ref_to_id = {}
    existing = {t["id"] for t in plan}
    for s in specs:
        tid = _next_id(plan)
        ref_to_id[s.get("ref") or tid] = tid
        deps = []
        for d in s.get("depends_on") or []:
            if d in ref_to_id:
                deps.append(ref_to_id[d])
            elif d in existing:
                deps.append(d)
        plan.append({"id": tid, "type": s["type"], "agent": TASK_AGENT[s["type"]], "goal": s.get("goal", ""),
                     "depends_on": deps, "status": "pending", "result": "", "round": round_no})
    return plan


def _template(state) -> list[dict]:
    """Rule-based plan (mock mode and LLM fallback)."""
    facts, ev = state.get("facts") or {}, state.get("evidence") or {}
    intents = set(facts.get("intents") or [])
    specs, last = [], None

    def add(ref, type_, goal, deps):
        specs.append({"ref": ref, "type": type_, "goal": goal, "depends_on": [d for d in deps if d]})
        return ref

    order_needed = bool(intents - {"general_question", "other", "human_request"})
    if order_needed and not ev.get("order"):
        last = add("a", "find_order", "Identify the shipment", [])
    inv = None
    if intents & (REMEDY | {"track", "cod_issue", "partner_complaint"}):
        goal = {"not_received": "Verify the delivery claim: tracking and proof of delivery",
                "delay": "Find where the parcel is, the cause of delay and any declared disruption",
                "damaged": "Confirm delivery date and condition records"}.get(
            next((i for i in ("not_received", "delay", "damaged") if i in intents), ""),
            "Get the current shipment status")
        inv = add("b", "investigate", goal, [last])
    pol = None
    if intents & POLICY_INTENTS:
        pol = add("c", "retrieve_policy", "Policy for: " + ", ".join(sorted(intents & POLICY_INTENTS)), [last])
    reply_deps = [inv, pol]
    if intents & REMEDY:
        r = add("d", "propose_resolution", "Decide actions within policy", [inv, pol])
        q = add("e", "qa_review", "Check proposal", [r])
        x = add("f", "execute_actions", "Carry out approved actions", [q])
        reply_deps = [x]
    add("g", "reply_customer", "Reply with outcome, timelines and policy references", reply_deps or [last])
    return specs


def _validate(specs: list[dict], state) -> list[dict]:
    facts, ev = state.get("facts") or {}, state.get("evidence") or {}
    specs = [s for s in specs if s.get("type") in TASK_AGENT][:8]
    intents = set(facts.get("intents") or []) - {"general_question", "other", "human_request"}
    types0 = {s["type"] for s in specs}
    if intents and not ev.get("order") and not types0 & {"find_order", "ask_customer", "escalate_human"}:
        for s in specs:
            if not s.get("depends_on"):
                s["depends_on"] = ["fo_auto"]
        specs.insert(0, {"ref": "fo_auto", "type": "find_order", "goal": "Identify the shipment", "depends_on": []})
    types = [s["type"] for s in specs]
    refs = [s.get("ref") for s in specs]
    # QA must sit between resolution and execution
    if "propose_resolution" in types and "qa_review" not in types:
        i = types.index("propose_resolution")
        specs.insert(i + 1, {"ref": "qa_auto", "type": "qa_review", "goal": "Check proposal",
                             "depends_on": [specs[i].get("ref")]})
    types = [s["type"] for s in specs]
    if "execute_actions" in types:
        qa_ref = [s.get("ref") for s in specs if s["type"] == "qa_review"]
        x = specs[types.index("execute_actions")]
        if qa_ref and qa_ref[-1] not in (x.get("depends_on") or []):
            x["depends_on"] = list(x.get("depends_on") or []) + [qa_ref[-1]]
    if "propose_resolution" in types and "execute_actions" not in types:
        q = [s.get("ref") for s in specs if s["type"] == "qa_review"][-1]
        specs.append({"ref": "x_auto", "type": "execute_actions", "goal": "Carry out approved actions",
                      "depends_on": [q]})
    terminal = {"reply_customer", "ask_customer", "escalate_human"}
    if not any(s["type"] in terminal for s in specs):
        specs.append({"ref": "r_auto", "type": "reply_customer", "goal": "Reply to the customer",
                      "depends_on": [specs[-1].get("ref")] if specs else []})
    # guardrail: sensitive cases always go to a human, whatever the LLM planned
    if facts.get("sensitive") and "escalate_human" not in [s["type"] for s in specs]:
        specs = [s for s in specs if s["type"] in ("find_order", "investigate", "retrieve_policy")]
        specs.append({"ref": "esc", "type": "escalate_human", "goal": "Sensitive: " + ", ".join(facts["sensitive"]),
                      "depends_on": [s.get("ref") for s in specs]})
    return specs


def _llm_plan(state, trigger_text: str) -> tuple[list[dict] | None, str]:
    plan = state.get("plan") or []
    done = [f"{t['id']} {t['type']} → {t['result'][:120]}" for t in plan if t["status"] in ("done", "failed")]
    facts = state.get("facts") or {}
    user = (f"Trigger: {trigger_text}\nFacts: {j({k: facts.get(k) for k in ('intents', 'awb', 'customer_id', 'preferred_resolution', 'sentiment', 'sensitive', 'missing', 'summary')})}\n"
            f"Evidence:\n{evidence_brief(state.get('evidence'))}\n"
            f"Proposal so far: {j((state.get('proposal') or {}).get('actions'))}\n"
            f"QA: {j((state.get('qa') or {}).get('verdict'))}  Supervisor notes: {j(state.get('supervisor_notes') or [])}\n"
            f"Completed tasks:\n" + ("\n".join(done) or "none"))
    out = llm.chat_json(state["case_id"], "planner", "plan tasks", SYSTEM, user, tier="strong", max_tokens=1200)
    if not out or not isinstance(out.get("tasks"), list):
        return None, ""
    tasks = [t for t in out["tasks"] if isinstance(t, dict)]
    justified = facts.get("sensitive") or "escalate" in trigger_text or "human" in (facts.get("intents") or []) \
        or not (state.get("policy") or {}).get("answerable", True)
    if any(t.get("type") == "escalate_human" for t in tasks) and not justified:
        events.emit(state["case_id"], "planner", "guard", "Guardrail: LLM planned an escalation with no "
                    "SOP-ESC reason — using the standard plan instead")
        return None, ""
    return tasks, out.get("reasoning", "")


def _replan(state, plan: list[dict], triggers: list[dict]) -> tuple[list[dict], str]:
    """Apply triggers to the plan. Returns (plan, explanation)."""
    case_id = state["case_id"]
    triggers = [t for t in triggers if t["type"] != "approved"]
    if not triggers:
        return plan, ""
    kinds = [t["type"] for t in triggers]
    round_no = max([t.get("round", 1) for t in plan] or [0]) + 1
    facts, ev = state.get("facts") or {}, state.get("evidence") or {}
    detail = "; ".join(f"{t['type']}: {t.get('detail')}" for t in triggers)

    # -- targeted, code-only adjustments (no LLM needed)
    if "sensitive" in kinds:
        _supersede_pending(plan)
        specs = []
        if (facts.get("awb") or facts.get("customer_id")) and not ev.get("order"):
            specs.append({"ref": "a", "type": "find_order", "goal": "Identify shipment for the handoff note"})
        specs.append({"ref": "b", "type": "escalate_human", "goal": "Sensitive: " + ", ".join(facts.get("sensitive") or []),
                      "depends_on": ["a"] if specs else []})
        return _append(plan, specs, round_no), "Sensitive case (SOP-ESC) — the AI hands it to a human."
    if "missing_info" in kinds:
        _supersede_pending(plan)
        q = next(t.get("detail") for t in triggers if t["type"] == "missing_info")
        return _append(plan, [{"ref": "a", "type": "ask_customer", "goal": q}], round_no), \
            "Required information is missing — ask the customer before going further."
    if "escalate" in kinds:
        _supersede_pending(plan)
        why = next(t.get("detail") for t in triggers if t["type"] == "escalate")
        return _append(plan, [{"ref": "a", "type": "escalate_human", "goal": why}], round_no), \
            f"Outside the AI's authority — escalate ({why})."
    if "needs_approval" in kinds:
        qa_task = _done(plan, "qa_review")[-1]
        appr = {"ref": "h", "type": "human_approval", "goal": "Supervisor approval: " +
                "; ".join(state.get("qa", {}).get("reasons", []))[:200], "depends_on": [qa_task["id"]]}
        plan = _append(plan, [appr], qa_task.get("round", 1))
        hid = plan[-1]["id"]
        plan.insert(plan.index(qa_task) + 1, plan.pop())
        for t in plan:
            if t["type"] == "execute_actions" and t["status"] == "pending":
                t["depends_on"] = list(dict.fromkeys(t["depends_on"] + [hid]))
        return plan, "QA requires human approval before anything is executed."
    if "qa_revise" in kinds or "rejected" in kinds:
        _supersede_pending(plan)
        why = next(t.get("detail") for t in triggers if t["type"] in ("qa_revise", "rejected"))
        specs = [{"ref": "a", "type": "propose_resolution", "goal": f"Revise proposal: {why}"},
                 {"ref": "b", "type": "qa_review", "goal": "Re-check revised proposal", "depends_on": ["a"]},
                 {"ref": "c", "type": "execute_actions", "goal": "Carry out approved actions", "depends_on": ["b"]},
                 {"ref": "d", "type": "reply_customer", "goal": "Reply with the outcome", "depends_on": ["c"]}]
        who = "Supervisor rejected the proposal" if "rejected" in kinds else "QA found problems"
        return _append(plan, specs, round_no), f"{who} — revise the resolution: {why}"
    # -- full (re)plan: new request, changed requirements, answers, tool failures, guidance, stuck
    if "requirements_changed" in kinds or "customer_answered" in kinds:
        # earlier proposal / QA verdict no longer valid
        state = {**state, "proposal": None, "qa": {}}
    _supersede_pending(plan)
    specs, reasoning = _llm_plan({**state, "plan": plan}, detail)
    source = "LLM"
    if specs is None:
        specs, reasoning, source = _template({**state, "plan": plan}), "Rule template for intents " + \
            ", ".join(facts.get("intents") or []), "rules"
        # adapt the template to failures
        if "tool_failure" in kinds or "execution_failed" in kinds:
            specs = [s for s in specs if s["type"] not in ("find_order", "investigate")
                     or "fallback" in s.get("goal", "")]
            if "tool_failure" in kinds and not any(s["type"] == "propose_resolution" for s in specs):
                specs = [s for s in specs if s["type"] != "reply_customer"] + [
                    {"ref": "f", "type": "propose_resolution", "goal": "Data unavailable — arrange a follow-up (SOP-SLA §5)"},
                    {"ref": "g", "type": "qa_review", "goal": "Check", "depends_on": ["f"]},
                    {"ref": "h", "type": "execute_actions", "goal": "Create follow-up", "depends_on": ["g"]},
                    {"ref": "i", "type": "reply_customer", "goal": "Explain honestly, no guessing", "depends_on": ["h"]}]
            for s in specs:
                s["depends_on"] = [d for d in s.get("depends_on") or [] if d in {x.get("ref") for x in specs}]
            if "execution_failed" in kinds:
                specs = [{"ref": "f", "type": "propose_resolution",
                          "goal": "Execution failed — propose a follow-up instead"},
                         {"ref": "g", "type": "qa_review", "goal": "Check", "depends_on": ["f"]},
                         {"ref": "h", "type": "execute_actions", "goal": "Create follow-up", "depends_on": ["g"]},
                         {"ref": "i", "type": "reply_customer", "goal": "Explain the delay honestly",
                          "depends_on": ["h"]}]
    # do not repeat completed info tasks whose output we already have
    have = {"find_order": bool(ev.get("order")), "investigate": bool(_done(plan, "investigate"))
            and "customer_answered" not in kinds,
            "retrieve_policy": bool(_done(plan, "retrieve_policy")) and "requirements_changed" not in kinds}
    kept = []
    for s in specs:
        if have.get(s["type"]) and "tool_failure" not in kinds:
            continue
        kept.append(s)
    refs = {s.get("ref") for s in kept}
    for s in kept:
        s["depends_on"] = [d for d in s.get("depends_on") or [] if d in refs or d in {t["id"] for t in plan}]
    if sum(1 for t in plan if t["type"] == "investigate" and t["status"] == "failed") >= 2:
        kept = [s for s in kept if s["type"] not in ("investigate", "find_order")]
    kept = _validate(kept, state)
    plan = _append(plan, kept, round_no)
    return plan, f"[{source}] {reasoning}"


def _ready(plan):
    done = {t["id"] for t in plan if t["status"] in ("done", "skipped")}
    for t in plan:
        if t["status"] == "pending" and all(d in done for d in t["depends_on"]):
            return t
    return None


def run(state):
    case_id = state["case_id"]
    plan = [dict(t) for t in state.get("plan") or []]
    triggers = list(state.get("triggers") or [])
    steps = state.get("steps", 0) + 1
    out = {"steps": steps, "triggers": []}

    if steps > config.MAX_GRAPH_STEPS:
        events.emit(case_id, "planner", "warning", "Step budget exhausted — escalating to a human")
        _supersede_pending(plan)
        plan = _append(plan, [{"ref": "a", "type": "escalate_human", "goal": "Agent loop budget exhausted"}], 99)
        triggers = []

    if triggers:
        first = not plan
        plan, why = _replan(state, plan, triggers)
        if why:
            kind = "plan" if first else "replan"
            title = ("Initial plan" if first else "Re-plan after " + ", ".join(t["type"] for t in triggers))
            events.emit(case_id, "planner", kind, f"{title}: {why}"[:240],
                        {"triggers": triggers, "tasks": [f"{t['id']} {t['type']} ← {t['depends_on']}"
                                                         for t in plan if t["status"] == "pending"]})
            out["replans"] = state.get("replans", 0) + (0 if first else 1)

    # a failed dependency blocks a task → plan around it
    failed = {t["id"] for t in plan if t["status"] == "failed"}
    blocked = [t for t in plan if t["status"] == "pending" and failed & set(t["depends_on"])]
    if blocked:
        for t in blocked:
            t["depends_on"] = [d for d in t["depends_on"] if d not in failed]

    nxt = _ready(plan)
    # adapt to intermediate results: an information-only request that the evidence already answers
    # needs no resolution / QA / execution — skip that branch instead of running it
    facts, ev = state.get("facts") or {}, state.get("evidence") or {}
    info_only = set(facts.get("intents") or []) <= {"track", "general_question", "other"}
    if nxt and nxt["type"] == "propose_resolution" and info_only and (ev.get("tracking") or not ev.get("order")):
        skip = {nxt["id"]}
        for t in plan:  # downstream of the skipped task
            if t["status"] == "pending" and t["type"] in ("qa_review", "execute_actions", "human_approval") \
                    and (set(t["depends_on"]) & skip or t["type"] != "qa_review"):
                skip.add(t["id"])
        for t in plan:
            if t["id"] in skip:
                t["status"], t["result"] = "skipped", "not needed — information request already answered"
        events.emit(case_id, "planner", "decision", "Skipping resolution branch: the evidence already answers "
                    "this information request", {"skipped": sorted(skip)})
        nxt = _ready(plan)
    if nxt is None:
        pending = [t for t in plan if t["status"] == "pending"]
        if pending:  # deadlock — should not happen; unblock the first one
            events.emit(case_id, "planner", "warning", f"Dependency deadlock on {pending[0]['id']} — unblocking")
            pending[0]["depends_on"] = []
            nxt = pending[0]
        else:
            out.update(plan=plan, next="finish", current=None)
            persist(case_id, plan=plan, replans=out.get("replans", state.get("replans", 0)))
            return out
    nxt["status"] = "running"
    events.emit(case_id, "planner", "info", f"Next: {nxt['id']} {nxt['type']} → {nxt['agent']}"
                + (f" — {nxt['goal']}" if nxt.get("goal") else ""))
    out.update(plan=plan, current=nxt["id"], next=TASK_NODE[nxt["type"]])
    persist(case_id, plan=plan, replans=out.get("replans", state.get("replans", 0)))
    return out
