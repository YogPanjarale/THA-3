"""SQLite storage: domain data (customers, orders, tracking...), cases, conversation, agent trace, approvals.

One short-lived connection per call keeps it safe across the worker threads that run agent graphs.
"""
import json
import sqlite3
import threading
from datetime import datetime

from . import config

_write_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers(
  id TEXT PRIMARY KEY, name TEXT, phone TEXT, email TEXT, tier TEXT, city TEXT, contacts_30d INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS partners(
  id TEXT PRIMARY KEY, name TEXT, hub TEXT, rating REAL, open_complaints INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS orders(
  awb TEXT PRIMARY KEY, customer_id TEXT, merchant TEXT, item TEXT, category TEXT,
  declared_value REAL, shipping_fee REAL, payment TEXT, status TEXT,
  origin_city TEXT, dest_city TEXT, address TEXT, pincode TEXT, partner_id TEXT,
  booked_on TEXT, promised_on TEXT, delivered_on TEXT, reschedules INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS tracking(
  id INTEGER PRIMARY KEY AUTOINCREMENT, awb TEXT, ts TEXT, location TEXT, status TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS partner_pings(
  id INTEGER PRIMARY KEY AUTOINCREMENT, awb TEXT, partner_id TEXT, ts TEXT, location TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS pod(
  awb TEXT PRIMARY KEY, otp_verified INTEGER, gps_distance_m INTEGER, photo INTEGER, received_by TEXT);
CREATE TABLE IF NOT EXISTS disruptions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, city TEXT, kind TEXT, start TEXT, end TEXT, declared INTEGER, note TEXT);

CREATE TABLE IF NOT EXISTS cases(
  id TEXT PRIMARY KEY, customer_id TEXT, awb TEXT, status TEXT, priority TEXT,
  intents TEXT, sentiment TEXT, summary TEXT, resolution TEXT,
  plan_json TEXT, facts_json TEXT, evidence_json TEXT, policy_json TEXT, proposal_json TEXT, qa_json TEXT,
  human_touches INTEGER DEFAULT 0, llm_calls INTEGER DEFAULT 0, replans INTEGER DEFAULT 0,
  source TEXT DEFAULT 'chat', created TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, ts TEXT, role TEXT, text TEXT, meta TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, ts TEXT, agent TEXT, kind TEXT, title TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS approvals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, created TEXT, status TEXT,
  proposal TEXT, reasons TEXT, decided_by TEXT, decision_note TEXT, decided_at TEXT);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, awb TEXT, kind TEXT, amount REAL, detail TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, channel TEXT, recipient TEXT, subject TEXT, body TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS feedback_memory(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, intent TEXT, category TEXT, note TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(config.DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init(reset: bool = False) -> None:
    with connect() as con:
        if reset:  # drop tables instead of deleting the file (open handles on Windows)
            for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                       "AND name NOT LIKE 'sqlite_%'").fetchall():
                con.execute(f"DROP TABLE {name}")
        con.executescript(SCHEMA)
        for k, v in config.DEFAULT_SETTINGS.items():
            con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))


def query(sql: str, args: tuple = ()) -> list[dict]:
    with connect() as con:
        return [dict(r) for r in con.execute(sql, args).fetchall()]


def one(sql: str, args: tuple = ()) -> dict | None:
    rows = query(sql, args)
    return rows[0] if rows else None


def execute(sql: str, args: tuple = ()) -> int:
    """Run a write; returns lastrowid."""
    with _write_lock, connect() as con:
        cur = con.execute(sql, args)
        return cur.lastrowid


# ---------- settings ----------
def get_setting(key: str) -> str:
    row = one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else config.DEFAULT_SETTINGS.get(key, "")


def set_setting(key: str, value: str) -> None:
    execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)))


def all_settings() -> dict:
    out = dict(config.DEFAULT_SETTINGS)
    out.update({r["key"]: r["value"] for r in query("SELECT key, value FROM settings")})
    return out


# ---------- cases ----------
JSON_COLS = ("plan_json", "facts_json", "evidence_json", "policy_json", "proposal_json", "qa_json")


def _decode_case(row: dict | None) -> dict | None:
    if not row:
        return None
    for col in JSON_COLS:
        row[col.replace("_json", "")] = json.loads(row[col]) if row.get(col) else None
    row["intents"] = json.loads(row["intents"]) if row.get("intents") else []
    return row


def create_case(case_id: str, customer_id: str | None, source: str = "chat") -> None:
    ts = now()
    execute("INSERT INTO cases(id, customer_id, status, priority, source, created, updated) VALUES(?,?,?,?,?,?,?)",
            (case_id, customer_id, "active", "P3", source, ts, ts))


