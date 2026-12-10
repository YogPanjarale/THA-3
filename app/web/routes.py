"""Web layer: pages, HTMX partials and the SSE stream.

Only calls `service.*` (module attribute lookup so the real implementation drops in), db read helpers,
db.set_setting and rag.search / rag.list_docs.
"""
import asyncio
import html
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sse_starlette.sse import EventSourceResponse

from app import config, db, service

log = logging.getLogger("herondesk.web")
router = APIRouter()
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

SETTINGS_KEYS = ("auto_approve_limit", "min_confidence", "llm_enabled",
                 "chaos_tracking", "chaos_partner_app", "chaos_payments")
CASE_STATUSES = ("active", "waiting_customer", "waiting_approval", "resolved", "escalated")


# ---------------------------------------------------------------- helpers / filters
def _safe(fn, default):
    try:
        return fn()
    except Exception:
        log.exception("web helper failed")
        return default


def inr(value) -> str:
    """₹ with Indian digit grouping (1,23,456)."""
    if value is None or value == "":
        return "—"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    neg, v = v < 0, abs(v)
    whole, frac = divmod(round(v * 100), 100)
    s = str(int(whole))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = ",".join(re.findall(r"\d{1,2}", head[::-1]))[::-1] if head else ""
        s = head + "," + tail
    out = "₹" + s + (f".{int(frac):02d}" if frac else "")
    return "-" + out if neg else out


def hhmmss(ts) -> str:
    if not ts:
        return ""
    s = str(ts)
    return s[11:19] if len(s) >= 19 else s


def short_ts(ts) -> str:
    if not ts:
        return ""
    try:
        d = datetime.fromisoformat(str(ts))
        return d.strftime("%d %b %H:%M")
    except ValueError:
        return str(ts)


def pretty_json(value) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def anchor(citation) -> str:
    """Stable HTML id for a citation: 'POL-REF v3 §2' -> 'POL-REF-v3-§2'."""
    return re.sub(r"\s+", "-", str(citation or "").strip())


def humanize(s) -> str:
    return str(s or "").replace("_", " ")


