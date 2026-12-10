"""Executor: carries out actions with external consequences. Not an LLM: it re-checks authorisation in code
(defence in depth), calls the action tools, and reports failures so the Planner can adapt."""
from .. import db, events, policy_engine, tools
from .common import add_trigger, finish_task, persist


def run(state):
    case_id = state["case_id"]
    ev, facts = state.get("evidence") or {}, state.get("facts") or {}
    order = ev.get("order") or {}
    proposal = state.get("proposal") or {}
    approval = state.get("approval") or {}
    actions = proposal.get("actions") or []

    approved = approval.get("status") in ("approved", "edited")
    if not approved:
        reasons = policy_engine.approval_reasons(actions, facts, ev, float(proposal.get("confidence") or 0),
                                                 db.all_settings(), order)
        if reasons:
            events.emit(case_id, "executor", "guard", "Refused to execute without human approval", {"reasons": reasons})
            return {"plan": finish_task(state, "failed", "not authorised"),
                    "qa": {**(state.get("qa") or {}), "verdict": "needs_human", "reasons": reasons},
                    "triggers": add_trigger(state, "needs_approval", reasons[0])}

    awb = order.get("awb", "")
    done, failed = [], []
    for a in actions:
        t, amt, reason = a.get("type"), a.get("amount"), a.get("reason", "")
        p = a.get("params") or {}
        call = {
            "refund": ("issue_refund", {"awb": awb, "amount": amt, "reason": reason}),
            "voucher": ("issue_voucher", {"awb": awb, "amount": amt, "reason": reason}),
            "reship": ("create_reshipment", {"awb": awb, "reason": reason}),
            "reschedule": ("schedule_delivery", {"awb": awb, "kind": "reschedule", "date_str": p.get("date", "")}),
            "reattempt": ("schedule_delivery", {"awb": awb, "kind": "reattempt"}),
            "hold_at_hub": ("schedule_delivery", {"awb": awb, "kind": "hold_at_hub"}),
            "address_update": ("update_address", {"awb": awb, "new_address": p.get("new_address") or facts.get("new_address") or ""}),
            "partner_investigation": ("open_partner_investigation", {"awb": awb, "note": reason}),
            "followup": ("create_followup", {"awb": awb, "note": reason, "hours": int(p.get("hours", 4))}),
        }.get(t)
        if call is None:
            continue
        res = tools.run(case_id, "executor", call[0], call[1])
        (failed if res.get("error") else done).append({"action": a, "result": res})

    executed = list(state.get("executed") or []) + done
    if failed:
        msg = "; ".join(f"{f['action']['type']}: {f['result']['error']}" for f in failed)
        events.emit(case_id, "executor", "warning", f"{len(failed)} action(s) failed — {msg}")
        return {"executed": executed, "failed_actions": failed, "plan": finish_task(state, "failed", msg),
                "triggers": add_trigger(state, "execution_failed", msg)}
    events.emit(case_id, "executor", "decision", f"Executed {len(done)} action(s)",
                {"done": [d["action"]["type"] for d in done]})
    db.update_case(case_id, resolution="; ".join(d["action"]["type"] for d in done))
    return {"executed": executed, "failed_actions": [],
            "plan": finish_task(state, "done", ", ".join(d["action"]["type"] for d in done) or "nothing to execute")}
