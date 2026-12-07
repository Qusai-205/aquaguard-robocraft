"""Forecast features and the flow-balance computation used by the forecast service."""
from __future__ import annotations

from datetime import datetime, timedelta

import joblib
import numpy as np
import pandas as pd

from . import analytics, config

QUANTILES = (0.1, 0.5, 0.9)


def make_features(y: pd.Series) -> pd.DataFrame:
    """Calendar features plus the value one week earlier (same hour). The weekly lag lets the model follow
    slow seasonal change; a new leak still shows up as a residual for about a week."""
    idx = y.index
    doy = idx.day_of_year.values
    X = pd.DataFrame({
        "hour": idx.hour, "dow": idx.day_of_week, "weekend": (idx.day_of_week >= 5).astype(int),
        "doy_sin": np.sin(2 * np.pi * doy / 365.25), "doy_cos": np.cos(2 * np.pi * doy / 365.25),
        "lag_168": y.shift(168).values,
        "lag_168_mean24": y.shift(168).rolling(24, min_periods=12).mean().values,
    }, index=idx)
    return X


_cache: dict[str, dict] = {}


def load_model(zone: str) -> dict:
    if zone not in _cache:
        path = config.MODELS_DIR / f"forecast_{zone}.joblib"
        if not path.exists():
            raise FileNotFoundError(f"model for zone {zone} not trained - run scripts/train_forecast.py")
        _cache[zone] = joblib.load(path)
    return _cache[zone]


def forecast(zone: str, start: datetime, end: datetime) -> pd.DataFrame:
    """Hourly forecast of zone inflow with p10/p50/p90 and the measured value."""
    if zone == "LAB":
        return lab_forecast(start, end)
    bundle = load_model(zone)
    hist_start = start - timedelta(days=9)
    y = analytics.zone_demand(zone, hist_start, end, "1h")
    X = make_features(y)
    X = X[X.index >= pd.Timestamp(start).floor("1h")]
    X = X[bundle["features"]]
    ok = X.dropna().index
    out = pd.DataFrame(index=X.index)
    for q, m in bundle["models"].items():
        out[f"p{int(q * 100)}"] = np.nan
        if len(ok):
            out.loc[ok, f"p{int(q * 100)}"] = m.predict(X.loc[ok])
    # quantile crossing guard, then the calibrated band width (k from scripts/train_forecast.py)
    out["p10"], out["p90"] = np.minimum(out["p10"], out["p50"]), np.maximum(out["p90"], out["p50"])
    k = bundle.get("band_scale", 1.0)
    out["p10"] = out["p50"] - k * (out["p50"] - out["p10"])
    out["p90"] = out["p50"] + k * (out["p90"] - out["p50"])
    out["actual"] = y.reindex(out.index)
    return out


LAB_CALIBRATION = config.DATA_DIR / "lab_calibration.json"


def lab_calibration() -> dict:
    import json
    try:
        return json.loads(LAB_CALIBRATION.read_text())
    except (OSError, ValueError):
        return {"ratio": 1.0, "noise": 0.25, "calibrated_at": None}


def calibrate_lab(minutes: float = 2.0) -> dict:
    """Run with the leak tap closed: learns the in/out meter ratio (YF-S201 meters differ by a few %)."""
    import json
    end = datetime.now()
    df = analytics.read_lab(end - timedelta(minutes=minutes), end)
    df = df[(df["flow_out"] > 0.5)].dropna(subset=["flow_in", "flow_out"])
    if len(df) < 10:
        raise ValueError("need at least 10 readings with water flowing to calibrate")
    r = df["flow_in"] / df["flow_out"]
    ratio = float(np.clip(r.median(), 0.8, 1.25))
    noise = float(max(0.15, (df["flow_in"] - ratio * df["flow_out"]).std()))
    cal = {"ratio": round(ratio, 4), "noise": round(noise, 3), "samples": int(len(df)),
           "calibrated_at": end.strftime("%Y-%m-%d %H:%M:%S")}
    LAB_CALIBRATION.write_text(json.dumps(cal))
    return cal


def lab_forecast(start: datetime, end: datetime) -> pd.DataFrame:
    """Lab rig: the two meters bound a pipe segment, so the expected inflow is the outlet meter (metered
    consumption) times the stored meter-calibration ratio. Band = calibration noise + 8% meter tolerance."""
    df = analytics.read_lab(start, end)
    if df.empty:
        return pd.DataFrame(columns=["p10", "p50", "p90", "actual"])
    cal = lab_calibration()
    per = df[["flow_in", "flow_out"]].resample("1min").mean()
    exp = per["flow_out"] * cal["ratio"]
    band = np.maximum(1.28 * cal["noise"], 0.08 * exp)
    return pd.DataFrame({"p10": exp - band, "p50": exp, "p90": exp + band, "actual": per["flow_in"]})


