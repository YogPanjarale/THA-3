"""Resolution agent: decides the concrete actions (refund, voucher, reship, reattempt, address change, partner
investigation, follow-up) for the case. It calls the compensation calculator / eligibility tools itself, honours
the customer's latest preference, QA and supervisor feedback, and guidance remembered from past supervisor
decisions (feedback memory)."""
import re

from .. import db, events, llm, tools
from .common import current_task, evidence_brief, finish_task, j, persist, rules_brief

ISSUE_OF = {"delay": "delay", "not_received": "not_received", "damaged": "damaged"}

SYSTEM = """You are the Resolution agent of a parcel-delivery support desk. Decide the actions for this case.
Use calculate_compensation (issue = delay | lost | damaged | not_received) for any money or reship, and
check_address_change for address requests. Never exceed what the calculator allows; amounts must come from it.
Action types: refund, voucher, reship, reschedule, reattempt, address_update, hold_at_hub, partner_investigation,
followup, none. If tracking is stale (>72 h, not delivered) include a followup for the hub query (SOP-SLA §3).
Respect the customer's latest preference when policy allows it. Do not give both a full refund
and a reship for the same issue. Cite only the policy citations given to you.
Final JSON: {"actions": [{"type": "...", "amount": number|null, "params": {}, "reason": "..."}],
"rationale": "2-3 sentences", "citations": ["POL-REF v3 §2"], "confidence": 0-1,
"customer_summary": "one sentence the customer will read", "needs": null|"claims_team"|"human_review"}"""


def _memory(facts, order) -> list[str]:
    rows = db.query("SELECT intent, category, note FROM feedback_memory ORDER BY id DESC LIMIT 20")
    intents = set(facts.get("intents") or [])
    cat = (order or {}).get("category")
    return [r["note"] for r in rows if r["intent"] in intents or (cat and r["category"] == cat)][:3]


def _rules(state, comp: dict, memory: list[str]) -> dict:
    facts, ev = state.get("facts") or {}, state.get("evidence") or {}
    order = ev.get("order") or {}
    intents = set(facts.get("intents") or [])
    pref = facts.get("preferred_resolution", "none")
    feedback = " ".join((state.get("supervisor_notes") or []) + memory).lower()
    actions, cites, needs, conf = [], [], None, 0.85

    def opt(issue, t):
        return next((o for o in comp.get(issue, {}).get("options", []) if o["type"] == t), None)

    for issue, c in comp.items():
        cites += c.get("citations", [])
        needs = needs or c.get("needs")
    if "delay" in comp:
        for o in comp["delay"]["options"]:
            actions.append({"type": o["type"], "amount": o["amount"], "params": {}, "reason": o["note"]})
    if "lost" in comp and not comp["lost"].get("needs") and comp["lost"]["options"]:
        choice = "reship" if pref == "reship" else "refund"
        o = opt("lost", choice)
        actions.append({"type": choice, "amount": o["amount"], "params": {}, "reason": "lost parcel — " + o["note"]})
    for issue in ("damaged", "not_received"):
        if issue not in comp:
            continue
        c = comp[issue]
        if issue == "not_received":
            actions.append({"type": "partner_investigation", "amount": None, "params": {},
                            "reason": "Delivery disputed — 48 h partner investigation"})
            if c.get("pod_strength") == "strong" or not opt(issue, "reship"):
                actions.append({"type": "followup", "amount": None, "params": {"hours": 48},
                                "reason": "Share investigation outcome"})
                continue
        wants_replacement = bool(re.search(r"reship|replacement|replace", feedback))
        prefer_reship = pref == "reship" or (wants_replacement and (order.get("category", "") in feedback
                                                                    or "not a refund" in feedback or "not refund" in feedback))
        choice = "reship" if prefer_reship or (pref == "none" and issue == "not_received") else "refund"
        o = opt(issue, choice) or opt(issue, "reship") or opt(issue, "refund")
        if o:
            actions.append({"type": o["type"], "amount": o["amount"], "params": {}, "reason": o["note"]})
    if "address_change" in intents and order:
        el = tools.check_address_change(order["awb"])
        cites.append(el["citation"])
        if el["eligible"] and facts.get("new_address"):
            actions.append({"type": "address_update", "amount": None, "params": {"new_address": facts["new_address"]},
                            "reason": el["reason"]})
        elif el["eligible"]:
            actions.append({"type": "followup", "amount": None, "params": {},
                            "reason": "Eligible — waiting for the new address"})
        else:
            alt = "reattempt" if "reattempt" in el.get("alternatives", []) else "none"
            actions.append({"type": alt, "amount": None, "params": {}, "reason": el["reason"] + " Offering next-day re-attempt."})
    if "reschedule" in intents and order and order["status"] != "delivered" and \
            not any(a["type"] in ("reattempt", "reschedule") for a in actions):
        actions.append({"type": "reschedule", "amount": None, "params": {}, "reason": "Customer asked to reschedule"})
    if (ev.get("tracking") or {}).get("stale") and order.get("status") != "delivered" and needs is None:
        actions.append({"type": "followup", "amount": None, "params": {"hours": 24},
                        "reason": "Tracking stale > 72 h — hub query raised (SOP-SLA §3)"})
        cites.append("SOP-SLA v4 §3")
    if ev.get("failures") and not ev.get("tracking"):
        actions.append({"type": "followup", "amount": None, "params": {"hours": 4},
                        "reason": "Tracking unavailable — follow up within 4 h (SOP-SLA §5)"})
        cites.append("SOP-SLA v4 §5")
    if ev.get("conflicts"):
        conf = 0.7
    if not actions:
        actions = [{"type": "none", "amount": None, "params": {}, "reason": "No compensation due under policy"}]
    summary = "; ".join(a["reason"] for a in actions)
    return {"actions": actions, "rationale": f"Rule-based decision from the compensation calculator. {summary}",
            "citations": list(dict.fromkeys(cites)), "confidence": conf, "customer_summary": summary,
            "needs": needs}


