"""The agent trace. Every agent step, tool call, LLM call, plan change and decision is written here.

The UI streams these rows over SSE, so the agentic process is visible live.
kind is one of: info, plan, replan, tool, tool_error, llm, fallback, decision, approval, message, warning, guard
"""
import json

from . import db

AGENTS = ("intake", "planner", "investigator", "policy", "resolution", "qa", "executor",
          "communicator", "supervisor", "customer", "system")


def emit(case_id: str, agent: str, kind: str, title: str, detail=None) -> int:
    return db.execute(
        "INSERT INTO events(case_id, ts, agent, kind, title, detail) VALUES(?,?,?,?,?,?)",
        (case_id, db.now(), agent, kind, title, json.dumps(detail, default=str) if detail is not None else None),
    )
