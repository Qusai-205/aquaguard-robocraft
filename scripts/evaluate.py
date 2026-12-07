"""Evaluate the investigation pipeline on the 19 new BattLeDIM 2019 leaks.

Same protocol as the old-model figure in the proposal (3/19 within 12 h, 6/19 within 24 h,
8/19 within 72 h): for each leak, run a full investigation at start+3h, +6h, ... +72h and
record the first time the audited verdict is 'leak_suspected'.
False alarms: investigations at times when no new leak started in the previous 7 days.

It runs the real services in-process (FastAPI TestClient) with the offline rule planner,
so the result is reproducible and costs nothing. Ground truth is read only here.

Run:  python scripts/evaluate.py            (about 10-20 minutes)
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import config  # noqa: E402

config.EVIDENCE_DB = Path(tempfile.gettempdir()) / "aquaguard_eval.db"   # keep the real evidence log clean
if config.EVIDENCE_DB.exists():
    config.EVIDENCE_DB.unlink()

from fastapi.testclient import TestClient  # noqa: E402

from aquaguard import agent, notify, store, tools  # noqa: E402
from services import forecast_api, telemetry_api  # noqa: E402

store.init()
CLIENTS = {config.TELEMETRY_URL: TestClient(telemetry_api.app), config.FORECAST_URL: TestClient(forecast_api.app)}
notify.send_operator_alert = lambda *a, **k: {"dashboard": {"sent": True}, "outbox": {"sent": False, "file": None}}


class InProcessToolbox(tools.Toolbox):
    def _get(self, base, path, params=None):
        r = CLIENTS[base].get(path, params=params)
        if r.status_code >= 400:
            raise tools.ToolError(f"{r.status_code}: {r.json().get('detail')}")
        return r.json()


def investigate(zone: str, as_of: datetime) -> str:
    inv = store.create_investigation(f"eval {zone}", zone, str(as_of), "offline", None)
    tb = InProcessToolbox(inv, as_of, zone)
    agent.RulePlanner(inv, tb, f"حقق في تنبيهات المنطقة {zone}").run()
    return tb.audits[-1]["verdict"] if tb.audits else "none"


def main() -> None:
    gt = json.loads(config.GROUND_TRUTH_FILE.read_text())
    leaks = gt["leaks_2019_new"]
    steps = list(range(3, 73, 3))
    rows = []
    for ev in leaks:
        zone = "C" if ev["zone"] == "C" else "A"   # Area B has no meter: its inflow is inside A's balance
        start = datetime.fromisoformat(ev["start"])
        # Was the zone already flagged before this leak began (an older leak still growing)?
        # Then a later 'detection' cannot be attributed to this leak.
        pre = investigate(zone, start - timedelta(hours=3))
        detected = None
        for h in steps:
            if investigate(zone, start + timedelta(hours=h)) == "leak_suspected":
                detected = h
                break
        rows.append({"link": ev["link"], "zone": ev["zone"], "investigated_zone": zone, "type": ev["kind"],
                     "start": ev["start"], "verdict_3h_before_start": pre,
                     "attributable": pre != "leak_suspected", "detected_after_h": detected})
        print(rows[-1], flush=True)

    starts = [datetime.fromisoformat(e["start"]) for e in leaks]
    all_leaks = leaks + gt["leaks_from_2018_still_active"]

    def growing_leak(zone: str, t: datetime) -> str | None:
        """A leak whose outflow is still rising at time t in the investigated balance zone
        (incipient leak before its peak, or any leak in its first 7 days). The weekly-lag forecast
        cannot absorb these, so a leak verdict there is not a false alarm."""
        zones = {"A": ("A", "B"), "C": ("C",)}[zone]
        for e in all_leaks:
            if e["zone"] not in zones:
                continue
            s, pk = datetime.fromisoformat(e["start"]), datetime.fromisoformat(e["peak"])
            end = datetime.fromisoformat(e["end"])
            if s <= t <= end and (t <= pk or t - s <= timedelta(days=7)):
                return e["link"]
        return None

    random.seed(1)
    quiet = []
    while len(quiet) < 40:
        t = datetime(2019, 1, 2) + timedelta(hours=random.randrange(0, 364 * 24))
        t = t.replace(minute=0)
        if any(timedelta(0) <= t - s <= timedelta(days=7) for s in starts):
            continue
        zone = random.choice(["A", "C"])
        v = investigate(zone, t)
        quiet.append({"zone": zone, "as_of": str(t), "verdict": v, "growing_leak": growing_leak(zone, t)})
        print(quiet[-1], flush=True)
    stable = [q for q in quiet if not q["growing_leak"]]
    growing = [q for q in quiet if q["growing_leak"]]
    fa = sum(q["verdict"] == "leak_suspected" for q in stable)

    def within(h, only_attributable=False):
        return sum(1 for r in rows if r["detected_after_h"] is not None and r["detected_after_h"] <= h
                   and (r["attributable"] or not only_attributable))

    clean = [r for r in rows if r["attributable"]]
    summary = {
        "protocol": "investigation at leak start + 3h steps up to 72h; first audited leak_suspected verdict",
        "leaks": len(rows), "detected_within_12h": within(12), "detected_within_24h": within(24),
        "detected_within_72h": within(72),
        "leaks_with_clean_baseline": len(clean),
        "clean_detected_within_12h": within(12, True), "clean_detected_within_24h": within(24, True),
        "clean_detected_within_72h": within(72, True),
        "clean_baseline_note": "a leak is 'clean' when the investigation 3 h before it started did not already say "
                               "leak_suspected (otherwise an older growing leak may explain the detection)",
        "old_model_reference": {"within_12h": 3, "within_24h": 6, "within_72h": 8},
        "random_investigations_without_new_leak": len(quiet),
        "of_which_stable": len(stable), "false_leak_verdicts_on_stable": fa,
        "stable_verdicts": {v: sum(1 for q in stable if q["verdict"] == v) for v in {q["verdict"] for q in stable}},
        "of_which_growing_incipient_leak": len(growing),
        "leak_verdicts_on_growing": sum(q["verdict"] == "leak_suspected" for q in growing),
        "note": "Simulated benchmark (BattLeDIM L-TOWN). Not field validation.",
    }
    out = {"summary": summary, "leaks": rows, "quiet": quiet, "run_at": datetime.now().isoformat(timespec="seconds")}
    (config.ROOT / "docs").mkdir(exist_ok=True)
    (config.ROOT / "docs" / "evaluation_results.json").write_text(json.dumps(out, indent=2, ensure_ascii=False))
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