def run(state):
    case_id, facts = state["case_id"], state.get("facts") or {}
    ev = state.get("evidence") or {}
    order = ev.get("order")
    task = current_task(state) or {}
    memory = _memory(facts, order)
    if memory:
        events.emit(case_id, "resolution", "info", f"Applying {len(memory)} supervisor guidance note(s) from past cases",
                    {"notes": memory})

    # issues the calculator should look at
    intents = set(facts.get("intents") or [])
    issues = [ISSUE_OF[i] for i in ("delay", "not_received", "damaged") if i in intents]
    tr = ev.get("tracking") or {}
    if order and order["status"] in ("in_transit", "at_hub") and (tr.get("stale") or "refund_request" in intents):
        issues.append("lost")
    if order and "refund_request" in intents and not issues and order["status"] != "delivered":
        issues.append("delay")

    def call(name, args):
        return tools.run(case_id, "resolution", name, args)

    comp = {}
    if order:
        for issue in dict.fromkeys(issues):
            comp[issue] = call("calculate_compensation", {"awb": order["awb"], "issue": issue})

    schemas = [tools.READ_TOOLS[n][1] for n in ("calculate_compensation", "check_address_change")]
    qa_fb = (state.get("qa") or {}).get("reasons") if (state.get("qa") or {}).get("verdict") == "revise" else None
    out = llm.tool_loop(case_id, "resolution", "decide resolution", SYSTEM,
                        f"Task goal: {task.get('goal')}\nCustomer: {facts.get('summary')}\nIntents: {sorted(intents)}\n"
                        f"Customer's latest preference: {facts.get('preferred_resolution')}  New address: {facts.get('new_address')}\n"
                        f"Evidence:\n{evidence_brief(ev)}\nApplicable policy:\n{rules_brief(state.get('policy'))}\n"
                        f"Calculator results already computed: {j(comp)}\n"
                        f"QA feedback to fix: {j(qa_fb)}\nSupervisor notes on this case: {j(state.get('supervisor_notes') or [])}\n"
                        f"Guidance from past supervisor decisions: {j(memory)}\n"
                        f"Actions that FAILED to execute just now (do not repeat; arrange a follow-up instead): "
                        f"{j([f['action'] for f in state.get('failed_actions') or []])}",
                        schemas, call, tier="strong", max_steps=3) if order else None
    if out is None or not isinstance(out.get("actions"), list):
        out = _rules(state, comp, memory)
        source = "rules"
    else:
        source = "LLM"
        # the LLM must not invent needs/claims; bring calculator 'needs' in
        calc_needs = next((c.get("needs") for c in comp.values() if c.get("needs")), None)
        out["needs"] = calc_needs or ("human_review" if out.get("needs") in ("human_review", "claims_team") else None)
    actions = []
    for a in out.get("actions") or []:
        if not isinstance(a, dict) or not a.get("type"):
            continue
        amt = a.get("amount")
        try:
            amt = float(amt) if amt not in (None, "") else None
        except (TypeError, ValueError):
            amt = None
        actions.append({"type": a["type"], "amount": amt, "params": a.get("params") or {},
                        "reason": str(a.get("reason", ""))[:200]})
    # never re-propose an action that just failed to execute (e.g. payment gateway down)
    failed_types = {f["action"]["type"] for f in state.get("failed_actions") or []}
    if failed_types:
        kept = [a for a in actions if a["type"] not in failed_types]
        lost = [f["action"] for f in state["failed_actions"]]
        if len(kept) < len(actions) or not kept:
            events.emit(case_id, "resolution", "decision", "Dropping actions that failed to execute: "
                        + ", ".join(sorted(failed_types)) + " — arranging a follow-up instead")
        actions = kept + [{"type": "followup", "amount": None, "params": {"hours": 4},
                           "reason": "Approved " + ", ".join(f"{a['type']}" + (f" ₹{a['amount']:,.0f}" if a.get('amount') else "")
                                                            for a in lost) + " could not be processed (system outage); our team will complete it and confirm within 4 hours"}]
    calc_cites = [c for v in comp.values() for c in v.get("citations", [])]
    proposal = {"actions": actions, "rationale": str(out.get("rationale", ""))[:600],
                "citations": list(dict.fromkeys((out.get("citations") or []) + calc_cites)),
                "confidence": float(out.get("confidence") or 0.7), "customer_summary": out.get("customer_summary", ""),
                "needs": out.get("needs"), "calculator": comp, "source": source}
    desc = ", ".join(f"{a['type']}" + (f" ₹{a['amount']:,.0f}" if a.get("amount") else "") for a in actions)
    events.emit(case_id, "resolution", "decision", f"Proposal [{source}]: {desc} (confidence {proposal['confidence']:.2f})",
                {"actions": actions, "rationale": proposal["rationale"], "citations": proposal["citations"],
                 "needs": proposal["needs"]})
    persist(case_id, proposal=proposal)
    return {"proposal": proposal, "approval": None, "plan": finish_task(state, "done", desc or "no actions")}
