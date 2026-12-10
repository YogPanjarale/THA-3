"""Web layer tests: every page/partial renders against a throwaway DB, and the main POST flows call the
service API correctly. Service functions are monkeypatched, so no LLM / agents are needed."""
import json
import os

os.environ.setdefault("MOCK_LLM", "1")

import pytest
from fastapi.testclient import TestClient

from app import config, db, events, service

CASE = "CS-TEST01"


def _populate():
    db.init(reset=True)
    for c in [("C001", "Aarav Sharma", "Plus", "Mumbai"), ("C002", "Priya Nair", "Standard", "Kochi")]:
        db.execute("INSERT INTO customers(id,name,phone,email,tier,city) VALUES(?,?,?,?,?,?)",
                   (c[0], c[1], "9800000000", "x@example.com", c[2], c[3]))
    db.create_case(CASE, "C002", "chat")
    plan = [
        {"id": "t1", "type": "find_order", "agent": "investigator", "goal": "Find order", "depends_on": [],
         "status": "done", "result": "found", "round": 1},
        {"id": "t2", "type": "investigate", "agent": "investigator", "goal": "Tracking", "depends_on": ["t1"],
         "status": "superseded", "round": 1},
        {"id": "t3", "type": "investigate", "agent": "investigator", "goal": "Partner app", "depends_on": ["t1"],
         "status": "running", "round": 2},
    ]
    proposal = {"actions": [{"type": "refund", "amount": 3499, "params": {"method": "original"}, "reason": "lost"},
                            {"type": "voucher", "amount": 100, "params": {}, "reason": "goodwill"}],
                "rationale": "Parcel lost", "citations": ["POL-REF v3 §3"], "confidence": 0.7}
    db.update_case(CASE, plan=plan, proposal=proposal, qa={"verdict": "needs_human", "reasons": ["over limit"]},
                   evidence={"order": {"awb": "BH100245", "declared_value": 3499, "shipping_fee": 120},
                             "tracking": {"events": [{"ts": "2026-12-01T10:00:00", "location": "Kochi",
                                                      "status": "at_hub"}], "source": "tracking"},
                             "pod": {"otp_verified": 0, "gps_distance_m": 400, "photo": 0},
                             "conflicts": ["scan mismatch"], "failures": ["tracking down"]},
                   policy={"queries": ["lost parcel"], "rules": [{"citation": "POL-REF v3 §3", "rule": "refund"}],
                           "chunks": [{"citation": "POL-REF v2 §4", "title": "Old", "status": "superseded",
                                       "score": 0.5, "text": "old"}], "conflicts": []},
                   awb="BH100245", intents=["not_received"], status="waiting_approval", priority="P2")
    db.add_message(CASE, "customer", "Where is my parcel?")
    db.add_message(CASE, "assistant", "Checking.", {"kind": "reply", "citations": ["POL-REF v3 §3"]})
    db.add_message(CASE, "human_agent", "Supervisor here.")
    db.add_message(CASE, "system", "Escalated")
    for i, (agent, kind) in enumerate([("intake", "llm"), ("planner", "plan"), ("investigator", "tool_error"),
                                       ("planner", "replan"), ("qa", "approval"), ("system", "guard")]):
        events.emit(CASE, agent, kind, f"<script>step {i}</script>", {"i": i} if i % 2 else None)
    return db.create_approval(CASE, proposal, ["Refund exceeds ₹500 auto limit"])


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(config, "EVAL_DIR", tmp_path / "eval")
    monkeypatch.setattr(service, "is_busy", lambda case_id: False)
    monkeypatch.setattr(service, "llm_mode", lambda: "Mock (rule-based)")
    approval_id = _populate()
    from app.main import app
    c = TestClient(app)  # no `with`: skip lifespan (seeding / RAG index build)
    c.approval_id = approval_id
    return c


PAGES = ["/healthz", "/", f"/?case={CASE}", "/?case=CS-MISSING", "/console", "/console/metrics", "/console/queue",
         "/console/cases", "/console/cases?status=resolved", "/kb", "/kb/search?q=refund", "/kb/search?q=", "/eval",
         "/settings", "/static/app.css", "/static/htmx.min.js", "/static/htmx-ext-sse.js", "/static/app.js"] + \
        [f"/cases/{CASE}/{p}" for p in ("chat", "header", "plan", "trace", "evidence", "policy", "approval",
                                         "approval?edit=1")]


@pytest.mark.parametrize("url", PAGES)
def test_routes_render(client, url):
    r = client.get(url)
    assert r.status_code == 200, r.text[:500]


def test_workspace_content(client):
    html = client.get(f"/?case={CASE}").text
    assert f'sse-connect="/cases/{CASE}/stream?after=' in html
    assert "&lt;script&gt;step 0" in html and "<script>step" not in html  # trace titles are escaped
    assert "Priya Nair" in html


def test_partials_content(client):
    assert "Round 2" in client.get(f"/cases/{CASE}/plan").text
    assert "Human agent" in client.get(f"/cases/{CASE}/chat").text
    assert "/kb#POL-REF-v3-§3" in client.get(f"/cases/{CASE}/chat").text
    ap = client.get(f"/cases/{CASE}/approval").text
    assert "Approval needed" in ap and "₹3,499" in ap
    assert "scan mismatch" in client.get(f"/cases/{CASE}/evidence").text
    assert "superseded" in client.get(f"/cases/{CASE}/policy").text


