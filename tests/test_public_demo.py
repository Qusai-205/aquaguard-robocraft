"""Public demo (no password): an anonymous, signed, short-lived session with the lowest role.

Everything here is enforced by the agent service, not by hidden buttons:
- what a demo session may and may not call (approval, dispatch, lab rig, faults, provider checks, audit log)
- demo runs are isolated: their own scope, 'demo_draft' work orders that can never be claimed, no external alerts
- one visitor cannot see another visitor's runs, nor the operators' records
- no privilege escalation through forged / altered / unknown-role tokens or reserved usernames
- quota protection: per session, per visitor per hour, concurrent runs, daily runs and daily Gemini caps
"""
from __future__ import annotations

import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from aquaguard import agent, auth, config, store
from services import agent_api


def demo(system, visitor: str | None = None) -> dict:
    """New demo session; every test uses its own visitor address so per-visitor limits do not interact."""
    vis = visitor or ("t-" + uuid.uuid4().hex[:10])
    r = system["agent"].post("/auth/demo", headers={"X-AquaGuard-Visitor": vis})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["role"] == "demo" and body["username"].startswith("demo-") and "password" not in r.text
    return {"Authorization": f"Bearer {body['token']}", "X-AquaGuard-Visitor": vis}


def wait(system, h, inv_id, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        inv = system["agent"].get(f"/investigations/{inv_id}", headers=h).json()
        if inv["status"] != "running":
            return inv
        time.sleep(0.2)
    raise AssertionError("did not finish")


LEAK = {"goal": "حقق في تنبيهات المنطقة A", "zone": "A", "as_of": "2019-01-17 06:00", "mode": "offline"}


def run_demo(system, h, body=LEAK):
    r = system["agent"].post("/investigations", headers=h, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["public_demo"] is True
    return wait(system, h, r.json()["id"])


# ============================================================ what a demo session can and cannot do
def test_demo_session_needs_no_password_and_reads_safe_data(system):
    h = demo(system)
    a = system["agent"]
    assert a.get("/auth/me", headers=h).json()["role"] == "demo"
    for path in ("/stats", "/investigations", "/work_orders", "/activity", "/errors", "/outcomes", "/demo/limits"):
        assert a.get(path, headers=h).status_code == 200, path
    assert a.get("/outcomes", headers=h).json() == []


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/work_orders/WO-x/decision", {"decision": "approve"}),
    ("POST", "/work_orders/WO-x/outcome", {"field_result": "leak_found"}),
    ("POST", "/lab/command", {"command": "close_valve"}),
    ("POST", "/lab/calibrate", None),
    ("POST", "/faults", {"sensor": "p227", "kind": "dropout", "start": "2019-01-15 00:00", "end": "2019-01-16 00:00"}),
    ("DELETE", "/faults", None),
    ("GET", "/audit_log", None),
    ("POST", "/llm/check", None),
    ("POST", "/gemini/check", None),
])
def test_demo_cannot_act_or_reach_privileged_endpoints(system, method, path, body):
    h = demo(system)
    r = system["agent"].request(method, path, headers=h, json=body)
    assert r.status_code == 403, (path, r.status_code, r.text)


def test_demo_cannot_use_paid_claude(system):
    h = demo(system)
    r = system["agent"].post("/investigations", headers=h, json=LEAK | {"mode": "claude"})
    assert r.status_code == 403
    r = system["agent"].post("/investigations", headers=h, json=LEAK | {"mode": "llm"})
    assert r.status_code == 403


def test_demo_cannot_command_the_lab_rig_directly(system):
    """The telemetry service (the only path to the ESP32) needs the ops token, which never leaves the agent service."""
    h = demo(system)
    r = system["tel"].post("/device/lab-01/commands", headers={"Authorization": h["Authorization"]},
                           json={"command": "close_valve", "payload": {}, "request_id": "demo-probe-1", "requested_by": "demo"})
    assert r.status_code == 401


