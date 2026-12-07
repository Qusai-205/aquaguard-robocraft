"""Agent service - port 8100.

Starts investigations (each runs in its own thread, no chat window needed),
exposes the evidence log, and holds the human approval gate: a drafted work
order is dispatched only through POST /work_orders/{id}/decision, by a logged-in
operator. It is also the only holder of the ops token, so every lab-rig command
passes through an operator login, a role check and the audit log.

Run:  uvicorn services.agent_api:app --port 8100
"""
from __future__ import annotations

import contextlib
import re
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import requests
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import agent, auth, config, notify, store  # noqa: E402

store.init()
app = FastAPI(title="AquaGuard Agent API", version="1.1")

MAX_RUNNING = 4
_running = threading.BoundedSemaphore(MAX_RUNNING)


def _client(request: Request) -> str:
    return request.client.host if request.client else "?"


_LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}


def _visitor(request: Request) -> str:
    """Who a public-demo request comes from, for the per-visitor limits. The dashboard (same machine) forwards the
    browser's address in X-AquaGuard-Visitor; the header is trusted only from loopback, because this service
    listens on 127.0.0.1 and only the dashboard is exposed to visitors."""
    host = _client(request)
    fwd = request.headers.get("x-aquaguard-visitor", "")
    if host in _LOOPBACK and fwd and re.fullmatch(r"[0-9A-Za-z.:_-]{1,64}", fwd):
        return "v:" + fwd
    return host


def session(min_role: str):
    """FastAPI dependency: valid bearer session with at least `min_role`. Refusals are audited."""
    def dep(request: Request, authorization: str | None = Header(default=None)) -> dict:
        try:
            return auth.require(authorization, min_role)
        except auth.AuthError as exc:
            if exc.status in (401, 403):
                store.audit("access_denied", None, None, f"{request.method} {request.url.path}", False,
                            {"status": exc.status, "detail": exc.detail}, _client(request))
            raise HTTPException(exc.status, exc.detail) from None
    return dep


demo, viewer, operator, supervisor = session("demo"), session("viewer"), session("operator"), session("supervisor")


def _owner(sess: dict) -> str | None:
    """Demo sessions see only their own runs; accounts (viewer and up) see the operational records."""
    return sess["sub"] if sess["role"] == "demo" else None


# ------------------------------------------------------------------ public-demo limits (server side)
_demo_lock = threading.Lock()
_demo_running = threading.BoundedSemaphore(max(1, config.DEMO_MAX_RUNNING))
_demo_sessions: dict[str, list[float]] = {}


def demo_limits() -> dict:
    return {"enabled": config.PUBLIC_DEMO, "open_admin": config.OPEN_ADMIN, "session_hours": round(config.DEMO_SESSION_SECONDS / 3600, 1),
            "max_running_all_visitors": config.DEMO_MAX_RUNNING, "per_session": config.DEMO_MAX_PER_SESSION,
            "per_visitor_per_hour": config.DEMO_MAX_PER_CLIENT_HOUR, "daily_runs": config.DEMO_DAILY_RUNS,
            "daily_gemini_runs": config.DEMO_GEMINI_DAILY_RUNS, "daily_gemini_tokens": config.DEMO_GEMINI_DAILY_TOKENS,
            "providers": ["gemini", "offline"]}


def _demo_refusal(mode: str, u: dict, local: bool = False) -> str | None:
    """First demo limit this request would break, or None. Order: per session, per visitor, global."""
    if u["running_session"] >= 1:
        return "your previous demo investigation is still running; wait for it to finish"
    if u["session_total"] >= config.DEMO_MAX_PER_SESSION:
        return f"this demo session has used its {config.DEMO_MAX_PER_SESSION} investigations"
    if not local and u["client_hour"] >= config.DEMO_MAX_PER_CLIENT_HOUR:
        return f"demo limit: {config.DEMO_MAX_PER_CLIENT_HOUR} investigations per visitor per hour"
    if u["running_all"] >= config.DEMO_MAX_RUNNING:
        return f"{config.DEMO_MAX_RUNNING} demo investigations are already running; try again in a minute"
    if u["day_runs"] >= config.DEMO_DAILY_RUNS:
        return "the public demo has reached today's investigation limit"
    if mode == "gemini" and (u["day_gemini_runs"] >= config.DEMO_GEMINI_DAILY_RUNS
                             or u["day_gemini_tokens"] >= config.DEMO_GEMINI_DAILY_TOKENS):
        return "today's Gemini quota for the public demo is used up; choose the offline rule planner (labelled) instead"
    return None


