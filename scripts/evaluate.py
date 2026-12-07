"""Evaluate the investigation pipeline on BattLeDIM 2019 (simulated benchmark, not field validation).

Detection (same protocol as the old-model figure in the proposal: 3/19 within 12 h, 6/19 within 24 h,
8/19 within 72 h): for each of the 19 leaks that start in 2019, run a full investigation at start+3h,
+6h, ... +72h and record the first time the AUDITED verdict is 'leak_suspected'.

Three views are reported separately, never mixed:
  raw    : all 19 leaks.
  clean  : only leaks where the same zone was NOT already 'leak_suspected' 3 h and 12 h before the leak
           began. Otherwise an older leak may be what the system is reacting to (prior-alert contamination).
  contaminated : the excluded leaks, listed with the pre-start verdicts.

False alerts: a regular scan, one investigation every 2 days at 06:00 for zones A and C over 2019.
Each scan window is classified from the ground truth:
  stable  : no leak started in the zone in the previous 7 days and no leak is still growing
  growing : some leak in the zone is still growing (incipient before its peak, or in its first 7 days)
  A 'leak_suspected' verdict on a stable window is counted as a false alert.
95 % Wilson intervals are given for every proportion, because the counts are small.

Leakage controls:
  - the forecast model is trained on 2018 only (scripts/train_forecast.py);
  - ground truth is read only by this script, never by the tools or the agent;
  - every tool refuses data after the investigation time.
  Known limitation: the auditor and rule-planner thresholds were chosen while looking at 2019
  windows, so 2019 is not a fully held-out test set. This is stated in the results file.

It runs the real services in-process (FastAPI TestClient) with the offline rule planner, so the
result is reproducible and costs nothing.   Run:  python scripts/evaluate.py   (about 20-40 minutes)
"""
from __future__ import annotations

import json
import math
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import config  # noqa: E402

config.EVIDENCE_DB = Path(tempfile.gettempdir()) / "aquaguard_eval.db"   # keep the real evidence log clean
if config.EVIDENCE_DB.exists():
    config.EVIDENCE_DB.unlink()

from fastapi.testclient import TestClient  # noqa: E402

from aquaguard import agent, analytics, notify, store, tools  # noqa: E402
from services import forecast_api, telemetry_api  # noqa: E402

store.init()
CLIENTS = {config.TELEMETRY_URL: TestClient(telemetry_api.app), config.FORECAST_URL: TestClient(forecast_api.app)}
notify.send_operator_alert = lambda *a, **k: {"dashboard": {"sent": True}, "outbox": {"sent": False, "file": None}}
STEPS = list(range(3, 73, 3))


class InProcessToolbox(tools.Toolbox):
    def _get(self, base, path, params=None):
        r = CLIENTS[base].get(path, params=params)
        if r.status_code >= 400:
            raise tools.ToolError(f"{r.status_code}: {r.json().get('detail')}")
        return r.json()


TIMINGS: list[float] = []
AUDITABLE: list[bool] = []


def investigate(zone: str, as_of: datetime, goal: str | None = None) -> str:
    inv = store.create_investigation(f"eval {zone}", zone, str(as_of), "offline", None)
    tb = InProcessToolbox(inv, as_of, zone)
    t = time.perf_counter()
    agent.RulePlanner(inv, tb, goal or f"حقق في تنبيهات المنطقة {zone}").run()
    TIMINGS.append(time.perf_counter() - t)
    # auditable = an independent audit ran and every claim of the final submission cites stored, successful evidence
    last = tb.audits[-1] if tb.audits else None
    AUDITABLE.append(bool(last) and all(c.get("accepted") for c in last.get("claims", [])) and bool(last.get("claims")))
    return last["verdict"] if last else "none"


def pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * (len(xs) - 1) + 0.5))], 2)


def wilson(k: int, n: int) -> list[float] | None:
    if n == 0:
        return None
    z, p = 1.96, k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(max(0.0, c - h), 3), round(min(1.0, c + h), 3)]


def prop(k: int, n: int) -> dict:
    return {"count": k, "of": n, "rate": round(k / n, 3) if n else None, "ci95": wilson(k, n)}