# ============================================================ isolation
def test_demo_run_is_isolated_and_its_draft_can_never_be_dispatched(system):
    h, op = demo(system), system["login"]("op")
    outbox_before = set(config.OUTBOX_DIR.glob("*"))
    ops_stats_before = system["agent"].get("/stats", headers=op).json()
    inv = run_demo(system, h)
    assert inv["id"].startswith("DEMO-") and inv["scope"] == "demo" and inv["verdict"] == "leak_suspected"
    # tool calls, evidence ids and the independent audit are visible to the visitor
    tools = [s for s in inv["steps"] if s["kind"] == "tool"]
    assert tools and all(s["evidence_id"] for s in tools)
    assert any(s["kind"] == "audit" and s["planner"] == "auditor" for s in inv["steps"])
    wo = inv["work_orders"][0]
    assert wo["status"] == "demo_draft" and wo["id"].startswith("DEMO-WO-")
    # no external notification and no outbox file from a demo run
    alert = inv["alerts"][0]
    assert '"outbox": {"sent": false' in alert["channels"].replace(" ", " ")
    assert set(config.OUTBOX_DIR.glob("*")) == outbox_before
    # an operator cannot approve it either, and it is not in the operators' queue or numbers
    for decision in ("approve", "edit_and_approve", "reject"):
        r = system["agent"].post(f"/work_orders/{wo['id']}/decision", headers=op, json={"decision": decision})
        assert r.status_code == 403, r.text
    assert store.get_work_order(wo["id"])["status"] == "demo_draft"
    assert wo["id"] not in {w["id"] for w in system["agent"].get("/work_orders", headers=op).json()}
    assert inv["id"] not in {i["id"] for i in system["agent"].get("/investigations?limit=200", headers=op).json()}
    assert system["agent"].get("/stats", headers=op).json()["investigations"] == ops_stats_before["investigations"]
    # but the visitor sees it in its own lists and numbers
    assert wo["id"] in {w["id"] for w in system["agent"].get("/work_orders", headers=h).json()}
    assert system["agent"].get("/stats", headers=h).json()["investigations"] == 1


def test_visitors_cannot_see_each_other_or_operator_records(system):
    a, b, op = demo(system), demo(system), system["login"]("op")
    inv_a = run_demo(system, a)
    r = system["agent"].post("/investigations", headers=op, json=LEAK)
    ops_inv = wait(system, op, r.json()["id"])
    for h, other in ((b, inv_a["id"]), (a, ops_inv["id"]), (b, ops_inv["id"])):
        assert system["agent"].get(f"/investigations/{other}", headers=h).status_code == 404
    assert system["agent"].get("/investigations", headers=b).json() == []
    assert system["agent"].get("/work_orders", headers=b).json() == []
    assert system["agent"].get("/activity", headers=b).json() == []
    ids_a = {i["id"] for i in system["agent"].get("/investigations", headers=a).json()}
    assert ids_a == {inv_a["id"]}


