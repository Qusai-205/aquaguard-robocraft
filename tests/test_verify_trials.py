"""The live-validation checker must never pass a report that is not a genuine Gemini run."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import verify_gemini_trials as V  # noqa: E402


def good_run(**kw):
    r = {"case": "leak", "status": "awaiting_approval", "mode": "gemini", "model": "gemini-2.5-flash",
         "planners": ["auditor", "gemini:gemini-2.5-flash"], "verdict": "leak_suspected", "auditor_decisions": ["approve"],
         "work_order": True, "tokens_in": 9000, "tokens_out": 700,
         "tool_calls": [{"tool": "check_sensor_quality", "evidence_id": "E1", "error": None},
                        {"tool": "compare_flow_balance", "evidence_id": "E2", "error": None},
                        {"tool": "submit_findings", "evidence_id": "E3", "error": None}]}
    r.update(kw)
    return r


def test_genuine_run_passes():
    assert V.check_run(good_run()) == []


def test_fallback_or_mislabelled_runs_fail():
    assert V.check_run(good_run(mode="offline (fallback)"))
    assert V.check_run(good_run(planners=["auditor", "gemini:x", "rules"]))
    assert V.check_run(good_run(planners=["auditor", "claude:claude-haiku-5-5"]))
    assert V.check_run(good_run(model="claude-haiku-5-5"))


def test_too_few_tools_or_no_audit_fail():
    assert V.check_run(good_run(tool_calls=[{"tool": "submit_findings", "evidence_id": "E1", "error": None}]))
    assert V.check_run(good_run(auditor_decisions=[]))
    assert V.check_run(good_run(status="failed"))


def test_report_requires_live_check_and_one_pass(tmp_path):
    def run(rep):
        f = tmp_path / "r.json"
        f.write_text(json.dumps(rep), encoding="utf-8")
        return subprocess.run([sys.executable, str(ROOT / "scripts" / "verify_gemini_trials.py"), str(f)],
                              capture_output=True, text=True, encoding="utf-8").returncode
    base = {"run_at": "x", "provider": "Gemini", "models": ["gemini-2.5-flash"], "sdk": "google-genai",
            "fallback": "disabled", "connection_check": {"verified": True, "model": "gemini-2.5-flash"}}
    assert run({**base, "results": [good_run()]}) == 0
    assert run({**base, "connection_check": {"verified": False}, "results": [good_run()]}) == 1
    assert run({**base, "results": [good_run(status="not run (daily quota exhausted)")]}) == 1
    assert subprocess.run([sys.executable, str(ROOT / "scripts" / "verify_gemini_trials.py"), str(tmp_path / "missing.json")],
                          capture_output=True).returncode == 1
