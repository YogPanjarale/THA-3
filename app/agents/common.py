"""Helpers shared by the agents: plan bookkeeping, persistence of state snapshots, compact context strings."""
import json

from .. import db

TASK_AGENT = {
    "find_order": "investigator", "investigate": "investigator", "retrieve_policy": "policy",
    "propose_resolution": "resolution", "qa_review": "qa", "human_approval": "supervisor",
    "execute_actions": "executor", "reply_customer": "communicator", "ask_customer": "communicator",
    "escalate_human": "supervisor",
}
# graph node that runs each task type
TASK_NODE = {
    "find_order": "investigator", "investigate": "investigator", "retrieve_policy": "policy",
    "propose_resolution": "resolution", "qa_review": "qa", "human_approval": "request_approval",
    "execute_actions": "executor", "reply_customer": "communicator", "ask_customer": "ask_customer",
    "escalate_human": "escalate",
}


def persist(case_id: str, **fields) -> None:
    """Mirror graph state into the cases row so the UI can render it."""
    db.update_case(case_id, **fields)


def current_task(state) -> dict | None:
    cur = state.get("current")
    for t in state.get("plan") or []:
        if t["id"] == cur:
            return t
    return None


def finish_task(state, status: str, result: str) -> list[dict]:
    """Return a copy of the plan with the current task closed."""
    plan = [dict(t) for t in state.get("plan") or []]
    for t in plan:
        if t["id"] == state.get("current"):
            t["status"], t["result"] = status, result[:300]
    return plan


def add_trigger(state, type_: str, detail="") -> list[dict]:
    return list(state.get("triggers") or []) + [{"type": type_, "detail": detail}]


def conversation(case_id: str, last: int = 8) -> str:
    msgs = db.messages(case_id)[-last:]
    who = {"customer": "Customer", "assistant": "Assistant", "human_agent": "Human agent", "system": "System"}
    return "\n".join(f"{who.get(m['role'], m['role'])}: {m['text']}" for m in msgs)


def order_brief(o: dict | None) -> str:
    if not o:
        return "unknown"
    return (f"AWB {o['awb']} · {o['item']} ({o['category']}) · declared ₹{o['declared_value']:,.0f} · "
            f"fee ₹{o['shipping_fee']:,.0f} · {o['payment']} · status {o['status']} · {o['origin_city']}→"
            f"{o['dest_city']} · promised {o['promised_on']} · delivered {o.get('delivered_on') or '-'}")


def evidence_brief(ev: dict | None) -> str:
    ev = ev or {}
    lines = []
    if ev.get("customer"):
        c = ev["customer"]
        lines.append(f"Customer {c['id']} {c['name']} · tier {c['tier']} · {c['city']}")
    if ev.get("order"):
        lines.append("Order: " + order_brief(ev["order"]))
    tr = ev.get("tracking") or {}
    if tr.get("latest"):
        l = tr["latest"]
        lines.append(f"Latest scan ({tr.get('source', 'tracking API')}): {l.get('ts')} {l.get('location')} — "
                     f"{l.get('status')} {l.get('note', '')}")
    if ev.get("partner_status", {}).get("last_ping"):
        p = ev["partner_status"]["last_ping"]
        lines.append(f"Partner app: {p['ts']} {p['location']} — {p['status']}")
    if ev.get("pod", {}).get("available"):
        p = ev["pod"]
        lines.append(f"POD: otp_verified={bool(p['otp_verified'])}, gps_distance={p['gps_distance_m']} m, "
                     f"photo={bool(p['photo'])} → {p['strength']}")
    for d in ev.get("disruptions") or []:
        lines.append(f"Disruption {d['city']}: {d['kind']} {d['start']}→{d['end']} declared={bool(d['declared'])}")
    for k in ("conflicts", "failures", "notes"):
        for x in ev.get(k) or []:
            lines.append(f"{k[:-1].upper()}: {x}")
    return "\n".join(lines) or "no evidence yet"


def rules_brief(policy: dict | None) -> str:
    rules = (policy or {}).get("rules") or []
    return "\n".join(f"[{r['citation']}] {r['rule']}" for r in rules) or "none retrieved"


def j(x) -> str:
    return json.dumps(x, default=str, ensure_ascii=False)