def update_case(case_id: str, **fields) -> None:
    if not fields:
        return
    cols, vals = [], []
    for k, v in fields.items():
        if k in ("plan", "facts", "evidence", "policy", "proposal", "qa"):
            k, v = k + "_json", json.dumps(v, default=str)
        elif k == "intents":
            v = json.dumps(v)
        cols.append(f"{k}=?")
        vals.append(v)
    cols.append("updated=?")
    vals.append(now())
    execute(f"UPDATE cases SET {', '.join(cols)} WHERE id=?", (*vals, case_id))


def bump_case(case_id: str, col: str, by: int = 1) -> None:
    execute(f"UPDATE cases SET {col}=COALESCE({col},0)+? WHERE id=?", (by, case_id))


def get_case(case_id: str) -> dict | None:
    return _decode_case(one("SELECT * FROM cases WHERE id=?", (case_id,)))


def list_cases(status: str | None = None, limit: int = 200) -> list[dict]:
    if status:
        rows = query("SELECT * FROM cases WHERE status=? ORDER BY updated DESC LIMIT ?", (status, limit))
    else:
        rows = query("SELECT * FROM cases ORDER BY updated DESC LIMIT ?", (limit,))
    return [_decode_case(r) for r in rows]


# ---------- conversation ----------
def add_message(case_id: str, role: str, text: str, meta: dict | None = None) -> int:
    """role: customer | assistant | human_agent | system"""
    return execute("INSERT INTO messages(case_id, ts, role, text, meta) VALUES(?,?,?,?,?)",
                   (case_id, now(), role, text, json.dumps(meta or {})))


def messages(case_id: str) -> list[dict]:
    rows = query("SELECT * FROM messages WHERE case_id=? ORDER BY id", (case_id,))
    for r in rows:
        r["meta"] = json.loads(r["meta"] or "{}")
    return rows


# ---------- trace ----------
def events(case_id: str | None = None, after_id: int = 0, limit: int = 500) -> list[dict]:
    if case_id:
        rows = query("SELECT * FROM events WHERE case_id=? AND id>? ORDER BY id LIMIT ?", (case_id, after_id, limit))
    else:
        rows = query("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after_id, limit))
    for r in rows:
        r["detail"] = json.loads(r["detail"]) if r.get("detail") else None
    return rows


# ---------- approvals ----------
def create_approval(case_id: str, proposal: dict, reasons: list[str]) -> int:
    return execute("INSERT INTO approvals(case_id, created, status, proposal, reasons) VALUES(?,?,?,?,?)",
                   (case_id, now(), "pending", json.dumps(proposal, default=str), json.dumps(reasons)))


def decide_approval(approval_id: int, status: str, by: str, note: str = "") -> None:
    execute("UPDATE approvals SET status=?, decided_by=?, decision_note=?, decided_at=? WHERE id=?",
            (status, by, note, now(), approval_id))


def _decode_approval(r: dict) -> dict:
    r["proposal"] = json.loads(r["proposal"] or "{}")
    r["reasons"] = json.loads(r["reasons"] or "[]")
    return r


def get_approval(approval_id: int) -> dict | None:
    r = one("SELECT * FROM approvals WHERE id=?", (approval_id,))
    return _decode_approval(r) if r else None


def approvals(status: str | None = "pending", case_id: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM approvals WHERE 1=1", []
    if status:
        sql += " AND status=?"
        args.append(status)
    if case_id:
        sql += " AND case_id=?"
        args.append(case_id)
    return [_decode_approval(r) for r in query(sql + " ORDER BY id DESC", tuple(args))]


# ---------- metrics for the console ----------
def metrics() -> dict:
    rows = query("SELECT status, COUNT(*) n FROM cases GROUP BY status")
    by = {r["status"]: r["n"] for r in rows}
    total = sum(by.values())
    resolved_auto = one("SELECT COUNT(*) n FROM cases WHERE status='resolved' AND human_touches=0")["n"]
    touches = one("SELECT COALESCE(SUM(human_touches),0) n FROM cases")["n"]
    money = one("SELECT COALESCE(SUM(amount),0) s FROM ledger WHERE kind IN ('refund','voucher')")["s"]
    return {
        "total": total,
        "by_status": by,
        "resolved_auto": resolved_auto,
        "auto_rate": round(100 * resolved_auto / total) if total else 0,
        "pending_approvals": one("SELECT COUNT(*) n FROM approvals WHERE status='pending'")["n"],
        "human_touches": touches,
        "compensation_issued": money,
        "llm_calls": one("SELECT COALESCE(SUM(llm_calls),0) n FROM cases")["n"],
    }
