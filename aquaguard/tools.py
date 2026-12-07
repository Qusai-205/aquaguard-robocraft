"""The investigator's toolbox.

Each tool is a real call: HTTP to the telemetry / forecast services, the local
energy calculation, the rule-based auditor, or an outbound notification.
Every call is written to the evidence log with an id (E1, E2, ...) that the
investigator must cite in its findings.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta

import requests

from . import auditor, config, energy, notify, store

TOOL_SPECS = [
    {"name": "list_zones",
     "description": "List the network zones, their sensors and whether a flow balance is possible. Use once at the start if unsure.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "list_alerts",
     "description": "Monitoring alerts (runs of hours where measured inflow exceeded the p90 forecast) for a zone, "
                    "ending at the investigation time. An alert is only a first signal, not a conclusion.",
     "input_schema": {"type": "object", "properties": {
         "zone": {"type": "string", "enum": ["A", "B", "C", "LAB"]},
         "hours_back": {"type": "number", "description": "Look-back window in hours (default 72; LAB default 0.5)"}},
         "required": ["zone"], "additionalProperties": False}},
    {"name": "read_telemetry",
     "description": "Raw readings for a zone with units, per-sensor summary and a resampled series. "
                    "Use to look at specific sensors, a neighbouring window, or another time range.",
     "input_schema": {"type": "object", "properties": {
         "zone": {"type": "string", "enum": ["A", "B", "C", "LAB"]},
         "hours": {"type": "number", "description": "Window length ending at `end` (default 24; LAB 0.25)"},
         "end": {"type": "string", "description": "Window end 'YYYY-MM-DD HH:MM'. Default = investigation time. Cannot be later."},
         "sensors": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of sensor ids"}},
         "required": ["zone"], "additionalProperties": False}},
    {"name": "check_sensor_quality",
     "description": "Quality score per sensor: missing values, frozen values, non-physical jumps, out-of-range readings. "
                    "Run this before trusting any reading.",
     "input_schema": {"type": "object", "properties": {
         "zone": {"type": "string", "enum": ["A", "B", "C", "LAB"]},
         "hours": {"type": "number"}, "end": {"type": "string"}},
         "required": ["zone"], "additionalProperties": False}},
    {"name": "get_forecast",
     "description": "Expected zone inflow (demand forecast) with p10/p50/p90 band, from the forecast model service.",
     "input_schema": {"type": "object", "properties": {
         "zone": {"type": "string", "enum": ["A", "C", "LAB"]},
         "hours": {"type": "number"}, "end": {"type": "string"}},
         "required": ["zone"], "additionalProperties": False}},
    {"name": "compare_flow_balance",
     "description": "Measured inflow vs expected demand: unexplained volume with low/high bounds, share of periods above "
                    "the p90 band, and (network zones) the minimum-night-flow comparison, which is independent of the model.",
     "input_schema": {"type": "object", "properties": {
         "zone": {"type": "string", "enum": ["A", "B", "C", "LAB"]},
         "hours": {"type": "number"}, "end": {"type": "string"}},
         "required": ["zone"], "additionalProperties": False}},
    {"name": "check_pressure_trend",
     "description": "Zone pressures in the window vs the same hours of previous days. Reports the zone-wide shift and the "
                    "strongest local drop (a hint of where to start a field inspection). Independent of the forecast model.",
     "input_schema": {"type": "object", "properties": {
         "zone": {"type": "string", "enum": ["A", "B", "C", "LAB"]},
         "hours": {"type": "number"}, "end": {"type": "string"},
         "exclude_sensors": {"type": "array", "items": {"type": "string"},
                             "description": "Sensors to leave out (e.g. ones flagged by the quality check)"}},
         "required": ["zone"], "additionalProperties": False}},
    {"name": "estimate_energy_loss",
     "description": "Energy (kWh) and CO2 (kg) associated with a lost-water volume, as a range. Pass the low/high "
                    "unexplained volume from compare_flow_balance. Never call the result a realized saving.",
     "input_schema": {"type": "object", "properties": {
         "zone": {"type": "string", "enum": ["A", "B", "C", "LAB"]},
         "volume_low": {"type": "number"}, "volume_high": {"type": "number"},
         "volume_units": {"type": "string", "enum": ["m3", "L"]}},
         "required": ["zone", "volume_low", "volume_high", "volume_units"], "additionalProperties": False}},
    {"name": "suggest_pump_schedule",
     "description": "Suggest a pump schedule for a tank-fed zone (zone C: PUMP_1 fills tank T1) for the next hours, "
                    "from the demand forecast, the tank level and the network's own control levels, checked against "
                    "high (p90) demand. SUGGESTION ONLY: it is never sent to the pump. Use when the goal asks about "
                    "pumping, the pump schedule or pumping energy.",
     "input_schema": {"type": "object", "properties": {
         "zone": {"type": "string", "enum": ["A", "B", "C"], "description": "Only C is pumped; A and B are gravity-fed"},
         "hours": {"type": "integer", "minimum": 6, "maximum": 48, "description": "Planning horizon, default 24"}},
         "required": ["zone"], "additionalProperties": False}},
    {"name": "rank_zones",
     "description": "Rank all zones for inspection on the same window by expected risk, size of the possible loss, "
                    "confidence in the data and inspection cost (km of pipe to survey). Use when the goal asks which "
                    "zone to inspect first.",
     "input_schema": {"type": "object", "properties": {"hours": {"type": "number"}, "end": {"type": "string"}},
                      "additionalProperties": False}},
    {"name": "submit_findings",
     "description": "Send your conclusion to the independent rule-based auditor. Every claim must cite evidence ids "
                    "(E1, E2, ...). The auditor may reject claims, lower confidence or downgrade the verdict. "
                    "You may gather more evidence and resubmit (max 3 submissions).",
     "input_schema": {"type": "object", "properties": {
         "zone": {"type": "string", "enum": ["A", "B", "C", "LAB"]},
         "verdict": {"type": "string", "enum": list(auditor.VERDICTS)},
         "confidence": {"type": "number", "description": "0..1"},
         "summary": {"type": "string", "description": "2-4 sentences for the operator, in Arabic"},
         "claims": {"type": "array", "items": {"type": "object", "properties": {
             "text": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}}},
             "required": ["text", "evidence"], "additionalProperties": False}},
         "missing_evidence": {"type": "string", "description": "What evidence is missing or contradictory (required for undetermined)"},
         "excluded_explanations": {"type": "array", "items": {"type": "string"},
                                   "description": "Explanations you ruled out and why"}},
         "required": ["zone", "verdict", "confidence", "summary", "claims"], "additionalProperties": False}},
    {"name": "send_alert",
     "description": "Notify the operator (dashboard, outbox file, and phone push if configured). Allowed only after "
                    "submit_findings. Does not change the network and does not dispatch anyone.",
     "input_schema": {"type": "object", "properties": {
         "severity": {"type": "string", "enum": ["high", "medium", "low", "info"]},
         "message": {"type": "string", "description": "Short Arabic message: status, confidence, what the operator should decide"}},
         "required": ["severity", "message"], "additionalProperties": False}},
    {"name": "draft_work_order",
     "description": "Draft an inspection work order. Allowed only when the auditor approved a leak_suspected or "
                    "sensor_fault verdict. The draft waits for operator approval; it is NOT sent by you.",
     "input_schema": {"type": "object", "properties": {
         "title": {"type": "string"},
         "priority": {"type": "string", "enum": ["P1", "P2", "P3"]},
         "location_hint": {"type": "string", "description": "Where to start, e.g. near the sensor with the strongest pressure drop"},
         "actions": {"type": "array", "items": {"type": "string"}},
         "justification": {"type": "string", "description": "Arabic, cites evidence ids"}},
         "required": ["title", "priority", "location_hint", "actions", "justification"], "additionalProperties": False}},
]

TOOL_NAMES = [t["name"] for t in TOOL_SPECS]


class ToolError(Exception):
    pass


class Toolbox:
    def __init__(self, inv_id: str, as_of: datetime | None, default_zone: str | None = None):
        self.inv_id = inv_id
        self.as_of = as_of            # None = live (LAB)
        self.default_zone = default_zone
        self.evidence: dict[str, dict] = {}
        self.audits: list[dict] = []
        self.alert_sent = False
        self.work_order_id: str | None = None
        self.planner = "rules"   # set by the planner driving this toolbox; recorded on every step
        self.http = requests.Session()

    # ----------------------------------------------------------------- helpers
    def _end(self, zone: str, end: str | None) -> datetime:
        if zone == "LAB":
            return datetime.now()
        if self.as_of is None:
            raise ToolError("no investigation time set for a network zone")
        if not end:
            return self.as_of
        try:
            e = datetime.fromisoformat(end.replace("T", " ")[:16])
        except ValueError as exc:
            raise ToolError(f"bad end time '{end}', use 'YYYY-MM-DD HH:MM'") from exc
        if e > self.as_of:
            raise ToolError(f"end {e} is after the investigation time {self.as_of}; future data is not available")
        return e

    def _window(self, zone: str, hours: float | None, end: str | None) -> dict:
        e = self._end(zone, end)
        h = float(hours) if hours else (0.25 if zone == "LAB" else 24.0)
        if h <= 0 or h > 24 * 31:
            raise ToolError("hours must be between 0 and 744")
        s = e - timedelta(hours=h)
        return {"start": s.strftime("%Y-%m-%d %H:%M:%S"), "end": e.strftime("%Y-%m-%d %H:%M:%S")}

    def _get(self, base: str, path: str, params: dict | None = None) -> dict:
        try:
            r = self.http.get(f"{base}{path}", params=params, timeout=60)
        except requests.RequestException as exc:
            raise ToolError(f"service unreachable ({base}): {exc.__class__.__name__}") from exc
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = r.text[:200]
            raise ToolError(f"{r.status_code}: {detail}")
        return r.json()

    # ----------------------------------------------------------------- dispatcher
    def run(self, name: str, args: dict, reason: str | None = None) -> dict:
        eid = f"E{len(self.evidence) + 1}"
        t0 = time.perf_counter()
        error = False
        try:
            if name not in TOOL_NAMES:
                raise ToolError(f"unknown tool {name}")
            out = getattr(self, f"t_{name}")(**(args or {}))
        except ToolError as exc:
            out, error = {"error": str(exc)}, True
        except TypeError as exc:
            out, error = {"error": f"bad arguments: {exc}"}, True
        except Exception as exc:  # never crash the investigation on a tool failure
            out, error = {"error": f"{exc.__class__.__name__}: {exc}"}, True
        ms = int((time.perf_counter() - t0) * 1000)
        self.evidence[eid] = {"tool": name, "input": args or {}, "output": out, "error": error}
        store.add_step(self.inv_id, "tool", tool=name, reason=reason, input=args, output=out, error=error, planner=self.planner,
                       evidence_id=eid, duration_ms=ms)
        return {"evidence_id": eid, **out} if isinstance(out, dict) else {"evidence_id": eid, "result": out}

    # ----------------------------------------------------------------- tools
    def t_list_zones(self) -> dict:
        return {"zones": self._get(config.TELEMETRY_URL, "/zones"),
                "investigation_time": str(self.as_of) if self.as_of else "live (LAB)"}

    def t_list_alerts(self, zone: str, hours_back: float | None = None) -> dict:
        w = self._window(zone, hours_back or (0.5 if zone == "LAB" else 72), None)
        return self._get(config.FORECAST_URL, f"/alerts/{zone}", w)

    def t_read_telemetry(self, zone: str, hours: float | None = None, end: str | None = None,
                         sensors: list[str] | None = None) -> dict:
        w = self._window(zone, hours, end)
        if sensors:
            w["sensors"] = ",".join(sensors)
        w["max_points"] = 36
        return self._get(config.TELEMETRY_URL, f"/telemetry/{zone}", w)

    def t_check_sensor_quality(self, zone: str, hours: float | None = None, end: str | None = None) -> dict:
        out = self._get(config.TELEMETRY_URL, f"/quality/{zone}", self._window(zone, hours, end))
        # keep the answer compact: full rows only for sensors with problems
        out["sensors"] = [s for s in out["sensors"] if s["status"] != "ok"] or "all sensors ok"
        return out

    def t_get_forecast(self, zone: str, hours: float | None = None, end: str | None = None) -> dict:
        out = self._get(config.FORECAST_URL, f"/forecast/{zone}", self._window(zone, hours, end))
        if "series" in out:  # thin the series for the language model
            s = out["series"]
            k = max(1, len(s["ts"]) // 12)
            out["series"] = {key: v[::k] for key, v in s.items()}
        return out

    def t_compare_flow_balance(self, zone: str, hours: float | None = None, end: str | None = None) -> dict:
        return self._get(config.FORECAST_URL, f"/balance/{zone}", self._window(zone, hours, end))

    def t_check_pressure_trend(self, zone: str, hours: float | None = None, end: str | None = None,
                               exclude_sensors: list[str] | None = None) -> dict:
        w = self._window(zone, hours, end)
        if exclude_sensors:
            w["exclude"] = ",".join(exclude_sensors)
        return self._get(config.TELEMETRY_URL, f"/pressure_trend/{zone}", w)

    def t_estimate_energy_loss(self, zone: str, volume_low: float, volume_high: float, volume_units: str) -> dict:
        try:
            return energy.estimate(zone, float(volume_low), float(volume_high), volume_units)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    def t_suggest_pump_schedule(self, zone: str = "C", hours: int = 24) -> dict:
        if zone == "LAB" or self.as_of is None:
            raise ToolError("pump scheduling is for the network zones at a set investigation time")
        return self._get(config.FORECAST_URL, f"/pump_plan/{zone}",
                         {"end": self.as_of.strftime("%Y-%m-%d %H:%M:%S"), "hours": int(hours)})

    def t_rank_zones(self, hours: float | None = None, end: str | None = None) -> dict:
        """Inspection priority from the Phase One criteria: expected risk, size of the possible loss, confidence in
        the data, and inspection cost (pipe length to survey, from the L-TOWN model). No prices are assumed."""
        rows = []
        zones = ["A", "B", "C"] if self.as_of else ["LAB"]
        try:
            lengths = self._get(config.TELEMETRY_URL, "/network", {}).get("zone_length_km", {})
        except ToolError:
            lengths = {}
        for z in zones:
            w = self._window(z, hours, end)
            row = {"zone": z}
            try:
                q = self._get(config.TELEMETRY_URL, f"/quality/{z}", w)
                row["quality"] = q["summary"]
                row["balance_inputs_ok"] = q["flow_balance_inputs_ok"]
                b = self._get(config.FORECAST_URL, f"/balance/{z}", w)
                if b.get("available"):
                    row["unexplained_volume"] = b["unexplained_volume"]
                    row["share_above_p90"] = b["share_periods_above_p90"]
                    row["night_flow_z"] = b.get("night_flow", {}).get("z_score")
                else:
                    row["balance"] = b.get("reason")
                p = self._get(config.TELEMETRY_URL, f"/pressure_trend/{z}", w)
                if p.get("available"):
                    row["strongest_local_drop_m"] = p.get("strongest_local_drop", {}).get("beyond_zone_median_m")
            except ToolError as exc:
                row["error"] = str(exc)
            vol = (row.get("unexplained_volume") or {}).get("point") or 0
            score = (max(0.0, row.get("share_above_p90", 0) or 0) * 0.5 + (0.3 if (row.get("night_flow_z") or 0) >= 2 else 0)
                     + (0.2 if (row.get("strongest_local_drop_m") or 0) <= -0.15 else 0))
            if not row.get("balance_inputs_ok", True):
                score *= 0.5
            row["risk_score"] = round(score, 2)
            row["excess_volume_point"] = vol
            # possible loss: upper end of the unexplained volume in the window (m3); 0 when it cannot be measured
            row["possible_loss_m3"] = round(max(0.0, (row.get("unexplained_volume") or {}).get("high") or 0), 1)
            # confidence in the data behind the score
            row["data_confidence"] = (0.3 if "unexplained_volume" not in row else 0.5 if not row.get("balance_inputs_ok", True)
                                      else 1.0)
            km = lengths.get(z)
            row["inspection_cost_km"] = km
            row["priority"] = round(score * row["data_confidence"] * row["possible_loss_m3"] / km, 1) if km else None
            rows.append(row)
        rows.sort(key=lambda r: (r["priority"] or 0, r["risk_score"], r["excess_volume_point"]), reverse=True)
        for i, r in enumerate(rows, 1):
            r["rank"] = i
        return {"ranking": rows,
                "basis": "priority = risk x data confidence x possible loss (m3, upper bound) / inspection cost (km of pipe to "
                         "survey, from the L-TOWN model) = expected unexplained m3 per km surveyed. risk = persistence above "
                         "p90 (50%) + night-flow rise (30%) + local pressure drop (20%), halved if flow sensors are unhealthy. "
                         "data confidence 1.0 healthy meters / 0.5 unhealthy / 0.3 no flow balance (pressure only). "
                         "Ties: risk, then excess volume. A zone without a flow balance ranks low because its loss cannot "
                         "be sized, not because it is safe: state that as missing evidence.",
                "criteria_source": "Phase One proposal: expected risk, size of possible damage, confidence, inspection cost"}

    def t_submit_findings(self, zone: str, verdict: str, confidence: float, summary: str, claims: list[dict],
                          missing_evidence: str | None = None, excluded_explanations: list[str] | None = None) -> dict:
        if len(self.audits) >= 3:
            raise ToolError("maximum of 3 submissions reached; send the alert with the last audit result")
        findings = {"zone": zone, "verdict": verdict, "confidence": confidence, "summary": summary, "claims": claims,
                    "missing_evidence": missing_evidence, "excluded_explanations": excluded_explanations or []}
        result = auditor.audit(findings, self.evidence)
        result["findings"] = findings
        self.audits.append(result)
        store.add_step(self.inv_id, "audit", tool="audit_evidence", input=findings, output=result, planner="auditor")
        store.update_investigation(self.inv_id, verdict=result["verdict"], confidence=result["adjusted_confidence"],
                                   summary=summary, zone=zone)
        return {k: v for k, v in result.items() if k != "findings"}

    def t_send_alert(self, severity: str, message: str) -> dict:
        if not self.audits:
            raise ToolError("submit_findings first: alerts carry the audited verdict")
        a = self.audits[-1]
        details = {"verdict": a["verdict"], "confidence": a["adjusted_confidence"], "auditor": a["decision"],
                   "zone": a["findings"]["zone"], "issues": a["issues"]}
        if store.investigation_scope(self.inv_id)[0] == "demo":
            # public demo: the alert is shown in the visitor's own session only, never sent to real channels
            off = {"sent": False, "reason": "public demo session: no external notifications"}
            channels = {"dashboard": {"sent": True}, "outbox": dict(off), "ntfy": dict(off), "telegram": dict(off)}
        else:
            channels = notify.send_operator_alert(self.inv_id, severity, message, details)
        store.add_alert(self.inv_id, severity, message, channels)
        self.alert_sent = True
        return {"sent": True, "channels": {k: v.get("sent") for k, v in channels.items()},
                "outbox_file": channels["outbox"].get("file")}

    def t_draft_work_order(self, title: str, priority: str, location_hint: str, actions: list[str],
                           justification: str) -> dict:
        if not self.audits:
            raise ToolError("no audited findings yet")
        a = self.audits[-1]
        if not a.get("may_draft_work_order"):
            raise ToolError(f"auditor did not approve a work order (decision={a['decision']}, verdict={a['verdict']}). "
                            "Escalate with send_alert instead.")
        if self.work_order_id:
            raise ToolError(f"work order {self.work_order_id} already drafted for this investigation")
        zone = a["findings"]["zone"]
        energy_ev = next((e["output"] for e in reversed(list(self.evidence.values()))
                          if e["tool"] == "estimate_energy_loss" and not e["error"]), None)
        body = {"location_hint": location_hint, "actions": actions, "justification": justification,
                "verdict": a["verdict"], "confidence": a["adjusted_confidence"], "auditor_decision": a["decision"],
                "auditor_issues": a["issues"], "energy": energy_ev, "summary": a["findings"]["summary"],
                "evidence_ids": sorted({r for c in a["findings"]["claims"] for r in c["evidence"]})}
        wo_id = store.create_work_order(self.inv_id, zone, a["work_order_type"], priority, title, body)
        self.work_order_id = wo_id
        status = (store.get_work_order(wo_id) or {}).get("status", "pending_approval")
        return {"work_order_id": wo_id, "status": status,
                "note": "Public demo draft: it can never be approved or dispatched." if status == "demo_draft"
                else "Waiting for the operator. Nothing has been sent to the field."}
