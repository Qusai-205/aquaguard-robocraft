"""Integration tests: the real services in-process, end to end.

Covers: complete investigation through the agent API and the external HTTP tools, evidence
validation, human approval, dispatch, device command safety, concurrency, unexpected inputs and
failure recovery. Run:  python -m pytest -q
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import hmac
import time
import uuid
from datetime import datetime

import pytest

from aquaguard import config, store as store_mod

LEAK_CASE = {"goal": "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "zone": "A",
             "as_of": "2019-01-17 06:00", "mode": "offline"}


def wait(system, headers, inv_id, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        inv = system["agent"].get(f"/investigations/{inv_id}", headers=headers).json()
        if inv["status"] != "running":
            return inv
        time.sleep(0.3)
    raise AssertionError("investigation did not finish")


def run_case(system, headers, body=LEAK_CASE):
    r = system["agent"].post("/investigations", headers=headers, json=body)
    assert r.status_code == 200, r.text
    return wait(system, headers, r.json()["id"])


def lab_work_order(inv_id="INV-test"):
    """A pending LAB work order, as the agent would draft it after an approved audit."""
    return store_mod.create_work_order(inv_id, "LAB", "leak_inspection", "P1", "فحص اشتباه فاقد - المختبر",
                                       {"verdict": "leak_suspected", "confidence": 0.7, "actions": ["فحص"],
                                        "evidence_ids": ["E1"], "summary": "test", "justification": "test"})


# ===================================================================== authentication
def test_login_and_roles(system):
    a = system["agent"]
    assert a.post("/auth/login", json={"username": "op", "password": "wrong-password"}).status_code == 401
    assert a.post("/auth/login", json={"username": "nobody", "password": "whatever-123"}).status_code == 401
    me = a.get("/auth/me", headers=system["login"]("op")).json()
    assert me["username"] == "op" and me["role"] == "operator"


def test_every_protected_route_needs_login(system):
    a = system["agent"]
    for method, path in [("POST", "/investigations"), ("GET", "/investigations"), ("GET", "/work_orders"),
                         ("POST", "/work_orders/WO-x/decision"), ("POST", "/lab/command"), ("POST", "/faults"),
                         ("GET", "/audit_log"), ("POST", "/lab/calibrate")]:
        assert a.request(method, path, json={}).status_code == 401, path


def test_tampered_or_foreign_token_rejected(system):
    a = system["agent"]
    good = system["login"]("op")["Authorization"].split()[1]
    body, sig = good.split(".")
    import base64
    import json
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    payload["role"] = "supervisor"
    payload["sub"] = "sup"
    forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + "." + sig
    assert a.get("/auth/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    assert a.get("/auth/me", headers={"Authorization": "Bearer not-a-token"}).status_code == 401


def test_expired_token_rejected(system):
    tok = system["auth"].issue_token("op", "operator", now=time.time() - 9 * 3600)
    assert system["agent"].get("/auth/me", headers={"Authorization": f"Bearer {tok}"}).status_code == 401


def test_lockout_after_repeated_failures(system):
    a = system["agent"]
    system["auth"].add_operator("victim", "operator", "victim-pass-1")
    for _ in range(5):
        a.post("/auth/login", json={"username": "victim", "password": "bad-guess-123"})
    r = a.post("/auth/login", json={"username": "victim", "password": "victim-pass-1"})
    assert r.status_code == 429   # even the right password is refused while locked


def test_viewer_cannot_act(system):
    v = system["login"]("view")
    assert system["agent"].post("/investigations", headers=v, json=LEAK_CASE).status_code == 403
    wo = lab_work_order()
    assert system["agent"].post(f"/work_orders/{wo}/decision", headers=v, json={"decision": "approve"}).status_code == 403
    assert store_mod.get_work_order(wo)["status"] == "pending_approval"


# ===================================================================== full investigation + approval
def test_full_leak_investigation_then_approval(system):
    op = system["login"]("op")
    inv = run_case(system, op)
    assert inv["status"] == "awaiting_approval" and inv["verdict"] == "leak_suspected"
    assert inv["requested_by"] == "op"
    tools_used = [s["tool"] for s in inv["steps"] if s["kind"] == "tool"]
    # external HTTP tools on both services were really called, in a data-driven order
    assert {"list_alerts", "check_sensor_quality", "compare_flow_balance", "check_pressure_trend",
            "estimate_energy_loss", "submit_findings", "send_alert", "draft_work_order"} <= set(tools_used)
    assert tools_used.index("check_sensor_quality") < tools_used.index("compare_flow_balance")
    # every step says who made it; offline runs never claim to be Claude
    planners = {s["planner"] for s in inv["steps"]}
    assert planners <= {"operator", "rules", "auditor"} and not any(p and p.startswith("claude") for p in planners)
    # every claim cites evidence that exists in this investigation
    audit = next(s for s in inv["steps"] if s["kind"] == "audit")
    ids = {s["evidence_id"] for s in inv["steps"] if s["evidence_id"]}
    for c in audit["input"]["claims"]:
        assert set(c["evidence"]) <= ids
    assert audit["output"]["decision"] == "approve"

    wo = inv["work_orders"][0]
    assert wo["status"] == "pending_approval"
    files_before = set(config.OUTBOX_DIR.glob("*work-order-*"))
    r = system["agent"].post(f"/work_orders/{wo['id']}/decision", headers=op,
                             json={"decision": "edit_and_approve", "actions": ["فحص صوتي قرب n506"], "priority": "P2",
                                   "note": "ok"})
    assert r.status_code == 200 and r.json()["by"] == "op"
    after = store_mod.get_work_order(wo["id"])
    assert after["status"] == "dispatched" and after["operator"] == "op" and after["body"]["actions"] == ["فحص صوتي قرب n506"]
    new_files = set(config.OUTBOX_DIR.glob("*work-order-*")) - files_before
    assert len(new_files) == 1 and "op" in next(iter(new_files)).read_text(encoding="utf-8")
    # second decision on the same order is refused
    r2 = system["agent"].post(f"/work_orders/{wo['id']}/decision", headers=op, json={"decision": "approve"})
    assert r2.status_code == 409
    # field outcome closes the loop
    r3 = system["agent"].post(f"/work_orders/{wo['id']}/outcome", headers=op, json={"field_result": "leak_found"})
    assert r3.status_code == 200 and store_mod.get_work_order(wo["id"])["status"] == "closed"


def test_quiet_period_is_explained_without_work_order(system):
    op = system["login"]("op")
    inv = run_case(system, op, {**LEAK_CASE, "as_of": "2019-01-10 12:00"})
    assert inv["verdict"] == "explained_by_demand" and not inv["work_orders"] and inv["status"] == "closed"


def test_zone_without_meter_is_undetermined(system):
    op = system["login"]("op")
    inv = run_case(system, op, {**LEAK_CASE, "zone": "B", "goal": "حقق في المنطقة B", "as_of": "2019-07-12 12:00"})
    assert inv["verdict"] == "undetermined" and not inv["work_orders"]


def test_injected_sensor_fault_is_caught(system):
    sup = system["login"]("sup")
    a = system["agent"]
    assert a.post("/faults", headers=sup, json={"sensor": "p227", "kind": "stuck", "start": "2019-01-16 00:00",
                                                "end": "2019-01-17 06:00"}).status_code == 200
    try:
        inv = run_case(system, sup)
        assert inv["verdict"] == "sensor_fault"
        assert inv["work_orders"] and inv["work_orders"][0]["kind"] == "sensor_inspection"
    finally:
        assert a.delete("/faults", headers=sup).status_code == 200


def test_reject_closes_without_dispatch(system):
    op = system["login"]("op")
    wo = lab_work_order()
    r = system["agent"].post(f"/work_orders/{wo}/decision", headers=op, json={"decision": "reject", "note": "no"})
    assert r.status_code == 200 and store_mod.get_work_order(wo)["status"] == "rejected"
    assert store_mod.get_work_order(wo)["dispatch"] is None


# ===================================================================== concurrency / replay
def test_concurrent_approvals_dispatch_once(system):
    sup = system["login"]("sup")
    wo = lab_work_order()
    with cf.ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(lambda _: system["agent"].post(f"/work_orders/{wo}/decision", headers=sup,
                                                           json={"decision": "approve"}).status_code, range(8)))
    assert sorted(codes) == [200] + [409] * 7
    hist = system["tel"].get("/device/lab-01/history", params={"limit": 50}).json()
    assert sum(1 for h in hist if h["command"] == "dispatch_indicator" and wo in h["payload"]) == 1


def test_concurrent_investigations_are_independent(system):
    op = system["login"]("op")
    with cf.ThreadPoolExecutor(3) as ex:
        ids = list(ex.map(lambda b: system["agent"].post("/investigations", headers=op, json=b).json()["id"],
                          [LEAK_CASE, {**LEAK_CASE, "as_of": "2019-01-10 12:00"}, LEAK_CASE]))
    invs = [wait(system, op, i) for i in ids]
    assert [i["verdict"] for i in invs] == ["leak_suspected", "explained_by_demand", "leak_suspected"]
    for inv in invs:   # evidence ids restart per investigation and never mix
        eids = [s["evidence_id"] for s in inv["steps"] if s["evidence_id"]]
        assert eids == [f"E{k}" for k in range(1, len(eids) + 1)]


# ===================================================================== valve / device safety
def test_valve_isolation_needs_supervisor(system):
    op, sup = system["login"]("op"), system["login"]("sup")
    wo = lab_work_order()
    r = system["agent"].post(f"/work_orders/{wo}/decision", headers=op, json={"decision": "approve", "isolate_valve": True})
    assert r.status_code == 403 and store_mod.get_work_order(wo)["status"] == "pending_approval"
    r = system["agent"].post(f"/work_orders/{wo}/decision", headers=sup, json={"decision": "approve", "isolate_valve": True})
    assert r.status_code == 200 and r.json()["dispatch"]["device_valve"]["sent"]
    assert system["agent"].post("/lab/command", headers=op, json={"command": "close_valve"}).status_code == 403


def _poll(system, token=None):
    return system["tel"].get("/device/lab-01/commands", headers={"X-Device-Token": token or config.DEVICE_TOKEN})


def _verify(c):
    msg = f"{c['id']}|lab-01|{c['command']}|{c['expires']}".encode()
    return hmac.compare_digest(hmac.new(config.DEVICE_TOKEN.encode(), msg, hashlib.sha256).hexdigest(), c["sig"])


def test_device_commands_signed_delivered_once_and_acked(system):
    sup = system["login"]("sup")
    _poll(system)                                   # drain earlier commands
    r = system["agent"].post("/lab/command", headers=sup, json={"command": "open_valve"})
    assert r.status_code == 200 and r.json()["queued"]
    cmds = _poll(system).json()["commands"]
    assert len(cmds) == 1 and _verify(cmds[0])
    tampered = dict(cmds[0], command="close_valve")
    assert not _verify(tampered)                    # device would refuse an altered command
    assert _poll(system).json()["commands"] == []   # delivered once only
    ack = system["tel"].post("/device/lab-01/ack", headers={"X-Device-Token": config.DEVICE_TOKEN},
                             json={"id": cmds[0]["id"], "result": "done"})
    assert ack.json()["ok"]
    hist = system["tel"].get("/device/lab-01/history").json()
    assert hist[0]["status"] == "executed" and hist[0]["requested_by"] == "sup"


def test_device_endpoints_reject_bad_tokens(system):
    t = system["tel"]
    assert _poll(system, "wrong-token-wrong-token-wrong").status_code == 401
    assert t.post("/ingest", json={"device_id": "lab-01", "flow_in": 1, "flow_out": 1}).status_code == 401
    body = {"command": "close_valve", "request_id": "attack-0001", "requested_by": "attacker"}
    assert t.post("/device/lab-01/commands", json=body).status_code == 401
    assert t.post("/device/lab-01/commands", json=body, headers={"X-Ops-Token": "change-me-lab-token"}).status_code == 401
    # the device token is not an ops token: a stolen device token cannot queue valve commands
    assert t.post("/device/lab-01/commands", json=body, headers={"X-Ops-Token": config.DEVICE_TOKEN}).status_code == 401


def test_duplicate_request_id_queued_once(system):
    h = {"X-Ops-Token": config.OPS_TOKEN}
    body = {"command": "clear", "request_id": f"dup-{uuid.uuid4().hex[:8]}", "requested_by": "sup"}
    first = system["tel"].post("/device/lab-01/commands", json=body, headers=h).json()
    second = system["tel"].post("/device/lab-01/commands", json=body, headers=h).json()
    assert first["queued"] and second["duplicate"] and second["id"] == first["id"]


def test_expired_command_never_delivered(system, monkeypatch):
    _poll(system)
    monkeypatch.setattr(config, "COMMAND_TTL_SECONDS", -1)
    system["tel"].post("/device/lab-01/commands", headers={"X-Ops-Token": config.OPS_TOKEN},
                       json={"command": "close_valve", "request_id": f"old-{uuid.uuid4().hex[:8]}", "requested_by": "sup"})
    assert _poll(system).json()["commands"] == []
    assert system["tel"].get("/device/lab-01/history").json()[0]["status"] == "expired"


def test_device_control_fails_closed_without_strong_tokens(system, monkeypatch):
    monkeypatch.setattr(config, "OPS_TOKEN", "change-me-lab-token")
    r = system["tel"].post("/device/lab-01/commands", headers={"X-Ops-Token": "change-me-lab-token"},
                           json={"command": "close_valve", "request_id": "weak-0001", "requested_by": "attacker"})
    assert r.status_code == 503
    sup = system["login"]("sup")
    assert system["agent"].post("/lab/command", headers=sup, json={"command": "close_valve"}).status_code == 503


def test_unknown_device_and_bad_readings(system):
    h = {"X-Device-Token": config.DEVICE_TOKEN}
    assert system["tel"].post("/ingest", headers=h, json={"device_id": "pump-station-1", "flow_in": 1}).status_code == 403
    assert system["tel"].post("/ingest", headers=h, json={"device_id": "lab-01", "flow_in": -5}).status_code == 422
    assert system["tel"].post("/ingest", headers=h, json={"device_id": "lab-01", "pressure": 999}).status_code == 422
    assert system["tel"].post("/device/other/commands", headers={"X-Ops-Token": config.OPS_TOKEN},
                              json={"command": "clear", "request_id": "other-0001", "requested_by": "attacker"}).status_code == 404


# ===================================================================== unexpected inputs
@pytest.mark.parametrize("body,code", [
    ({**LEAK_CASE, "as_of": "yesterday"}, 422),
    ({**LEAK_CASE, "as_of": "2021-01-01 00:00"}, 422),
    ({**LEAK_CASE, "zone": "Z"}, 422),
    ({**LEAK_CASE, "goal": "x"}, 422),
    ({**LEAK_CASE, "goal": "ح" * 600}, 422),
    ({**LEAK_CASE, "mode": "turbo"}, 422),
    ({"goal": "حقق في المنطقة A", "zone": "A"}, 422),          # no investigation time
])
def test_bad_investigation_requests(system, body, code):
    assert system["agent"].post("/investigations", headers=system["login"]("op"), json=body).status_code == code


def test_bad_decisions_rejected(system):
    op = system["login"]("op")
    wo = lab_work_order()
    a = system["agent"]
    assert a.post(f"/work_orders/{wo}/decision", headers=op, json={"decision": "launch"}).status_code == 422
    assert a.post(f"/work_orders/{wo}/decision", headers=op, json={"decision": "approve", "priority": "P9"}).status_code == 422
    assert a.post(f"/work_orders/{wo}/decision", headers=op,
                  json={"decision": "edit_and_approve", "actions": ["x" * 400]}).status_code == 422
    assert a.post("/work_orders/WO-missing/decision", headers=op, json={"decision": "approve"}).status_code == 404
    assert store_mod.get_work_order(wo)["status"] == "pending_approval"
    sup = system["login"]("sup")
    assert a.post("/faults", headers=sup, json={"sensor": "p227'; DROP TABLE scada;--", "kind": "stuck",
                                                "start": "2019-01-01 00:00", "end": "2019-01-02 00:00"}).status_code == 422


def test_too_many_running_investigations(system, monkeypatch):
    from services import agent_api
    import threading
    monkeypatch.setattr(agent_api, "_running", threading.BoundedSemaphore(1))
    agent_api._running.acquire()
    try:
        r = system["agent"].post("/investigations", headers=system["login"]("op"), json=LEAK_CASE)
        assert r.status_code == 429
    finally:
        agent_api._running.release()


# ===================================================================== failure recovery
def test_forecast_service_down_gives_undetermined_not_crash(system, monkeypatch):
    from aquaguard import tools
    real = tools.Toolbox._get

    def broken(self, base, path, params=None):
        if base == config.FORECAST_URL:
            raise tools.ToolError("forecast service unreachable: ConnectionError")
        return real(self, base, path, params)
    monkeypatch.setattr(tools.Toolbox, "_get", broken)
    inv = run_case(system, system["login"]("op"))
    assert inv["status"] in ("closed", "awaiting_approval")
    assert inv["verdict"] != "leak_suspected"
    assert any(s["error"] for s in inv["steps"])


def test_dispatch_survives_device_service_down(system, monkeypatch):
    from aquaguard import notify
    import requests

    def down(url, **kw):
        raise requests.ConnectionError("telemetry down")
    monkeypatch.setattr(notify.requests, "post", down)
    sup = system["login"]("sup")
    wo = lab_work_order()
    r = system["agent"].post(f"/work_orders/{wo}/decision", headers=sup, json={"decision": "approve"})
    assert r.status_code == 200
    d = r.json()["dispatch"]
    assert d["outbox"]["sent"] and d["device_indicator"]["sent"] is False   # reported honestly, not hidden


def test_audit_log_records_refusals(system):
    op, sup = system["login"]("op"), system["login"]("sup")
    system["agent"].post("/lab/command", headers=op, json={"command": "close_valve"})
    events = system["agent"].get("/audit_log", headers=sup).json()
    assert any(e["event"] == "access_denied" for e in events)
    assert any(e["event"] == "login" and e["ok"] for e in events)
    assert system["agent"].get("/audit_log", headers=op).status_code == 403


def test_no_default_secrets_in_code():
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    for f in list((root / "aquaguard").glob("*.py")) + list((root / "services").glob("*.py")):
        text = f.read_text(encoding="utf-8")
        assert not re.search(r'getenv\("AQUAGUARD_(DEVICE_TOKEN|OPS_TOKEN|SECRET_KEY)", "[^"]+"\)', text), f
        assert not re.search(r"sk-ant-[A-Za-z0-9]", text), f
    _ = datetime  # keep import used


# ===================================================================== stability / missing data
def test_repeated_runs_give_the_same_verdict_and_path(system):
    op = system["login"]("op")
    runs = [run_case(system, op) for _ in range(3)]
    assert len({r["verdict"] for r in runs}) == 1 and len({r["confidence"] for r in runs}) == 1
    paths = {tuple(s["tool"] for s in r["steps"] if s["kind"] == "tool") for r in runs}
    assert len(paths) == 1


def test_missing_data_is_not_called_a_leak(system):
    sup = system["login"]("sup")
    a = system["agent"]
    assert a.post("/faults", headers=sup, json={"sensor": "p227", "kind": "dropout", "start": "2019-01-16 06:00",
                                                "end": "2019-01-17 06:00"}).status_code == 200
    try:
        inv = run_case(system, sup)
        assert inv["verdict"] in ("sensor_fault", "undetermined")
    finally:
        a.delete("/faults", headers=sup)
