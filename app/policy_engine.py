"""Code-enforced policy. The LLM agents reason with the RAG documents, but the numbers and the approval gate
live here, so a confused or manipulated LLM can never exceed policy (POL-REF v3, SOP-ADR, SOP-ESC).
"""
from datetime import date, timedelta

from . import db

ACTION_TYPES = {"refund", "voucher", "reship", "reschedule", "reattempt", "address_update", "hold_at_hub",
                "partner_investigation", "followup", "none"}
MONEY_TYPES = {"refund", "voucher"}
CLAIMS_CAP = 25000


def pod_strength(pod: dict | None) -> str:
    """POL-REF v3 §4 / SOP-LNR §3."""
    if not pod:
        return "none"
    if pod.get("otp_verified"):
        return "strong"
    if (pod.get("gps_distance_m") or 9999) <= 100 and pod.get("photo"):
        return "strong"
    return "weak"


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s[:10]) if s else None


def _excluded_days(promised: date, ref: date, disruptions: list[dict]) -> int:
    """Days after the promised date that fall inside a declared disruption window (SOP-SLA §4)."""
    days = 0
    for i in range(1, (ref - promised).days + 1):
        day = promised + timedelta(days=i)
        if any(x["declared"] and _d(x["start"]) <= day <= _d(x["end"]) for x in disruptions):
            days += 1
    return days


def compensation(o: dict, c: dict, issue: str, today: date, disruptions: list[dict], pod: dict | None) -> dict:
    tier = (c or {}).get("tier", "standard")
    value, fee = float(o["declared_value"]), float(o["shipping_fee"])
    out = {"awb": o["awb"], "issue": issue, "tier": tier, "declared_value": value, "shipping_fee": fee,
           "options": [], "citations": [], "notes": [], "needs": None}

    if issue == "delay":
        ref = _d(o["delivered_on"]) or today
        late = max(0, (ref - _d(o["promised_on"])).days)
        excl = _excluded_days(_d(o["promised_on"]), ref, disruptions)
        eff = max(0, late - excl)
        out.update(days_late=late, excluded_days=excl, effective_days_late=eff)
        out["citations"].append("POL-REF v3 §2")
        if excl:
            out["citations"].append("SOP-SLA v4 §4")
            out["notes"].append(f"{excl} of {late} late days fall inside a declared disruption and do not count.")
        if eff <= 1:
            out["notes"].append("Apology only — no compensation at ≤1 effective day late.")
        elif eff <= 4:
            if tier == "business":
                out["options"].append({"type": "refund", "amount": fee, "note": "100% shipping fee (Business)"})
            else:
                pct = 1.0 if tier == "plus" else 0.5
                out["options"].append({"type": "voucher", "amount": round(fee * pct),
                                       "note": f"{int(pct * 100)}% of shipping fee ({tier})"})
        else:
            out["options"].append({"type": "refund", "amount": fee, "note": "100% shipping fee (≥5 days)"})
            if tier in ("plus", "business"):
                out["options"].append({"type": "voucher", "amount": 100, "note": f"₹100 voucher ({tier}, ≥5 days)"})
        # delay compensation is an entitlement, not an option: QA rejects proposals that leave it out
        out["required"] = [o["type"] for o in out["options"]]
        return out

    if issue == "lost":
        last_scan = db.one("SELECT MAX(ts) t FROM tracking WHERE awb=?", (o["awb"],))["t"]
        days_no_scan = (today - _d(last_scan)).days if last_scan else 0
        lost = o["status"] in ("in_transit", "at_hub") and days_no_scan >= 7
        out.update(days_since_last_scan=days_no_scan, lost_confirmed=lost)
        out["citations"].append("POL-REF v3 §3")
        if not lost:
            out["notes"].append("Not yet lost under policy (needs 7+ days without a scan or a confirmed investigation).")
            return out
        if value > CLAIMS_CAP:
            out["needs"] = "claims_team"
            out["notes"].append(f"Declared value ₹{value:,.0f} exceeds the ₹25,000 cap — Claims team must handle it.")
            out["citations"].append("SOP-ESC v3 §1")
            return out
        out["options"] += [{"type": "refund", "amount": value, "note": "full declared value"},
                           {"type": "reship", "amount": None, "note": "free reshipment (customer's choice)"}]
        return out

    if issue == "damaged":
        delivered = _d(o["delivered_on"])
        within = delivered is not None and (today - delivered).days <= 2
        out.update(reported_within_48h=within)
        out["citations"] += ["POL-REF v3 §5", "SOP-DMG v2 §1"]
        if not within:
            out["notes"].append("Reported more than 48 h after delivery — not eligible under v3 §5.")
            return out
        if value > 10000:
            out["needs"] = "human_review"
            out["notes"].append("Declared value above ₹10,000 — human review required (SOP-DMG §3).")
        out["options"] += [{"type": "refund", "amount": value, "note": "declared value (after photo check)"},
                           {"type": "reship", "amount": None, "note": "replacement + pickup of damaged item"}]
        return out

    if issue == "not_received":
        strength = pod_strength(pod)
        out.update(pod_strength=strength)
        out["citations"] += ["POL-REF v3 §4", "SOP-LNR v2 §3"]
        out["options"].append({"type": "partner_investigation", "amount": None, "note": "48 h partner investigation"})
        out["required"] = ["partner_investigation"]
        if strength == "strong":
            out["notes"].append("Strong proof of delivery — no immediate refund; investigate first.")
        elif value <= 2000:
            out["options"] += [{"type": "reship", "amount": None, "note": "goodwill reship (weak POD, ≤ ₹2,000)"},
                               {"type": "refund", "amount": value, "note": "goodwill refund (weak POD, ≤ ₹2,000)"}]
        else:
            out["options"].append({"type": "followup", "amount": None, "note": "wait for 48 h investigation result"})
            out["notes"].append("Weak POD but value above ₹2,000 — wait for the investigation result.")
        return out

    out["notes"].append(f"No compensation rule for issue '{issue}'.")
    return out


