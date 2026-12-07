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
from aquaguard import analytics, auth, config  # noqa: E402

app = FastAPI(title="AquaGuard Telemetry API", version="1.1")

LAB_DEVICES = {"lab-01"}
DEVICE_COMMANDS = ("dispatch_indicator", "close_valve", "open_valve", "clear")


def _migrate() -> None:
    """Add the command-safety columns to telemetry databases built before v1.1."""
    try:
        con = analytics.connect()
    except Exception:  # noqa: BLE001 - data not prepared yet
        return
    for col in ("expires_at TEXT", "request_id TEXT", "requested_by TEXT", "executed_at TEXT", "result TEXT"):
        try:
            con.execute(f"ALTER TABLE device_commands ADD COLUMN {col}")
        except Exception:  # noqa: BLE001 - column exists
            pass
    try:
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_cmd_request ON device_commands(request_id)")
    except Exception:  # noqa: BLE001
        pass
    con.commit()
    con.close()


_migrate()


def _guard(given: str | None, expected: str, what: str) -> None:
    try:
        auth.check_shared_token(given, expected, what)
    except auth.AuthError as exc:
        raise HTTPException(exc.status, exc.detail) from None


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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
    device_id: str = Field(..., pattern=r"^[a-z0-9-]{3,20}$")
    flow_in: float | None = Field(None, ge=0, le=100, description="L/min, inlet meter")
    flow_out: float | None = Field(None, ge=0, le=100, description="L/min, outlet meter")
    pressure: float | None = Field(None, ge=-1, le=20, description="bar")
    valve_open: int | None = Field(1, ge=0, le=1)
    pulses_in: int | None = Field(None, ge=0)
    pulses_out: int | None = Field(None, ge=0)
    rssi: int | None = Field(None, ge=-130, le=0)
    source: str = Field("esp32", pattern=r"^(esp32|simulator)$")