def test_new_chat_starts_case(client, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "start_case", lambda cid, text, source="chat": calls.append((cid, text)) or "CS-NEW1")
    r = client.post("/chat", data={"text": "hello", "customer_id": "guest", "case_id": ""})
    assert r.status_code == 204 and r.headers["HX-Redirect"] == "/?case=CS-NEW1"
    assert calls == [(None, "hello")]


def test_chat_in_existing_case(client, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "post_customer_message", lambda cid, text: calls.append((cid, text)))
    r = client.post("/chat", data={"text": "any update?", "case_id": CASE})
    assert r.status_code == 200 and calls == [(CASE, "any update?")]


def test_reject_requires_note(client, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "supervisor_decide", lambda *a: calls.append(a))
    r = client.post(f"/approvals/{client.approval_id}/decide", data={"decision": "reject", "note": ""})
    assert r.status_code == 200 and "needs a feedback note" in r.text and not calls
    client.post(f"/approvals/{client.approval_id}/decide", data={"decision": "reject", "note": "wrong policy"})
    assert calls == [(client.approval_id, "reject", "wrong policy", None)]


def test_edit_decision_parses_actions(client, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "supervisor_decide", lambda *a: calls.append(a))
    data = {"decision": "edit", "note": "smaller", "a_type": ["refund", "voucher"], "a_amount": ["400", "50"],
            "a_reason": ["r1", "r2"], "a_params": [json.dumps({"method": "original"}), "{}"], "a_keep": ["0"]}
    r = client.post(f"/approvals/{client.approval_id}/decide", data=data)
    assert r.status_code == 200
    (aid, decision, note, edited), = calls
    assert decision == "edit" and edited == [{"type": "refund", "amount": 400.0,
                                              "params": {"method": "original"}, "reason": "r1"}]


def test_queue_approve(client, monkeypatch):
    calls = []
    monkeypatch.setattr(service, "supervisor_decide", lambda *a: calls.append(a))
    r = client.post(f"/approvals/{client.approval_id}/decide", data={"decision": "approve", "return": "queue"})
    assert r.status_code == 200 and calls[0][1] == "approve"


def test_supervisor_actions(client, monkeypatch):
    seen = []
    monkeypatch.setattr(service, "supervisor_reply", lambda cid, text: seen.append(("reply", text)))
    monkeypatch.setattr(service, "supervisor_handback", lambda cid, note: seen.append(("handback", note)))
    monkeypatch.setattr(service, "close_case", lambda cid, note="": seen.append(("close", note)))
    assert client.post(f"/cases/{CASE}/reply", data={"text": "hi"}).status_code == 200
    assert client.post(f"/cases/{CASE}/handback", data={"note": "offer reship"}).status_code == 200
    assert client.post(f"/cases/{CASE}/close", data={}).status_code == 200
    assert seen == [("reply", "hi"), ("handback", "offer reship"), ("close", "")]


def test_settings_save(client):
    r = client.post("/settings", data={"llm_present": "1", "auto_approve_limit": "750", "min_confidence": "0.7",
                                       "chaos_tracking": "down", "chaos_partner_app": "ok", "chaos_payments": "ok"})
    assert r.status_code == 200
    s = db.all_settings()
    assert s["auto_approve_limit"] == "750" and s["chaos_tracking"] == "down" and s["llm_enabled"] == "0"
    client.post("/settings", data={"llm_present": "1", "llm_enabled": "1", "min_confidence": "5"})
    s = db.all_settings()
    assert s["llm_enabled"] == "1" and s["min_confidence"] == "0.7"  # invalid value rejected


def test_scenario_and_reset(client, monkeypatch):
    monkeypatch.setattr(service, "run_scenario", lambda name: "CS-SCN1")
    monkeypatch.setattr(service, "reset_demo", lambda: None)
    assert client.post("/scenarios/delay").headers["HX-Redirect"] == "/?case=CS-SCN1"
    assert client.post("/reset").headers["HX-Redirect"] == "/"


def test_eval_page_with_results(client):
    d = config.EVAL_DIR / "results"
    d.mkdir(parents=True)
    (d / "latest.json").write_text(json.dumps({"summary": {"pass_rate": 0.9}, "rows": [
        {"scenario": "delay", "pass": True}, {"scenario": "lost", "pass": False}]}), encoding="utf-8")
    html = client.get("/eval").text
    assert "1 passed" in html and "1 failed" in html


def test_portal_flow(client):
    r = client.get("/portal")
    assert r.status_code == 200 and "Help centre" in r.text and "Live trace" not in r.text
    r = client.post("/portal/chat", data={"text": "Where is BH100231?", "customer_id": "C001"})
    assert r.status_code == 204 and r.headers["HX-Redirect"].startswith("/portal?case=")
    cid = r.headers["HX-Redirect"].split("=")[1]
    page = client.get(f"/portal?case={cid}")
    assert page.status_code == 200 and cid in page.text and "Supervisor" not in page.text
    assert client.get(f"/portal/cases/{cid}/chat").status_code == 200
    assert client.get("/portal?customer=C001").status_code == 200
