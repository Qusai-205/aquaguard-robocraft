"""Forecast service - port 8102.

Wraps the demand-forecast models (LightGBM quantile, trained on BattLeDIM 2018)
and computes the flow balance (measured inflow vs expected demand) and the
monitoring alerts. The agent reaches it only over HTTP.

Run:  uvicorn services.forecast_api:app --port 8102
"""
from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from fastapi import FastAPI, Header, HTTPException, Query

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import analytics, auth, config, forecasting  # noqa: E402

app = FastAPI(title="AquaGuard Forecast API", version="1.0")


def _clean(obj):
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        return None if math.isnan(float(obj)) or math.isinf(float(obj)) else round(float(obj), 4)
    if isinstance(obj, np.integer):
        return int(obj)
    return obj


def _window(zone: str, start: str | None, end: str | None, hours: float | None):
    zones = analytics.load_zones()
    if zone not in zones:
        raise HTTPException(404, f"unknown zone '{zone}'. Known zones: {', '.join(zones)}")
    try:
        end_dt = analytics.parse_ts(end) if end else (datetime.now() if zone == "LAB" else None)
        if end_dt is None:
            raise HTTPException(422, "end (the investigation time) is required for network zones")
        start_dt = analytics.parse_ts(start) if start else end_dt - timedelta(hours=hours or (0.25 if zone == "LAB" else 24))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, f"could not read the time window: {exc}") from exc
    if start_dt >= end_dt:
        raise HTTPException(422, "start must be before end")
    if zone != "LAB" and not (datetime(2018, 1, 10) <= start_dt and end_dt <= datetime(2020, 1, 1)):
        raise HTTPException(422, "forecast available for 2018-01-10 .. 2019-12-31 (needs one week of history)")
    if (end_dt - start_dt) > timedelta(days=31):
        raise HTTPException(422, "window longer than 31 days")
    return start_dt, end_dt


@app.get("/health")
def health():
    trained = [z for z in ("A", "C") if (config.MODELS_DIR / f"forecast_{z}.joblib").exists()]
    report = config.MODELS_DIR / "forecast_report.json"
    return {"status": "ok", "service": "forecast", "trained_zones": trained,
            "test_metrics": json.loads(report.read_text()) if report.exists() else None}


@app.get("/forecast/{zone}")
def forecast(zone: str, start: str | None = None, end: str | None = None, hours: float | None = None):
    start_dt, end_dt = _window(zone, start, end, hours)
    if not analytics.load_zones()[zone].get("has_flow_balance"):
        return {"zone": zone, "available": False, "reason": "zone has no flow meter, so there is nothing to forecast against"}
    fc = forecasting.forecast(zone, start_dt, end_dt)
    if fc.dropna().empty:
        return {"zone": zone, "available": False, "reason": "no readings in window"}
    step = max(1, math.ceil(len(fc) / 72))
    f = fc.iloc[::step]
    return _clean({
        "zone": zone, "available": True, "units": "L/min" if zone == "LAB" else "m3/h",
        "model": "calibrated outlet meter" if zone == "LAB" else "LightGBM quantile, trained on BattLeDIM 2018",
        "mean_p50": fc["p50"].mean(), "mean_band": [fc["p10"].mean(), fc["p90"].mean()],
        "mean_actual": fc["actual"].mean(),
        "series": {"ts": [t.strftime("%Y-%m-%d %H:%M") for t in f.index], "p10": f["p10"].tolist(),
                   "p50": f["p50"].tolist(), "p90": f["p90"].tolist(), "actual": f["actual"].tolist()},
    })


@app.get("/pump_plan/{zone}")
def pump_plan(zone: str, end: str | None = None, hours: int = Query(24, ge=6, le=48)):
    """Pump-schedule suggestion for a tank-fed zone, from data up to `end` only. Never sent to a pump."""
    from aquaguard import pumping
    zones = analytics.load_zones()
    if zone not in zones or zone == "LAB":
        raise HTTPException(404, f"unknown network zone '{zone}'")
    if not end:
        raise HTTPException(422, "end (the investigation time) is required")
    as_of = analytics.parse_ts(end)
    if not (datetime(2018, 1, 12) <= as_of <= datetime(2019, 12, 31, 23, 0)):
        raise HTTPException(422, "end must be inside the BattLeDIM range 2018-01-12 .. 2019-12-31")
    return _clean(pumping.plan(zone, as_of, hours))


@app.get("/balance/{zone}")
def balance(zone: str, start: str | None = None, end: str | None = None, hours: float | None = None):
    start_dt, end_dt = _window(zone, start, end, hours)
    return _clean(forecasting.flow_balance(zone, start_dt, end_dt))


@app.post("/lab/calibrate")
def lab_calibrate(minutes: float = Query(2.0, ge=0.5, le=30), x_ops_token: str = Header(default="")):
    """Recalibration changes what counts as a leak on the lab rig, so only the agent service
    (after a supervisor login) may call it."""
    try:
        auth.check_shared_token(x_ops_token, config.OPS_TOKEN, "ops token")
    except auth.AuthError as exc:
        raise HTTPException(exc.status, exc.detail) from None
    try:
        return forecasting.calibrate_lab(minutes)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/lab/calibration")
def lab_calibration():
    return forecasting.lab_calibration()


@app.get("/alerts/{zone}")
def alerts(zone: str, start: str | None = None, end: str | None = None, hours: float | None = None, min_hours: int = 3):
    start_dt, end_dt = _window(zone, start, end, hours)
    if not analytics.load_zones()[zone].get("has_flow_balance"):
        return {"zone": zone, "alerts": [], "note": "no flow meter in this zone - monitoring cannot raise flow alerts"}
    return _clean({"zone": zone, "alerts": forecasting.detect_alerts(zone, start_dt, end_dt,
                                                                    min_hours if zone != "LAB" else 2)})