def resolve_mode(requested: str | None, allow_llm: bool = True) -> str:
    """auto = first provider in config.AUTO_ORDER (default Claude, Gemini, offline rules, as in the Phase One
    proposal) whose credentials are present. allow_llm=False skips Claude (public demo: no paid credits).
    'claude' is accepted as an alias of 'llm'."""
    m = (requested or config.AGENT_MODE or "auto").lower()
    if m == "claude":
        m = "llm"
    if m == "auto":
        have = {"llm": allow_llm and config.has_llm_credentials(), "gemini": config.has_gemini_credentials(),
                "offline": True}
        return next((p for p in config.AUTO_ORDER + ["offline"] if have.get(p.replace("claude", "llm"))), "offline").replace("claude", "llm")
    if m not in ("gemini", "llm", "offline"):
        raise HTTPException(422, "mode must be auto | gemini | claude | llm | offline")
    return m


def model_for(mode: str) -> str | None:
    if mode == "llm":
        return config.ANTHROPIC_MODEL
    if mode == "gemini":
        return config.GEMINI_MODEL or "gemini (resolved at run time)"
    return None


def _gemini_last_check() -> dict | None:
    from aquaguard import gemini_agent
    return dict(gemini_agent.LAST_CHECK) or None


# ------------------------------------------------------------------ health and login
@app.get("/health")
def health():
    return {"status": "ok", "service": "agent", "default_mode": resolve_mode(None),
            "model": config.ANTHROPIC_MODEL, "llm_credentials": config.has_llm_credentials(),
            "providers": {
                "gemini": {"credentials_present": config.has_gemini_credentials(),
                           "model_preferences": config.gemini_model_preferences(),
                           "last_check": _gemini_last_check()},
                "claude": {"credentials_present": config.has_llm_credentials(), "model": config.ANTHROPIC_MODEL},
                "offline": {"available": True}},
            "public_demo": demo_limits(),
            "security": {"operator_login": bool(auth.load_operators()) and len(config.SECRET_KEY) >= 32,
                         "device_control": auth.strong(config.OPS_TOKEN) and auth.strong(config.DEVICE_TOKEN)}}


class Login(BaseModel):
    username: str = Field(..., min_length=2, max_length=40)
    password: str = Field(..., min_length=1, max_length=200)


@app.post("/auth/login")
def login(body: Login, request: Request):
    try:
        res = auth.login(body.username, body.password)
    except auth.AuthError as exc:
        store.audit("login", body.username, None, None, False, exc.detail, _client(request))
        raise HTTPException(exc.status, exc.detail) from None
    store.audit("login", res["username"], res["role"], None, True, None, _client(request))
    return res


@app.post("/auth/demo")
def demo_session(request: Request):
    """Anonymous public-demo session (no password). Lowest role, 2 h, rate-limited per visitor."""
    who = _visitor(request)
    with _demo_lock:
        recent = [t for t in _demo_sessions.get(who, []) if time.time() - t < 3600]
        if len(recent) >= config.DEMO_SESSIONS_PER_CLIENT_HOUR:
            _demo_sessions[who] = recent
            store.audit("demo_session_refused", None, "demo", None, False, "rate limit", who)
            raise HTTPException(429, "too many demo sessions from this visitor; try again later")
        _demo_sessions[who] = recent + [time.time()]
    try:
        res = auth.issue_demo_session()
    except auth.AuthError as exc:
        raise HTTPException(exc.status, exc.detail) from None
    store.audit("demo_session", res["username"], "demo", None, True, None, who)
    return res


