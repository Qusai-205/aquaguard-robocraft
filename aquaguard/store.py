"""Evidence log and decisions (SQLite). Every tool call, audit, alert, work order,
operator decision and field outcome is written here with timestamps."""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta

from . import config

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS investigations (
    id TEXT PRIMARY KEY, goal TEXT, zone TEXT, as_of TEXT, mode TEXT, model TEXT,
    status TEXT, verdict TEXT, confidence REAL, summary TEXT, priority_score REAL,
    created_at TEXT, finished_at TEXT, tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT, inv_id TEXT, seq INTEGER, kind TEXT, tool TEXT,
    evidence_id TEXT, reason TEXT, input TEXT, output TEXT, error INTEGER DEFAULT 0,
    duration_ms INTEGER, created_at TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, inv_id TEXT, severity TEXT, message TEXT,
    channels TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS work_orders (
    id TEXT PRIMARY KEY, inv_id TEXT, zone TEXT, kind TEXT, priority TEXT, title TEXT, body TEXT,
    status TEXT, created_at TEXT, decided_at TEXT, operator TEXT, decision_note TEXT,
    isolate_valve INTEGER DEFAULT 0, dispatch TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, event TEXT, actor TEXT, role TEXT, target TEXT,
    ok INTEGER, detail TEXT, client TEXT
);
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, wo_id TEXT, inv_id TEXT, predicted TEXT,
    field_result TEXT, notes TEXT, created_at TEXT
);
"""


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(config.EVIDENCE_DB, timeout=10, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


MIGRATIONS = ["ALTER TABLE steps ADD COLUMN planner TEXT",
              "ALTER TABLE investigations ADD COLUMN fallback_reason TEXT",
              "ALTER TABLE investigations ADD COLUMN requested_by TEXT",
              # public demo isolation: 'ops' (operators' records) or 'demo' (an anonymous visitor's own runs)
              "ALTER TABLE investigations ADD COLUMN scope TEXT DEFAULT 'ops'",
              "ALTER TABLE investigations ADD COLUMN client TEXT"]


def _scope(owner: str | None, alias: str = "investigations") -> tuple[str, tuple]:
    """SQL filter: operators (owner None) see only operational records; a demo session sees only its own runs."""
    if owner:
        return f"{alias}.scope='demo' AND {alias}.requested_by=?", (owner,)
    return f"COALESCE({alias}.scope,'ops')='ops'", ()


def init() -> None:
    with _lock, connect() as con:
        con.executescript(SCHEMA)
        for m in MIGRATIONS:   # older evidence databases
            try:
                con.execute(m)
            except sqlite3.OperationalError:
                pass


def _dump(v) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


def create_investigation(goal: str, zone: str | None, as_of: str | None, mode: str, model: str | None,
                         requested_by: str | None = None, scope: str = "ops", client: str | None = None) -> str:
    assert scope in ("ops", "demo")
    inv_id = ("DEMO-" if scope == "demo" else "INV-") + datetime.now().strftime("%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    with _lock, connect() as con:
        con.execute("INSERT INTO investigations (id, goal, zone, as_of, mode, model, status, created_at, requested_by, scope, client)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (inv_id, goal, zone, as_of, mode, model, "running", now(), requested_by, scope, client))
    return inv_id


def update_investigation(inv_id: str, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with _lock, connect() as con:
        con.execute(f"UPDATE investigations SET {cols} WHERE id=?", (*fields.values(), inv_id))


def add_tokens(inv_id: str, tin: int, tout: int) -> None:
    with _lock, connect() as con:
        con.execute("UPDATE investigations SET tokens_in=tokens_in+?, tokens_out=tokens_out+? WHERE id=?", (tin, tout, inv_id))


def add_step(inv_id: str, kind: str, tool: str | None = None, reason: str | None = None, input=None, output=None,
             error: bool = False, evidence_id: str | None = None, duration_ms: int | None = None,
             planner: str | None = None) -> int:
    """planner = who decided this step: 'claude:<model>', 'rules' (offline planner), 'auditor', 'operator', 'system'."""
    with _lock, connect() as con:
        seq = con.execute("SELECT COALESCE(MAX(seq),0)+1 FROM steps WHERE inv_id=?", (inv_id,)).fetchone()[0]
        con.execute("INSERT INTO steps (inv_id, seq, kind, tool, evidence_id, reason, input, output, error, duration_ms, created_at, planner)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (inv_id, seq, kind, tool, evidence_id, reason, _dump(input), _dump(output), int(error), duration_ms, now(),
                     planner))
        return seq


def get_investigation(inv_id: str) -> dict | None:
    with connect() as con:
        r = con.execute("SELECT * FROM investigations WHERE id=?", (inv_id,)).fetchone()
        if not r:
            return None
        inv = dict(r)
        inv["steps"] = [dict(s) | {"input": json.loads(s["input"] or "null"), "output": json.loads(s["output"] or "null")}
                        for s in con.execute("SELECT * FROM steps WHERE inv_id=? ORDER BY seq", (inv_id,))]
        inv["alerts"] = [dict(a) for a in con.execute("SELECT * FROM alerts WHERE inv_id=?", (inv_id,))]
        inv["work_orders"] = [_wo(dict(w)) for w in con.execute("SELECT * FROM work_orders WHERE inv_id=?", (inv_id,))]
        return inv


def list_investigations(limit: int = 30, owner: str | None = None) -> list[dict]:
    where, p = _scope(owner)
    with connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT id, goal, zone, as_of, mode, model, status, verdict, confidence, fallback_reason, requested_by, created_at "
            f"FROM investigations WHERE {where} "
            "ORDER BY created_at DESC LIMIT ?", (*p, limit))]


def investigation_scope(inv_id: str) -> tuple[str, str | None]:
    """(scope, requested_by) of an investigation; ('ops', None) if unknown."""
    with connect() as con:
        r = con.execute("SELECT COALESCE(scope,'ops'), requested_by FROM investigations WHERE id=?", (inv_id,)).fetchone()
        return (r[0], r[1]) if r else ("ops", None)


def demo_usage(owner: str, client: str | None) -> dict:
    """Counts used by the public-demo limits (persisted, so a restart does not reset the daily caps)."""
    day = datetime.now().strftime("%Y-%m-%d")
    hour_ago = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    with connect() as con:
        q = lambda sql, *p: con.execute(sql, p).fetchone()  # noqa: E731
        # every session without an account counts: public-demo visitors and password-free admins
        demo = "(COALESCE(scope,'ops')='demo' OR requested_by LIKE 'guest-admin-%')"
        return {
            "running_all": q(f"SELECT COUNT(*) FROM investigations WHERE {demo} AND status='running'")[0],
            "running_session": q(f"SELECT COUNT(*) FROM investigations WHERE {demo} AND status='running' AND requested_by=?", owner)[0],
            "session_total": q(f"SELECT COUNT(*) FROM investigations WHERE {demo} AND requested_by=?", owner)[0],
            "client_hour": q(f"SELECT COUNT(*) FROM investigations WHERE {demo} AND client=? AND created_at>=?",
                             client or "?", hour_ago)[0],
            "day_runs": q(f"SELECT COUNT(*) FROM investigations WHERE {demo} AND substr(created_at,1,10)=?", day)[0],
            "day_gemini_runs": q(f"SELECT COUNT(*) FROM investigations WHERE {demo} AND mode='gemini' AND substr(created_at,1,10)=?",
                                 day)[0],
            "day_gemini_tokens": q(f"SELECT COALESCE(SUM(tokens_in+tokens_out),0) FROM investigations WHERE {demo} "
                                   "AND mode='gemini' AND substr(created_at,1,10)=?", day)[0],
        }


def add_alert(inv_id: str, severity: str, message: str, channels: dict) -> int:
    with _lock, connect() as con:
        cur = con.execute("INSERT INTO alerts (inv_id, severity, message, channels, created_at) VALUES (?,?,?,?,?)",
                          (inv_id, severity, message, _dump(channels), now()))
        return cur.lastrowid


def _wo(w: dict) -> dict:
    w["body"] = json.loads(w["body"] or "{}")
    w["dispatch"] = json.loads(w["dispatch"] or "null")
    return w


def create_work_order(inv_id: str, zone: str, kind: str, priority: str, title: str, body: dict) -> str:
    # a draft from a public-demo run is 'demo_draft': it is never in the approval queue and can never be claimed
    demo = investigation_scope(inv_id)[0] == "demo"
    wo_id = ("DEMO-WO-" if demo else "WO-") + datetime.now().strftime("%m%d%H%M%S") + "-" + uuid.uuid4().hex[:4]
    with _lock, connect() as con:
        con.execute("INSERT INTO work_orders (id, inv_id, zone, kind, priority, title, body, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (wo_id, inv_id, zone, kind, priority, title, _dump(body), "demo_draft" if demo else "pending_approval", now()))
    return wo_id


def get_work_order(wo_id: str) -> dict | None:
    with connect() as con:
        r = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        return _wo(dict(r)) if r else None


def list_work_orders(status: str | None = None, owner: str | None = None) -> list[dict]:
    where, p = _scope(owner, "i")
    with connect() as con:
        q = f"SELECT w.* FROM work_orders w LEFT JOIN investigations i ON i.id = w.inv_id WHERE {where}"
        if status:
            q, p = q + " AND w.status=?", (*p, status)
        return [_wo(dict(r)) for r in con.execute(q + " ORDER BY w.created_at DESC", p)]


def claim_work_order(wo_id: str, operator: str) -> bool:
    """Atomically move a pending work order to 'processing'. Only one concurrent decision can win,
    so a double click, a retried request or a replayed request can never dispatch twice."""
    with _lock, connect() as con:
        cur = con.execute("UPDATE work_orders SET status='processing', operator=? WHERE id=? AND status='pending_approval'",
                          (operator, wo_id))
        return cur.rowcount == 1


def release_work_order(wo_id: str) -> None:
    """Put a claimed order back to pending (used when dispatch raised before anything was sent)."""
    with _lock, connect() as con:
        con.execute("UPDATE work_orders SET status='pending_approval', operator=NULL WHERE id=? AND status='processing'", (wo_id,))


def audit(event: str, actor: str | None, role: str | None, target: str | None, ok: bool, detail=None,
          client: str | None = None) -> None:
    """Security audit trail: logins, decisions, device commands, refused attempts."""
    with _lock, connect() as con:
        con.execute("INSERT INTO audit_log (ts, event, actor, role, target, ok, detail, client) VALUES (?,?,?,?,?,?,?,?)",
                    (now(), event, actor, role, target, int(ok), _dump(detail), client))


def list_audit(limit: int = 100) -> list[dict]:
    with connect() as con:
        return [dict(r) | {"detail": json.loads(r["detail"] or "null")}
                for r in con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))]


def decide_work_order(wo_id: str, status: str, operator: str, note: str, body: dict | None, isolate_valve: bool,
                      dispatch: dict | None) -> None:
    with _lock, connect() as con:
        if body is not None:
            con.execute("UPDATE work_orders SET body=? WHERE id=?", (_dump(body), wo_id))
        con.execute("UPDATE work_orders SET status=?, decided_at=?, operator=?, decision_note=?, isolate_valve=?, dispatch=? WHERE id=?",
                    (status, now(), operator, note, int(isolate_valve), _dump(dispatch), wo_id))


def add_outcome(wo_id: str, inv_id: str, predicted: dict, field_result: str, notes: str) -> None:
    with _lock, connect() as con:
        con.execute("INSERT INTO outcomes (wo_id, inv_id, predicted, field_result, notes, created_at) VALUES (?,?,?,?,?,?)",
                    (wo_id, inv_id, _dump(predicted), field_result, notes, now()))
        con.execute("UPDATE work_orders SET status='closed' WHERE id=? AND status='dispatched'", (wo_id,))


def list_outcomes() -> list[dict]:
    with connect() as con:
        return [dict(r) | {"predicted": json.loads(r["predicted"] or "{}")}
                for r in con.execute("SELECT * FROM outcomes ORDER BY created_at DESC")]


def stats(owner: str | None = None) -> dict:
    """Counts straight from the evidence log, for the overview page (scoped: operators or one demo session)."""
    w, p = _scope(owner)
    wi, pi = _scope(owner, "i")
    with connect() as con:
        q = lambda sql, *a: con.execute(sql, a).fetchall()  # noqa: E731
        by_status = {r[0]: r[1] for r in q(f"SELECT status, COUNT(*) FROM investigations WHERE {w} GROUP BY status", *p)}
        by_verdict = {(r[0] or "none"): r[1] for r in q("SELECT verdict, COUNT(*) FROM investigations "
                                                         f"WHERE {w} AND status NOT IN ('running','failed') GROUP BY verdict", *p)}
        by_mode = {r[0]: r[1] for r in q(f"SELECT mode, COUNT(*) FROM investigations WHERE {w} GROUP BY mode", *p)}
        wo = {r[0]: r[1] for r in q("SELECT w.status, COUNT(*) FROM work_orders w LEFT JOIN investigations i ON i.id=w.inv_id "
                                    f"WHERE {wi} GROUP BY w.status", *pi)}
        last = q("SELECT id, zone, verdict, confidence, mode, finished_at FROM investigations "
                 f"WHERE {w} AND status IN ('closed','awaiting_approval','dispatched') ORDER BY finished_at DESC LIMIT 5", *p)
        tool_calls = q("SELECT COUNT(*), SUM(s.error) FROM steps s JOIN investigations i ON i.id=s.inv_id "
                       f"WHERE s.kind='tool' AND {wi}", *pi)[0]
        return {"investigations": sum(by_status.values()), "by_status": by_status, "by_verdict": by_verdict,
                "by_mode": by_mode, "work_orders": wo, "pending_approvals": wo.get("pending_approval", 0),
                "tool_calls": tool_calls[0] or 0, "tool_errors": tool_calls[1] or 0,
                "latest": [dict(zip(["id", "zone", "verdict", "confidence", "mode", "finished_at"], r)) for r in last]}


def recent_errors(limit: int = 30, owner: str | None = None) -> list[dict]:
    wi, pi = _scope(owner, "i")
    with connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT s.inv_id, s.seq, s.kind, s.tool, s.reason, s.planner, s.created_at FROM steps s "
            f"JOIN investigations i ON i.id=s.inv_id WHERE (s.error=1 OR s.kind='error') AND {wi} "
            "ORDER BY s.id DESC LIMIT ?", (*pi, limit))]


def recent_steps(limit: int = 15, owner: str | None = None) -> list[dict]:
    wi, pi = _scope(owner, "i")
    with connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT s.inv_id, s.seq, s.kind, s.tool, s.evidence_id, s.reason, s.planner, s.error, s.created_at FROM steps s "
            f"JOIN investigations i ON i.id=s.inv_id WHERE {wi} ORDER BY s.id DESC LIMIT ?", (*pi, limit))]