_INLINE = [
    (re.compile(r"\*\*(.+?)\*\*"), r"<strong>\1</strong>"),
    (re.compile(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?!\w)"), r"<em>\1</em>"),
    (re.compile(r"`([^`]+)`"), r"<code>\1</code>"),
]


def _inline(text: str) -> str:
    t = html.escape(text, quote=False)
    for rx, rep in _INLINE:
        t = rx.sub(rep, t)
    return t


def md(text) -> Markup:
    """Tiny markdown -> HTML (headings, bold/italic/code, lists, tables, paragraphs). Input is escaped."""
    out, para, items, table, list_tag = [], [], [], [], None

    def flush():
        nonlocal para, items, table, list_tag
        if para:
            out.append("<p>" + "<br>".join(_inline(p) for p in para) + "</p>")
        if items:
            out.append(f"<{list_tag}>" + "".join(f"<li>{_inline(i)}</li>" for i in items) + f"</{list_tag}>")
        if table:
            rows = [r for r in table if not re.fullmatch(r"\|?[\s:\-|]+\|?", r)]
            cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
            if cells:
                h = "".join(f"<th>{_inline(c)}</th>" for c in cells[0])
                b = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in cells[1:])
                out.append(f"<table><thead><tr>{h}</tr></thead><tbody>{b}</tbody></table>")
        para, items, table, list_tag = [], [], [], None

    for raw in str(text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            flush()
            continue
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            flush()
            lvl = min(len(m.group(1)) + 2, 6)
            out.append(f"<h{lvl}>{_inline(m.group(2))}</h{lvl}>")
            continue
        if line.lstrip().startswith("|"):
            if para or items:
                t = table
                table = []
                flush()
                table = t
            table.append(line)
            continue
        m = re.match(r"^\s*([-*]|\d+[.)])\s+(.*)", line)
        if m:
            tag = "ol" if m.group(1)[0].isdigit() else "ul"
            if para or table or (list_tag and list_tag != tag):
                flush()
            list_tag = tag
            items.append(m.group(2))
            continue
        if items or table:
            flush()
        para.append(line)
    flush()
    return Markup("\n".join(out))


templates.env.filters.update(inr=inr, hhmmss=hhmmss, short_ts=short_ts, pretty_json=pretty_json,
                             anchor=anchor, humanize=humanize, md=md)


def llm_mode() -> str:
    return _safe(service.llm_mode, "Unknown")


def _customers() -> list[dict]:
    return _safe(lambda: list(service.customers() or []), [])


def _customer_map() -> dict:
    return {c.get("id"): c for c in _customers() if isinstance(c, dict)}


def _scenarios() -> dict:
    return _safe(lambda: dict(getattr(service, "SCENARIOS", {}) or {}), {})


def _busy(case_id: str) -> bool:
    return bool(_safe(lambda: service.is_busy(case_id), False))


def render(request: Request, name: str, status_code: int = 200, headers: dict | None = None, **ctx):
    ctx.setdefault("llm_mode", llm_mode)
    return templates.TemplateResponse(request, name, ctx, status_code=status_code, headers=headers)


def hx_redirect(url: str) -> Response:
    return Response(status_code=204, headers={"HX-Redirect": url})


def _case_or_404(case_id: str):
    return db.get_case(case_id)


def _not_found(request: Request, case_id: str):
    return HTMLResponse(f'<div class="p-4 text-xs text-zinc-500">Case <span class="font-mono">'
                        f'{html.escape(case_id)}</span> not found.</div>', status_code=404)


def _last_event_id(case_id: str) -> int:
    row = db.one("SELECT COALESCE(MAX(id),0) n FROM events WHERE case_id=?", (case_id,))
    return int(row["n"]) if row else 0


# ---------------------------------------------------------------- workspace
@router.get("/", response_class=HTMLResponse)
def workspace(request: Request, case: str | None = None):
    c = db.get_case(case) if case else None
    evts = db.events(case) if c else []
    customers = _customers()
    cmap = {x.get("id"): x for x in customers}
    return render(request, "workspace.html", case=c, case_id=c["id"] if c else None, requested=case,
                  customers=customers, customer=cmap.get(c["customer_id"]) if c else None,
                  scenarios=_scenarios(), events=evts, last_event_id=evts[-1]["id"] if evts else 0,
                  settings=_safe(db.all_settings, dict(config.DEFAULT_SETTINGS)),
                  recent=_safe(lambda: db.list_cases(limit=8), []), page="workspace",
                  busy=_busy(c["id"]) if c else False)


@router.get("/cases/{case_id}/chat", response_class=HTMLResponse)
def chat_partial(request: Request, case_id: str):
    c = db.get_case(case_id)
    if not c:
        return _not_found(request, case_id)
    return render(request, "partials/chat.html", case=c, messages=db.messages(case_id), busy=_busy(case_id))


@router.get("/cases/{case_id}/header", response_class=HTMLResponse)
def header_partial(request: Request, case_id: str):
    c = db.get_case(case_id)
    if not c:
        return _not_found(request, case_id)
    return render(request, "partials/header.html", case=c, busy=_busy(case_id),
                  customer=_customer_map().get(c["customer_id"]))


@router.get("/cases/{case_id}/plan", response_class=HTMLResponse)
def plan_partial(request: Request, case_id: str):
    c = db.get_case(case_id)
    if not c:
        return _not_found(request, case_id)
    plan = [t for t in (c.get("plan") or []) if isinstance(t, dict)]
    rounds: dict = {}
    for t in plan:
        rounds.setdefault(t.get("round") or 1, []).append(t)
    return render(request, "partials/plan.html", case=c, plan=plan,
                  rounds=sorted(rounds.items(), key=lambda kv: kv[0]), busy=_busy(case_id))


@router.get("/cases/{case_id}/trace", response_class=HTMLResponse)
def trace_partial(request: Request, case_id: str, after: int = 0):
    return render(request, "partials/trace_rows.html", events=db.events(case_id, after_id=after))


@router.get("/cases/{case_id}/evidence", response_class=HTMLResponse)
def evidence_partial(request: Request, case_id: str):
    c = db.get_case(case_id)
    if not c:
        return _not_found(request, case_id)
    return render(request, "partials/evidence.html", case=c, ev=c.get("evidence") or {})


@router.get("/cases/{case_id}/policy", response_class=HTMLResponse)
def policy_partial(request: Request, case_id: str):
    c = db.get_case(case_id)
    if not c:
        return _not_found(request, case_id)
    return render(request, "partials/policy.html", case=c, pol=c.get("policy") or {})


def _approval_ctx(case_id: str, edit: bool = False, error: str = "", flash: str = "") -> dict:
    allap = db.approvals(status=None, case_id=case_id)
    pending = [a for a in allap if a["status"] == "pending"]
    decided = [a for a in allap if a["status"] != "pending"]
    c = db.get_case(case_id)
    return dict(case=c, approval=pending[0] if pending else None, more_pending=len(pending) - 1,
                last_decided=decided[0] if decided else None, edit=edit, error=error, flash=flash,
                qa=(c or {}).get("qa") or {}, action_types=ACTION_TYPES)


ACTION_TYPES = ("refund", "voucher", "reship", "reschedule", "reattempt", "address_update", "hold_at_hub",
                "partner_investigation", "followup", "none")


@router.get("/cases/{case_id}/approval", response_class=HTMLResponse)
def approval_partial(request: Request, case_id: str, edit: int = 0):
    return render(request, "partials/approval.html", **_approval_ctx(case_id, edit=bool(edit)))


# ---------------------------------------------------------------- SSE
def _snapshot(case_id: str) -> dict:
    c = db.one("SELECT updated, status FROM cases WHERE id=?", (case_id,))
    m = db.one("SELECT COUNT(*) n, COALESCE(MAX(id),0) mx FROM messages WHERE case_id=?", (case_id,))
    a = db.query("SELECT id FROM approvals WHERE case_id=? AND status='pending' ORDER BY id", (case_id,))
    return {"case": (c or {}).get("updated"), "status": (c or {}).get("status"),
            "msgs": (m["n"], m["mx"]) if m else (0, 0),
            "approvals": tuple(r["id"] for r in a), "busy": _busy(case_id)}


@router.get("/cases/{case_id}/stream")
async def stream(request: Request, case_id: str, after: int = 0):
    try:
        last_id = max(after, int(request.headers.get("last-event-id") or 0))
    except ValueError:
        last_id = after
    tpl = templates.get_template("partials/trace_rows.html")

    async def gen():
        nonlocal last_id
        prev = None
        while True:
            if await request.is_disconnected():
                break
            try:
                new = await asyncio.to_thread(db.events, case_id, last_id, 200)
                snap = await asyncio.to_thread(_snapshot, case_id)
            except Exception:
                log.exception("stream poll failed")
                new, snap = [], prev
            if new:
                last_id = new[-1]["id"]
                frag = tpl.render(events=new)
                yield {"event": "trace", "id": str(last_id), "data": frag.replace("\r", "")}
            if snap is not None and prev is not None:
                stamp = str(time.time())
                if snap["msgs"] != prev["msgs"] or snap["busy"] != prev["busy"]:
                    yield {"event": "chat", "id": str(last_id), "data": stamp}
                if snap["case"] != prev["case"] or snap["busy"] != prev["busy"]:
                    yield {"event": "case", "id": str(last_id), "data": stamp}
                if snap["approvals"] != prev["approvals"] or snap["status"] != prev["status"]:
                    yield {"event": "approval", "id": str(last_id), "data": stamp}
            if snap is not None:
                prev = snap
            await asyncio.sleep(0.6)

    return EventSourceResponse(gen(), ping=15, headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})


