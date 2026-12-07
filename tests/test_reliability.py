"""Reliability regressions found while preparing the judged demo.

- The overclaiming wording Gemini produced in live run 47846855360 ("تسريب مائي مؤكد", 0.95) must be
  returned by the auditor and the confidence capped.
- Approval / rejection receipts persist (fresh clients and a fresh DB connection see the same record).
- Judge-challenge investigations are computed from the data, not looked up: a new goal and time give
  evidence that depends on that time.
"""
from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

import pytest

from aquaguard import auditor, config

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gemini_agent as G  # noqa: E402  (fake Gemini client on real SDK types)
from test_gemini_agent import gemini_env  # noqa: E402,F401  (autouse: no pacing, fake key, fresh model cache)


def wait(system, h, inv_id, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        inv = system["agent"].get(f"/investigations/{inv_id}", headers=h).json()
        if inv["status"] != "running":
            return inv
        time.sleep(0.3)
    raise AssertionError("investigation did not finish")


def start(system, h, **body):
    body.setdefault("mode", "offline")
    r = system["agent"].post("/investigations", headers=h, json=body)
    assert r.status_code == 200, r.text
    return wait(system, h, r.json()["id"])


# ===================================================================== auditor overclaiming
REAL_PHRASES = ["أظهرت التحليلات في المنطقة A وجود تسريب مائي مؤكد بنسبة ثقة 95%.",
                "تم تأكيد شبه تسريب في المنطقة A بنسبة ثقة 95%.",
                "جميع المؤشرات متسقة وتؤكد وجود تسريب.",
                "The evidence confirms a leak in zone A."]


@pytest.mark.parametrize("text", REAL_PHRASES)
def test_overclaiming_wording_is_detected(text):
    assert auditor.overclaim(text)


@pytest.mark.parametrize("text", ["اشتباه تسرب في المنطقة A يحتاج فحصاً ميدانياً.", "التدفق ضمن النطاق المتوقع.",
                                  "فاقد مادي مشتبه به قرب n506."])
def test_suspicion_wording_is_allowed(text):
    assert not auditor.overclaim(text)


# live run 47850028581 (stuck-sensor case): a negated phrase was wrongly returned to the investigator
@pytest.mark.parametrize("text", ["لا يمكن الجزم بوجود تسريب مؤكد أو استبعاد كافة التفسيرات لعدم توفر موثوقية كاملة في مستشعر التدفق",
                                  "لا توجد أدلة كافية لتأكيد وجود تسريب.", "We cannot confirm a leak without a field visit."])
def test_negated_overclaim_is_allowed(text):
    assert not auditor.overclaim(text)


def test_live_run_overclaim_is_returned_then_accepted_when_restated(system, monkeypatch):
    """Replays the shape of live run 47846855360 (zone A) with the fake Gemini client."""
    overclaim = G.call("submit_findings", zone="A", verdict="leak_suspected", confidence=0.95,
                       summary="أظهرت التحليلات في المنطقة A وجود تسريب مائي مؤكد بنسبة ثقة 95%.",
                       claims=G.leak_claims(), missing_evidence="لا توجد أدلة مفقودة، جميع المؤشرات تؤكد وجود تسريب.",
                       reason="للمدقق")
    restated = G.call("submit_findings", zone="A", verdict="leak_suspected", confidence=0.95,
                      summary="اشتباه فاقد مادي في المنطقة A مدعوم بأدلة مستقلة، يحتاج فحصاً ميدانياً.",
                      claims=G.leak_claims(), reason="إعادة الصياغة")
    script = G.LEAK_SCRIPT[:4] + [G.resp([overclaim]), G.resp([restated])] + G.LEAK_SCRIPT[5:]
    inv, _ = G.run(monkeypatch, script)
    audits = [s["output"] for s in inv["steps"] if s["kind"] == "audit"]
    assert audits[0]["decision"] == "return_to_investigator"
    assert any(c["rule"].startswith("R1b") and not c["passed"] for c in audits[0]["checks"])
    assert audits[1]["decision"] == "approve"
    assert audits[1]["adjusted_confidence"] <= auditor.MAX_CONFIDENCE["leak_suspected"]
    assert any("capped" in i for i in audits[1]["issues"])
    assert inv["confidence"] <= 0.85 and inv["status"] == "awaiting_approval"


# ===================================================================== receipts persist
def test_approval_and_rejection_receipts_persist(system):
    op = system["login"]("op")
    leak = start(system, op, goal="حقق في تنبيهات المنطقة A", zone="A", as_of="2019-01-17 06:00")
    wo1 = leak["work_orders"][0]["id"]
    r = system["agent"].post(f"/work_orders/{wo1}/decision", headers=op,
                             json={"decision": "edit_and_approve", "note": "e2e", "actions": ["فحص صوتي قرب n506"]})
    assert r.status_code == 200, r.text
    leak2 = start(system, op, goal="حقق في تنبيهات المنطقة A", zone="A", as_of="2019-01-17 06:00")
    wo2 = leak2["work_orders"][0]["id"]
    assert system["agent"].post(f"/work_orders/{wo2}/decision", headers=op, json={"decision": "reject",
                                                                                 "note": "e2e reject"}).status_code == 200
    # a fresh client and a fresh DB connection read the same receipts (nothing kept only in memory)
    from fastapi.testclient import TestClient
    from services import agent_api
    fresh = TestClient(agent_api.app)
    wos = {w["id"]: w for w in fresh.get("/work_orders", headers=system["login"]("view")).json()}
    a, b = wos[wo1], wos[wo2]
    assert a["status"] == "dispatched" and a["operator"] == "op" and a["decided_at"]
    assert a["dispatch"]["outbox"]["sent"] and a["body"]["actions"] == ["فحص صوتي قرب n506"]
    assert b["status"] == "rejected" and b["operator"] == "op" and not b.get("dispatch")
    with sqlite3.connect(config.EVIDENCE_DB) as con:
        rows = dict(con.execute("SELECT id, status FROM work_orders WHERE id IN (?, ?)", (wo1, wo2)).fetchall())
        events = [r[0] for r in con.execute("SELECT event FROM audit_log WHERE target IN (?, ?)", (wo1, wo2))]
    assert rows == {wo1: "dispatched", wo2: "rejected"}
    assert events.count("decision") == 2
    # the decision is final: a second decision on either order is refused
    for w in (wo1, wo2):
        assert system["agent"].post(f"/work_orders/{w}/decision", headers=op, json={"decision": "approve"}).status_code == 409


# ===================================================================== judge challenge: no canned results
def test_new_goal_and_time_are_computed_from_data(system):
    op = system["login"]("op")
    runs = {t: start(system, op, goal="Is zone A normal at this hour, or should we inspect it?", zone="A", as_of=t)
            for t in ("2019-06-13 08:00", "2019-03-20 12:00")}
    outs = {}
    for t, inv in runs.items():
        bal = next(s["output"] for s in inv["steps"] if s["kind"] == "tool" and s["tool"] == "compare_flow_balance")
        outs[t] = (bal["unexplained_volume"]["point"], bal["share_periods_above_p90"], bal["window"])
        assert inv["goal"].startswith("Is zone A normal")
        assert inv["as_of"].startswith(t)
    assert outs["2019-06-13 08:00"] != outs["2019-03-20 12:00"]


def test_dashboard_has_no_canned_investigation_results():
    """The judge tab only sends the goal to the agent: no stored verdicts, evidence or tool outputs."""
    src = (config.ROOT / "app" / "dashboard.py").read_text(encoding="utf-8")
    for canned in ("unexplained_volume\": {", "\"adjusted_confidence\":", "\"evidence_id\": \"E", "INV-12"):
        assert canned not in src
