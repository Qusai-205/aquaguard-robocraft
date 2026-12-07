"""Data-layer computations shared by the telemetry and forecast services.

Every number returned by the tools comes from these functions, run on the
stored readings for the requested zone and time window.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from . import config

FLOW_UNITS = "m3/h"
PRESSURE_UNITS = "m"

# Physical limits used by the quality check (per sensor family).
LIMITS = {
    "flow": (-1.0, 400.0),        # m3/h, BattLeDIM inlet / pump meters
    "pressure": (0.0, 120.0),     # m
    "level": (0.0, 4.2),          # m, tank T1 max level is 4.0 m
    "lab_flow": (0.0, 40.0),      # L/min, YF-S201 range is about 1-30 L/min
    "lab_pressure": (0.0, 6.0),   # bar
}
MAX_STEP = {"flow": 60.0, "pressure": 8.0, "level": 0.5, "lab_flow": 15.0, "lab_pressure": 2.0}
FLATLINE_MIN = {"flow": 180, "pressure": 120, "level": 180, "lab_flow": 3, "lab_pressure": 5}


def load_zones() -> dict:
    return json.loads(config.ZONES_FILE.read_text(encoding="utf-8"))


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(config.TELEMETRY_DB, timeout=10, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    return con


def parse_ts(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return pd.Timestamp(value).to_pydatetime().replace(tzinfo=None)


def family(sensor: str) -> str:
    if sensor in ("flow_in", "flow_out"):
        return "lab_flow"
    if sensor == "pressure":
        return "lab_pressure"
    if sensor.startswith("n"):
        return "pressure"
    if sensor.startswith("T"):
        return "level"
    return "flow"


# --------------------------------------------------------------------------- reading
def read_scada(start: datetime, end: datetime, columns: list[str] | None = None) -> pd.DataFrame:
    con = connect()
    cols = "*" if not columns else ", ".join(["ts"] + [f'"{c}"' for c in columns])
    df = pd.read_sql_query(f"SELECT {cols} FROM scada WHERE ts >= ? AND ts <= ? ORDER BY ts", con,
                           params=(start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")))
    faults = pd.read_sql_query("SELECT * FROM fault_injections WHERE active = 1", con)
    con.close()
    df["ts"] = pd.to_datetime(df["ts"])
    df = df.set_index("ts")
    return apply_faults(df, faults)


def read_lab(start: datetime, end: datetime, device_id: str | None = None) -> pd.DataFrame:
    con = connect()
    q = "SELECT ts, device_id, flow_in, flow_out, pressure, valve_open, source FROM lab_readings WHERE ts >= ? AND ts <= ?"
    params: list = [start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")]
    if device_id:
        q += " AND device_id = ?"
        params.append(device_id)
    df = pd.read_sql_query(q + " ORDER BY ts", con, params=params)
    faults = pd.read_sql_query("SELECT * FROM fault_injections WHERE active = 1", con)
    con.close()
    df["ts"] = pd.to_datetime(df["ts"])
    df = df.set_index("ts")
    return apply_faults(df, faults)


def apply_faults(df: pd.DataFrame, faults: pd.DataFrame) -> pd.DataFrame:
    """Test-only fault injection (declared in the dashboard). The quality check never sees this table:
    it has to find the fault from the readings themselves."""
    if df.empty or faults.empty:
        return df
    df = df.copy()
    rng = np.random.default_rng(7)
    for _, f in faults.iterrows():
        if f["sensor"] not in df.columns:
            continue
        mask = (df.index >= pd.Timestamp(f["start"])) & (df.index <= pd.Timestamp(f["end"]))
        if not mask.any():
            continue
        col = f["sensor"]
        if f["kind"] == "stuck":
            df.loc[mask, col] = df.loc[mask, col].iloc[0]
        elif f["kind"] == "spike":
            idx = np.flatnonzero(mask)
            pick = idx[rng.random(len(idx)) < 0.08]
            df.iloc[pick, df.columns.get_loc(col)] = df.iloc[pick, df.columns.get_loc(col)] * rng.choice([3.0, -1.0], len(pick))
        elif f["kind"] == "dropout":
            df.loc[mask, col] = np.nan
        elif f["kind"] == "offset":
            df.loc[mask, col] = df.loc[mask, col] * 1.35
    return df


# --------------------------------------------------------------------------- zone demand
def zone_demand(zone: str, start: datetime, end: datetime, freq: str = "1h") -> pd.Series:
    """Water entering the zone (m3/h for network zones, L/min for LAB), averaged per `freq`."""
    zones = load_zones()
    z = zones[zone]
    if zone == "LAB":
        df = read_lab(start, end)
        if df.empty:
            return pd.Series(dtype=float)
        s = (df["flow_in"] - df["flow_out"]).resample(freq).mean()
        return s
    if not z.get("has_flow_balance"):
        return pd.Series(dtype=float)
    if zone == "A":
        df = read_scada(start, end, ["p227", "p235", "PUMP_1"])
        s = df["p227"] + df["p235"] - df["PUMP_1"]
        return s.resample(freq).mean()
    if zone == "C":
        df = read_scada(start - timedelta(hours=1), end, ["PUMP_1", "T1"])
        area = z["tank_area_m2"]
        pump = df["PUMP_1"].resample(freq).mean()
        # level change across each period: last reading of period minus last reading of previous period
        level = df["T1"].resample(freq).last()
        hours = pd.Timedelta(freq).total_seconds() / 3600
        storage = area * level.diff() / hours
        s = (pump - storage)
        return s[s.index >= pd.Timestamp(start).floor(freq)]
    raise ValueError(f"no demand formula for zone {zone}")


def lab_inflow(start: datetime, end: datetime, freq: str = "1min") -> pd.DataFrame:
    df = read_lab(start, end)
    if df.empty:
        return df
    return df[["flow_in", "flow_out", "pressure", "valve_open"]].resample(freq).mean()


# --------------------------------------------------------------------------- quality
def sensor_quality(series: pd.Series, sensor: str, step_minutes: float) -> dict:
    fam = family(sensor)
    s = series.astype(float)
    n = len(s)
    if n == 0:
        return {"sensor": sensor, "status": "no_data", "score": 0.0, "flags": ["no readings in window"]}
    missing = float(s.isna().mean())
    v = s.dropna()
    flags: list[str] = []
    score = 1.0

    lo, hi = LIMITS[fam]
    out_of_range = int(((v < lo) | (v > hi)).sum())
    if out_of_range:
        flags.append(f"{out_of_range} readings outside physical range [{lo}, {hi}]")
        score -= min(0.5, out_of_range / max(len(v), 1) * 5)

    # flatline: longest run of identical consecutive values (ignore exact zeros on LAB when idle)
    # A flow meter reading exactly 0 is a pump/valve that is off (PUMP_1 follows tank controls), not a frozen sensor.
    runs = (v != v.shift()).cumsum()
    run_len = v.groupby(runs).transform("size") if len(v) else v
    if fam in ("flow", "lab_flow") and len(v):
        run_len = run_len.where(v != 0, 0)
    longest = int(run_len.max()) if len(v) else 0
    longest_min = longest * step_minutes
    if longest_min >= FLATLINE_MIN[fam]:
        flags.append(f"value frozen for {longest_min:.0f} min (stuck sensor?)")
        score -= 0.5

    # non-physical jumps against a rolling median
    if len(v) > 5:
        med = v.rolling(7, center=True, min_periods=3).median()
        jumps = int(((v - med).abs() > MAX_STEP[fam]).sum())
        if jumps:
            flags.append(f"{jumps} non-physical jumps (> {MAX_STEP[fam]} vs rolling median)")
            score -= min(0.5, 0.1 + jumps / len(v) * 5)

    if missing > 0.05:
        flags.append(f"{missing:.0%} missing")
        score -= min(0.5, missing)

    score = max(0.0, round(score, 2))
    status = "ok" if score >= 0.8 else ("suspect" if score >= 0.5 else "bad")
    return {
        "sensor": sensor, "family": fam, "status": status, "score": score, "flags": flags,
        "samples": n, "missing_pct": round(missing * 100, 1),
        "mean": None if v.empty else round(float(v.mean()), 3),
        "min": None if v.empty else round(float(v.min()), 3),
        "max": None if v.empty else round(float(v.max()), 3),
        "longest_flat_min": round(longest_min, 1),
    }


def zone_quality(zone: str, start: datetime, end: datetime) -> dict:
    zones = load_zones()
    z = zones[zone]
    if zone == "LAB":
        df = read_lab(start, end)
        step = 2 / 60
        if len(df) > 2:
            step = float(np.median(np.diff(df.index.values).astype("timedelta64[s]").astype(float))) / 60
        sensors = ["flow_in", "flow_out", "pressure"]
    else:
        sensors = z.get("flow_sensors", []) + z.get("level_sensors", []) + z.get("pressure_sensors", [])
        df = read_scada(start, end, sensors)
        step = 5.0
    results = [sensor_quality(df[s] if s in df.columns else pd.Series(dtype=float), s, step) for s in sensors]
    if zone == "LAB" and not df.empty:
        # cross-check between the two meters: one reads 0 while the other sees water flowing
        for a_, b_ in (("flow_in", "flow_out"), ("flow_out", "flow_in")):
            dead = float(((df[a_] <= 0.05) & (df[b_] > 1.0)).mean())
            if dead > 0.5:
                r = next(x for x in results if x["sensor"] == a_)
                r["flags"].append(f"reads 0 while {b_} sees flow in {dead:.0%} of samples (dead sensor / unplugged?)")
                r["score"], r["status"] = 0.2, "bad"
    bad =[r["sensor"] for r in results if r["status"] in ("bad", "no_data")]
    suspect = [r["sensor"] for r in results if r["status"] == "suspect"]
    flow_issue = [s for s in bad + suspect if s in z.get("flow_sensors", []) + z.get("level_sensors", [])]
    return {
        "zone": zone, "window": [str(start), str(end)], "step_minutes": round(step, 3),
        "sensors": results, "bad": bad, "suspect": suspect,
        "flow_balance_inputs_ok": not flow_issue,
        "summary": f"{len(results) - len(bad) - len(suspect)} ok, {len(suspect)} suspect, {len(bad)} bad",
    }


# --------------------------------------------------------------------------- pressure trend
def pressure_trend(zone: str, start: datetime, end: datetime, baseline_days: int = 7,
                   exclude: list[str] | None = None) -> dict:
    """Compare zone pressures in the window against the same hours of the previous `baseline_days`.
    A leak lowers pressure near it; a demand rise also lowers pressure everywhere, so we report both
    the median shift and the spread across sensors."""
    zones = load_zones()
    exclude = set(exclude or [])
    if zone == "LAB":
        df = read_lab(start - timedelta(minutes=30), end)
        if df.empty or df["pressure"].dropna().empty:
            return {"zone": zone, "available": False, "reason": "no pressure readings from the lab rig"}
        p = df[df["valve_open"].fillna(1) == 1]["pressure"].dropna()   # a closed valve changes pressure by design
        base = p[p.index < pd.Timestamp(start)]
        cur = p[p.index >= pd.Timestamp(start)]
        basis = "30 min before the window"
        if len(base) < 5 and len(cur) >= 8:
            q = len(cur) // 4
            base, cur, basis = cur.iloc[:q], cur.iloc[-2 * q:], "first quarter vs last half of the window"
        if len(base) < 3 or cur.empty:
            return {"zone": zone, "available": False, "reason": "not enough lab pressure history"}
        delta = float(cur.mean() - base.mean())
        return {"zone": zone, "available": True, "units": "bar", "median_delta": round(delta, 3),
                "baseline_mean": round(float(base.mean()), 3), "current_mean": round(float(cur.mean()), 3),
                "sensors": [{"sensor": "pressure", "delta": round(delta, 3)}],
                "share_dropping": 1.0 if delta < -0.05 else 0.0, "baseline": basis}
    sensors = [s for s in zones[zone].get("pressure_sensors", []) if s not in exclude]
    if not sensors:
        return {"zone": zone, "available": False, "reason": "no usable pressure sensors"}
    level_sensors = zones[zone].get("level_sensors", [])
    df = read_scada(start - timedelta(days=baseline_days), end, sensors + level_sensors)
    if level_sensors:
        # Zone fed from a tank: node pressure follows the tank level metre for metre. Remove it so a
        # lower tank is not mistaken for a leak (pressure head relative to the tank level).
        lvl = df[level_sensors[0]]
        df = df[sensors].sub(lvl, axis=0)
    cur = df[df.index >= pd.Timestamp(start)]
    base = df[df.index < pd.Timestamp(start)]
    if cur.empty or base.empty:
        return {"zone": zone, "available": False, "reason": "not enough history"}
    tod_cur = cur.groupby(cur.index.hour).mean()
    tod_base = base.groupby(base.index.hour).mean()
    tod_std = base.groupby(base.index.hour).std()
    common = tod_cur.index.intersection(tod_base.index)
    delta = (tod_cur.loc[common] - tod_base.loc[common]).mean()
    noise = tod_std.loc[common].mean().replace(0, np.nan)
    z = (delta / noise).fillna(0)
    rows = sorted(({"sensor": s, "delta_m": round(float(delta[s]), 3), "z": round(float(z[s]), 2)}
                   for s in sensors if s in delta.index), key=lambda r: r["delta_m"])
    med = float(np.median([r["delta_m"] for r in rows]))
    relative = [r["delta_m"] - med for r in rows]  # local drop beyond the zone-wide shift
    return {
        "zone": zone, "available": True, "units": PRESSURE_UNITS,
        "baseline": f"same hours over previous {baseline_days} days",
        "median_delta": round(med, 3),
        "share_dropping": round(float(np.mean([r["delta_m"] < -0.10 for r in rows])), 2),
        "strongest_local_drop": {"sensor": rows[0]["sensor"], "delta_m": rows[0]["delta_m"],
                                 "beyond_zone_median_m": round(relative[0], 3)},
        "sensors": rows[:10],
        "sensors_used": len(rows), "excluded": sorted(exclude),
        "tank_level_removed": bool(level_sensors),
    }