# ============================================================ privilege escalation
def test_altered_or_forged_demo_tokens_are_rejected(system):
    h = demo(system)
    token = h["Authorization"].split(" ", 1)[1]
    body, sig = token.split(".")
    import base64
    import json
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    payload["role"] = "supervisor"
    forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + "." + sig
    assert system["agent"].get("/audit_log", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    # a correctly signed demo-role token for a real account name is still refused (demo subs only)
    bad = auth.issue_token("op", "demo")
    assert system["agent"].get("/stats", headers={"Authorization": f"Bearer {bad}"}).status_code == 401
    # an unknown role is below every route, not equal to the lowest one
    odd = auth.issue_token("demo-x", "admin")
    assert system["agent"].get("/stats", headers={"Authorization": f"Bearer {odd}"}).status_code in (401, 403)


def test_demo_names_and_role_are_reserved(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OPERATORS_FILE", tmp_path / "ops.json")
    with pytest.raises(ValueError):
        auth.add_operator("demo-admin", "supervisor", "a-long-password-1")
    with pytest.raises(ValueError):
        auth.add_operator("someone", "demo", "a-long-password-1")


def test_visitor_header_is_trusted_only_from_the_local_dashboard():
    req = lambda host, hdr: SimpleNamespace(client=SimpleNamespace(host=host),  # noqa: E731
                                            headers={"x-aquaguard-visitor": hdr})
    assert agent_api._visitor(req("127.0.0.1", "203.0.113.9")) == "v:203.0.113.9"
    assert agent_api._visitor(req("198.51.100.7", "203.0.113.9")) == "198.51.100.7"     # remote caller cannot pick
    assert agent_api._visitor(req("127.0.0.1", "x" * 200)) == "127.0.0.1"               # malformed header ignored


def test_disabling_the_demo_revokes_existing_demo_sessions(system, monkeypatch):
    h = demo(system)
    monkeypatch.setattr(config, "PUBLIC_DEMO", False)
    assert system["agent"].get("/stats", headers=h).status_code == 401
    assert system["agent"].post("/auth/demo").status_code == 403
    op = system["login"]("op")
    assert system["agent"].get("/stats", headers=op).status_code == 200      # operators unaffected


# ============================================================ quota protection
def test_per_session_limit(system, monkeypatch):
    monkeypatch.setattr(config, "DEMO_MAX_PER_SESSION", 1)
    h = demo(system)
    run_demo(system, h)
    r = system["agent"].post("/investigations", headers=h, json=LEAK)
    assert r.status_code == 429 and "session" in r.json()["detail"]


def test_per_visitor_hourly_limit_survives_new_sessions(system, monkeypatch):
    monkeypatch.setattr(config, "DEMO_MAX_PER_CLIENT_HOUR", 1)
    vis = "t-" + uuid.uuid4().hex[:8]
    run_demo(system, demo(system, vis))
    r = system["agent"].post("/investigations", headers=demo(system, vis), json=LEAK)   # fresh session, same visitor
    assert r.status_code == 429 and "per visitor" in r.json()["detail"]
    run_demo(system, demo(system))                                                      # another visitor is fine


def test_demo_session_creation_is_rate_limited(system, monkeypatch):
    monkeypatch.setattr(config, "DEMO_SESSIONS_PER_CLIENT_HOUR", 2)
    vis = "t-" + uuid.uuid4().hex[:8]
    codes = [system["agent"].post("/auth/demo", headers={"X-AquaGuard-Visitor": vis}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_daily_gemini_cap_blocks_gemini_but_keeps_labelled_offline(system, monkeypatch):
    monkeypatch.setattr(config, "DEMO_GEMINI_DAILY_RUNS", 0)
    h = demo(system)
    r = system["agent"].post("/investigations", headers=h, json=LEAK | {"mode": "gemini"})
    assert r.status_code == 429 and "Gemini" in r.json()["detail"]
    inv = run_demo(system, h)                       # offline still works, labelled as the rule planner
    assert inv["mode"] == "offline"


def test_daily_token_and_run_caps():
    base = {"running_session": 0, "session_total": 0, "client_hour": 0, "running_all": 0, "day_runs": 0,
            "day_gemini_runs": 0, "day_gemini_tokens": 0}
    assert agent_api._demo_refusal("gemini", base) is None
    assert "Gemini" in agent_api._demo_refusal("gemini", base | {"day_gemini_tokens": config.DEMO_GEMINI_DAILY_TOKENS})
    assert agent_api._demo_refusal("offline", base | {"day_gemini_tokens": config.DEMO_GEMINI_DAILY_TOKENS}) is None
    assert "today" in agent_api._demo_refusal("offline", base | {"day_runs": config.DEMO_DAILY_RUNS})
    assert "still running" in agent_api._demo_refusal("offline", base | {"running_session": 1})


def test_global_concurrency_cap_under_parallel_requests(system, monkeypatch):
    """Many visitors at once: never more than DEMO_MAX_RUNNING demo runs in flight (atomic check-and-start)."""
    release = threading.Event()
    real = agent.run_investigation

    def slow(*a, **kw):
        release.wait(30)
        return real(*a, **kw)

    monkeypatch.setattr(agent, "run_investigation", slow)
    sessions = [demo(system) for _ in range(6)]
    codes, ids = [], []

    def go(h):
        r = system["agent"].post("/investigations", headers=h, json=LEAK)
        codes.append(r.status_code)
        if r.status_code == 200:
            ids.append((h, r.json()["id"]))

    threads = [threading.Thread(target=go, args=(h,)) for h in sessions]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    release.set()
    assert codes.count(200) == config.DEMO_MAX_RUNNING and codes.count(429) == 6 - config.DEMO_MAX_RUNNING
    for h, i in ids:
        wait(system, h, i)
    run_demo(system, demo(system))              # slots are released afterwards


def test_viewer_account_still_cannot_start_investigations(system):
    r = system["agent"].post("/investigations", headers=system["login"]("view"), json=LEAK)
    assert r.status_code == 403


# ============================================================ password-free admin (OFF by default)
def test_open_admin_is_off_by_default():
    """With AQUAGUARD_OPEN_ADMIN unset, the server offers no password-free supervisor session."""
    import os
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k != "AQUAGUARD_OPEN_ADMIN"}
    code = ("import dotenv; dotenv.load_dotenv = lambda *a, **k: None; "     # ignore this machine's .env
            "from aquaguard import config; print(config.OPEN_ADMIN)")
    out = subprocess.run([sys.executable, "-c", code],
                         cwd=str(config.ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "False", out.stderr


def test_anonymous_visitor_cannot_become_supervisor_by_default(system, monkeypatch):
    monkeypatch.setattr(config, "OPEN_ADMIN", False)
    a = system["agent"]
    assert a.post("/auth/open_admin").status_code == 403
    assert a.get("/health").json()["public_demo"]["open_admin"] is False
    forged = auth.issue_token("guest-admin-1234", "supervisor")           # even a correctly signed guest-admin token
    assert a.get("/audit_log", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    for m, p, j in (("POST", "/work_orders/WO-x/decision", {"decision": "approve"}), ("GET", "/audit_log", None),
                    ("POST", "/lab/command", {"command": "close_valve"}),
                    ("POST", "/faults", {"sensor": "p227", "kind": "dropout", "start": "2019-01-15 00:00", "end": "2019-01-16 00:00"})):
        assert a.request(m, p, json=j).status_code == 401, p             # no session at all
    r = system["tel"].post("/device/lab-01/commands",
                           json={"command": "close_valve", "payload": {}, "request_id": "anon-probe-1", "requested_by": "anonymous"})
    assert r.status_code == 401                                          # ESP32 queue needs the ops token


@pytest.fixture
def open_admin_on(monkeypatch):
    monkeypatch.setattr(config, "OPEN_ADMIN", True)


def guest_admin(system, visitor: str | None = None) -> dict:
    vis = visitor or ("t-" + uuid.uuid4().hex[:10])
    r = system["agent"].post("/auth/open_admin", headers={"X-AquaGuard-Visitor": vis})
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "supervisor" and r.json()["username"].startswith("guest-admin-")
    return {"Authorization": f"Bearer {r.json()['token']}", "X-AquaGuard-Visitor": vis}


def test_open_admin_gives_an_audited_supervisor_session_without_password(system, open_admin_on):
    h = guest_admin(system)
    me = system["agent"].get("/auth/me", headers=h).json()
    assert me["role"] == "supervisor"
    log = system["agent"].get("/audit_log", headers=h)
    assert log.status_code == 200
    assert any(e["event"] == "open_admin_session" and e["actor"] == me["username"] for e in log.json())


def test_guest_admin_decisions_are_recorded_under_its_session_name(system, open_admin_on):
    h = guest_admin(system)
    r = system["agent"].post("/investigations", headers=h, json=LEAK)
    assert r.status_code == 200 and r.json()["id"].startswith("INV-")
    inv = wait(system, h, r.json()["id"])
    wo = inv["work_orders"][0]
    d = system["agent"].post(f"/work_orders/{wo['id']}/decision", headers=h, json={"decision": "reject", "note": "guest"})
    assert d.status_code == 200
    me = system["agent"].get("/auth/me", headers=h).json()["username"]
    assert store.get_work_order(wo["id"])["operator"] == me


def test_guest_admin_shares_quota_limits_and_cannot_use_claude(system, monkeypatch, open_admin_on):
    h = guest_admin(system)
    assert system["agent"].post("/investigations", headers=h, json=LEAK | {"mode": "claude"}).status_code == 403
    monkeypatch.setattr(config, "DEMO_MAX_PER_SESSION", 0)
    r = system["agent"].post("/investigations", headers=h, json=LEAK)
    assert r.status_code == 429


def test_switching_open_admin_off_revokes_guest_sessions(system, monkeypatch, open_admin_on):
    h = guest_admin(system)
    monkeypatch.setattr(config, "OPEN_ADMIN", False)
    assert system["agent"].get("/audit_log", headers=h).status_code == 401
    assert system["agent"].post("/auth/open_admin").status_code == 403
    assert system["agent"].get("/audit_log", headers=system["login"]("sup")).status_code == 200   # real accounts unaffected


def test_guest_admin_tokens_cannot_be_bent(system, tmp_path, monkeypatch):
    # a guest-admin name with any role other than supervisor is refused (no account behind it)
    bad = auth.issue_token("guest-admin-x", "operator")
    assert system["agent"].get("/stats", headers={"Authorization": f"Bearer {bad}"}).status_code == 401
    monkeypatch.setattr(config, "OPERATORS_FILE", tmp_path / "ops.json")
    with pytest.raises(ValueError):
        auth.add_operator("guest-admin-1", "operator", "a-long-password-1")


# ============================================================ who counts as one visitor
def test_resolve_visitor_rules():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
    from ui import resolve_visitor
    assert resolve_visitor("127.0.0.1", None) == "local"                         # presenter's own browser
    assert resolve_visitor("::1", None) == "local"
    assert resolve_visitor("127.0.0.1", "203.0.113.5") == "203.0.113.5"           # behind a local tunnel / proxy
    assert resolve_visitor("127.0.0.1", "127.0.0.1, 198.51.100.2") == "198.51.100.2"   # forged first entry ignored
    assert resolve_visitor("127.0.0.1", "127.0.0.1") is None                      # proxy hides the client: no exemption
    assert resolve_visitor("198.51.100.7", "127.0.0.1") == "198.51.100.7"         # internet cannot claim 'local'


def test_local_presenter_is_exempt_from_hourly_limit_only(system, monkeypatch):
    monkeypatch.setattr(config, "DEMO_MAX_PER_CLIENT_HOUR", 0)
    h = demo(system, "local")
    run_demo(system, h)                                       # hourly limit 0, but the local presenter is exempt
    monkeypatch.setattr(config, "DEMO_MAX_PER_SESSION", 1)
    r = system["agent"].post("/investigations", headers=h, json=LEAK)
    assert r.status_code == 429 and "session" in r.json()["detail"]   # session cap still applies
    other = demo(system, "198.51.100.9")
    r = system["agent"].post("/investigations", headers=other, json=LEAK)
    assert r.status_code == 429 and "per visitor" in r.json()["detail"]
