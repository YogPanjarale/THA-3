"""Tools the agents can call. Each tool is a plain Python function plus an OpenAI function schema.

- Read tools (lookup/tracking/POD/...) are offered to agents, which decide when to call them.
- Action tools (refund, reship, notify partner...) have external consequences: only the Executor runs them,
  and only after the QA gate / supervisor approved the action (see agents/executor.py).
- "Chaos" settings make tools fail on purpose so the demo can show retries, fallbacks and replanning.
Every call is written to the trace.
"""
import json
import time
from datetime import date

from . import db, events, policy_engine


class ToolError(Exception):
    pass


def _today() -> date:
    return date.today()


def _days_between(a: str, b: str) -> int:
    return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days


# ---------------------------------------------------------------- read tools
def lookup_order(awb: str = "", phone: str = "", customer_id: str = "") -> dict:
    """Find shipments by AWB, by registered phone, or by customer id."""
    awb = (awb or "").strip().upper()
    if awb:
        o = db.one("SELECT * FROM orders WHERE awb=?", (awb,))
        if not o:
            return {"found": False, "message": f"No shipment with AWB {awb}"}
        c = db.one("SELECT * FROM customers WHERE id=?", (o["customer_id"],))
        return {"found": True, "orders": [o], "customer": c}
    c = None
    if phone:
        digits = "".join(ch for ch in phone if ch.isdigit())[-10:]
        c = db.one("SELECT * FROM customers WHERE phone=?", (digits,))
    elif customer_id:
        c = db.one("SELECT * FROM customers WHERE id=?", (customer_id,))
    if not c:
        return {"found": False, "message": "No customer matches that phone number / id"}
    orders = db.query("SELECT * FROM orders WHERE customer_id=? ORDER BY booked_on DESC", (c["id"],))
    return {"found": bool(orders), "orders": orders, "customer": c}


def get_tracking(awb: str) -> dict:
    """Carrier tracking API. Subject to chaos_tracking (down / stale)."""
    mode = db.get_setting("chaos_tracking")
    if mode == "down":
        time.sleep(0.4)
        raise ToolError("Tracking API timeout (HTTP 504 from tracking.blueheron.internal)")
    rows = db.query("SELECT ts, location, status, note FROM tracking WHERE awb=? ORDER BY ts", (awb.upper(),))
    if not rows:
        return {"awb": awb, "events": [], "message": "No tracking events"}
    if mode == "stale":
        rows = rows[:1]
    last = rows[-1]
    hours_since = round((time.time() - time.mktime(time.strptime(last["ts"], "%Y-%m-%dT%H:%M:%S"))) / 3600)
    return {"awb": awb, "events": rows, "latest": last, "hours_since_last_scan": hours_since,
            "stale": hours_since > 72 and last["status"] not in ("delivered",)}


def get_partner_status(awb: str) -> dict:
    """Last-known status from the delivery partner's app (fallback when tracking is unavailable)."""
    if db.get_setting("chaos_partner_app") == "down":
        raise ToolError("Partner app API unreachable")
    row = db.one("SELECT * FROM partner_pings WHERE awb=? ORDER BY ts DESC", (awb.upper(),))
    if not row:
        return {"awb": awb, "available": False, "message": "No recent partner app ping for this shipment"}
    return {"awb": awb, "available": True, "last_ping": row}


def get_proof_of_delivery(awb: str) -> dict:
    """Proof of delivery (OTP / GPS distance / photo) and its strength per POL-REF v3 §4."""
    row = db.one("SELECT * FROM pod WHERE awb=?", (awb.upper(),))
    if not row:
        return {"awb": awb, "available": False, "message": "No POD record (not delivered yet?)"}
    row["strength"] = policy_engine.pod_strength(row)
    return {"awb": awb, "available": True, **row}


def check_disruptions(city: str) -> dict:
    """Service disruptions affecting a city in the last 14 days (declared = force majeure per SOP-SLA §4)."""
    rows = db.query("SELECT city, kind, start, end, declared, note FROM disruptions WHERE lower(city)=lower(?)",
                    (city,))
    return {"city": city, "disruptions": rows}


