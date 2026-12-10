"""Investigator agent: finds the shipment and gathers evidence with tools. The LLM decides which tools to call
for the task's goal; code then checks the evidence for conflicts, staleness and tool failures, and raises
triggers so the Planner can adapt (ask the customer, use a fallback source, re-plan)."""
from .. import events, llm, tools
from .common import add_trigger, finish_task, current_task, evidence_brief, j, order_brief, persist

INV_TOOLS = ["get_tracking", "get_partner_status", "get_proof_of_delivery", "check_disruptions", "get_case_history",
             "lookup_order"]

SYSTEM = """You are the Investigator agent of a parcel-delivery support desk. Use the tools to gather the facts
needed for the goal. Prefer facts from tools over the customer's claims; note disagreements. If a tool fails,
try an alternative source (e.g. get_partner_status when tracking is down). Never guess a location.
Final JSON: {"findings": "2-3 sentences of facts", "eta": "string or null", "conflicts": ["..."], "confidence": 0-1}"""


def _pick_order(orders, intents, text=""):
    """Choose the relevant shipment among a customer's orders, or None if ambiguous."""
    if len(orders) == 1:
        return orders[0]
    t = (text or "").lower()
    named = [o for o in orders if o["awb"].lower() in t or any(
        w in t for w in o["item"].lower().replace("(", " ").split() if len(w) > 3)]
    if len(named) == 1:
        return named[0]
    return None  # never assume which shipment the customer means


def find_order(state):
    case_id, facts = state["case_id"], state.get("facts") or {}
    ev = dict(state.get("evidence") or {})
    triggers = list(state.get("triggers") or [])
    if facts.get("awb"):
        res = tools.run(case_id, "investigator", "lookup_order", {"awb": facts["awb"]})
    elif facts.get("phone"):
        res = tools.run(case_id, "investigator", "lookup_order", {"phone": facts["phone"]})
    elif facts.get("customer_id"):
        res = tools.run(case_id, "investigator", "lookup_order", {"customer_id": facts["customer_id"]})
    else:
        res = {"found": False, "message": "no identifier"}

    if res.get("error"):
        return {"plan": finish_task(state, "failed", res["error"]),
                "triggers": add_trigger(state, "tool_failure", f"order lookup: {res['error']}")}
    if not res.get("found"):
        q = ("I couldn't find a shipment with that AWB. Could you double-check the tracking number (BH followed by "
             "6 digits) or share the phone number used for the booking?") if facts.get("awb") else \
            "Could you share your AWB / tracking number (BH followed by 6 digits) or the phone number used for the booking?"
        if facts.get("awb"):
            facts = {**facts, "awb": None}
        events.emit(case_id, "investigator", "decision", "Shipment not identified — need more information")
        persist(case_id, facts=facts)
        return {"facts": facts, "plan": finish_task(state, "done", res.get("message", "not found")),
                "triggers": add_trigger(state, "missing_info", q)}

    orders, customer = res["orders"], res.get("customer")
    ev.update(orders=orders, customer=customer)
    from .. import db as _db
    last = [m["text"] for m in _db.messages(case_id) if m["role"] == "customer"][-1:] or [""]
    order = _pick_order(orders, facts.get("intents") or [], last[0])
    if order is None:
        listing = "; ".join(f"{o['awb']} ({o['item']}, {o['status'].replace('_', ' ')})" for o in orders[:5])
        q = f"I can see {len(orders)} shipments on your account: {listing}. Which one is this about?"
        events.emit(case_id, "investigator", "decision", f"{len(orders)} shipments match — ambiguous, ask the customer",
                    {"orders": [o["awb"] for o in orders]})
        persist(case_id, evidence=ev)
        return {"evidence": ev, "plan": finish_task(state, "done", f"{len(orders)} candidate orders"),
                "triggers": add_trigger(state, "missing_info", q)}
    if len(orders) > 1:
        events.emit(case_id, "investigator", "decision",
                    f"Inferred {order['awb']} from {len(orders)} orders using the intent and status")
    facts = {**facts, "awb": order["awb"], "customer_id": order["customer_id"]}
    ev["order"] = order
    persist(case_id, evidence=ev, facts=facts, awb=order["awb"], customer_id=order["customer_id"])
    return {"evidence": ev, "facts": facts, "customer_id": order["customer_id"],
            "plan": finish_task(state, "done", order_brief(order)), "triggers": triggers}


def _rules_investigate(case_id, order, intents, call):
    call("get_tracking", {"awb": order["awb"]})
    if "get_tracking" in failed_or_empty(call):
        call("get_partner_status", {"awb": order["awb"]})
    if order["status"] == "delivered" and set(intents) & {"not_received", "damaged", "cod_issue", "partner_complaint"}:
        call("get_proof_of_delivery", {"awb": order["awb"]})
    if order["status"] != "delivered" or "delay" in intents:
        call("check_disruptions", {"city": order["dest_city"]})
    call("get_case_history", {"customer_id": order["customer_id"]})


def failed_or_empty(call):
    return {n for n, r in call.results.items() if r.get("error")}


