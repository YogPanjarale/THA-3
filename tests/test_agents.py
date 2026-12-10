"""Agent and policy tests (mock mode): code-enforced policy, planner guardrails and full scenario runs."""
from datetime import date, timedelta

import pytest

from app import db, policy_engine, rag, seed, service
from app.agents import planner
from eval.run_eval import CASES, run_case


@pytest.fixture(scope="module", autouse=True)
def data():
    seed.seed(reset=True)
    rag.build_index()


def _order(**kw):
    o = dict(awb="BH000001", declared_value=3000, shipping_fee=100, status="in_transit", promised_on=None,
             delivered_on=None, pincode="411001", dest_city="Pune")
    o.update(kw)
    return o


def test_delay_compensation_by_tier():
    today = date.today()
    promised = (today - timedelta(days=3)).isoformat()
    std = policy_engine.compensation(_order(promised_on=promised), {"tier": "standard"}, "delay", today, [], None)
    plus = policy_engine.compensation(_order(promised_on=promised), {"tier": "plus"}, "delay", today, [], None)
    biz = policy_engine.compensation(_order(promised_on=promised), {"tier": "business"}, "delay", today, [], None)
    assert std["options"] == [{"type": "voucher", "amount": 50, "note": "50% of shipping fee (standard)"}]
    assert plus["options"][0]["amount"] == 100
    assert biz["options"][0]["type"] == "refund"


def test_declared_disruption_days_do_not_count():
    today = date.today()
    o = _order(promised_on=(today - timedelta(days=3)).isoformat())
    dis = [{"declared": 1, "start": (today - timedelta(days=5)).isoformat(), "end": (today - timedelta(days=1)).isoformat()}]
    out = policy_engine.compensation(o, {"tier": "standard"}, "delay", today, dis, None)
    assert out["excluded_days"] == 2 and out["options"] == []


def test_pod_strength():
    assert policy_engine.pod_strength({"otp_verified": 1}) == "strong"
    assert policy_engine.pod_strength({"otp_verified": 0, "gps_distance_m": 50, "photo": 1}) == "strong"
    assert policy_engine.pod_strength({"otp_verified": 0, "gps_distance_m": 850, "photo": 0}) == "weak"


def test_approval_reasons_and_validation():
    s = db.all_settings()
    acts = [{"type": "refund", "amount": 900}]
    assert any("above the AI limit" in r for r in policy_engine.approval_reasons(acts, {}, {}, 0.9, s, _order()))
    assert policy_engine.approval_reasons([{"type": "voucher", "amount": 100}], {}, {}, 0.9, s, _order()) == []
    assert policy_engine.approval_reasons([{"type": "partner_investigation"}], {}, {}, 0.9, s, _order())
    errs = policy_engine.validate([{"type": "refund", "amount": 5000}], [{"type": "refund", "amount": 3000}], _order())
    assert errs and "exceeds" in errs[0]
    assert policy_engine.validate([{"type": "teleport"}], [], _order())


def test_planner_guardrails():
    state = {"case_id": "X", "facts": {"intents": ["damaged"], "sensitive": []}, "evidence": {"order": {"awb": "BH1"}}}
    specs = planner._validate([{"ref": "a", "type": "propose_resolution"}, {"ref": "b", "type": "execute_actions"}], state)
    types = [s["type"] for s in specs]
    assert types.index("qa_review") < types.index("execute_actions") and types[-1] == "reply_customer"
    sens = {**state, "facts": {"intents": ["partner_complaint"], "sensitive": ["partner_misconduct"]}}
    specs = planner._validate([{"ref": "a", "type": "propose_resolution"}], sens)
    assert specs[-1]["type"] == "escalate_human"
    assert "propose_resolution" not in [s["type"] for s in specs]


@pytest.mark.parametrize("name", list(CASES))
def test_scenario(name):
    service.reset_demo()
    r = run_case(name, CASES[name], service, db)
    for k in ("chaos_tracking", "chaos_partner_app", "chaos_payments"):
        db.set_setting(k, "ok")
    failed = [c for c in r["checks"] if not c["ok"]]
    assert not failed, failed
