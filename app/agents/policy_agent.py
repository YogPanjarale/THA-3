"""Policy agent (RAG): retrieves the policy sections that apply to this case, resolves version conflicts
(current vs superseded documents) and extracts the applicable rules with citations. It may only cite chunks it
actually retrieved; anything else is dropped and logged."""
from .. import events, llm, rag
from .common import add_trigger, current_task, evidence_brief, finish_task, j, persist

INTENT_QUERIES = {
    "delay": "delay compensation days late voucher shipping fee by tier",
    "not_received": "marked delivered but not received proof of delivery partner investigation goodwill",
    "damaged": "damaged parcel photos within 48 hours refund or reship",
    "address_change": "change delivery address allowed status same city",
    "reschedule": "reschedule delivery reattempt hold at hub",
    "refund_request": "refund method timelines approval limits",
    "cod_issue": "cash on delivery partner asked for extra money misconduct",
    "partner_complaint": "delivery partner misconduct rude escalation to human",
    "track": "tracking unavailable partner app status delay communication",
    "lost": "lost parcel no scan 7 days refund declared value cap claims",
}

SYSTEM = """You are the Policy agent. From the retrieved policy chunks ONLY, extract the rules that apply to this
support case. Every rule must cite the exact citation label of the chunk it comes from. Superseded documents must
not be used when a current version exists. If the chunks do not answer the customer's question, say so.
Return JSON: {"rules": [{"citation": "POL-REF v3 §2", "rule": "short paraphrase applied to this case"}],
"answerable": true|false, "gap": "what is not covered, or null"}"""


def _queries(state) -> list[str]:
    facts, ev = state.get("facts") or {}, state.get("evidence") or {}
    intents = facts.get("intents") or []
    qs = [INTENT_QUERIES[i] for i in intents if i in INTENT_QUERIES]
    order = ev.get("order") or {}
    tr = (ev.get("tracking") or {})
    if order and order.get("status") in ("in_transit", "at_hub") and tr.get("stale"):
        qs.append(INTENT_QUERIES["lost"])
    if ev.get("disruptions") and any(d["declared"] for d in ev["disruptions"]):
        qs.append("declared service disruption cyclone no delay compensation")
    if ev.get("failures"):
        qs.append("tracking system unavailable what to tell customer follow-up")
    if order.get("status") == "out_for_delivery" and "address_change" in intents:
        qs.append("out for delivery cannot change address alternatives")
    task = current_task(state) or {}
    if not qs or "general_question" in intents or "other" in intents:
        qs.append(facts.get("summary") or task.get("goal") or "")
    if task.get("goal") and task["goal"] not in qs and len(task["goal"]) > 25:
        qs.append(task["goal"])
    return [q for q in dict.fromkeys(qs) if q][:5]


def run(state):
    case_id, facts = state["case_id"], state.get("facts") or {}
    queries = _queries(state)
    chunks, conflicts = rag.retrieve(queries, k=7)
    events.emit(case_id, "policy", "tool", f"search_policy × {len(queries)} queries → {len(chunks)} sections",
                {"queries": queries, "hits": [f"{c['citation']} ({c['score']:.3f})" for c in chunks]})
    for note in conflicts:
        events.emit(case_id, "policy", "decision", f"Version conflict resolved: {note}")

    ctx = "\n\n".join(f"<chunk citation=\"{c['citation']}\" status=\"{c['status']}\">\n{c['text'][:900]}\n</chunk>"
                      for c in chunks)
    out = llm.chat_json(case_id, "policy", "extract applicable rules", SYSTEM,
                        f"Case: {facts.get('summary')}\nIntents: {facts.get('intents')}\n"
                        f"Evidence:\n{evidence_brief(state.get('evidence'))}\n\nRetrieved chunks:\n{ctx}",
                        tier="fast", max_tokens=900)
    valid = {c["citation"] for c in chunks}
    if out and isinstance(out.get("rules"), list):
        rules, dropped = [], []
        for r in out["rules"]:
            if isinstance(r, dict) and r.get("citation") in valid:
                rules.append({"citation": r["citation"], "rule": str(r.get("rule", ""))[:300]})
            elif isinstance(r, dict):
                dropped.append(r.get("citation"))
        if dropped:
            events.emit(case_id, "policy", "guard", f"Dropped {len(dropped)} rule(s) citing sections that were not "
                        "retrieved", {"dropped": dropped})
        answerable, gap = bool(out.get("answerable", True)), out.get("gap")
    else:
        rules = [{"citation": c["citation"], "rule": c["text"].split("\n", 1)[-1].strip()[:260]}
                 for c in chunks if c["status"] == "current" and c["doc_id"] != "GUIDE-COMM"][:4]
        answerable, gap = bool(chunks), None

    policy = {"queries": queries, "chunks": chunks, "rules": rules, "conflicts": conflicts,
              "answerable": answerable, "gap": gap}
    persist(case_id, policy=policy)
    triggers = list(state.get("triggers") or [])
    intents = set(facts.get("intents") or [])
    if not answerable and intents <= {"general_question", "other"}:
        triggers = add_trigger(state, "escalate", f"No supporting policy found ({gap or 'question not covered'}) — SOP-ESC")
    events.emit(case_id, "policy", "decision", f"{len(rules)} applicable rule(s): " +
                ", ".join(r["citation"] for r in rules), {"rules": rules, "answerable": answerable, "gap": gap})
    return {"policy": policy, "triggers": triggers,
            "plan": finish_task(state, "done", ", ".join(r["citation"] for r in rules) or "no rules")}
