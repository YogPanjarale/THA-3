"""LangGraph wiring. The Planner is the hub: after every agent step control returns to it, and it decides what
runs next (or re-plans). Two nodes pause the graph with interrupt() for humans:
  wait_customer   — the assistant asked a question and waits for the customer's answer
  wait_supervisor — an action needs approval; the supervisor approves / edits / rejects
A customer message that arrives while an approval is pending supersedes it (requirements changed).
State is checkpointed in SQLite, so a case can wait for hours for a human.

  START ─► (intake | planner)
  intake ─► planner ─► investigator | policy | resolution | qa | executor | communicator
                     | ask_customer ─► wait_customer ─► intake
                     | request_approval ─► wait_supervisor ─► planner | intake
                     | escalate ─► END   | finish ─► END
  every agent ─► planner
"""
import sqlite3
from typing import Any, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from . import config, db, events, policy_engine
from .agents import common, communicator, executor, intake, investigator, planner, policy_agent, qa, resolution


class CaseState(TypedDict, total=False):
    case_id: str
    customer_id: str | None
    pending_text: str | None
    facts: dict
    plan: list
    evidence: dict
    policy: dict
    proposal: dict | None
    qa: dict
    approval: dict | None
    executed: list
    failed_actions: list
    triggers: list
    current: str | None
    next: str
    status: str
    steps: int
    replans: int
    revisions: int
    supervisor_notes: list


# ------------------------------------------------------------------ human-in-the-loop nodes
def request_approval(state):
    case_id = state["case_id"]
    proposal, qa_ = state.get("proposal") or {}, state.get("qa") or {}
    aid = db.create_approval(case_id, {k: proposal.get(k) for k in ("actions", "rationale", "citations", "confidence",
                                                                    "customer_summary")}, qa_.get("reasons") or [])
    events.emit(case_id, "supervisor", "approval", f"Approval #{aid} requested: " + "; ".join(qa_.get("reasons") or [])[:180],
                {"approval_id": aid, "actions": proposal.get("actions")})
    tier = ((state.get("evidence") or {}).get("customer") or {}).get("tier", "standard")
    within = {"standard": "4 hours", "plus": "2 hours", "business": "1 hour"}.get(tier, "4 hours")
    db.add_message(case_id, "assistant",
                   f"Thanks for your patience. I've prepared a resolution for your case and it's with a team member "
                   f"for a quick review, which our policy requires for this kind of action. You'll hear back within "
                   f"{within}. You can keep chatting here if anything changes.\n\n{communicator.SIGN}",
                   {"kind": "holding", "citations": ["POL-REF v3 §6", "SOP-SLA v4 §2"]})
    common.persist(case_id, status="waiting_approval")
    return {"approval": {"id": aid, "status": "pending"}, "status": "waiting_approval"}


def wait_supervisor(state):
    payload: dict[str, Any] = interrupt({"kind": "supervisor", "approval_id": (state.get("approval") or {}).get("id")})
    case_id = state["case_id"]
    approval = dict(state.get("approval") or {})
    if payload.get("source") == "customer":
        db.decide_approval(approval["id"], "superseded", "system", "customer changed the request")
        events.emit(case_id, "supervisor", "approval", f"Approval #{approval['id']} superseded — customer sent a new message")
        plan = common.finish_task(state, "superseded", "customer changed the request")
        return {"pending_text": payload["text"], "approval": None, "plan": plan, "status": "active"}

    decision, note = payload.get("decision"), payload.get("note", "")
    notes = list(state.get("supervisor_notes") or []) + ([note] if note else [])
    db.bump_case(case_id, "human_touches")
    common.persist(case_id, status="active")
    if decision in ("approve", "edit"):
        proposal = dict(state.get("proposal") or {})
        if decision == "edit" and payload.get("edited_actions") is not None:
            proposal["actions"] = payload["edited_actions"]
            common.persist(case_id, proposal=proposal)
        approval.update(status="approved" if decision == "approve" else "edited", note=note)
        events.emit(case_id, "supervisor", "approval", f"Supervisor {'approved' if decision == 'approve' else 'edited and approved'}"
                    f" #{approval['id']}" + (f" — “{note}”" if note else ""), {"actions": proposal.get("actions")})
        return {"approval": approval, "proposal": proposal, "supervisor_notes": notes, "status": "active",
                "plan": common.finish_task(state, "done", approval["status"] + (f": {note}" if note else "")),
                "triggers": [{"type": "approved", "detail": note}]}
    approval.update(status="rejected", note=note)
    events.emit(case_id, "supervisor", "approval", f"Supervisor rejected #{approval['id']}: “{note}”")
    return {"approval": approval, "supervisor_notes": notes, "status": "active",
            "plan": common.finish_task(state, "done", f"rejected: {note}"),
            "triggers": common.add_trigger(state, "rejected", note or "rejected by supervisor")}