@app.post("/auth/open_admin")
def open_admin_session(request: Request):
    """Password-free supervisor session (only while AQUAGUARD_OPEN_ADMIN is on). Audited, rate-limited per visitor."""
    who = _visitor(request)
    key = "admin:" + who
    with _demo_lock:
        recent = [t for t in _demo_sessions.get(key, []) if time.time() - t < 3600]
        # every browser refresh opens a new session: the local presenter is not limited, remote visitors are
        if who != "v:local" and len(recent) >= config.DEMO_SESSIONS_PER_CLIENT_HOUR:
            _demo_sessions[key] = recent
            store.audit("open_admin_refused", None, "supervisor", None, False, "rate limit", who)
            raise HTTPException(429, "too many admin sessions from this visitor; try again later")
        _demo_sessions[key] = recent + [time.time()]
    try:
        res = auth.issue_guest_admin_session()
    except auth.AuthError as exc:
        raise HTTPException(exc.status, exc.detail) from None
    store.audit("open_admin_session", res["username"], "supervisor", None, True, None, who)
    return res


@app.get("/demo/limits")
def get_demo_limits(sess: dict = Depends(demo)):
    out = {"limits": demo_limits()}
    if auth.is_guest(sess["sub"]):
        out["usage"] = store.demo_usage(sess["sub"], None)
    return out


@app.get("/auth/me")
def me(sess: dict = Depends(demo)):
    return {"username": sess["sub"], "role": sess["role"], "expires": sess["exp"]}


# ------------------------------------------------------------------ investigations
class InvestigationRequest(BaseModel):
    goal: str = Field(..., min_length=3, max_length=500)
    as_of: str | None = Field(None, max_length=19, description="Investigation time 'YYYY-MM-DD HH:MM' for BattLeDIM zones")
    zone: str | None = Field(None, max_length=4)
    mode: str | None = Field(None, max_length=8)
    allow_fallback: bool = Field(True, description="gemini/llm modes: if the model API fails, let the labelled rule planner finish")


def _run(inv_id, goal, as_of, zone, mode, allow_fallback, demo_slot=False):
    try:
        agent.run_investigation(inv_id, goal, as_of, zone, mode, allow_fallback)
    finally:
        _running.release()
        if demo_slot:
            _demo_running.release()


@app.post("/investigations")
def start(req: InvestigationRequest, request: Request, sess: dict = Depends(demo)):
    is_demo = sess["role"] == "demo"
    limited = auth.is_guest(sess["sub"])     # visitors and password-free admins share the quota limits
    if sess["role"] == "viewer":
        store.audit("access_denied", sess["sub"], "viewer", "POST /investigations", False, None, _client(request))
        raise HTTPException(403, "role 'viewer' cannot do this (needs operator)")
    zone = (req.zone or agent.parse_zone(req.goal) or "").upper() or None
    if zone and zone not in ("A", "B", "C", "LAB"):
        raise HTTPException(422, "zone must be A, B, C or LAB")
    as_of = None
    if zone != "LAB":
        if not req.as_of:
            raise HTTPException(422, "as_of (investigation time) is required for BattLeDIM zones, e.g. 2019-04-05 12:00")
        try:
            as_of = datetime.fromisoformat(req.as_of.replace("T", " ")[:16])
        except ValueError as exc:
            raise HTTPException(422, "as_of must look like 2019-04-05 12:00") from exc
        if not (datetime(2018, 1, 12) <= as_of <= datetime(2019, 12, 31, 23, 0)):
            raise HTTPException(422, "as_of must be between 2018-01-12 and 2019-12-31 (BattLeDIM data range)")
    if limited and (req.mode or "").lower() in ("llm", "claude"):
        raise HTTPException(403, "Claude is not offered in the public demo (paid API); use gemini or offline")
    mode = resolve_mode(req.mode, allow_llm=not limited)    # the demo never spends paid Claude credits
    visitor = _visitor(request)
    demo_slot = False
    # check-and-create is atomic for demo requests, so parallel requests cannot slip past a limit
    with (_demo_lock if limited else contextlib.nullcontext()):
        if limited:
            # the presenter's own browser on this machine has no per-visitor hourly limit (session and daily caps stay)
            why = _demo_refusal(mode, store.demo_usage(sess["sub"], visitor), local=visitor == "v:local")
            if why or not _demo_running.acquire(blocking=False):
                why = why or f"{config.DEMO_MAX_RUNNING} demo investigations are already running; try again in a minute"
                store.audit("demo_limit", sess["sub"], sess["role"], None, False, {"reason": why, "mode": mode}, visitor)
                raise HTTPException(429, why)
            demo_slot = True
        if not _running.acquire(blocking=False):
            if demo_slot:
                _demo_running.release()
            raise HTTPException(429, f"{MAX_RUNNING} investigations are already running; try again shortly")
        try:
            inv_id = store.create_investigation(req.goal, zone, str(as_of) if as_of else "live", mode,
                                                model_for(mode), sess["sub"], scope="demo" if is_demo else "ops",
                                                client=visitor if limited else None)
        except Exception:
            _running.release()
            if demo_slot:
                _demo_running.release()
            raise
    try:
        store.add_step(inv_id, "goal", reason=req.goal, planner="operator",
                       input={"as_of": str(as_of) if as_of else "live", "zone": zone, "mode": mode,
                              "allow_fallback": req.allow_fallback, "requested_by": sess["sub"]})
        threading.Thread(target=_run, args=(inv_id, req.goal, as_of, zone, mode, req.allow_fallback, demo_slot),
                         daemon=True).start()
    except Exception:
        store.update_investigation(inv_id, status="failed")
        _running.release()
        if demo_slot:
            _demo_running.release()
        raise
    store.audit("investigation_started", sess["sub"], sess["role"], inv_id, True, {"zone": zone, "mode": mode},
                visitor if limited else _client(request))
    return {"id": inv_id, "mode": mode, "status": "running", "public_demo": is_demo}


