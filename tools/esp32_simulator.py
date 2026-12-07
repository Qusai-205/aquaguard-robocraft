"""ESP32 lab-rig simulator - sends the same JSON as the real firmware, to the same endpoint.

Use it when the hardware is not at hand (and as the fallback plan in the live session).
Readings are labelled source="simulator" in the database, so they are never mixed up
with real hardware readings.

Scenario control (file data/sim_state.json, also editable from the dashboard):
    normal | leak | sensor_stuck | demand_up | sensor_dead

Run:  python tools/esp32_simulator.py [--url http://127.0.0.1:8101]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import random
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from aquaguard import config  # noqa: E402

STATE = ROOT / "data" / "sim_state.json"


def scenario() -> str:
    try:
        return json.loads(STATE.read_text()).get("scenario", "normal")
    except (OSError, ValueError):
        return "normal"


def verify(c: dict, token: str, last_id: int) -> str | None:
    """Same checks as the firmware: authentic (HMAC), not expired, not seen before. Returns a refusal reason."""
    msg = f"{c['id']}|lab-01|{c['command']}|{c.get('expires', 0)}".encode()
    good = hmac.new(token.encode(), msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, str(c.get("sig", ""))):
        return "bad signature"
    if c.get("expires", 0) and c["expires"] < time.time():
        return "expired"
    if c["id"] <= last_id:
        return "replayed"
    return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=config.TELEMETRY_URL)
    ap.add_argument("--period", type=float, default=2.0)
    args = ap.parse_args()
    if not config.DEVICE_TOKEN:
        sys.exit("AQUAGUARD_DEVICE_TOKEN is not set in .env - run: python scripts/manage_operators.py init")
    headers = {"X-Device-Token": config.DEVICE_TOKEN}
    last_id = 0
    valve_open, indicator = 1, None
    base, t = 6.0, 0
    stuck_value = None
    print(f"simulator -> {args.url}  (scenario file: {STATE})")
    while True:
        sc = scenario()
        demand = base + 0.6 * random.uniform(-1, 1) + (3.0 if sc == "demand_up" else 0.0)
        if not valve_open:
            demand = 0.0
        flow_out = max(0.0, demand + random.gauss(0, 0.12))
        leak = 1.8 if sc == "leak" and valve_open else 0.0
        flow_in = max(0.0, flow_out + leak + random.gauss(0, 0.12))
        pressure = (1.6 - 0.02 * flow_in - (0.12 if leak else 0.0) + random.gauss(0, 0.01)) if valve_open else 1.75
        if sc == "sensor_stuck":
            stuck_value = stuck_value if stuck_value is not None else round(flow_in, 2)
            flow_in = stuck_value
        else:
            stuck_value = None
        if sc == "sensor_dead":
            flow_in = 0.0
        body = {"device_id": "lab-01", "flow_in": round(flow_in, 3), "flow_out": round(flow_out, 3),
                "pressure": round(pressure, 3), "valve_open": valve_open, "rssi": -55, "source": "simulator"}
        try:
            requests.post(f"{args.url}/ingest", json=body, headers=headers, timeout=5)
            if t % 3 == 0:
                cmds = requests.get(f"{args.url}/device/lab-01/commands", headers=headers, timeout=5).json()["commands"]
                for c in cmds:
                    refused = verify(c, config.DEVICE_TOKEN, last_id)
                    if refused:
                        print(f"command {c.get('id')} refused: {refused}")
                        requests.post(f"{args.url}/device/lab-01/ack", json={"id": c["id"], "result": "rejected"},
                                      headers=headers, timeout=5)
                        continue
                    last_id = c["id"]
                    if c["command"] == "close_valve":
                        valve_open = 0
                    elif c["command"] == "open_valve":
                        valve_open = 1
                    elif c["command"] == "dispatch_indicator":
                        indicator = c["payload"].get("wo")
                    elif c["command"] == "clear":
                        indicator = None
                    print(f"command executed: {c['command']} {c['payload']}  -> valve_open={valve_open} indicator={indicator}")
                    requests.post(f"{args.url}/device/lab-01/ack", json={"id": c["id"], "result": "done"},
                                  headers=headers, timeout=5)
        except requests.RequestException as exc:
            print("telemetry unreachable:", exc.__class__.__name__)
        t += 1
        time.sleep(args.period)


if __name__ == "__main__":
    main()
