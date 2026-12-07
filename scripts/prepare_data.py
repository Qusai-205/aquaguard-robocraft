"""Prepare BattLeDIM data for AquaGuard.

1. Parse the L-TOWN EPANET model and split it into zones (A, B, C).
2. Load the 2018/2019 SCADA CSV files into the telemetry SQLite database.
3. Write zones.json (served to the agent) and ground_truth_2019.json (evaluation only).

Run:  python scripts/prepare_data.py
"""
from __future__ import annotations

import json
import math
import sqlite3
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import config  # noqa: E402
from aquaguard.network import find_zones, parse_inp, pipe_zone  # noqa: E402


def read_scada(name: str) -> pd.DataFrame:
    path = config.RAW_DIR / name
    df = pd.read_csv(path, sep=";", decimal=",")
    df["Timestamp"] = pd.to_datetime(df["Timestamp"])
    return df.set_index("Timestamp")


def read_leak_config() -> list[dict]:
    """Leak list from dataset_configuration.yaml (link, start, end, diameter, type, peak)."""
    events = []
    for line in (config.RAW_DIR / "dataset_configuration.yaml").read_text().splitlines():
        line = line.strip()
        if not line.startswith("- p"):
            continue
        parts = [p.strip() for p in line[2:].split(",")]
        if len(parts) < 6:
            continue  # sensor lists (e.g. "- p227") are not leaks
        events.append(dict(link=parts[0], start=parts[1], end=parts[2], diameter_m=float(parts[3]),
                           kind=parts[4], peak=parts[5]))
    return events


def main() -> None:
    print("Parsing L-TOWN.inp ...")
    net = parse_inp(config.RAW_DIR / "L-TOWN.inp")
    node_zone = find_zones(net)

    frames = []
    for year in (2018, 2019):
        f = read_scada(f"{year}_SCADA_Flows.csv")
        p = read_scada(f"{year}_SCADA_Pressures.csv")
        lv = read_scada(f"{year}_SCADA_Levels.csv")
        frames.append(f.join(p, how="outer").join(lv, how="outer"))
    scada = pd.concat(frames).sort_index()
    scada = scada[~scada.index.duplicated()]
    print(f"SCADA rows: {len(scada):,}  columns: {len(scada.columns)}")

    pressure_sensors = [c for c in scada.columns if c.startswith("n")]
    zones_sensors: dict[str, list[str]] = {"A": [], "B": [], "C": []}
    for s in pressure_sensors:
        z = node_zone.get(s)
        if z in zones_sensors:
            zones_sensors[z].append(s)

    tank = net["tanks"]["T1"]
    tank_area = math.pi * (tank["diameter_m"] / 2) ** 2
    curve = net["curves"].get("1", [])
    counts = {z: sum(1 for v in node_zone.values() if v == z) for z in ("A", "B", "C")}

    zones = {
        "A": {
            "name_ar": "المنطقة A (الرئيسية)",
            "source": "BattLeDIM L-TOWN (simulated benchmark)",
            "nodes": counts["A"],
            "feed": "Reservoirs R1, R2 through PRV-1 / PRV-2",
            "inflow_formula": "p227 + p235 - PUMP_1  (includes Area B, which has no flow meter of its own)",
            "flow_sensors": ["p227", "p235", "PUMP_1"],
            "pressure_sensors": zones_sensors["A"],
            "has_flow_balance": True,
            "energy": {"kind": "gravity_in_model",
                       "note": "Gravity-fed in the benchmark model; pumping energy is a declared context hypothesis."},
        },
        "B": {
            "name_ar": "المنطقة B (خلف PRV-3)",
            "source": "BattLeDIM L-TOWN (simulated benchmark)",
            "nodes": counts["B"],
            "feed": "From Area A through PRV-3",
            "inflow_formula": None,
            "flow_sensors": [],
            "pressure_sensors": zones_sensors["B"],
            "has_flow_balance": False,
            "energy": {"kind": "gravity_in_model",
                       "note": "No dedicated flow meter: volume can only be bounded, not measured."},
        },
        "C": {
            "name_ar": "المنطقة C (الخزان T1 والمضخة)",
            "source": "BattLeDIM L-TOWN (simulated benchmark)",
            "nodes": counts["C"],
            "feed": "PUMP_1 fills tank T1, which supplies the area",
            "inflow_formula": "PUMP_1 - tank_area * dLevel/dt",
            "flow_sensors": ["PUMP_1"],
            "level_sensors": ["T1"],
            "tank_area_m2": round(tank_area, 2),
            "pressure_sensors": zones_sensors["C"],
            "has_flow_balance": True,
            "energy": {"kind": "pumped", "pump": "PUMP_1", "pump_curve_q_h": curve,
                       "efficiency_model": net["global_efficiency"]},
        },
        "LAB": {
            "name_ar": "منصة المختبر (ESP32 + حساسا تدفق + صمام)",
            "source": "Live hardware readings from the ESP32 lab rig",
            "flow_sensors": ["flow_in", "flow_out"],
            "pressure_sensors": ["pressure"],
            "inflow_formula": "flow_in - flow_out (pipe segment between the two meters)",
            "has_flow_balance": True,
            "energy": {"kind": "lab_pump", "head_m": [1.5, 4.0], "efficiency": [0.15, 0.35]},
        },
    }
    config.ZONES_FILE.write_text(json.dumps(zones, indent=2, ensure_ascii=False), encoding="utf-8")
    print("zones.json written:", {z: len(v.get("pressure_sensors", [])) for z, v in zones.items()})

    # Ground truth (evaluation only).
    leaks = read_leak_config()
    for ev in leaks:
        ev["zone"] = pipe_zone(net, node_zone, ev["link"])
    gt = {"note": "Reference leak list from dataset_configuration.yaml. Used ONLY by scripts/evaluate.py, "
                  "never exposed through the tool APIs.",
          "leaks_2019_new": [e for e in leaks if e["start"].startswith("2019")],
          "leaks_from_2018_still_active": [e for e in leaks if e["start"].startswith("2018")
                                           and e["end"].startswith("2019")]}
    config.GROUND_TRUTH_FILE.write_text(json.dumps(gt, indent=2), encoding="utf-8")
    print(f"ground truth: {len(gt['leaks_2019_new'])} new 2019 leaks")

    print("Writing telemetry.db ...")
    if config.TELEMETRY_DB.exists():
        config.TELEMETRY_DB.unlink()
    con = sqlite3.connect(config.TELEMETRY_DB)
    out = scada.copy()
    out.index = out.index.strftime("%Y-%m-%d %H:%M:%S")
    out.index.name = "ts"
    out.to_sql("scada", con, index=True, chunksize=20000)
    con.execute("CREATE UNIQUE INDEX idx_scada_ts ON scada(ts)")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS lab_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL, device_id TEXT NOT NULL,
            flow_in REAL, flow_out REAL, pressure REAL,
            valve_open INTEGER, pulses_in INTEGER, pulses_out INTEGER, rssi INTEGER, source TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_lab_ts ON lab_readings(ts);
        CREATE TABLE IF NOT EXISTS device_commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL, command TEXT NOT NULL, payload TEXT,
            created_at TEXT NOT NULL, acked_at TEXT, status TEXT DEFAULT 'pending'
        );
        CREATE TABLE IF NOT EXISTS fault_injections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor TEXT NOT NULL, kind TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
            created_at TEXT NOT NULL, active INTEGER DEFAULT 1
        );
        """
    )
    con.commit()
    con.close()
    print("Done:", config.TELEMETRY_DB)


if __name__ == "__main__":
    main()