@app.get("/investigations")
def list_inv(limit: int = 30, sess: dict = Depends(demo)):
    return store.list_investigations(max(1, min(limit, 200)), owner=_owner(sess))


@app.get("/investigations/{inv_id}")
def get_inv(inv_id: str, sess: dict = Depends(demo)):
    inv = store.get_investigation(inv_id)
    # a demo session sees only its own runs; anything else looks exactly like a missing id
    if not inv or (sess["role"] == "demo" and (inv.get("scope") != "demo" or inv.get("requested_by") != sess["sub"])):
        raise HTTPException(404, "not found")
    return inv


# ------------------------------------------------------------------ approval gate
@app.get("/work_orders")
def work_orders(status: str | None = None, sess: dict = Depends(demo)):
    return store.list_work_orders(status, owner=_owner(sess))


class Decision(BaseModel):
    decision: str  # approve | reject | edit_and_approve
    note: str = Field("", max_length=500)
    priority: str | None = Field(None, pattern=r"^P[123]$")
    actions: list[str] | None = Field(None, max_length=10)
    isolate_valve: bool = False


@app.post("/work_orders/{wo_id}/decision")
def decide(wo_id: str, d: Decision, request: Request, sess: dict = Depends(operator)):
    who, role = sess["sub"], sess["role"]
    if d.decision not in ("approve", "reject", "edit_and_approve"):
        raise HTTPException(422, "decision must be approve | reject | edit_and_approve")
    wo = store.get_work_order(wo_id)
    if not wo:
        raise HTTPException(404, "work order not found")
    if wo["status"] == "demo_draft" or store.investigation_scope(wo["inv_id"])[0] == "demo":
        store.audit("decision_refused", who, role, wo_id, False, "public demo draft", _client(request))
        raise HTTPException(403, "public-demo drafts are practice only and can never be approved or dispatched")
    if d.actions and any(len(a) > 300 for a in d.actions):
        raise HTTPException(422, "each action must be at most 300 characters")
    isolate = bool(d.isolate_valve and wo["zone"] == "LAB" and d.decision != "reject")
    if isolate and auth.ROLES[role] < auth.ROLES["supervisor"]:
        store.audit("decision_refused", who, role, wo_id, False, "valve isolation needs supervisor", _client(request))
        raise HTTPException(403, "isolating the lab valve needs a supervisor")
    if isolate and not (auth.strong(config.OPS_TOKEN) and auth.strong(config.DEVICE_TOKEN)):
        raise HTTPException(503, "device control is not configured; approve without isolation")
    # atomic claim: a second click, a retried or a replayed request finds the order no longer pending
    if not store.claim_work_order(wo_id, who):
        current = store.get_work_order(wo_id)["status"]
        store.audit("decision_replay_blocked", who, role, wo_id, False, {"status": current}, _client(request))
        raise HTTPException(409, f"work order already {current}")
    try:
        if d.decision == "reject":
            store.decide_work_order(wo_id, "rejected", who, d.note, None, False, None)
            store.add_step(wo["inv_id"], "decision", tool="operator", planner="operator",
                           reason=f"رفض المشغّل {who} ({role}): {d.note}", output={"work_order": wo_id, "decision": "rejected"})
            store.update_investigation(wo["inv_id"], status="closed")
            store.audit("decision", who, role, wo_id, True, {"decision": "reject", "note": d.note}, _client(request))
            return {"status": "rejected", "by": who}
        body = None
        if d.decision == "edit_and_approve":
            body = dict(wo["body"])
            if d.actions:
                body["actions"] = [a.strip() for a in d.actions if a.strip()]
            if d.priority:
                wo["priority"] = d.priority
            wo["body"] = body
        dispatch = notify.dispatch_work_order(wo, who, isolate)
    except Exception:
        store.release_work_order(wo_id)   # nothing was recorded as dispatched; the order can be decided again
        raise
    store.decide_work_order(wo_id, "dispatched", who, d.note, body, isolate, dispatch)
    store.add_step(wo["inv_id"], "decision", tool="operator", planner="operator",
                   reason=f"وافق المشغّل {who} ({role}) على {wo_id}" + (" مع عزل صمام المختبر" if isolate else ""),
                   output={"work_order": wo_id, "decision": d.decision, "dispatch": dispatch})
    store.update_investigation(wo["inv_id"], status="dispatched")
    store.audit("decision", who, role, wo_id, True, {"decision": d.decision, "isolate_valve": isolate}, _client(request))
    return {"status": "dispatched", "by": who, "dispatch": dispatch}