@app.post("/ingest")
def ingest(r: LabReading, x_device_token: str = Header(default="")):
    _guard(x_device_token, config.DEVICE_TOKEN, "device token")
    if r.device_id not in LAB_DEVICES:
        raise HTTPException(403, "unknown device")
    con = analytics.connect()
    con.execute(
        "INSERT INTO lab_readings (ts, device_id, flow_in, flow_out, pressure, valve_open, pulses_in, pulses_out, rssi, source)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (_now(), r.device_id, r.flow_in, r.flow_out, r.pressure, r.valve_open, r.pulses_in, r.pulses_out, r.rssi, r.source))
    con.commit()
    con.close()
    return {"ok": True}


@app.get("/lab/latest")
def lab_latest(limit: int = Query(300, ge=1, le=2000)):
    con = analytics.connect()
    rows = con.execute("SELECT ts, device_id, flow_in, flow_out, pressure, valve_open, source FROM lab_readings "
                       "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    keys = ["ts", "device_id", "flow_in", "flow_out", "pressure", "valve_open", "source"]
    return [dict(zip(keys, r)) for r in reversed(rows)]


class Command(BaseModel):
    command: str
    payload: dict = {}
    request_id: str = Field(..., pattern=r"^[A-Za-z0-9:_-]{6,80}$",
                            description="Idempotency key: the same request_id is queued only once")
    requested_by: str = Field(..., min_length=2, max_length=60)


@app.post("/device/{device_id}/commands")
def queue_command(device_id: str, c: Command, x_ops_token: str = Header(default="")):
    """Only the agent service (which checked the operator's login and role) holds the ops token."""
    _guard(x_ops_token, config.OPS_TOKEN, "ops token")
    if device_id not in LAB_DEVICES:
        raise HTTPException(404, "unknown device (commands are limited to the lab rig)")
    if c.command not in DEVICE_COMMANDS:
        raise HTTPException(422, "unknown command")
    if len(json.dumps(c.payload)) > 500:
        raise HTTPException(422, "payload too large")
    con = analytics.connect()
    try:
        prev = con.execute("SELECT id, status FROM device_commands WHERE request_id=?", (c.request_id,)).fetchone()
        if prev:
            return {"queued": False, "duplicate": True, "id": prev[0], "status": prev[1]}
        expires = (datetime.now() + timedelta(seconds=config.COMMAND_TTL_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
        cur = con.execute("INSERT INTO device_commands (device_id, command, payload, created_at, expires_at, request_id, requested_by)"
                          " VALUES (?,?,?,?,?,?,?)",
                          (device_id, c.command, json.dumps(c.payload, ensure_ascii=False), _now(), expires, c.request_id,
                           c.requested_by))
        con.commit()
        return {"queued": True, "id": cur.lastrowid, "expires_at": expires}
    finally:
        con.close()


@app.get("/device/{device_id}/commands")
def poll_commands(device_id: str, x_device_token: str = Header(default="")):
    """The ESP32 polls this. Each pending, unexpired command is handed out exactly once (atomic claim);
    expired ones are marked 'expired' and never delivered. Each carries an HMAC tag (key = device token)."""
    _guard(x_device_token, config.DEVICE_TOKEN, "device token")
    if device_id not in LAB_DEVICES:
        raise HTTPException(404, "unknown device")
    con = analytics.connect()
    now = _now()
    con.execute("UPDATE device_commands SET status='expired' WHERE device_id=? AND status='pending' "
                "AND expires_at IS NOT NULL AND expires_at < ?", (device_id, now))
    rows = con.execute("SELECT id, command, payload, expires_at FROM device_commands WHERE device_id=? AND status='pending' "
                       "ORDER BY id", (device_id,)).fetchall()
    out = []
    for r in rows:
        claimed = con.execute("UPDATE device_commands SET status='delivered', acked_at=? WHERE id=? AND status='pending'",
                              (now, r[0])).rowcount
        if claimed != 1:
            continue
        exp = int(datetime.fromisoformat(r[3]).timestamp()) if r[3] else 0
        out.append({"id": r[0], "command": r[1], "payload": json.loads(r[2] or "{}"), "expires": exp,
                    "sig": auth.sign_command(r[0], device_id, r[1], exp)})
    con.commit()
    con.close()
    return {"commands": out}


class Ack(BaseModel):
    id: int
    result: str = Field("done", pattern=r"^(done|rejected|failed)$")


@app.post("/device/{device_id}/ack")
def ack_command(device_id: str, a: Ack, x_device_token: str = Header(default="")):
    """The device confirms it executed (or refused) a delivered command."""
    _guard(x_device_token, config.DEVICE_TOKEN, "device token")
    con = analytics.connect()
    n = con.execute("UPDATE device_commands SET status=?, executed_at=?, result=? WHERE id=? AND device_id=? AND status='delivered'",
                    ("executed" if a.result == "done" else a.result, _now(), a.result, a.id, device_id)).rowcount
    con.commit()
    con.close()
    return {"ok": n == 1}


@app.get("/device/{device_id}/history")
def command_history(device_id: str, limit: int = Query(20, ge=1, le=200)):
    con = analytics.connect()
    rows = con.execute("SELECT id, command, payload, requested_by, created_at, acked_at, executed_at, status FROM device_commands "
                       "WHERE device_id=? ORDER BY id DESC LIMIT ?", (device_id, limit)).fetchall()
    con.close()
    return [dict(zip(["id", "command", "payload", "requested_by", "created_at", "delivered_at", "executed_at", "status"], r))
            for r in rows]


# --------------------------------------------------------------------------- test fault injection
class Fault(BaseModel):
    sensor: str = Field(..., pattern=r"^[A-Za-z0-9_]{1,20}$")
    kind: str  # stuck | spike | dropout | offset
    start: str = Field(..., max_length=19)
    end: str = Field(..., max_length=19)


@app.post("/faults")
def add_fault(f: Fault, x_ops_token: str = Header(default="")):
    _guard(x_ops_token, config.OPS_TOKEN, "ops token")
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
def clear_faults(x_ops_token: str = Header(default="")):
    _guard(x_ops_token, config.OPS_TOKEN, "ops token")
    con = analytics.connect()
    con.execute("UPDATE fault_injections SET active=0")
    con.commit()
    con.close()
    return {"ok": True}


# --------------------------------------------------------------------------- network topology (map)
@app.get("/network")
def network():
    """L-TOWN topology for the schematic map: pipe segments with their zone, sensor positions.
    Zone-level only: the map never places a leak on a specific pipe."""
    return _network_cached()


def _network_cached(_cache: dict = {}):  # noqa: B006 - deliberate module-level cache
    if "net" in _cache:
        return _cache["net"]
    from aquaguard import network as netmod
    inp = config.RAW_DIR / "L-TOWN.inp"
    if not inp.exists():
        raise HTTPException(503, "L-TOWN.inp not found - run scripts/download_data.py")
    net = netmod.parse_inp(inp)
    node_zone = netmod.find_zones(net)
    xy = net["coords"]
    segs = []
    for pid, p in net["pipes"].items():
        if p["n1"] in xy and p["n2"] in xy:
            segs.append({"id": pid, "zone": netmod.pipe_zone(net, node_zone, pid) or "SRC",
                         "x": [xy[p["n1"]][0], xy[p["n2"]][0]], "y": [xy[p["n1"]][1], xy[p["n2"]][1]]})
    zones = analytics.load_zones()
    sensors = []
    for z, info in zones.items():
        if z == "LAB":
            continue
        for s in info.get("pressure_sensors", []):
            if s in xy:
                sensors.append({"id": s, "zone": z, "kind": "pressure", "x": xy[s][0], "y": xy[s][1]})
        for s in info.get("flow_sensors", []) + info.get("level_sensors", []):
            link = net["pipes"].get(s) or net["pumps"].get(s)
            if link and link["n1"] in xy and link["n2"] in xy:
                sensors.append({"id": s, "zone": z, "kind": "flow", "x": (xy[link["n1"]][0] + xy[link["n2"]][0]) / 2,
                                "y": (xy[link["n1"]][1] + xy[link["n2"]][1]) / 2})
            elif s in xy:
                sensors.append({"id": s, "zone": z, "kind": "level", "x": xy[s][0], "y": xy[s][1]})
    special = [{"id": k, "kind": "reservoir", "x": xy[k][0], "y": xy[k][1]} for k in net["reservoirs"] if k in xy]
    special += [{"id": k, "kind": "tank", "x": xy[k][0], "y": xy[k][1]} for k in net["tanks"] if k in xy]
    _cache["net"] = {"source": "BattLeDIM L-TOWN.inp (simulated benchmark network)", "pipes": segs,
                     "sensors": sensors, "special": special,
                     "zone_counts": {z: sum(1 for s in segs if s["zone"] == z) for z in {s["zone"] for s in segs}},
                     # pipe length per zone from the INP model: the length a field team would have to survey
                     "zone_length_km": {z: round(sum(p["length_m"] for pid, p in net["pipes"].items()
                                                     if (netmod.pipe_zone(net, node_zone, pid) or "SRC") == z) / 1000, 2)
                                        for z in {s["zone"] for s in segs}}}
    return _cache["net"]
