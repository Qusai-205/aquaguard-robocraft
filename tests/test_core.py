"""Core tests. Run:  python -m pytest -q
The service tests need the prepared data (scripts/prepare_data.py + train_forecast.py)."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import auditor, config, energy  # noqa: E402

HAS_DATA = config.TELEMETRY_DB.exists() and (config.MODELS_DIR / "forecast_A.joblib").exists()


# ----------------------------------------------------------------- energy
def test_specific_energy_formula():
    assert energy.specific_energy(36.7, 0.5) == pytest.approx(0.2)


def test_efficiency_must_be_decimal():
    with pytest.raises(ValueError):
        energy.specific_energy(50, 65)


def test_energy_is_a_range_and_never_realized():
    e = energy.estimate("C", 100, 200, "m3")
    lo, hi = e["energy_associated_kwh"]
    assert 0 < lo < hi
    assert "not available" in e["realized_saving"]
    assert e["status"] == "estimate"


def test_negative_volume_clipped():
    e = energy.estimate("A", -50, 10, "m3")
    assert e["energy_associated_kwh"][0] == 0


# ----------------------------------------------------------------- auditor
def _ev(tool, zone, output):
    return {"tool": tool, "input": {"zone": zone}, "output": output, "error": False}


GOOD_Q = {"flow_balance_inputs_ok": True, "bad": [], "suspect": []}
LEAK_B = {"available": True, "unexplained_volume": {"low": 120, "point": 300, "high": 480},
          "share_periods_above_p90": 0.9, "night_flow": {"available": True, "z_score": 0.5, "delta": 3}}
NO_DROP_P = {"available": True, "median_delta": 0.01, "share_dropping": 0.1,
             "strongest_local_drop": {"sensor": "n1", "beyond_zone_median_m": -0.02}}
DROP_P = {"available": True, "median_delta": -0.2, "share_dropping": 0.8,
          "strongest_local_drop": {"sensor": "n506", "beyond_zone_median_m": -0.25}}
ENERGY = {"energy_associated_kwh": [10, 30]}


def _findings(verdict="leak_suspected", refs=("E1", "E2", "E3"), text="excess flow"):
    return {"zone": "A", "verdict": verdict, "confidence": 0.8, "summary": "s",
            "claims": [{"text": text, "evidence": list(refs)}]}


def test_leak_without_independent_evidence_is_not_approved():
    ev = {"E1": _ev("check_sensor_quality", "A", GOOD_Q), "E2": _ev("compare_flow_balance", "A", LEAK_B),
          "E3": _ev("check_pressure_trend", "A", NO_DROP_P), "E4": _ev("estimate_energy_loss", "A", ENERGY)}
    r = auditor.audit(_findings(), ev)
    assert not any(c["passed"] for c in r["checks"] if c["rule"].startswith("R6"))
    assert r["decision"] == "downgrade_to_undetermined" and not r["may_draft_work_order"]


def test_leak_without_energy_goes_back_to_investigator():
    ev = {"E1": _ev("check_sensor_quality", "A", GOOD_Q), "E2": _ev("compare_flow_balance", "A", LEAK_B),
          "E3": _ev("check_pressure_trend", "A", DROP_P)}
    r = auditor.audit(_findings(), ev)
    assert r["decision"] == "return_to_investigator" and not r["may_draft_work_order"]


def test_consistent_leak_is_approved_and_allows_work_order():
    ev = {"E1": _ev("check_sensor_quality", "A", GOOD_Q), "E2": _ev("compare_flow_balance", "A", LEAK_B),
          "E3": _ev("check_pressure_trend", "A", DROP_P), "E4": _ev("estimate_energy_loss", "A", ENERGY)}
    r = auditor.audit(_findings(), ev)
    assert r["decision"] == "approve" and r["may_draft_work_order"]


def test_bad_flow_sensor_downgrades_leak():
    q = {"flow_balance_inputs_ok": False, "bad": ["p227"], "suspect": []}
    ev = {"E1": _ev("check_sensor_quality", "A", q), "E2": _ev("compare_flow_balance", "A", LEAK_B),
          "E3": _ev("check_pressure_trend", "A", DROP_P), "E4": _ev("estimate_energy_loss", "A", ENERGY)}
    r = auditor.audit(_findings(), ev)
    assert r["decision"] == "downgrade_to_undetermined" and not r["may_draft_work_order"]


def test_claims_must_cite_existing_evidence():
    r = auditor.audit(_findings(refs=("E99",)), {"E1": _ev("check_sensor_quality", "A", GOOD_Q)})
    assert not r["claims"][0]["accepted"]


def test_realized_saving_wording_rejected():
    ev = {"E1": _ev("check_sensor_quality", "A", GOOD_Q)}
    r = auditor.audit(_findings(verdict="undetermined", refs=("E1",), text="وفر متحقق 30 kWh"), ev)
    assert not r["claims"][0]["accepted"]


# ----------------------------------------------------------------- services (real data)
@pytest.mark.skipif(not HAS_DATA, reason="prepared data not available")
def test_tools_return_different_results_for_different_inputs():
    """Guards against hard-coded tool outputs: results depend on the requested window."""
    from fastapi.testclient import TestClient
    from services import forecast_api
    c = TestClient(forecast_api.app)
    quiet = c.get("/balance/A", params={"start": "2019-01-09 12:00", "end": "2019-01-10 12:00"}).json()
    leak = c.get("/balance/A", params={"start": "2019-01-16 06:00", "end": "2019-01-17 06:00"}).json()
    assert quiet["unexplained_volume"]["low"] < 0 < leak["unexplained_volume"]["low"]
    assert leak["share_periods_above_p90"] > quiet["share_periods_above_p90"]


@pytest.mark.skipif(not HAS_DATA, reason="prepared data not available")
def test_toolbox_refuses_future_data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "EVIDENCE_DB", tmp_path / "e.db")
    from aquaguard import store, tools
    store.init()
    inv = store.create_investigation("t", "A", "2019-01-10 12:00", "offline", None)
    tb = tools.Toolbox(inv, datetime(2019, 1, 10, 12), "A")
    out = tb.run("read_telemetry", {"zone": "A", "end": "2019-02-01 00:00"})
    assert "error" in out and "future" in out["error"]


@pytest.mark.skipif(not HAS_DATA, reason="prepared data not available")
def test_zone_b_has_no_flow_balance():
    from fastapi.testclient import TestClient
    from services import forecast_api
    r = TestClient(forecast_api.app).get("/balance/B", params={"start": "2019-07-11 12:00", "end": "2019-07-12 12:00"}).json()
    assert r["available"] is False
