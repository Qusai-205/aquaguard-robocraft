"""Real Claude trials: run several different goals with the LLM planner and fallback DISABLED,
then write docs/llm_trials.md (tool sequence, Claude's reason for each call, auditor decisions,
verdict, tokens) and docs/llm_trials.json.

Fallback is off on purpose: if the API fails, the trial is reported as failed, never silently
replaced by the rule planner. Each goal can be repeated to check that verdicts are stable.

Needs credentials (ANTHROPIC_API_KEY in .env, or `ant auth login`). Costs a few cents per goal.
Run:  python scripts/llm_trials.py            (8 goals)
      python scripts/llm_trials.py --repeat 2 (each goal twice, to check consistency)
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import config  # noqa: E402

GOALS = [
    ("leak, zone A", "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", "2019-01-17 06:00"),
    ("normal demand, zone A", "هل الارتفاع في استهلاك المنطقة A اليوم طبيعي أم يحتاج فحصاً؟", "A", "2019-01-10 12:00"),
    ("no flow meter, zone B", "حقق في المنطقة B وحدد إن كانت تحتاج فحصاً", "B", "2019-07-12 12:00"),
    ("which zone first", "أي منطقة يجب فحصها أولاً؟ رتب المناطق وحقق في الأعلى خطراً", None, "2019-04-05 06:00"),
    ("tank zone C", "تحقق من المنطقة C: هل هناك فاقد مرتبط بالخزان والمضخة؟", "C", "2019-06-20 06:00"),
    ("old leak still active", "المشغّل لاحظ ضغطاً منخفضاً في المنطقة A هذا الأسبوع. حقق وقرر", "A", "2019-09-10 06:00"),
    ("judge-style free text", "Investigate zone A for the last 24 hours and tell me if a crew is needed", None, "2019-03-01 06:00"),
    ("injected stuck sensor", "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", "2019-01-17 06:00"),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--only", type=int, nargs="*", help="indexes of GOALS to run")
    args = ap.parse_args()
    if not config.has_llm_credentials():
        sys.exit("No Claude credentials. Put ANTHROPIC_API_KEY in .env (or run `ant auth login`), then retry.")

    config.EVIDENCE_DB = Path(tempfile.gettempdir()) / f"aquaguard_llm_trials_{int(time.time())}.db"
    from fastapi.testclient import TestClient

    from aquaguard import agent, analytics, notify, store, tools
    from services import forecast_api, telemetry_api
    store.init()
    clients = {config.TELEMETRY_URL: TestClient(telemetry_api.app), config.FORECAST_URL: TestClient(forecast_api.app)}

    def tb_get(self, base, path, params=None):
        r = clients[base].get(path, params=params)
        if r.status_code >= 400:
            raise tools.ToolError(f"{r.status_code}: {r.json().get('detail')}")
        return r.json()
    tools.Toolbox._get = tb_get
    notify.send_operator_alert = lambda *a, **k: {"dashboard": {"sent": True}}

    results = []
    picks = args.only if args.only is not None else range(len(GOALS))
    for i in picks:
        name, goal, zone, as_of = GOALS[i]
        for rep in range(args.repeat):
            fault_id = None
            if name == "injected stuck sensor":
                con = analytics.connect()
                fault_id = con.execute("INSERT INTO fault_injections (sensor, kind, start, end, created_at) VALUES (?,?,?,?,?)",
                                       ("p227", "stuck", "2019-01-16 00:00", "2019-01-17 06:00", store.now())).lastrowid
                con.commit()
                con.close()
            t0 = time.time()
            inv_id = store.create_investigation(goal, zone, as_of, "llm", config.ANTHROPIC_MODEL, "llm_trials")
            try:
                agent.run_investigation(inv_id, goal, datetime.fromisoformat(as_of), zone, "llm", allow_fallback=False)
            finally:
                if fault_id:
                    con = analytics.connect()
                    con.execute("UPDATE fault_injections SET active=0 WHERE id=?", (fault_id,))
                    con.commit()
                    con.close()
            inv = store.get_investigation(inv_id)
            calls = [s for s in inv["steps"] if s["kind"] == "tool"]
            audits = [s["output"]["decision"] for s in inv["steps"] if s["kind"] == "audit"]
            results.append({
                "case": name, "goal": goal, "zone": zone, "as_of": as_of, "repeat": rep + 1,
                "status": inv["status"], "mode": inv["mode"], "model": inv["model"], "verdict": inv["verdict"],
                "confidence": inv["confidence"], "auditor_decisions": audits,
                "work_order": bool(inv["work_orders"]), "tokens_in": inv["tokens_in"], "tokens_out": inv["tokens_out"],
                "seconds": round(time.time() - t0, 1),
                "planners": sorted({s["planner"] for s in inv["steps"] if s["planner"]}),
                "tool_calls": [{"tool": s["tool"], "reason": s["reason"], "input": s["input"],
                                "error": (s["output"] or {}).get("error") if s["error"] else None} for s in calls],
                "error": next((s["reason"] for s in inv["steps"] if s["kind"] == "error"), None),
            })
            r = results[-1]
            print(f"[{name} #{rep + 1}] {r['status']} {r['verdict']} audits={audits} calls={len(calls)} "
                  f"tokens={r['tokens_in']}/{r['tokens_out']} {r['seconds']}s", flush=True)

    out = config.ROOT / "docs"
    (out / "llm_trials.json").write_text(json.dumps({"run_at": datetime.now().isoformat(timespec="seconds"),
                                                     "model": config.ANTHROPIC_MODEL, "results": results},
                                                    indent=2, ensure_ascii=False), encoding="utf-8")
    lines = ["# Claude trials (real API, fallback disabled)", "",
             f"Run {datetime.now():%Y-%m-%d %H:%M}, model `{config.ANTHROPIC_MODEL}` (escalation "
             f"`{config.ANTHROPIC_ESCALATION_MODEL}`). Generated by `scripts/llm_trials.py`; raw data in `llm_trials.json`.", "",
             "| # | Case | Status | Verdict | Auditor | Work order | Tool calls | Tokens in/out | s |",
             "|---|---|---|---|---|---|---|---|---|"]
    for k, r in enumerate(results, 1):
        lines.append(f"| {k} | {r['case']} (run {r['repeat']}) | {r['status']} | {r['verdict']} | "
                     f"{', '.join(r['auditor_decisions']) or '-'} | {'yes' if r['work_order'] else 'no'} | "
                     f"{len(r['tool_calls'])} | {r['tokens_in']}/{r['tokens_out']} | {r['seconds']} |")
    if args.repeat > 1:
        lines += ["", "## Consistency across repeats", ""]
        for name in dict.fromkeys(r["case"] for r in results):
            c = Counter(r["verdict"] for r in results if r["case"] == name)
            lines.append(f"- {name}: " + ", ".join(f"{v} x{n}" for v, n in c.items()))
    lines += ["", "## Tool sequence and Claude's stated reason for each call", ""]
    for k, r in enumerate(results, 1):
        lines += [f"### {k}. {r['case']} (run {r['repeat']}) - {r['goal']}", ""]
        if r["error"]:
            lines.append(f"> error: {r['error']}")
        for j, c in enumerate(r["tool_calls"], 1):
            lines.append(f"{j}. `{c['tool']}` - {c['reason'] or ''}" + (f"  (tool error: {c['error']})" if c["error"] else ""))
        lines.append("")
    (out / "llm_trials.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote docs/llm_trials.md and docs/llm_trials.json ({len(results)} runs)")


if __name__ == "__main__":
    main()