# ---------------------------------------------------------------- customer portal (customer-facing page)
_PORTAL_STATUS = {"resolved": "Resolved", "closed": "Closed", "escalated": "With our team", "human": "With our team",
                  "waiting_approval": "Under review", "waiting_customer": "Needs your reply", "active": "In progress"}


@router.get("/portal", response_class=HTMLResponse)
def portal(request: Request, case: str | None = None, customer: str | None = None):
    c = db.get_case(case) if case else None
    cmap = _customer_map()
    cust = cmap.get(c["customer_id"]) if c else cmap.get(customer or "")
    my_cases = []
    if cust:
        my_cases = [x for x in _safe(lambda: db.list_cases(limit=200), []) if x.get("customer_id") == cust.get("id")][:8]
    return render(request, "portal.html", case=c, customer=cust, customers=_customers(), my_cases=my_cases,
                  last_event_id=_last_event_id(c["id"]) if c else 0,
                  status_label=lambda st: _PORTAL_STATUS.get(st, "In progress"))


@router.get("/portal/cases/{case_id}/chat", response_class=HTMLResponse)
def portal_chat(request: Request, case_id: str):
    c = db.get_case(case_id)
    if not c:
        return _not_found(request, case_id)
    return render(request, "partials/chat.html", case=c, messages=db.messages(case_id), busy=_busy(case_id), portal=True)


