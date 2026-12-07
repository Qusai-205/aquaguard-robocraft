"""Independent auditor - plain rules, no language model.

It does not trust the investigator's wording: it re-reads the stored tool outputs
that each claim cites and checks them against fixed thresholds. It can accept,
lower confidence, return the case to the investigator, or downgrade the verdict
to 'undetermined'.
"""
from __future__ import annotations

import re

VERDICTS = ("leak_suspected", "explained_by_demand", "sensor_fault", "undetermined")

# Thresholds (documented in docs/TECHNICAL.md).
LEAK_MIN_SHARE_ABOVE_P90 = 0.5
EXPLAINED_MAX_SHARE_ABOVE_P90 = 0.3
PRESSURE_LOCAL_DROP_M = -0.15       # strongest sensor drop beyond the zone median
ZONE_PRESSURE_DROP_M = -0.10        # zone-wide median drop, with at least half the sensors dropping
NIGHT_FLOW_MIN_Z = 2.0
LAB_PRESSURE_DROP_BAR = -0.05
_LEAK = r"(?:تسرب|تسريب|تسرّب|كسر)"
FORBIDDEN = re.compile(
    r"(realized|realised|achieved) saving|وفر متحقق|وفر محقق|تم توفير|سرقة مؤكدة"
    r"|confirm(?:s|ed)?\s+(?:a\s+|the\s+)?leak|leak\s+(?:is\s+)?confirmed|definite leak"
    rf"|{_LEAK}\s+(?:\S+\s+)?مؤكد|مؤكد(?:ة)?\s+(?:وجود\s+)?{_LEAK}|(?:تؤكد|يؤكد|أكدت|أكد|تأكيد|تأكد)\s+(?:شبه\s+)?(?:وجود\s+)?{_LEAK}",
    re.IGNORECASE)
# negated statements ("لا يمكن الجزم بوجود تسريب مؤكد", "cannot confirm a leak") are the opposite of an overclaim
_NEGATION = re.compile(r"(?:^|\s)(?:لا|لم|لن|ليس|ليست|غير|بدون|دون|عدم|يتعذر|يصعب|cannot|can't|not|no|unable to|without)"
                       r"(?:\s+\S+){0,4}\s*$", re.IGNORECASE)


def overclaim(text: str) -> str | None:
    """First overclaiming phrase in text that is not negated, else None."""
    for m in FORBIDDEN.finditer(text or ""):
        if not _NEGATION.search(text[max(0, m.start() - 40):m.start()]):
            return m.group(0)
    return None


# A suspected leak rests on SCADA/model evidence only, never on a field visit: its confidence is capped.
MAX_CONFIDENCE = {"leak_suspected": 0.85, "sensor_fault": 0.9, "explained_by_demand": 0.9, "undetermined": 0.6}


def _latest(evidence: dict, tool: str, zone: str | None = None) -> tuple[str, dict] | None:
    for eid in sorted(evidence, key=lambda e: int(e[1:]), reverse=True):
        ev = evidence[eid]
        if ev["tool"] == tool and not ev.get("error") and (zone is None or ev["input"].get("zone") == zone):
            return eid, ev["output"]
    return None