def wait_customer(state):
    payload = interrupt({"kind": "customer"})
    return {"pending_text": payload.get("text", ""), "status": "waiting_customer"}


def escalate(state):
    case_id = state["case_id"]
    facts, ev = state.get("facts") or {}, state.get("evidence") or {}
    task = common.current_task(state) or {}
    pri = policy_engine.escalation_priority(facts.get("sensitive") or [])
    if "Claims" in (task.get("goal") or "") or "cap" in (task.get("goal") or ""):
        pri = "P2"
    hours = {"P1": "1 hour", "P2": "4 hours", "P3": "24 hours"}[pri]
    handoff = {"reason": task.get("goal"), "priority": pri, "summary": facts.get("summary"),
               "order": (ev.get("order") or {}).get("awb"), "evidence": common.evidence_brief(ev),
               "policy": [r["citation"] for r in (state.get("policy") or {}).get("rules") or []]}
    events.emit(case_id, "supervisor", "approval", f"Escalated to a human ({pri}): {task.get('goal')}", handoff)
    msg = ("I'm sorry about this experience. I've passed your case to a senior member of our support team"
           f" with all the details, so you won't need to repeat yourself. They'll contact you within {hours} "
           f"[SOP-ESC v3]. Your reference is {case_id}.\n\n{communicator.SIGN}")
    db.add_message(case_id, "assistant", msg, {"kind": "escalation", "citations": ["SOP-ESC v3 §1"]})
    common.persist(case_id, status="escalated", priority=pri)
    return {"status": "escalated", "plan": common.finish_task(state, "done", f"handed to human ({pri})")}


def finish(state):
    case_id = state["case_id"]
    events.emit(case_id, "planner", "info", "All tasks complete — case resolved")
    common.persist(case_id, status="resolved")
    return {"status": "resolved"}


# ------------------------------------------------------------------ routing
def route_start(state):
    return "intake" if state.get("pending_text") else "planner"


def route_planner(state):
    return state.get("next", "finish")


def route_after_supervisor(state):
    return "intake" if state.get("pending_text") else "planner"


def _persisting(fn):
    """Mirror every plan change to the cases row, whichever node made it."""
    def node(state):
        out = fn(state) or {}
        if "plan" in out:
            common.persist(state["case_id"], plan=out["plan"])
        return out
    node.__name__ = getattr(fn, "__name__", "node")
    return node


def build(checkpointer=None):
    g = StateGraph(CaseState)
    _add = g.add_node
    g.add_node = lambda name, fn: _add(name, _persisting(fn))
    g.add_node("intake", intake.run)
    g.add_node("planner", planner.run)
    g.add_node("investigator", investigator.run)
    g.add_node("policy", policy_agent.run)
    g.add_node("resolution", resolution.run)
    g.add_node("qa", qa.run)
    g.add_node("executor", executor.run)
    g.add_node("communicator", communicator.run)
    g.add_node("ask_customer", communicator.run)
    g.add_node("wait_customer", wait_customer)
    g.add_node("request_approval", request_approval)
    g.add_node("wait_supervisor", wait_supervisor)
    g.add_node("escalate", escalate)
    g.add_node("finish", finish)

    g.add_conditional_edges(START, route_start, ["intake", "planner"])
    g.add_edge("intake", "planner")
    g.add_conditional_edges("planner", route_planner, ["investigator", "policy", "resolution", "qa", "executor",
                                                      "communicator", "ask_customer", "request_approval",
                                                      "escalate", "finish"])
    for n in ("investigator", "policy", "resolution", "qa", "executor", "communicator"):
        g.add_edge(n, "planner")
    g.add_edge("ask_customer", "wait_customer")
    g.add_edge("wait_customer", "intake")
    g.add_edge("request_approval", "wait_supervisor")
    g.add_conditional_edges("wait_supervisor", route_after_supervisor, ["planner", "intake"])
    g.add_edge("escalate", END)
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)


_graph = None


def get():
    global _graph
    if _graph is None:
        con = sqlite3.connect(str(config.DATA_DIR / "checkpoints.db"), check_same_thread=False)
        _graph = build(SqliteSaver(con))
    return _graph


def reset():
    global _graph
    _graph = None
    p = config.DATA_DIR / "checkpoints.db"
    if p.exists():
        try:
            p.unlink()
        except OSError:
            pass