@router.post("/portal/chat")
async def portal_post(request: Request):
    form = await request.form()
    text = str(form.get("text") or "").strip()
    case_id = str(form.get("case_id") or "").strip()
    if not text:
        return portal_chat(request, case_id) if case_id else Response(status_code=204)
    if not case_id:
        cust = str(form.get("customer_id") or "").strip()
        new_id = service.start_case(cust or None, text)
        return hx_redirect(f"/portal?case={new_id}")
    service.post_customer_message(case_id, text)
    return portal_chat(request, case_id)


# ---------------------------------------------------------------- customer actions
@router.post("/chat")
async def post_chat(request: Request):
    form = await request.form()
    text = str(form.get("text") or "").strip()
    case_id = str(form.get("case_id") or "").strip()
    if not text:
        if case_id:
            return chat_partial(request, case_id)
        return Response(status_code=204)
    if not case_id:
        cust = str(form.get("customer_id") or "").strip()
        new_id = service.start_case(None if cust in ("", "guest") else cust, text)
        return hx_redirect(f"/?case={new_id}")
    service.post_customer_message(case_id, text)
    return chat_partial(request, case_id)


@router.post("/scenarios/{name}")
def run_scenario(name: str):
    case_id = service.run_scenario(name)
    return hx_redirect(f"/?case={case_id}")


# ---------------------------------------------------------------- supervisor actions
def _parse_actions(form) -> list[dict]:
    types, amounts = form.getlist("a_type"), form.getlist("a_amount")
    reasons, params = form.getlist("a_reason"), form.getlist("a_params")
    keep = set(form.getlist("a_keep"))
    out = []
    for i, t in enumerate(types):
        if str(i) not in keep:
            continue
        amt = (amounts[i] if i < len(amounts) else "").strip()
        try:
            amount = float(amt) if amt else None
        except ValueError:
            amount = None
        try:
            p = json.loads(params[i]) if i < len(params) and params[i] else {}
        except ValueError:
            p = {}
        out.append({"type": t, "amount": amount, "params": p, "reason": reasons[i] if i < len(reasons) else ""})
    return out


@router.post("/approvals/{approval_id}/decide", response_class=HTMLResponse)
async def decide(request: Request, approval_id: int):
    form = await request.form()
    decision = str(form.get("decision") or "")
    note = str(form.get("note") or "").strip()
    ret = str(form.get("return") or "case")
    ap = db.get_approval(approval_id)
    if not ap:
        return HTMLResponse('<div class="p-3 text-xs text-zinc-500">Approval not found.</div>', status_code=404)
    case_id = ap["case_id"]
    error = ""
    if decision not in ("approve", "reject", "edit"):
        error = "Unknown decision."
    elif decision == "reject" and not note:
        error = "A rejection needs a feedback note so the agents can learn from it."
    elif ap["status"] != "pending":
        error = f"This approval was already {ap['status']}."
    if not error:
        try:
            edited = _parse_actions(form) if decision == "edit" else None
            if decision == "edit" and not edited:
                error = "Keep at least one action (or reject instead)."
            else:
                service.supervisor_decide(approval_id, decision, note, edited)
        except Exception as e:  # surface service errors in the card instead of a 500
            log.exception("supervisor_decide failed")
            error = f"Could not apply decision: {e}"
    if ret == "queue":
        return console_queue(request, error=error, error_id=approval_id if error else None)
    flash = "" if error else {"approve": "Approved — executing actions.", "reject": "Rejected — feedback sent to the agents.",
                              "edit": "Edited actions approved."}[decision]
    return render(request, "partials/approval.html",
                  **_approval_ctx(case_id, edit=bool(error) and decision == "edit", error=error, flash=flash))