def main() -> None:
    t0 = time.time()
    if analytics.connect().execute("SELECT COUNT(*) FROM fault_injections WHERE active=1").fetchone()[0]:
        sys.exit("Active fault injections found - clear them (dashboard or DELETE /faults) before evaluating.")
    gt = json.loads(config.GROUND_TRUTH_FILE.read_text())
    leaks = gt["leaks_2019_new"]
    all_leaks = leaks + gt["leaks_from_2018_still_active"]
    balance_zones = {"A": ("A", "B"), "C": ("C",)}    # Area B has no meter: its inflow is inside A's balance

    # ---------------------------------------------------------------- detection
    rows = []
    for ev in leaks:
        zone = "C" if ev["zone"] == "C" else "A"
        start = datetime.fromisoformat(ev["start"])
        pre = {"minus_3h": investigate(zone, start - timedelta(hours=3)),
               "minus_12h": investigate(zone, start - timedelta(hours=12))}
        detected = None
        for h in STEPS:
            if investigate(zone, start + timedelta(hours=h)) == "leak_suspected":
                detected = h
                break
        rows.append({"link": ev["link"], "zone": ev["zone"], "investigated_zone": zone, "type": ev["kind"],
                     "start": ev["start"], "pre_start_verdicts": pre,
                     "clean_baseline": "leak_suspected" not in pre.values(), "detected_after_h": detected})
        print(rows[-1], flush=True)

    def within(rs, h):
        return sum(1 for r in rs if r["detected_after_h"] is not None and r["detected_after_h"] <= h)

    clean = [r for r in rows if r["clean_baseline"]]
    contaminated = [r for r in rows if not r["clean_baseline"]]

    # ---------------------------------------------------------------- regular scan (false alerts)
    def state(zone: str, t: datetime) -> tuple[str, str | None]:
        for e in all_leaks:
            if e["zone"] not in balance_zones[zone]:
                continue
            s, pk, end = (datetime.fromisoformat(e[k]) for k in ("start", "peak", "end"))
            if s <= t <= end and (t <= pk or t - s <= timedelta(days=7)):
                return "growing", e["link"]
        return "stable", None

    scan = []
    t = datetime(2019, 1, 2, 6, 0)
    while t <= datetime(2019, 12, 30, 6, 0):
        for zone in ("A", "C"):
            cls, link = state(zone, t)
            scan.append({"zone": zone, "as_of": str(t), "window": cls, "growing_leak": link, "verdict": investigate(zone, t)})
        print(t.date(), scan[-2]["verdict"], scan[-1]["verdict"], flush=True)
        t += timedelta(days=2)

    # ---------------------------------------------------------------- zone ranking (Phase One indicator)
    ranking = []
    for ev in leaks:
        at = datetime.fromisoformat(ev["start"]) + timedelta(hours=24)
        tb = InProcessToolbox("RANK", at)
        order = [r["zone"] for r in tb.t_rank_zones()["ranking"]]
        balance = "C" if ev["zone"] == "C" else "A"      # B's inflow is measured inside A's balance
        ranking.append({"link": ev["link"], "true_zone": ev["zone"], "at": str(at), "order": order,
                        "rank_true_zone": order.index(ev["zone"]) + 1, "rank_balance_zone": order.index(balance) + 1})

    # ---------------------------------------------------------------- the four reference cases (Phase One indicator)
    four = [("leak", "A", datetime(2019, 1, 17, 6), "leak_suspected"),
            ("explained by demand", "A", datetime(2019, 1, 10, 12), "explained_by_demand"),
            ("no flow meter", "B", datetime(2019, 7, 12, 12), "undetermined")]
    four_cases = [{"case": c, "zone": z, "as_of": str(t), "expected": e, "verdict": investigate(z, t)} for c, z, t, e in four]

    stable = [s for s in scan if s["window"] == "stable"]
    growing = [s for s in scan if s["window"] == "growing"]
    leak_calls = [s for s in scan if s["verdict"] == "leak_suspected"]
    per_zone = {}
    for z in ("A", "C"):
        st_z = [s for s in stable if s["zone"] == z]
        per_zone[z] = {"stable_windows": len(st_z),
                       "false_leak_verdicts": prop(sum(s["verdict"] == "leak_suspected" for s in st_z), len(st_z))}

    summary = {
        "benchmark": "BattLeDIM 2019 (L-TOWN, simulated). Not field validation.",
        "planner": "offline rule planner (deterministic). Claude-mode runs are reported separately in docs/llm_trials.md.",
        "detection_protocol": "investigations at leak start + 3 h steps up to 72 h; first audited leak_suspected verdict",
        "old_model_reference_raw": {"within_12h": 3, "within_24h": 6, "within_72h": 8, "of": 19},
        "detection_raw": {f"within_{h}h": prop(within(rows, h), len(rows)) for h in (12, 24, 72)},
        "detection_clean_baseline": {f"within_{h}h": prop(within(clean, h), len(clean)) for h in (12, 24, 72)},
        "contaminated_leaks": [{"link": r["link"], "pre_start": r["pre_start_verdicts"], "detected_after_h": r["detected_after_h"]}
                               for r in contaminated],
        "clean_baseline_rule": "the same zone was not already leak_suspected 3 h and 12 h before the leak started",
        "scan": {"design": "one investigation every 2 days at 06:00, zones A and C, 2019-01-02..2019-12-30",
                 "investigations": len(scan), "stable_windows": len(stable), "growing_leak_windows": len(growing),
                 "false_leak_verdicts_on_stable": prop(sum(s["verdict"] == "leak_suspected" for s in stable), len(stable)),
                 "per_zone": per_zone,
                 "verdicts_on_stable": {v: sum(1 for s in stable if s["verdict"] == v) for v in sorted({s["verdict"] for s in stable})},
                 "leak_verdicts_on_growing": prop(sum(s["verdict"] == "leak_suspected" for s in growing), len(growing)),
                 "leak_verdicts_total": len(leak_calls),
                 "share_of_leak_verdicts_during_growing_leak": prop(sum(s["window"] == "growing" for s in leak_calls),
                                                                    len(leak_calls))},
        "phase_one_indicators": {
            "investigation_time_s": {"median": pct(TIMINGS, 0.5), "p90": pct(TIMINGS, 0.9), "n": len(TIMINGS),
                                     "note": "machine time of the offline rule planner for alert -> audited verdict; "
                                             "Gemini runs take about 50-140 s (docs/gemini_trials_run*.md). No manual "
                                             "baseline was timed."},
            "false_alerts_per_week": {
                "value": round(sum(s["verdict"] == "leak_suspected" for s in stable) / (364 / 7), 3),
                "basis": "false leak verdicts on stable windows / 52 weeks of 2019, zones A and C, one check every 2 days "
                         "(a continuous monitor checks more often, so this is a lower bound)"},
            "zone_ranking": {
                "true_zone_ranked_first": prop(sum(r["rank_true_zone"] == 1 for r in ranking), len(ranking)),
                "balance_zone_ranked_first": prop(sum(r["rank_balance_zone"] == 1 for r in ranking), len(ranking)),
                "mean_rank_true_zone": round(sum(r["rank_true_zone"] for r in ranking) / len(ranking), 2),
                "basis": "rank_zones 24 h after each 2019 leak start; B has no flow meter, so its leaks can only be sized "
                         "through A's balance (balance zone)"},
            "four_cases_agree": prop(sum(c["verdict"] == c["expected"] for c in four_cases), len(four_cases)),
            "auditable_decisions": prop(sum(AUDITABLE), len(AUDITABLE)),
            "auditable_basis": "share of evaluation investigations whose final submission passed through the independent "
                               "auditor with every claim citing stored, successful evidence (operator decisions are "
                               "checked separately by scripts/smoke_e2e.py)"},
        "leakage_controls": ["forecast trained on 2018 only", "ground truth read only by this script",
                             "tools refuse data after the investigation time"],
        "known_limitations": ["auditor / rule thresholds were tuned while inspecting 2019 windows: not a fully held-out test",
                              "zone B has no flow meter; its leaks are evaluated through zone A's balance",
                              "a 'growing leak' window can contain a real but old leak, so leak verdicts there are not "
                              "counted as false alerts; they are reported separately"],
        "runtime_minutes": round((time.time() - t0) / 60, 1),
    }
    out = {"summary": summary, "leaks": rows, "scan": scan, "ranking": ranking, "four_cases": four_cases, "run_at": datetime.now().isoformat(timespec="seconds")}
    (config.ROOT / "docs").mkdir(exist_ok=True)
    (config.ROOT / "docs" / "evaluation_results.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