class Outcome(BaseModel):
    field_result: str = Field(..., pattern=r"^(leak_found|no_leak|sensor_fault_confirmed|other)$")
    notes: str = Field("", max_length=1000)


@app.post("/work_orders/{wo_id}/outcome")
def outcome(wo_id: str, o: Outcome, request: Request, sess: dict = Depends(operator)):
    wo = store.get_work_order(wo_id)
    if not wo:
        raise HTTPException(404, "work order not found")
    if wo["status"] != "dispatched":
        raise HTTPException(409, "outcome can be logged only for a dispatched work order")
    predicted = {"verdict": wo["body"].get("verdict"), "confidence": wo["body"].get("confidence"),
                 "energy_kwh": (wo["body"].get("energy") or {}).get("energy_associated_kwh")}
    store.add_outcome(wo_id, wo["inv_id"], predicted, o.field_result, o.notes)
    store.add_step(wo["inv_id"], "outcome", tool="log_outcome", planner="operator",
                   reason=f"نتيجة الفحص الميداني ({sess['sub']}): {o.field_result}",
                   output={"predicted": predicted, "verified": o.field_result, "notes": o.notes})
    store.audit("outcome", sess["sub"], sess["role"], wo_id, True, {"field_result": o.field_result}, _client(request))
    return {"ok": True}


@app.get("/outcomes")
def outcomes(sess: dict = Depends(demo)):
    return [] if sess["role"] == "demo" else store.list_outcomes()   # field results are operational records


@app.get("/audit_log")
def audit_log(limit: int = 100, _: dict = Depends(supervisor)):
    return store.list_audit(max(1, min(limit, 500)))


# ------------------------------------------------------------------ lab rig (supervisor only, via ops token)
def _ops(method: str, url: str, **kw):
    if not auth.strong(config.OPS_TOKEN):
        raise HTTPException(503, "device control is not configured (AQUAGUARD_OPS_TOKEN)")
    try:
        r = requests.request(method, url, headers={"X-Ops-Token": config.OPS_TOKEN}, timeout=10, **kw)
    except requests.RequestException as exc:
        raise HTTPException(502, f"service unavailable: {exc.__class__.__name__}") from None
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text[:200]
        raise HTTPException(r.status_code, detail)
    return r.json()


