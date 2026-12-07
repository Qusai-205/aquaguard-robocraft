"""End-to-end check of the RUNNING system (start.bat / run_all.py first). Judges can run it.

Uses only the public HTTP APIs with the demo accounts from data/demo_credentials.txt (passwords
are read from that file and never printed). Exercises the offline backup demo (rule planner,
clearly labelled) so it needs no API key:

  1. services healthy
  2. suspected leak (A, 2019-01-17 06:00): tools, evidence ids, independent audit, draft waits
  3. inconclusive missing-sensor case (B has no flow meter, 2019-07-12 12:00): undetermined, no draft
  4. missing sensor data (injected dropout on flow meter p227): not called a leak
  5. human approval with edited actions -> receipt (outbox file on disk), replay refused (409)
  6. rejection -> receipt, nothing dispatched
  7. no login (401); forged token cannot decide (401); public demo: runs, cannot decide, isolated
  8. optional: --provider gemini runs case 2 with Gemini, fallback disabled (needs GEMINI_API_KEY in .env)

Writes docs/e2e_results.md with the values actually observed. Exit code 0 only if every check passed.
Run:  python scripts/smoke_e2e.py [--provider gemini]
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from aquaguard import config  # noqa: E402

A = config.AGENT_URL
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""), flush=True)
    return ok


def creds() -> dict:
    f = config.DATA_DIR / "demo_credentials.txt"
    if not f.exists():
        sys.exit("data/demo_credentials.txt not found: run setup.bat (or scripts/manage_operators.py init) first")
    out = {}
    for line in f.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(supervisor|operator)\s*/\s*(\S+)", line.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def login(user: str, pw: str) -> dict:
    r = requests.post(f"{A}/auth/login", json={"username": user, "password": pw}, timeout=10)
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['token']}"}


def investigate(h, goal, zone, as_of, mode="offline", allow_fallback=True, timeout=600) -> dict:
    r = requests.post(f"{A}/investigations", headers=h, timeout=15,
                      json={"goal": goal, "zone": zone, "as_of": as_of, "mode": mode, "allow_fallback": allow_fallback})
    r.raise_for_status()
    inv_id, t0 = r.json()["id"], time.time()
    while time.time() - t0 < timeout:
        inv = requests.get(f"{A}/investigations/{inv_id}", headers=h, timeout=15).json()
        if inv["status"] != "running":
            inv["_seconds"] = round(time.time() - t0, 1)
            return inv
        time.sleep(1)
    raise TimeoutError(inv_id)


def summary(inv) -> str:
    tools = [s for s in inv["steps"] if s["kind"] == "tool"]
    audits = [s["output"]["decision"] for s in inv["steps"] if s["kind"] == "audit"]
    return (f"{inv['id']} mode={inv['mode']} verdict={inv['verdict']} conf={inv['confidence']} audit={audits} "
            f"tools={len(tools)} evidence={[s['evidence_id'] for s in tools][:10]} {inv.get('_seconds')}s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", choices=["offline", "gemini"], default="offline")
    args = ap.parse_args()
    c = creds()
    # 1 health
    for name, url in (("agent", A), ("telemetry", config.TELEMETRY_URL), ("forecast", config.FORECAST_URL)):
        try:
            ok = requests.get(f"{url}/health", timeout=5).ok
        except requests.RequestException:
            ok = False
        check(f"service {name} healthy", ok, url)
    if not all(ok for _, ok, _ in RESULTS):
        return finish(args)
    sup, op = login("supervisor", c["supervisor"]), login("operator", c["operator"])
    check("no login -> 401", requests.post(f"{A}/investigations", json={"goal": "x"}, timeout=5).status_code == 401)

    # 2 suspected leak
    leak = investigate(op, "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", "2019-01-17 06:00")
    tools = [s for s in leak["steps"] if s["kind"] == "tool"]
    audits = [s["output"] for s in leak["steps"] if s["kind"] == "audit"]
    check("leak case: verdict leak_suspected", leak["verdict"] == "leak_suspected", summary(leak))
    check("leak case: every tool step has an evidence id", tools and all(s["evidence_id"] for s in tools))
    check("leak case: independent audit ran and approved", audits and audits[-1]["decision"].startswith("approve"))
    check("leak case: labelled as rule planner (not an AI model)", leak["mode"] == "offline"
          and {s["planner"] for s in tools} == {"rules"})
    check("leak case: draft waits for a human", leak["status"] == "awaiting_approval"
          and leak["work_orders"][0]["status"] == "pending_approval")

    # 3 inconclusive missing-sensor case
    b = investigate(op, "حقق في المنطقة B وحدد إن كانت تحتاج فحصاً", "B", "2019-07-12 12:00")
    check("zone B (no flow meter): undetermined, no work order", b["verdict"] == "undetermined" and not b["work_orders"],
          summary(b))

    # 3b pump-schedule suggestion (Phase One): constrained, never sent to the pump
    pp = requests.get(f"{config.FORECAST_URL}/pump_plan/C", params={"end": "2019-06-20 12:00", "hours": 24}, timeout=60).json()
    check("pump plan: suggestion only, tank kept in band under p90 demand",
          pp.get("suggestion_only") is True and pp.get("sent_to_pump") is False
          and (pp.get("constraints") or {}).get("service_kept_under_p90") is True, str(pp.get("constraints"))[:160])

    # 4 missing sensor data
    r = requests.post(f"{A}/faults", headers=sup, timeout=10,
                      json={"sensor": "p227", "kind": "dropout", "start": "2019-01-15 00:00", "end": "2019-01-17 06:00"})
    try:
        check("inject dropout on p227 (supervisor)", r.ok, r.text[:120])
        miss = investigate(op, "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", "2019-01-17 06:00")
        check("missing flow data: not called a leak", miss["verdict"] != "leak_suspected", summary(miss))
    finally:
        requests.delete(f"{A}/faults", headers=sup, timeout=10)

    # 5 approval with edits -> receipt
    wo = leak["work_orders"][0]["id"]
    d = requests.post(f"{A}/work_orders/{wo}/decision", headers=op, timeout=30,
                      json={"decision": "edit_and_approve", "note": "e2e", "priority": "P1",
                            "actions": ["مسح صوتي يبدأ قرب الحساس المذكور", "تسجيل النتيجة في النظام"]})
    check("approve (edited) -> 200", d.status_code == 200, d.text[:160])
    w = next(x for x in requests.get(f"{A}/work_orders", headers=op, timeout=10).json() if x["id"] == wo)
    f = (w.get("dispatch") or {}).get("outbox", {}).get("file")
    path = (ROOT / f) if f and not Path(f).is_absolute() else Path(f) if f else None
    check("receipt: status dispatched, decided by operator", w["status"] == "dispatched" and w["operator"] == "operator",
          f"decided_at={w.get('decided_at')}")
    check("receipt: work-order file written outside the chat", bool(path and path.exists()), str(f))
    check("replayed approval refused (409)", requests.post(f"{A}/work_orders/{wo}/decision", headers=op, timeout=10,
                                                         json={"decision": "approve"}).status_code == 409)

    # 6 rejection
    leak2 = investigate(op, "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", "2019-01-17 06:00")
    wo2 = leak2["work_orders"][0]["id"]
    rj = requests.post(f"{A}/work_orders/{wo2}/decision", headers=op, json={"decision": "reject", "note": "e2e"}, timeout=10)
    w2 = next(x for x in requests.get(f"{A}/work_orders", headers=op, timeout=10).json() if x["id"] == wo2)
    check("reject -> receipt, nothing dispatched", rj.ok and w2["status"] == "rejected" and not w2.get("dispatch"))

    # 7 tokens
    r = requests.post(f"{A}/work_orders/{wo2}/decision", headers={"Authorization": "Bearer forged"}, json={"decision": "approve"},
                      timeout=10)
    check("forged token cannot decide (401)", r.status_code == 401)

    # 7b public demo (no password): runs and sees its own investigation, cannot decide, isolated from operators
    # each run is its own visitor, so the per-visitor hourly limit (which this script also exercises) does not
    # carry over between runs; the header is accepted only from this machine
    vis = {"X-AquaGuard-Visitor": "smoke-" + datetime.now().strftime("%H%M%S%f")}
    dr = requests.post(f"{A}/auth/demo", headers=vis, timeout=10)
    if check("public demo session without password", dr.ok and dr.json().get("role") == "demo", dr.text[:80] if not dr.ok else ""):
        dh = {"Authorization": f"Bearer {dr.json()['token']}"} | vis
        dinv = investigate(dh, "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", "2019-01-17 06:00")
        dwo = (dinv.get("work_orders") or [{}])[0]
        check("demo run: tools + evidence + independent audit visible", dinv["id"].startswith("DEMO-")
              and any(s["kind"] == "audit" for s in dinv["steps"]) and all(s["evidence_id"] for s in dinv["steps"] if s["kind"] == "tool"),
              summary(dinv))
        check("demo draft is practice-only (demo_draft)", dwo.get("status") == "demo_draft", str(dwo.get("id")))
        check("demo cannot approve (403)", requests.post(f"{A}/work_orders/{dwo.get('id')}/decision", headers=dh, timeout=10,
                                                         json={"decision": "approve"}).status_code == 403)
        check("operator cannot approve a demo draft (403)", requests.post(f"{A}/work_orders/{dwo.get('id')}/decision", headers=op,
                                                                          timeout=10, json={"decision": "approve"}).status_code == 403)
        check("demo cannot touch lab rig / faults / audit log (403)",
              [requests.request(m, f"{A}{u}", headers=dh, timeout=10, json=j).status_code for m, u, j in
               (("POST", "/lab/command", {"command": "close_valve"}), ("DELETE", "/faults", None), ("GET", "/audit_log", None))]
              == [403, 403, 403])
        check("demo cannot read operator investigations (404)",
              requests.get(f"{A}/investigations/{leak['id']}", headers=dh, timeout=10).status_code == 404)
        ga = requests.post(f"{A}/auth/open_admin", headers=vis, timeout=10)
        if ga.status_code == 403:
            check("password-free supervisor refused (open admin OFF, default) (403)", True)
        else:
            gh_ = {"Authorization": f"Bearer {ga.json()['token']}"}
            check("password-free admin: supervisor session, audited",
                  ga.ok and ga.json()["role"] == "supervisor"
                  and any(e["event"] == "open_admin_session" for e in requests.get(f"{A}/audit_log", headers=gh_, timeout=10).json()))
        check("operators' queue excludes demo runs", dinv["id"] not in
              {i["id"] for i in requests.get(f"{A}/investigations?limit=200", headers=op, timeout=10).json()})

    # 8 optional Gemini
    if args.provider == "gemini":
        g = investigate(op, "حقق في المنطقة B وحدد إن كانت تحتاج فحصاً", "B", "2019-07-12 12:00", mode="gemini",
                        allow_fallback=False)
        planners = {s["planner"] for s in g["steps"] if s["kind"] == "tool"}
        check("Gemini (fallback disabled): finished, every tool step labelled gemini:<model>",
              g["status"] in ("closed", "awaiting_approval") and planners and all(p.startswith("gemini:") for p in planners),
              summary(g) + (f" cause={g.get('fallback_reason')}" if g.get("fallback_reason") else ""))
    return finish(args)


def finish(args) -> int:
    ok = all(p for _, p, _ in RESULTS)
    lines = ["# End-to-end check of the running system", "",
             f"Run {datetime.now():%Y-%m-%d %H:%M} with `python scripts/smoke_e2e.py --provider {args.provider}` "
             "against the live local services. Values below are what the system returned.", "",
             "| Check | Result | Observed |", "|---|---|---|"]
    lines += [f"| {n} | {'PASS' if p else 'FAIL'} | {d.replace('|', '/')} |" for n, p, d in RESULTS]
    lines += ["", f"**{sum(p for _, p, _ in RESULTS)} / {len(RESULTS)} passed.**"]
    (ROOT / "docs" / "e2e_results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n{sum(p for _, p, _ in RESULTS)}/{len(RESULTS)} passed -> docs/e2e_results.md")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