def flow_balance(zone: str, start: datetime, end: datetime, night_days: int = 3) -> dict:
    zones = analytics.load_zones()
    z = zones[zone]
    if not z.get("has_flow_balance"):
        return {"zone": zone, "available": False,
                "reason": "zone has no dedicated flow meter; water volume cannot be measured, only pressure can be checked"}
    fc = forecast(zone, start, end).dropna()
    if fc.empty:
        return {"zone": zone, "available": False, "reason": "no readings / forecast in window"}
    step_h = 1.0 if zone != "LAB" else 1 / 60
    units_rate = "L/min" if zone == "LAB" else "m3/h"
    units_vol = "L" if zone == "LAB" else "m3"
    vol_scale = 60 * step_h if zone == "LAB" else step_h  # L/min * minutes = L ; m3/h * h = m3
    resid = fc["actual"] - fc["p50"]
    vol_point = float(resid.sum() * vol_scale)
    vol_low = float((fc["actual"] - fc["p90"]).sum() * vol_scale)
    vol_high = float((fc["actual"] - fc["p10"]).sum() * vol_scale)
    above = fc["actual"] > fc["p90"]
    below = fc["actual"] < fc["p10"]
    run = longest = 0
    for a in above:
        run = run + 1 if a else 0
        longest = max(longest, run)
    res = {
        "zone": zone, "available": True, "window": [str(start), str(end)],
        "units": {"rate": units_rate, "volume": units_vol}, "periods": int(len(fc)),
        "period": "1 min" if zone == "LAB" else "1 h",
        "measured_mean": round(float(fc["actual"].mean()), 3),
        "expected_mean_p50": round(float(fc["p50"].mean()), 3),
        "mean_excess_rate": round(float(resid.mean()), 3),
        "unexplained_volume": {"point": round(vol_point, 2), "low": round(vol_low, 2), "high": round(vol_high, 2),
                               "note": "low uses the p90 forecast, high uses p10; a low bound > 0 means the excess "
                                       "is larger than normal demand variation"},
        "share_periods_above_p90": round(float(above.mean()), 2),
        "share_periods_below_p10": round(float(below.mean()), 2),
        "longest_run_above_p90": f"{longest} periods",
        "label": "simulated benchmark" if zone != "LAB" else "measured (lab rig)",
    }
    if zone != "LAB":
        res["night_flow"] = night_flow(zone, start, end, night_days)
        res["model"] = {"type": "LightGBM quantile (p10/p50/p90)", "trained_on": "BattLeDIM 2018"}
    return res


def night_flow(zone: str, start: datetime, end: datetime, days: int = 3) -> dict:
    """Minimum-night-flow comparison (02:00-04:00): recent nights vs the 14 nights before the window.
    Night demand is low and stable, so a sustained rise is classic leak evidence that does not depend on the model."""
    y = analytics.zone_demand(zone, start - timedelta(days=14 + days), end, "1h")
    night = y[(y.index.hour >= 2) & (y.index.hour < 4)]
    nightly = night.groupby(night.index.date).mean()
    if len(nightly) < 5:
        return {"available": False}
    end_date = pd.Timestamp(end).date()
    recent = nightly[[d for d in nightly.index if (end_date - d).days < days]]
    base = nightly[[d for d in nightly.index if (end_date - d).days >= days]]
    if recent.empty or len(base) < 3:
        return {"available": False}
    delta = float(recent.mean() - base.mean())
    sd = float(base.std() or 0.1)
    return {"available": True, "units": "m3/h", "recent_nights": len(recent), "baseline_nights": len(base),
            "recent_mean": round(float(recent.mean()), 2), "baseline_mean": round(float(base.mean()), 2),
            "delta": round(delta, 2), "z_score": round(delta / sd, 2)}


def detect_alerts(zone: str, start: datetime, end: datetime, min_hours: int = 3) -> list[dict]:
    """Monitoring layer: flag runs of >= min_hours where measured inflow exceeds the p90 forecast.
    This is the 'first signal' the investigation starts from - it is not a conclusion."""
    fc = forecast(zone, start, end).dropna()
    alerts, cur = [], None
    for ts, row in fc.iterrows():
        if row["actual"] > row["p90"]:
            if cur is None:
                cur = {"start": ts, "end": ts, "peak_excess": 0.0, "hours": 0}
            cur["end"] = ts
            cur["hours"] += 1
            cur["peak_excess"] = max(cur["peak_excess"], float(row["actual"] - row["p50"]))
        else:
            if cur and cur["hours"] >= min_hours:
                alerts.append(cur)
            cur = None
    if cur and cur["hours"] >= min_hours:
        alerts.append(cur)
    unit = "L/min" if zone == "LAB" else "m3/h"
    key = "minutes" if zone == "LAB" else "hours"
    return [{"zone": zone, "start": str(a["start"]), "end": str(a["end"]), key: a["hours"],
             "peak_excess": round(a["peak_excess"], 2), "units": unit,
             "id": f"{zone}-{pd.Timestamp(a['start']).strftime('%Y%m%d%H')}"} for a in alerts]