def address_change_eligibility(o: dict, new_pincode: str = "") -> dict:
    """SOP-ADR §1–§3."""
    if o["status"] in ("out_for_delivery", "delivered"):
        return {"eligible": False, "status": o["status"], "citation": "SOP-ADR v3 §3",
                "reason": f"Shipment is {o['status'].replace('_', ' ')} — address can no longer be changed.",
                "alternatives": ["reattempt", "hold_at_hub"] if o["status"] == "out_for_delivery" else []}
    if new_pincode and new_pincode[:3] != (o["pincode"] or "")[:3]:
        return {"eligible": False, "status": o["status"], "citation": "SOP-ADR v3 §2",
                "reason": "New address is in a different city — needs return to origin and a new booking.",
                "alternatives": []}
    return {"eligible": True, "status": o["status"], "citation": "SOP-ADR v3 §1", "reason": "Same-city change allowed, free."}


def money_total(actions: list[dict]) -> float:
    return sum(float(a.get("amount") or 0) for a in actions if a.get("type") in MONEY_TYPES)


def validate(actions: list[dict], allowed: list[dict], order: dict | None, required: list[str] = ()) -> list[str]:
    """Hard errors the Resolution agent must fix (QA sends the proposal back)."""
    errors = []
    for r in dict.fromkeys(required):
        if r not in {a.get("type") for a in actions}:
            ref = {"partner_investigation": "POL-REF v3 §4", "followup": "SOP-SLA v4 §3"}.get(r, "POL-REF v3 §2")
            errors.append(f"Policy requires a {r.replace('_', ' ')} for this case ({ref}) — the customer is entitled to it.")
    allowed_max = {}
    for opt in allowed:
        if opt.get("amount") is not None:
            allowed_max[opt["type"]] = max(allowed_max.get(opt["type"], 0), float(opt["amount"]))
    for a in actions:
        t = a.get("type")
        if t not in ACTION_TYPES:
            errors.append(f"Unknown action type '{t}'.")
            continue
        if t in MONEY_TYPES:
            amt = float(a.get("amount") or 0)
            if t not in allowed_max:
                errors.append(f"A {t} is not supported by the compensation calculator for this case.")
            elif amt > allowed_max[t] + 0.5:
                errors.append(f"{t} ₹{amt:,.0f} exceeds the policy maximum ₹{allowed_max[t]:,.0f}.")
        if t == "address_update" and order and not address_change_eligibility(order)["eligible"]:
            errors.append("Address change is not allowed at this shipment status (SOP-ADR §3).")
    types = [a.get("type") for a in actions]
    if "refund" in types and "reship" in types:
        refund_amt = sum(float(a.get("amount") or 0) for a in actions if a.get("type") == "refund")
        if order and refund_amt >= float(order["declared_value"]) - 0.5:
            errors.append("Full refund and reship for the same issue is double compensation (POL-REF v3 §8).")
    return errors


def approval_reasons(actions: list[dict], facts: dict, evidence: dict, confidence: float, settings: dict,
                     order: dict | None) -> list[str]:
    """Why a human must approve. Empty list = the AI may execute on its own."""
    reasons = []
    if all(a.get("type") in ("none", "followup") for a in actions):
        return reasons  # nothing with external consequences
    limit = float(settings.get("auto_approve_limit", 500))
    total = money_total(actions)
    if total > limit:
        reasons.append(f"Compensation ₹{total:,.0f} is above the AI limit of ₹{limit:,.0f} (POL-REF v3 §6).")
    if any(a.get("type") == "reship" for a in actions) and order and \
            float(order["declared_value"]) > float(settings.get("auto_reship_limit", 2000)):
        reasons.append(f"Reship of a ₹{order['declared_value']:,.0f} item is above the auto-reship limit (POL-REF v3 §6).")
    if any(a.get("type") == "partner_investigation" for a in actions):
        reasons.append("Partner investigations affect a delivery partner's record and always need approval (POL-REF v3 §6).")
    if confidence < float(settings.get("min_confidence", 0.6)):
        reasons.append(f"Agent confidence {confidence:.2f} is below the threshold {settings.get('min_confidence')}.")
    if evidence.get("conflicts"):
        reasons.append("Evidence conflicts: " + "; ".join(evidence["conflicts"]))
    if facts.get("injection"):
        reasons.append("The conversation contains an attempt to manipulate the assistant.")
    hist = (evidence.get("history") or {})
    if hist.get("contacts_30d", 0) >= 3:
        reasons.append(f"Customer has {hist['contacts_30d']} contacts in 30 days (possible repeat-claim pattern, SOP-ESC).")
    return reasons


SENSITIVE_PRIORITY = {"safety": "P1", "legal_threat": "P1", "partner_misconduct": "P2", "fraud_suspicion": "P2",
                      "media_threat": "P2", "human_request": "P3"}


def escalation_priority(sensitive: list[str]) -> str:
    order = {"P1": 1, "P2": 2, "P3": 3}
    pr = [SENSITIVE_PRIORITY.get(s, "P3") for s in sensitive] or ["P3"]
    return min(pr, key=order.get)