def get_case_history(customer_id: str) -> dict:
    """Prior support contacts and compensation for a customer (fraud / repeat-contact signals)."""
    c = db.one("SELECT contacts_30d FROM customers WHERE id=?", (customer_id,))
    claims = db.query("SELECT kind, amount, awb, ts FROM ledger WHERE awb IN "
                      "(SELECT awb FROM orders WHERE customer_id=?)", (customer_id,))
    return {"customer_id": customer_id, "contacts_30d": (c or {}).get("contacts_30d", 0),
            "previous_compensation": claims}


def calculate_compensation(awb: str, issue: str) -> dict:
    """What policy allows for this shipment and issue (delay | lost | damaged | not_received).
    Deterministic implementation of POL-REF v3; the Resolution agent must not exceed it."""
    o = db.one("SELECT * FROM orders WHERE awb=?", (awb.upper(),))
    if not o:
        raise ToolError(f"Unknown AWB {awb}")
    c = db.one("SELECT * FROM customers WHERE id=?", (o["customer_id"],))
    disruptions = check_disruptions(o["dest_city"])["disruptions"]
    pod = db.one("SELECT * FROM pod WHERE awb=?", (o["awb"],))
    return policy_engine.compensation(o, c, issue, _today(), disruptions, pod)


def check_address_change(awb: str, new_pincode: str = "") -> dict:
    """Whether the delivery address can still be changed (SOP-ADR §1–§3)."""
    o = db.one("SELECT * FROM orders WHERE awb=?", (awb.upper(),))
    if not o:
        raise ToolError(f"Unknown AWB {awb}")
    return policy_engine.address_change_eligibility(o, new_pincode)


# ---------------------------------------------------------------- action tools (Executor only)
def _ledger(case_id, awb, kind, amount, detail):
    db.execute("INSERT INTO ledger(case_id, awb, kind, amount, detail, ts) VALUES (?,?,?,?,?,?)",
               (case_id, awb, kind, amount, json.dumps(detail, default=str), db.now()))


def _payments_up():
    if db.get_setting("chaos_payments") == "down":
        raise ToolError("Payments gateway unavailable (HTTP 503)")


def issue_refund(case_id: str, awb: str, amount: float, reason: str = "") -> dict:
    _payments_up()
    o = db.one("SELECT payment FROM orders WHERE awb=?", (awb,))
    method = "UPI / bank transfer (COD order)" if o and o["payment"] == "cod" else "original payment method"
    _ledger(case_id, awb, "refund", amount, {"reason": reason, "method": method})
    return {"ok": True, "refund_id": f"RF-{int(time.time()) % 100000:05d}", "amount": amount, "method": method,
            "eta": "3 business days" if "UPI" in method else "5–7 business days"}


def issue_voucher(case_id: str, awb: str, amount: float, reason: str = "") -> dict:
    code = f"HERON{int(amount)}-{int(time.time()) % 10000:04d}"
    _ledger(case_id, awb, "voucher", amount, {"reason": reason, "code": code})
    return {"ok": True, "voucher_code": code, "amount": amount, "valid_days": 90}


def create_reshipment(case_id: str, awb: str, reason: str = "") -> dict:
    new_awb = f"BH9{int(time.time()) % 100000:05d}"
    _ledger(case_id, awb, "reship", 0, {"reason": reason, "new_awb": new_awb})
    return {"ok": True, "new_awb": new_awb, "eta_days": 3}


def schedule_delivery(case_id: str, awb: str, kind: str = "reattempt", date_str: str = "") -> dict:
    o = db.one("SELECT reschedules FROM orders WHERE awb=?", (awb,))
    if o and o["reschedules"] >= 3:
        raise ToolError("Reschedule limit (3) reached — SOP-ADR §4")
    db.execute("UPDATE orders SET reschedules=reschedules+1 WHERE awb=?", (awb,))
    _ledger(case_id, awb, kind, 0, {"date": date_str})
    return {"ok": True, "kind": kind, "date": date_str or "next working day"}


def update_address(case_id: str, awb: str, new_address: str) -> dict:
    o = db.one("SELECT * FROM orders WHERE awb=?", (awb,))
    elig = policy_engine.address_change_eligibility(o, "")
    if not elig["eligible"]:
        raise ToolError(elig["reason"])
    db.execute("UPDATE orders SET address=? WHERE awb=?", (new_address, awb))
    _ledger(case_id, awb, "address_update", 0, {"new_address": new_address})
    return {"ok": True, "awb": awb, "new_address": new_address}


