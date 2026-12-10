"""QA / Supervisor-gate agent: checks the proposal before anything happens.

Hard checks in code (amounts vs calculator, allowed action types, grounded citations, double compensation,
address eligibility) → send back for revision. Approval rules in code (POL-REF v3 §6, SOP-ESC) → human approval.
An LLM critic additionally checks that the proposal follows from the evidence and the customer's request.
"""
from .. import config, db, events, llm, policy_engine
from .common import add_trigger, evidence_brief, finish_task, j, persist, rules_brief

CRITIC = """You are the QA critic of a parcel-delivery support desk. Check whether the proposed actions follow
from the evidence, the applicable policy and what the customer asked for. Do not recompute amounts (code does).
The calculator facts given to you (days late, POD strength, limits) are authoritative — do not dispute them.
Flag only clear problems: an action the evidence does not support, or ignoring what the customer asked for.
Return JSON: {"ok": true|false, "issue": "short description or null"}"""


def run(state):
    case_id = state["case_id"]
    facts, ev = state.get("facts") or {}, state.get("evidence") or {}
    proposal = state.get("proposal") or {}
    actions = proposal.get("actions") or []
    order = ev.get("order")
    settings = db.all_settings()
    checks, errors = [], []

    allowed = [o for c in (proposal.get("calculator") or {}).values() for o in c.get("options", [])]
    required = [r for c in (proposal.get("calculator") or {}).values() for r in c.get("required", [])]
    tr = ev.get("tracking") or {}
    if tr.get("stale") and order and order.get("status") not in ("delivered",):
        required.append("followup")  # SOP-SLA §3: stale tracking > 72 h → raise a hub query
    errs = policy_engine.validate(actions, allowed, order, required)
    checks.append({"name": "Amounts & actions within policy", "ok": not errs, "detail": "; ".join(errs) or "ok"})
    errors += errs

    retrieved = {c["citation"] for c in (state.get("policy") or {}).get("chunks") or []}
    calc = {c for v in (proposal.get("calculator") or {}).values() for c in v.get("citations", [])}
    other = {"SOP-ADR v3 §1", "SOP-ADR v3 §2", "SOP-ADR v3 §3", "SOP-SLA v4 §3", "SOP-SLA v4 §5"}
    bad = [c for c in proposal.get("citations") or [] if c not in retrieved | calc | other]
    checks.append({"name": "Citations grounded in retrieved policy", "ok": not bad,
                   "detail": ("Unsupported: " + ", ".join(bad)) if bad else f"{len(proposal.get('citations') or [])} ok"})
    if bad:
        proposal = {**proposal, "citations": [c for c in proposal["citations"] if c not in bad]}

    pref = facts.get("preferred_resolution", "none")
    types = {a.get("type") for a in actions}
    pref_ok = pref == "none" or pref in types or not ({"refund", "reship"} & types)
    if not pref_ok:
        option_exists = any(o["type"] == pref for o in allowed)
        if option_exists:
            errors.append(f"Customer now wants a {pref}, but the proposal gives {', '.join(sorted(types))}.")
    checks.append({"name": "Matches the customer's latest request", "ok": pref_ok,
                   "detail": f"customer wants {pref}; proposal {', '.join(sorted(types))}"})

    pre_reasons = policy_engine.approval_reasons(actions, facts, ev, float(proposal.get("confidence") or 0), settings, order)
    consequential = any(a.get("type") not in ("none", "followup") for a in actions)
    critic = None if (pre_reasons or errors or not consequential) else llm.chat_json(case_id, "qa", "critic review", CRITIC,
                           f"Customer: {facts.get('summary')} (wants {pref})\nEvidence:\n{evidence_brief(ev)}\n"
                           f"Policy:\n{rules_brief(state.get('policy'))}\nProposal: {j(actions)}\n"
                           f"Rationale: {proposal.get('rationale')}\nCalculator facts: "
                           f"{j({k: {x: v.get(x) for x in ('days_late', 'effective_days_late', 'excluded_days', 'pod_strength', 'reported_within_48h', 'lost_confirmed', 'options', 'notes')} for k, v in (proposal.get('calculator') or {}).items()})}",
                           tier="fast", max_tokens=400)
    critic_note = None
    if critic is not None:
        ok = bool(critic.get("ok", True))
        checks.append({"name": "LLM critic", "ok": ok, "detail": critic.get("issue") or "consistent"})
        if not ok:
            critic_note = critic.get("issue")

    reasons = policy_engine.approval_reasons(actions, facts, ev, float(proposal.get("confidence") or 0), settings, order)
    if critic_note:
        reasons.append(f"QA critic: {critic_note}")
    revisions = state.get("revisions", 0)
    triggers = list(state.get("triggers") or [])

    if proposal.get("needs") == "claims_team":
        verdict = "escalate"
        triggers = add_trigger(state, "escalate", "Claim above ₹25,000 cap — Claims team (POL-REF v3 §3, SOP-ESC)")
    elif errors and revisions < config.MAX_QA_REVISIONS:
        verdict = "revise"
        triggers = add_trigger(state, "qa_revise", " ".join(errors))
        revisions += 1
    else:
        if errors:
            reasons.append("QA problems not fixed after revisions: " + " ".join(errors))
        if proposal.get("needs") == "human_review":
            calc_flag = any(c.get("needs") == "human_review" for c in (proposal.get("calculator") or {}).values())
            reasons.append("High-value item — human review required (SOP-DMG §3)." if calc_flag else
                           "Resolution agent asked for a human review: " + (proposal.get("rationale") or "")[:160])
        verdict = "needs_human" if reasons else "auto_approve"
        if verdict == "needs_human":
            triggers = add_trigger(state, "needs_approval", reasons[0])
    qa = {"verdict": verdict, "reasons": reasons if verdict != "revise" else errors, "checks": checks}
    events.emit(case_id, "qa", "decision", {
        "auto_approve": "Approved for automatic execution — within AI limits",
        "needs_human": "Needs human approval: " + (reasons[0] if reasons else ""),
        "revise": "Sent back to Resolution: " + "; ".join(errors),
        "escalate": "Escalate: outside AI authority"}[verdict][:220], qa)
    persist(case_id, qa=qa, proposal=proposal)
    return {"qa": qa, "proposal": proposal, "revisions": revisions, "triggers": triggers,
            "plan": finish_task(state, "done", verdict)}
