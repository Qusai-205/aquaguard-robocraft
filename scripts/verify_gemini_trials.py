"""Check a real Gemini trials report (docs/gemini_trials.json) and print a Markdown summary.

Exit code 0 only if the live connection check passed and at least one investigation was planned
by Gemini end to end: the provider/model labels say Gemini, several tools really ran (with evidence
ids), the independent auditor ruled, and no rule-planner step appears. Runs that hit the free-tier
daily quota are reported as not run, never as passed. Reads the report only; needs no API key.

Run:  python scripts/verify_gemini_trials.py [path/to/gemini_trials.json] [--min-runs N]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FINAL_TOOLS = {"submit_findings", "send_alert", "draft_work_order"}


def check_run(r: dict) -> list[str]:
    problems = []
    if r["status"] not in ("closed", "awaiting_approval"):
        problems.append(f"status {r['status']}")
    if r["mode"] != "gemini":
        problems.append(f"mode {r['mode']} (expected gemini)")
    if not (r.get("model") or "").startswith("gemini"):
        problems.append(f"model {r.get('model')}")
    planners = set(r.get("planners") or [])
    if not any(p.startswith("gemini:") for p in planners):
        problems.append("no step labelled gemini:<model>")
    if "rules" in planners:
        problems.append("rule-planner steps present (fallback must be disabled)")
    evidence_calls = [c for c in r["tool_calls"] if c["tool"] not in FINAL_TOOLS and not c.get("error") and c.get("evidence_id")]
    if len(evidence_calls) < 2:
        problems.append(f"only {len(evidence_calls)} successful evidence-gathering tool calls")
    if not r.get("auditor_decisions"):
        problems.append("no independent audit")
    if not r.get("tokens_in"):
        problems.append("no token usage recorded")
    if r.get("work_order") and r["status"] != "awaiting_approval":
        problems.append("work order not waiting for human approval")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("report", nargs="?", default=str(ROOT / "docs" / "gemini_trials.json"))
    ap.add_argument("--min-runs", type=int, default=1)
    a = ap.parse_args()
    p = Path(a.report)
    if not p.exists():
        print("## Gemini live validation: NOT VERIFIED\n\nNo trials report was produced (connection check failed or the run "
              "was aborted). See the step log for the cause.")
        return 1
    rep = json.loads(p.read_text(encoding="utf-8"))
    chk = rep.get("connection_check") or {}
    out = [f"## Gemini live validation ({rep.get('run_at')})", "",
           f"- Provider: **{rep.get('provider')}** · models: `{', '.join(rep.get('models') or []) or '-'}` · SDK: {rep.get('sdk')}",
           f"- Live connection check: **{'passed' if chk.get('verified') else 'FAILED'}** (model `{chk.get('model')}`)",
           f"- Fallback: {rep.get('fallback')}", "",
           "| # | Case | Status | Verdict | Auditor | Evidence calls | Tokens in/out | Check |",
           "|---|---|---|---|---|---|---|---|"]
    passed = not_run = 0
    failures = []
    for i, r in enumerate(rep["results"], 1):
        if str(r["status"]).startswith("not run"):
            not_run += 1
            out.append(f"| {i} | {r['case']} | {r['status']} | - | - | - | - | not run |")
            continue
        probs = check_run(r)
        n_ev = len([c for c in r["tool_calls"] if c["tool"] not in FINAL_TOOLS and not c.get("error")])
        out.append(f"| {i} | {r['case']} | {r['status']} | {r['verdict']} | {', '.join(r['auditor_decisions']) or '-'} | "
                   f"{n_ev} | {r['tokens_in']}/{r['tokens_out']} | {'✅' if not probs else '❌ ' + '; '.join(probs)} |")
        if probs:
            failures.append((r["case"], probs, r.get("fallback_reason") or r.get("error")))
        else:
            passed += 1
    out += ["", f"**{passed} passed, {len(failures)} failed, {not_run} not run (quota).**"]
    for case, probs, why in failures:
        out.append(f"- {case}: {'; '.join(probs)}" + (f" — cause: {why}" if why else ""))
    ok = bool(chk.get("verified")) and passed >= a.min_runs
    out += ["", "Result: " + ("**VERIFIED** for the passed runs above." if ok else "**NOT VERIFIED**.")]
    print("\n".join(out))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