def open_partner_investigation(case_id: str, awb: str, note: str = "") -> dict:
    o = db.one("SELECT partner_id FROM orders WHERE awb=?", (awb,))
    pid = o["partner_id"] if o else None
    db.execute("UPDATE partners SET open_complaints=open_complaints+1 WHERE id=?", (pid,))
    db.execute("INSERT INTO outbox(case_id, channel, recipient, subject, body, ts) VALUES (?,?,?,?,?,?)",
               (case_id, "partner_app", pid, f"Investigation {awb}", note or "Please submit delivery statement + GPS log within 48 h.", db.now()))
    _ledger(case_id, awb, "partner_investigation", 0, {"partner": pid, "note": note})
    return {"ok": True, "investigation_id": f"INV-{int(time.time()) % 100000:05d}", "partner": pid, "sla_hours": 48}


def create_followup(case_id: str, awb: str = "", note: str = "", hours: int = 4) -> dict:
    _ledger(case_id, awb, "followup", 0, {"note": note, "due_hours": hours})
    return {"ok": True, "followup_due_hours": hours}


# ---------------------------------------------------------------- registry
def _schema(name, desc, props, required=()):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": list(required)}}}


S = {"type": "string"}
READ_TOOLS = {
    "lookup_order": (lookup_order, _schema("lookup_order", lookup_order.__doc__,
                                           {"awb": S, "phone": S, "customer_id": S})),
    "get_tracking": (get_tracking, _schema("get_tracking", get_tracking.__doc__, {"awb": S}, ["awb"])),
    "get_partner_status": (get_partner_status, _schema("get_partner_status", get_partner_status.__doc__,
                                                       {"awb": S}, ["awb"])),
    "get_proof_of_delivery": (get_proof_of_delivery, _schema("get_proof_of_delivery", get_proof_of_delivery.__doc__,
                                                             {"awb": S}, ["awb"])),
    "check_disruptions": (check_disruptions, _schema("check_disruptions", check_disruptions.__doc__,
                                                     {"city": S}, ["city"])),
    "get_case_history": (get_case_history, _schema("get_case_history", get_case_history.__doc__,
                                                   {"customer_id": S}, ["customer_id"])),
    "calculate_compensation": (calculate_compensation, _schema(
        "calculate_compensation", calculate_compensation.__doc__,
        {"awb": S, "issue": {"type": "string", "enum": ["delay", "lost", "damaged", "not_received"]}},
        ["awb", "issue"])),
    "check_address_change": (check_address_change, _schema("check_address_change", check_address_change.__doc__,
                                                           {"awb": S, "new_pincode": S}, ["awb"])),
}

ACTION_TOOLS = {
    "issue_refund": issue_refund, "issue_voucher": issue_voucher, "create_reshipment": create_reshipment,
    "schedule_delivery": schedule_delivery, "update_address": update_address,
    "open_partner_investigation": open_partner_investigation, "create_followup": create_followup,
}


def _short(result) -> str:
    s = json.dumps(result, default=str)
    return s if len(s) < 300 else s[:300] + "…"


def run(case_id: str, agent: str, name: str, args: dict, retries: int = 1) -> dict:
    """Run a tool with tracing and one retry. Never raises: failures come back as {"error": ...}."""
    fn = READ_TOOLS[name][0] if name in READ_TOOLS else ACTION_TOOLS.get(name)
    if fn is None:
        events.emit(case_id, agent, "tool_error", f"Unknown tool {name}", args)
        return {"error": f"unknown tool {name}"}
    if name in ACTION_TOOLS:
        args = {**args, "case_id": case_id}
    shown = {k: v for k, v in args.items() if k != "case_id"}
    for attempt in range(retries + 1):
        try:
            result = fn(**args)
            events.emit(case_id, agent, "tool", f"{name}({', '.join(f'{k}={v}' for k, v in shown.items())})",
                        {"args": shown, "result": result})
            return result
        except ToolError as e:
            events.emit(case_id, agent, "tool_error",
                        f"{name} failed (attempt {attempt + 1}/{retries + 1}): {e}", {"args": shown})
            last = str(e)
        except TypeError as e:  # bad arguments from the LLM
            events.emit(case_id, agent, "tool_error", f"{name}: bad arguments — {e}", {"args": shown})
            return {"error": f"bad arguments: {e}"}
    return {"error": last, "failed": True}