@router.post("/cases/{case_id}/reply", response_class=HTMLResponse)
async def human_reply(request: Request, case_id: str):
    form = await request.form()
    text = str(form.get("text") or "").strip()
    flash, error = "", ""
    if not text:
        error = "Write a message first."
    else:
        try:
            service.supervisor_reply(case_id, text)
            flash = "Sent to the customer as a human agent."
        except Exception as e:
            error = f"Failed: {e}"
    return render(request, "partials/takeover.html", case=db.get_case(case_id), flash=flash, error=error)


@router.post("/cases/{case_id}/handback", response_class=HTMLResponse)
async def handback(request: Request, case_id: str):
    form = await request.form()
    note = str(form.get("note") or "").strip()
    flash, error = "", ""
    try:
        service.supervisor_handback(case_id, note)
        flash = "Handed back to the AI agents" + (" with your guidance." if note else ".")
    except Exception as e:
        error = f"Failed: {e}"
    return render(request, "partials/takeover.html", case=db.get_case(case_id), flash=flash, error=error)


@router.post("/cases/{case_id}/close", response_class=HTMLResponse)
async def close(request: Request, case_id: str):
    form = await request.form()
    flash, error = "", ""
    try:
        service.close_case(case_id, str(form.get("note") or "").strip())
        flash = "Case closed."
    except Exception as e:
        error = f"Failed: {e}"
    return render(request, "partials/takeover.html", case=db.get_case(case_id), flash=flash, error=error)


@router.get("/settings", response_class=HTMLResponse)
def settings_partial(request: Request):
    return render(request, "partials/settings.html", settings=db.all_settings())


@router.post("/settings", response_class=HTMLResponse)
async def save_settings(request: Request):
    form = await request.form()
    error = ""
    for key in SETTINGS_KEYS:
        if key == "llm_enabled":
            if "llm_enabled" in form or "llm_present" in form:
                db.set_setting(key, "1" if "1" in form.getlist("llm_enabled") else "0")
            continue
        if key not in form:
            continue
        val = str(form.get(key)).strip()
        if key in ("auto_approve_limit", "min_confidence"):
            try:
                num = float(val)
                if num < 0 or (key == "min_confidence" and num > 1):
                    raise ValueError
            except ValueError:
                error = f"Invalid value for {humanize(key)}."
                continue
        db.set_setting(key, val)
    return render(request, "partials/settings.html", settings=db.all_settings(),
                  flash="" if error else "Saved", error=error)


@router.post("/reset")
def reset():
    service.reset_demo()
    return hx_redirect("/")


# ---------------------------------------------------------------- console
@router.get("/console", response_class=HTMLResponse)
def console(request: Request, status: str = ""):
    return render(request, "console.html", page="console", status=status)


@router.get("/console/metrics", response_class=HTMLResponse)
def console_metrics(request: Request):
    return render(request, "partials/console_metrics.html", m=_safe(db.metrics, {}))


@router.get("/console/queue", response_class=HTMLResponse)
def console_queue(request: Request, error: str = "", error_id: int | None = None):
    return render(request, "partials/console_queue.html", approvals=db.approvals(status="pending"),
                  cmap=_customer_map(), cases={c["id"]: c for c in db.list_cases(limit=500)},
                  error=error, error_id=error_id)


@router.get("/console/cases", response_class=HTMLResponse)
def console_cases(request: Request, status: str = ""):
    status = status if status in CASE_STATUSES else ""
    counts = {r["status"]: r["n"] for r in db.query("SELECT status, COUNT(*) n FROM cases GROUP BY status")}
    return render(request, "partials/console_cases.html", cases=db.list_cases(status or None, limit=300),
                  status=status, statuses=CASE_STATUSES, counts=counts, total=sum(counts.values()),
                  cmap=_customer_map())


@router.post("/console/inbox", response_class=HTMLResponse)
def console_inbox(request: Request):
    try:
        ids = service.load_inbox(12) or []
        msg = f"Loaded {len(ids)} tickets — agents are working on them." if ids else "No tickets were loaded."
    except Exception as e:
        msg = f"Inbox load failed: {e}"
    return HTMLResponse(f'<span class="text-xs text-zinc-500">{html.escape(msg)}</span>')


# ---------------------------------------------------------------- knowledge base
def _rag():
    try:
        from app import rag
        return rag
    except Exception:
        return None


_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)


