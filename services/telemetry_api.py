"""Telemetry service (SCADA gateway) - port 8101.

Serves BattLeDIM SCADA readings and live ESP32 lab readings, runs the sensor
quality check and the pressure-trend comparison, and queues commands for the
lab device. The agent reaches it only over HTTP.

Run:  uvicorn services.telemetry_api:app --port 8101
"""
from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import analytics, config  # noqa: E402

app = FastAPI(title="AquaGuard Telemetry API", version="1.0")


def _clean(obj):
    """Make numpy/pandas values JSON-safe (NaN -> None)."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        return None if math.isnan(float(obj)) or math.isinf(float(obj)) else round(float(obj), 4)
    if isinstance(obj, np.integer):
        return int(obj)
    return obj


def _window(zone: str, start: str | None, end: str | None, hours: float | None) -> tuple[datetime, datetime]:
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
    except Exception as exc:  # bad date text
        raise HTTPException(422, f"could not read the time window: {exc}") from exc
    if start_dt >= end_dt:
        raise HTTPException(422, "start must be before end")
    if (end_dt - start_dt) > timedelta(days=31):
        raise HTTPException(422, "window longer than 31 days; ask for a shorter window")
    if zone != "LAB" and not (datetime(2018, 1, 1) <= end_dt <= datetime(2020, 1, 1)):
        raise HTTPException(422, "BattLeDIM data covers 2018-01-01 .. 2019-12-31")
    return start_dt, end_dt


@app.get("/health")
def health():
    return {"status": "ok", "service": "telemetry", "db": str(config.TELEMETRY_DB.name)}


@app.get("/zones")
def zones():
    z = analytics.load_zones()
    return {k: {kk: vv for kk, vv in v.items() if kk != "energy"} for k, v in z.items()}


@app.get("/telemetry/{zone}")
def telemetry(zone: str, start: str | None = None, end: str | None = None, hours: float | None = None,
              sensors: str | None = None, resample: str = "1h", max_points: int = 72):
    """Readings for a zone with units and a per-sensor summary. Series are resampled so the agent
    gets a readable amount of data."""
    start_dt, end_dt = _window(zone, start, end, hours)
    zinfo = analytics.load_zones()[zone]
    if zone == "LAB":
        df = analytics.read_lab(start_dt, end_dt)
        cols = ["flow_in", "flow_out", "pressure", "valve_open"]
        units = {"flow_in": "L/min", "flow_out": "L/min", "pressure": "bar", "valve_open": "1=open"}
        if resample == "1h":
            resample = "30s"
    else:
        cols = zinfo.get("flow_sensors", []) + zinfo.get("level_sensors", []) + zinfo.get("pressure_sensors", [])
        if sensors:
            wanted = [s.strip() for s in sensors.split(",") if s.strip()]
            unknown = [s for s in wanted if s not in cols]
            if unknown:
                raise HTTPException(422, f"sensors not in zone {zone}: {unknown}")
            cols = wanted
        df = analytics.read_scada(start_dt, end_dt, cols)
        units = {c: analytics.FLOW_UNITS if analytics.family(c) == "flow" else "m" for c in cols}
    if df.empty:
        return {"zone": zone, "window": [str(start_dt), str(end_dt)], "rows": 0, "sensors": {},
                "note": "no readings in this window" + (" - is the ESP32 rig online?" if zone == "LAB" else "")}
    df = df[[c for c in cols if c in df.columns]].apply(lambda s: s.astype(float))
    rs = df.resample(resample).mean()
    if len(rs) > max_points:
        rs = rs.iloc[:: math.ceil(len(rs) / max_points)]
    summary = {c: {"units": units.get(c), "mean": df[c].mean(), "min": df[c].min(), "max": df[c].max(),
                   "last": df[c].dropna().iloc[-1] if df[c].notna().any() else None,
                   "count": int(df[c].notna().sum())} for c in df.columns}
    out = {"zone": zone, "window": [str(start_dt), str(end_dt)], "rows": int(len(df)),
           "resample": resample, "sensors": summary,
           "series": {"ts": [t.strftime("%Y-%m-%d %H:%M:%S") for t in rs.index],
                      **{c: rs[c].tolist() for c in rs.columns}}}
    if zone in ("A", "C", "LAB"):
        dem = analytics.zone_demand(zone, start_dt, end_dt, "1h" if zone != "LAB" else "1min")
        out["zone_inflow"] = {"formula": zinfo.get("inflow_formula"),
                              "units": "L/min" if zone == "LAB" else analytics.FLOW_UNITS,
                              "mean": dem.mean() if len(dem) else None,
                              "min": dem.min() if len(dem) else None, "max": dem.max() if len(dem) else None}
    return _clean(out)


@app.get("/quality/{zone}")
def quality(zone: str, start: str | None = None, end: str | None = None, hours: float | None = None):
    start_dt, end_dt = _window(zone, start, end, hours)
    return _clean(analytics.zone_quality(zone, start_dt, end_dt))


@app.get("/pressure_trend/{zone}")
def pressure_trend(zone: str, start: str | None = None, end: str | None = None, hours: float | None = None,
                   baseline_days: int = Query(7, ge=1, le=21), exclude: str | None = None):
    start_dt, end_dt = _window(zone, start, end, hours)
    ex = [s.strip() for s in exclude.split(",")] if exclude else []
    return _clean(analytics.pressure_trend(zone, start_dt, end_dt, baseline_days, ex))


# --------------------------------------------------------------------------- ESP32 lab rig
class LabReading(BaseModel):
    device_id: str = Field(..., max_length=40)
    flow_in: float | None = Field(None, description="L/min, inlet meter")
    flow_out: float | None = Field(None, description="L/min, outlet meter")
    pressure: float | None = Field(None, description="bar")
    valve_open: int | None = 1
    pulses_in: int | None = None
    pulses_out: int | None = None
    rssi: int | None = None
    source: str | None = "esp32"


@app.post("/ingest")
def ingest(r: LabReading, x_device_token: str = Header(default="")):
    if x_device_token != config.DEVICE_TOKEN:
        raise HTTPException(401, "bad device token")
    con = analytics.connect()
    con.execute(
        "INSERT INTO lab_readings (ts, device_id, flow_in, flow_out, pressure, valve_open, pulses_in, pulses_out, rssi, source)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), r.device_id, r.flow_in, r.flow_out, r.pressure,
         r.valve_open, r.pulses_in, r.pulses_out, r.rssi, r.source))
    con.commit()
    con.close()
    return {"ok": True}


@app.get("/lab/latest")
def lab_latest(limit: int = 300):
    con = analytics.connect()
    rows = con.execute("SELECT ts, device_id, flow_in, flow_out, pressure, valve_open, source FROM lab_readings "
                       "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    keys = ["ts", "device_id", "flow_in", "flow_out", "pressure", "valve_open", "source"]
    return [dict(zip(keys, r)) for r in reversed(rows)]


class Command(BaseModel):
    command: str  # dispatch_indicator | close_valve | open_valve | clear
    payload: dict = {}


@app.post("/device/{device_id}/commands")
def queue_command(device_id: str, c: Command, x_ops_token: str = Header(default="")):
    if x_ops_token != config.DEVICE_TOKEN:
        raise HTTPException(401, "bad ops token")
    if c.command not in ("dispatch_indicator", "close_valve", "open_valve", "clear"):
        raise HTTPException(422, "unknown command")
    con = analytics.connect()
    cur = con.execute("INSERT INTO device_commands (device_id, command, payload, created_at) VALUES (?,?,?,?)",
                      (device_id, c.command, json.dumps(c.payload, ensure_ascii=False),
                       datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    con.commit()
    cid = cur.lastrowid
    con.close()
    return {"queued": True, "id": cid}


@app.get("/device/{device_id}/commands")
def poll_commands(device_id: str, x_device_token: str = Header(default="")):
    """The ESP32 polls this. Returned commands are marked delivered."""
    if x_device_token != config.DEVICE_TOKEN:
        raise HTTPException(401, "bad device token")
    con = analytics.connect()
    rows = con.execute("SELECT id, command, payload FROM device_commands WHERE device_id=? AND status='pending' ORDER BY id",
                       (device_id,)).fetchall()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for r in rows:
        con.execute("UPDATE device_commands SET status='delivered', acked_at=? WHERE id=?", (now, r[0]))
    con.commit()
    con.close()
    return {"commands": [{"id": r[0], "command": r[1], "payload": json.loads(r[2] or "{}")} for r in rows]}


@app.get("/device/{device_id}/history")
def command_history(device_id: str):
    con = analytics.connect()
    rows = con.execute("SELECT id, command, payload, created_at, acked_at, status FROM device_commands WHERE device_id=? "
                       "ORDER BY id DESC LIMIT 20", (device_id,)).fetchall()
    con.close()
    return [dict(zip(["id", "command", "payload", "created_at", "acked_at", "status"], r)) for r in rows]


# --------------------------------------------------------------------------- test fault injection
class Fault(BaseModel):
    sensor: str
    kind: str  # stuck | spike | dropout | offset
    start: str
    end: str


@app.post("/faults")
def add_fault(f: Fault):
    if f.kind not in ("stuck", "spike", "dropout", "offset"):
        raise HTTPException(422, "kind must be stuck | spike | dropout | offset")
    con = analytics.connect()
    con.execute("INSERT INTO fault_injections (sensor, kind, start, end, created_at) VALUES (?,?,?,?,?)",
                (f.sensor, f.kind, f.start, f.end, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    con.commit()
    con.close()
    return {"ok": True}


@app.get("/faults")
def list_faults():
    con = analytics.connect()
    rows = con.execute("SELECT id, sensor, kind, start, end, created_at FROM fault_injections WHERE active=1").fetchall()
    con.close()
    return [dict(zip(["id", "sensor", "kind", "start", "end", "created_at"], r)) for r in rows]


@app.delete("/faults")
def clear_faults():
    con = analytics.connect()
    con.execute("UPDATE fault_injections SET active=0")
    con.commit()
    con.close()
    return {"ok": True}