class ManualCommand(BaseModel):
    command: str = Field(..., pattern=r"^(open_valve|close_valve|clear)$")
    note: str = Field("", max_length=200)


@app.post("/lab/command")
def lab_command(c: ManualCommand, request: Request, sess: dict = Depends(supervisor)):
    res = _ops("POST", f"{config.TELEMETRY_URL}/device/lab-01/commands",
               json={"command": c.command, "payload": {"by": sess["sub"], "note": c.note},
                     "request_id": f"manual:{uuid.uuid4().hex}", "requested_by": sess["sub"]})
    store.audit("lab_command", sess["sub"], sess["role"], c.command, True, res, _client(request))
    return res


@app.post("/lab/calibrate")
def lab_calibrate(request: Request, minutes: float = 2.0, sess: dict = Depends(supervisor)):
    res = _ops("POST", f"{config.FORECAST_URL}/lab/calibrate", params={"minutes": minutes})
    store.audit("lab_calibrate", sess["sub"], sess["role"], "lab-01", True, res, _client(request))
    return res


class FaultReq(BaseModel):
    sensor: str = Field(..., pattern=r"^[A-Za-z0-9_]{1,20}$")
    kind: str = Field(..., pattern=r"^(stuck|spike|dropout|offset)$")
    start: str = Field(..., max_length=19)
    end: str = Field(..., max_length=19)


@app.post("/faults")
def add_fault(f: FaultReq, request: Request, sess: dict = Depends(supervisor)):
    res = _ops("POST", f"{config.TELEMETRY_URL}/faults", json=f.model_dump())
    store.audit("fault_injected", sess["sub"], sess["role"], f.sensor, True, f.model_dump(), _client(request))
    return res


@app.delete("/faults")
def clear_faults(request: Request, sess: dict = Depends(supervisor)):
    res = _ops("DELETE", f"{config.TELEMETRY_URL}/faults")
    store.audit("faults_cleared", sess["sub"], sess["role"], None, True, None, _client(request))
    return res


# ------------------------------------------------------------------ overview / health
@app.get("/stats")
def stats(sess: dict = Depends(demo)):
    return store.stats(owner=_owner(sess))


@app.get("/activity")
def activity(limit: int = 15, sess: dict = Depends(demo)):
    return store.recent_steps(max(1, min(limit, 100)), owner=_owner(sess))


@app.get("/errors")
def errors(limit: int = 30, sess: dict = Depends(demo)):
    return store.recent_errors(max(1, min(limit, 200)), owner=_owner(sess))


@app.post("/llm/check")
def llm_check(request: Request, sess: dict = Depends(supervisor)):
    """Verify that the Claude API is reachable with the configured credentials. Uses the models
    endpoint (no tokens generated). Never returns or logs the key."""
    if not config.has_llm_credentials():
        return {"verified": False, "reason": "no credentials configured"}
    try:
        import anthropic
        client = anthropic.Anthropic(max_retries=0, timeout=10)
        m = client.models.retrieve(config.ANTHROPIC_MODEL)
        res = {"verified": True, "model": m.id, "checked_at": store.now()}
    except Exception as exc:  # noqa: BLE001
        res = {"verified": False, "reason": f"{exc.__class__.__name__}", "checked_at": store.now()}
    store.audit("llm_check", sess["sub"], sess["role"], config.ANTHROPIC_MODEL, res["verified"], res, _client(request))
    return res


@app.post("/gemini/check")
def gemini_check(request: Request, sess: dict = Depends(supervisor)):
    """Real request with the local GEMINI_API_KEY: list models, pick a supported one, one-word prompt.
    Nothing about the key is returned or logged; billing is never touched."""
    from aquaguard import gemini_agent
    if not config.has_gemini_credentials():
        res = {"verified": False, "category": "no_key", "reason": "GEMINI_API_KEY is not set in .env", "checked_at": store.now()}
        gemini_agent.LAST_CHECK.clear()
        gemini_agent.LAST_CHECK.update(res)
    else:
        res = gemini_agent.check_connection()
    store.audit("gemini_check", sess["sub"], sess["role"], res.get("model"), res["verified"],
                {k: v for k, v in res.items() if k != "reply"}, _client(request))
    return res