def _parse_kb_file(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, body = {}, text
    m = _FRONT.match(text)
    if m:
        body = text[m.end():]
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
    doc_id = meta.get("doc_id") or path.stem.upper()
    version = str(meta.get("version") or "").lstrip("vV")
    family = meta.get("family") or doc_id
    title = meta.get("title") or path.stem
    intro, sections, cur = [], [], None
    for line in body.splitlines():
        h = re.match(r"^##\s+(.*)", line)
        if h:
            heading = h.group(1).strip()
            n = re.match(r"^(?:§\s*)?(\d+)[.):]?\s", heading + " ")
            num = n.group(1) if n else str(len(sections) + 1)
            cur = {"heading": heading, "num": num,
                   "citation": f"{family} v{version} §{num}" if version else f"{family} §{num}", "lines": []}
            sections.append(cur)
        elif re.match(r"^#\s+", line) and cur is None:
            continue
        elif cur is None:
            intro.append(line)
        else:
            cur["lines"].append(line)
    for s in sections:
        s["text"] = "\n".join(s.pop("lines")).strip()
    return {"doc_id": doc_id, "family": family, "title": title, "version": version,
            "status": meta.get("status") or "current", "effective": meta.get("effective") or "",
            "superseded_by": meta.get("superseded_by") or "", "file": path.name,
            "intro": "\n".join(intro).strip(), "sections": sections}


def _kb_docs() -> list[dict]:
    docs = {}
    if config.KB_DIR.exists():
        for p in sorted(config.KB_DIR.glob("*.md")):
            d = _parse_kb_file(p)
            if d:
                docs[(d["doc_id"], d["version"])] = d
    rag = _rag()
    if rag and hasattr(rag, "list_docs"):
        for r in _safe(lambda: list(rag.list_docs() or []), []):
            if not isinstance(r, dict):
                continue
            key = (r.get("doc_id"), str(r.get("version") or "").lstrip("vV"))
            if key in docs:
                docs[key].update({k: v for k, v in r.items() if k in ("title", "status", "effective", "family") and v})
            elif r.get("sections"):
                docs[key] = {**r, "version": key[1]}
    return sorted(docs.values(), key=lambda d: (d.get("status") != "current", str(d.get("doc_id")),
                                                -int(d["version"]) if str(d.get("version")).isdigit() else 0))


@router.get("/kb", response_class=HTMLResponse)
def kb(request: Request, q: str = ""):
    rag = _rag()
    return render(request, "kb.html", page="kb", docs=_kb_docs(), rag_ok=bool(rag and hasattr(rag, "search")), q=q)


@router.get("/kb/search", response_class=HTMLResponse)
def kb_search(request: Request, q: str = ""):
    q = q.strip()
    rag = _rag()
    results, error = [], ""
    if q:
        if not rag or not hasattr(rag, "search"):
            error = "The search index isn't available yet — browse the documents below."
        else:
            try:
                results = list(rag.search(q, k=6) or [])
            except Exception as e:
                log.exception("rag.search failed")
                error = f"Search failed: {e}"
    return render(request, "partials/kb_results.html", q=q, results=results, error=error)


# ---------------------------------------------------------------- evaluation
def _display_path(path: Path) -> str:
    try:
        return path.relative_to(config.ROOT).as_posix()
    except ValueError:
        return str(path)


@router.get("/eval", response_class=HTMLResponse)
def eval_page(request: Request):
    path = config.EVAL_DIR / "results" / "latest.json"
    data, error = None, ""
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            error = f"Could not read {path.name}: {e}"
    summary, rows, columns, meta = {}, [], [], {}
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        summary = data.get("summary") or data.get("metrics") or {}
        rows = data.get("rows") or data.get("scenarios") or data.get("results") or data.get("cases") or []
        meta = {k: v for k, v in data.items() if not isinstance(v, (dict, list))}
        if isinstance(rows, dict):
            rows = [{"scenario": k, **(v if isinstance(v, dict) else {"value": v})} for k, v in rows.items()]
    rows = [r for r in rows if isinstance(r, dict)]
    for r in rows:
        for k in r:
            if k not in columns:
                columns.append(k)
    pass_key = next((k for k in ("pass", "passed", "ok", "success") if k in columns), None)
    return render(request, "eval.html", page="eval", data=data, error=error, summary=summary, rows=rows,
                  columns=columns, pass_key=pass_key, meta=meta, path=_display_path(path))