def audit(findings: dict, evidence: dict) -> dict:
    """findings: what the investigator submitted. evidence: {"E3": {"tool", "input", "output", "error"}}."""
    verdict = findings.get("verdict")
    zone = findings.get("zone")
    claims = findings.get("claims", [])
    issues: list[str] = []
    checks: list[dict] = []
    claim_results = []
    rule_conf = 1.0

    def check(name: str, passed: bool, detail: str, weight: float = 0.0) -> bool:
        nonlocal rule_conf
        checks.append({"rule": name, "passed": bool(passed), "detail": detail})
        if not passed:
            rule_conf -= weight
        return passed

    if verdict not in VERDICTS:
        return {"decision": "return_to_investigator", "approved": False, "verdict": verdict,
                "issues": [f"unknown verdict '{verdict}'"], "checks": [], "claims": [], "adjusted_confidence": 0.0}

    # R1 - every claim must cite stored evidence that exists and succeeded
    for c in claims:
        refs = c.get("evidence", [])
        missing = [r for r in refs if r not in evidence]
        failed = [r for r in refs if r in evidence and evidence[r].get("error")]
        ok = bool(refs) and not missing and not failed
        reason = "ok" if ok else ("no evidence cited" if not refs else f"missing {missing} failed {failed}")
        if overclaim(c.get("text", "")):
            ok, reason = False, "claim states a realized saving or a confirmed leak - not allowed without field/before-after data"
        claim_results.append({"text": c.get("text", ""), "accepted": ok, "reason": reason})
    rejected_claims = [c for c in claim_results if not c["accepted"]]
    check("R1 claims cite real evidence", not rejected_claims,
          f"{len(rejected_claims)} of {len(claims)} claims rejected", 0.25 * len(rejected_claims))
    free_text = " ".join([findings.get("summary", "") or "", findings.get("missing_evidence", "") or "",
                          *[str(x) for x in findings.get("excluded_explanations", []) or []]])
    if (bad := overclaim(free_text)):
        check("R1b no realized-saving / confirmed-leak wording", False,
              f"forbidden wording: '{bad}' - a leak is only suspected until a field visit", 0.3)

    quality = _latest(evidence, "check_sensor_quality", zone)
    balance = _latest(evidence, "compare_flow_balance", zone)
    pressure = _latest(evidence, "check_pressure_trend", zone)
    energy = _latest(evidence, "estimate_energy_loss", zone)

    # R2 - sensor quality must have been checked for the zone
    check("R2 sensor quality checked", quality is not None, "check_sensor_quality on this zone" if quality else
          "no quality check for this zone", 0.3)

    if verdict == "leak_suspected":
        q_ok = quality is not None and quality[1].get("flow_balance_inputs_ok", False)
        check("R3 flow-balance inputs are healthy", q_ok,
              "flow/level sensors ok" if q_ok else "flow or level sensor is bad/suspect - balance cannot be trusted", 0.5)
        b = balance[1] if balance else None
        b_avail = bool(b and b.get("available"))
        check("R4 flow balance computed", b_avail, "balance available" if b_avail else
              (b or {}).get("reason", "no flow balance evidence"), 0.5)
        if b_avail:
            low = b["unexplained_volume"]["low"]
            share = b["share_periods_above_p90"]
            # both: the excess must exceed the p90 band in total AND persist in most periods
            persistent = low > 0 and share >= LEAK_MIN_SHARE_ABOVE_P90
            check("R5 excess beyond normal variation", persistent,
                  f"volume low bound={low}, share above p90={share}", 0.4)
        indep = []
        if pressure and pressure[1].get("available"):
            p = pressure[1]
            if zone == "LAB":
                if p.get("median_delta", 0) <= LAB_PRESSURE_DROP_BAR:
                    indep.append(f"lab pressure drop {p['median_delta']} bar")
            else:
                local = p.get("strongest_local_drop", {}).get("beyond_zone_median_m", 0)
                if local <= PRESSURE_LOCAL_DROP_M:
                    indep.append(f"local pressure drop at {p['strongest_local_drop']['sensor']} ({local} m beyond zone median)")
                elif p.get("median_delta", 0) <= ZONE_PRESSURE_DROP_M and p.get("share_dropping", 0) >= 0.5:
                    # extra unexplained inflow raises head loss across the zone: pressure sensors confirm the
                    # flow meters physically (rules out a flow-meter error), even without a local hot spot
                    indep.append(f"zone-wide pressure drop {p['median_delta']} m on {p['share_dropping']:.0%} of sensors")
        if b_avail and b.get("night_flow", {}).get("available") and b["night_flow"]["z_score"] >= NIGHT_FLOW_MIN_Z:
            indep.append(f"night flow up {b['night_flow']['delta']} m3/h (z={b['night_flow']['z_score']})")
        if zone == "LAB" and b_avail and b["share_periods_above_p90"] >= 0.8:
            indep.append("both lab meters healthy and the in/out gap persists (direct segment balance)")
        check("R6 independent evidence beyond the forecast model", bool(indep),
              "; ".join(indep) if indep else "no pressure drop and no night-flow rise - only the model residual", 0.3)
        check("R7 energy estimated as a range", energy is not None,
              "energy range present" if energy else "leak suspected but no energy estimate", 0.15)
    elif verdict == "explained_by_demand":
        b = balance[1] if balance else None
        ok = bool(b and b.get("available") and b["share_periods_above_p90"] <= EXPLAINED_MAX_SHARE_ABOVE_P90
                  and b["unexplained_volume"]["low"] <= 0)
        check("R3 inflow inside forecast band", ok,
              f"share above p90={b.get('share_periods_above_p90') if b else None}" if b else "no balance evidence", 0.5)
    elif verdict == "sensor_fault":
        flagged_in = [(eid, ev["output"].get("bad", []) + ev["output"].get("suspect", []))
                      for eid, ev in evidence.items()
                      if ev["tool"] == "check_sensor_quality" and not ev.get("error") and ev["input"].get("zone") == zone
                      and (ev["output"].get("bad") or ev["output"].get("suspect"))]
        check("R3 a sensor is actually flagged", bool(flagged_in),
              "; ".join(f"{e}: {s}" for e, s in flagged_in) if flagged_in else "no quality check flags any sensor", 0.6)
    else:  # undetermined - always allowed, but must say what is missing
        check("R3 missing evidence stated", bool(findings.get("missing_evidence")),
              findings.get("missing_evidence") or "no statement of what is missing", 0.1)

    stated = float(findings.get("confidence", 0.5))
    adjusted = round(max(0.0, min(stated, rule_conf, MAX_CONFIDENCE.get(verdict, 1.0))), 2)
    failed = [c for c in checks if not c["passed"]]
    failed_rules = {c["rule"].split()[0] for c in failed}
    if not failed:
        decision = "approve"
    elif verdict == "leak_suspected" and failed_rules & {"R3", "R4", "R5", "R6"}:
        # unhealthy inputs, no persistent excess, or nothing beyond the model residual -> not a leak finding
        decision = "downgrade_to_undetermined"
    elif failed_rules & {"R1b"}:
        # overclaiming wording: the investigator must restate it as a suspicion
        decision = "return_to_investigator"
    elif verdict == "leak_suspected" and failed_rules & {"R1", "R2", "R7"}:
        # fixable by the investigator: cite evidence, check sensors, estimate energy
        decision = "return_to_investigator"
    elif verdict in ("explained_by_demand", "sensor_fault") and any(c["rule"].startswith("R3") for c in failed):
        decision = "return_to_investigator"
    elif adjusted < 0.4:
        decision = "return_to_investigator"
    else:
        decision = "approve_with_lower_confidence"
    issues = [f"{c['rule']}: {c['detail']}" for c in failed]
    if stated > MAX_CONFIDENCE.get(verdict, 1.0):
        issues.append(f"confidence capped at {MAX_CONFIDENCE[verdict]} for '{verdict}' (no field confirmation)")
    return {
        "decision": decision,
        "approved": decision in ("approve", "approve_with_lower_confidence"),
        "verdict": verdict if decision != "downgrade_to_undetermined" else "undetermined",
        "submitted_verdict": verdict,
        "stated_confidence": stated, "adjusted_confidence": adjusted,
        "checks": checks, "claims": claim_results, "issues": issues,
        # leak -> field inspection order; sensor fault -> sensor maintenance order; others -> alert only
        "may_draft_work_order": decision in ("approve", "approve_with_lower_confidence")
                                and verdict in ("leak_suspected", "sensor_fault"),
        "work_order_type": {"leak_suspected": "leak_inspection", "sensor_fault": "sensor_inspection"}.get(verdict),
    }