def investigate(state):
    case_id, facts = state["case_id"], state.get("facts") or {}
    ev = dict(state.get("evidence") or {})
    order = ev.get("order")
    task = current_task(state) or {}
    if not order:
        return {"plan": finish_task(state, "failed", "no order identified"),
                "triggers": add_trigger(state, "missing_info",
                                        "Could you share your AWB / tracking number or registered phone number?")}

    def call(name, args):
        r = tools.run(case_id, "investigator", name, args)
        call.results[name] = r
        return r
    call.results = {}

    schemas = [tools.READ_TOOLS[n][1] for n in INV_TOOLS]
    out = llm.tool_loop(case_id, "investigator", "investigate", SYSTEM,
                        f"Goal: {task.get('goal')}\nCustomer says: {facts.get('summary')}\nIntents: {facts.get('intents')}\n"
                        f"Shipment: {order_brief(order)}\nCustomer id: {order['customer_id']}\n"
                        f"Known evidence:\n{evidence_brief(ev)}", schemas, call, tier="strong", max_steps=4)
    if out is None:
        _rules_investigate(case_id, order, facts.get("intents") or [], call)
        out = {}
    # essential evidence the LLM may have skipped
    if "get_tracking" not in call.results and "get_partner_status" not in call.results:
        call("get_tracking", {"awb": order["awb"]})
    if call.results.get("get_tracking", {}).get("error") and "get_partner_status" not in call.results:
        events.emit(case_id, "investigator", "decision", "Tracking API failed — switching to the partner app (SOP-SLA §5)")
        call("get_partner_status", {"awb": order["awb"]})
    if order["status"] == "delivered" and "not_received" in (facts.get("intents") or []) \
            and "get_proof_of_delivery" not in call.results:
        call("get_proof_of_delivery", {"awb": order["awb"]})
    if "get_case_history" not in call.results:
        call("get_case_history", {"customer_id": order["customer_id"]})

    r = call.results
    failures, conflicts, notes = [], list(out.get("conflicts") or []), []
    if "get_tracking" in r:
        if r["get_tracking"].get("error"):
            failures.append("Tracking API unavailable: " + r["get_tracking"]["error"])
        else:
            ev["tracking"] = {**r["get_tracking"], "source": "tracking API"}
            if r["get_tracking"].get("stale"):
                notes.append(f"Tracking stale: last scan {r['get_tracking']['hours_since_last_scan']} h ago "
                             "(SOP-SLA §3: raise hub query)")
    if "get_partner_status" in r:
        if r["get_partner_status"].get("error"):
            failures.append("Partner app unavailable: " + r["get_partner_status"]["error"])
        else:
            ev["partner_status"] = r["get_partner_status"]
            if "tracking" not in ev and r["get_partner_status"].get("available"):
                p = r["get_partner_status"]["last_ping"]
                ev["tracking"] = {"latest": {"ts": p["ts"], "location": p["location"], "status": p["status"]},
                                  "source": "partner app (fallback)"}
                notes.append("Location taken from the delivery partner app because tracking was unavailable.")
    if "get_proof_of_delivery" in r and not r["get_proof_of_delivery"].get("error"):
        ev["pod"] = r["get_proof_of_delivery"]
    if "check_disruptions" in r and not r["check_disruptions"].get("error"):
        ev["disruptions"] = r["check_disruptions"]["disruptions"]
    if "get_case_history" in r and not r["get_case_history"].get("error"):
        ev["history"] = r["get_case_history"]

    # code-level conflict detection (customer claim vs carrier data)
    intents = set(facts.get("intents") or [])
    if order["status"] == "delivered" and "not_received" in intents:
        strength = (ev.get("pod") or {}).get("strength", "none")
        c = f"Carrier marked {order['awb']} delivered but the customer says it was not received (POD {strength})"
        if not any("not received" in x for x in conflicts):
            conflicts.append(c)
    if order["status"] != "delivered" and "damaged" in intents:
        conflicts.append("Customer reports damage but the shipment is not delivered yet")
    ev.update(conflicts=conflicts, failures=failures, notes=notes, findings=out.get("findings"), eta=out.get("eta"))

    triggers = list(state.get("triggers") or [])
    have_location = bool(ev.get("tracking"))
    if failures and not have_location:
        triggers = add_trigger(state, "tool_failure", "; ".join(failures))
        status, result = "failed", "No tracking source available: " + "; ".join(failures)
    else:
        status = "done"
        latest = (ev.get("tracking") or {}).get("latest") or {}
        result = out.get("findings") or (f"Latest: {latest.get('status')} at {latest.get('location')}"
                                         + (f"; POD {ev['pod']['strength']}" if ev.get("pod") else ""))
        if conflicts:
            triggers = add_trigger(state, "conflict", conflicts[0])
    events.emit(case_id, "investigator", "decision" if status == "done" else "warning",
                f"Evidence: {result[:160]}", {"conflicts": conflicts, "failures": failures, "notes": notes})
    persist(case_id, evidence=ev)
    return {"evidence": ev, "plan": finish_task(state, status, result), "triggers": triggers}


def run(state):
    t = current_task(state) or {}
    return find_order(state) if t.get("type") == "find_order" else investigate(state)
