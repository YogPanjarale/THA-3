"""Communicator agent: writes what the customer reads — clarifying questions and final replies — grounded in
the evidence, executed actions and cited policy (GUIDE-COMM). It may not promise anything that was not done."""
from .. import config, db, events, llm
from .common import conversation, current_task, evidence_brief, finish_task, j, persist, rules_brief

SIGN = f"— {config.ASSISTANT_NAME} (AI) · {config.COMPANY}"

SYSTEM = f"""You are the Communicator agent of {config.COMPANY}'s support desk, writing to a customer in chat.
Follow the communication guidelines: empathetic, no blame, plain language, mention the AWB, concrete timelines,
only describe as done what is in "Executed actions" (never claim a query, investigation, refund or
call that is not listed there), never promise anything beyond those actions, never share partner phone numbers or internal
investigation details, never state a location or date that is not in the evidence. Refer to the policy citation
in brackets when you state a rule, e.g. [POL-REF v3 §2]. 60-130 words. Do not sign; a signature is added.
Return JSON: {{"reply": "...", "citations": ["..."]}}"""


def _fmt(a, res) -> str:
    t = a["type"]
    amt = f"₹{a['amount']:,.0f}" if a.get("amount") else ""
    return {
        "refund": f"a refund of {amt} to your {res.get('method', 'original payment method')} ({res.get('eta', '5–7 business days')})",
        "voucher": f"a {amt} voucher (code {res.get('voucher_code', '')}, valid 90 days)",
        "reship": f"a free replacement shipment (new AWB {res.get('new_awb', '')}, about {res.get('eta_days', 3)} days)",
        "reattempt": "a fresh delivery attempt on the next working day",
        "reschedule": "your delivery rescheduled",
        "hold_at_hub": "your parcel held at the hub for pickup (up to 7 days)",
        "address_update": f"the delivery address updated to {res.get('new_address', '')}",
        "partner_investigation": "an investigation with our delivery team (outcome within 48 hours)",
        "followup": f"a follow-up from our team within {a.get('params', {}).get('hours', 4)} hours",
    }.get(t, t)


def _template_reply(state) -> tuple[str, list[str]]:
    facts, ev = state.get("facts") or {}, state.get("evidence") or {}
    order = ev.get("order") or {}
    executed = state.get("executed") or []
    proposal = state.get("proposal") or {}
    tr = (ev.get("tracking") or {}).get("latest") or {}
    parts = []
    name = (ev.get("customer") or {}).get("name", "").split(" ")[0]
    parts.append(f"Hi {name}," if name else "Hi,")
    if order:
        parts.append(f"I checked your shipment {order['awb']} ({order['item']}).")
    if tr:
        src = (ev.get("tracking") or {}).get("source", "")
        parts.append(f"Its latest status is '{tr.get('status', '').replace('_', ' ')}' at {tr.get('location')}"
                     + (f" ({tr.get('ts', '')[:16].replace('T', ' ')})" if tr.get("ts") else "")
                     + (" according to our delivery partner's app" if "fallback" in src else "") + ".")
    elif ev.get("failures"):
        parts.append("Our tracking systems are temporarily unavailable, so I can't confirm its exact location "
                     "right now and I won't guess [SOP-SLA v4 §5].")
    cites = []
    calc = proposal.get("calculator") or {}
    for issue, c in calc.items():
        if issue == "lost" and not c.get("lost_confirmed"):
            continue
        for n in c.get("notes", []):
            parts.append(n)
        cites += c.get("citations", [])
    if executed:
        parts.append("I've arranged " + "; ".join(_fmt(e["action"], e["result"]) for e in executed) + ".")
    elif proposal.get("actions") and all(a["type"] == "none" for a in proposal["actions"]):
        parts.append("I'm sorry for the inconvenience.")
    rules = [r for r in (state.get("policy") or {}).get("rules") or [] if not r["citation"].startswith("GUIDE")]
    if rules and not executed and not calc:
        parts.append(rules[0]["rule"] + f" [{rules[0]['citation']}]")
        cites.append(rules[0]["citation"])
    if cites:
        parts.append("Policy reference: " + ", ".join(dict.fromkeys(cites)) + ".")
    return " ".join(parts), list(dict.fromkeys(cites))


def reply(state):
    case_id = state["case_id"]
    executed = state.get("executed") or []
    pending = state.get("approval") or {}
    facts = state.get("facts") or {}
    out = llm.chat_json(case_id, "communicator", "write reply", SYSTEM,
                        f"Conversation:\n{conversation(case_id)}\n\nCase facts: {j({k: facts.get(k) for k in ('intents', 'preferred_resolution', 'summary')})}\n"
                        f"Evidence:\n{evidence_brief(state.get('evidence'))}\nApplicable policy:\n{rules_brief(state.get('policy'))}\n"
                        f"Executed actions (these are DONE): {j([{'action': e['action'], 'result': e['result']} for e in executed])}\n"
                        f"Decision rationale: {(state.get('proposal') or {}).get('rationale')}\n"
                        f"Supervisor decision note: {pending.get('note') or '-'}", tier="fast", max_tokens=700)
    if out and out.get("reply"):
        norm = lambda s: s.replace("\u202f", " ").replace("\u00a0", " ").replace("\u2011", "-")
        text = norm(out["reply"].strip())
        cites = [norm(c).strip("[] ") for c in out.get("citations") or [] if isinstance(c, str)]
    else:
        text, cites = _template_reply(state)
    text = f"{text}\n\n{SIGN}"
    db.add_message(case_id, "assistant", text, {"citations": cites, "kind": "reply"})
    events.emit(case_id, "communicator", "message", "Replied to customer", {"citations": cites})
    return {"plan": finish_task(state, "done", "reply sent")}


def ask(state):
    case_id = state["case_id"]
    task = current_task(state) or {}
    q = task.get("goal") or "Could you share your AWB / tracking number?"
    out = llm.chat_text(case_id, "communicator", "phrase question",
                        "Rewrite this clarifying question for a customer in one or two friendly sentences. Keep every "
                        "AWB and detail exactly. Output only the question.",
                        f"Customer's last message context:\n{conversation(case_id, 3)}\n\nQuestion: {q}", tier="fast",
                        max_tokens=200)
    text = out or q
    db.add_message(case_id, "assistant", text, {"kind": "question"})
    events.emit(case_id, "communicator", "message", "Asked the customer for missing information", {"question": text})
    persist(case_id, status="waiting_customer")
    return {"plan": finish_task(state, "done", "question sent — waiting for customer"), "status": "waiting_customer"}


def run(state):
    t = current_task(state) or {}
    return ask(state) if t.get("type") == "ask_customer" else reply(state)
