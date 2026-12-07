"""Investigation agent.

Two planners drive the same toolbox:
  * LLMInvestigator - Claude decides, turn by turn, which tool to call next (dynamic planning).
  * RulePlanner     - deterministic fallback used when no API credentials / no internet. It still
                      branches on what each tool returns, and every run is labelled 'offline'.
Neither planner can change the network: the strongest thing either can do is draft a work order
that waits for a human.
"""
from __future__ import annotations

import json
import re
import traceback
from datetime import datetime, timedelta

from . import config, store
from .tools import TOOL_SPECS, Toolbox

SYSTEM_PROMPT = """You are the AquaGuard investigation agent for a water utility. An operator gives you a goal such as
"investigate the alerts in zone A and decide whether a maintenance crew should be sent". You plan the investigation yourself:
choose each tool from what the previous results showed, and stop when the evidence is enough or clearly insufficient.

How to reason
- A monitoring alert or a forecast residual is only a first signal. The old detection model has weak historical accuracy,
  so a leak needs independent evidence: a local pressure drop and/or a rise in minimum night flow, on healthy sensors.
- Check sensor quality before trusting readings. If a flow or level sensor is bad, do not build on it: look at another
  window or neighbouring sensors; if it stays bad, the finding is a sensor fault and the right action is a sensor inspection.
- If the inflow is inside the forecast band, the rise is explained by demand: close without a leak alarm.
- If the evidence conflicts (e.g. a large flow excess but pressures do not support it), the verdict is "undetermined":
  say what is missing and do not recommend an inspection.
- If the evidence is consistent (persistent excess beyond the band + independent evidence + healthy sensors), estimate the
  associated energy with estimate_energy_loss using the low/high unexplained volume, then submit.
- Zone B has no flow meter: you can only check pressure there; never claim a measured volume for B.
- When the goal asks which zone to inspect first, use rank_zones, then investigate the top zone.
- When the goal asks about pumping or the pump schedule, call suggest_pump_schedule (zone C is the only pumped zone).
  Present it as a suggestion for the operator, never as an action taken; the cost difference is in relative units under
  a declared synthetic tariff and is not a realized saving. Before recommending to pump more, check the zone for losses.

Rules
- Every claim in submit_findings must cite the evidence ids (E1, E2, ...) returned by the tools.
- Energy is always a range and an estimate. Never write "realized saving", "confirmed leak" or "theft".
- The auditor is independent. If it rejects or downgrades, you may gather the missing evidence and resubmit, or accept its verdict.
- After the audit: always call send_alert. Call draft_work_order only when the auditor allows it.
- You never operate pumps or valves, never cut water, never send a work order yourself: the operator approves.
- Each tool call has a `reason` field: one short Arabic sentence saying why you call it now, based on what you saw.
- Write operator-facing text (summary, alert, work order) in Arabic. Keep your final message to 3-5 lines in Arabic.
- Investigation time is fixed: you cannot read data after it."""


def _tools_with_reason() -> list[dict]:
    out = []
    for t in TOOL_SPECS:
        t = json.loads(json.dumps(t))
        t["input_schema"]["properties"]["reason"] = {"type": "string", "description": "Why this call, now (one Arabic sentence)"}
        t["input_schema"].setdefault("required", []).append("reason")
        out.append(t)
    return out


def parse_zone(goal: str) -> str | None:
    g = goal.upper()
    if "LAB" in g or "مختبر" in goal or "المختبر" in goal or "المنصة" in goal:
        return "LAB"
    m = re.search(r"(?:ZONE|AREA|المنطقة|منطقة)\s*([ABC])\b", g) or re.search(r"\b([ABC])\b", g)
    return m.group(1) if m else None


def wants_pump_schedule(goal: str) -> bool:
    return bool(re.search(r"(ضخ|مضخ|جدول التشغيل|pump|pumping)", goal, re.IGNORECASE))


def wants_ranking(goal: str) -> bool:
    return bool(re.search(r"(أي منطقة|اي منطقة|أولا|أولاً|اولا|رتب|ترتيب|which zone|rank|prioriti)", goal, re.IGNORECASE))


# =============================================================================== LLM planner
class LLMInvestigator:
    def __init__(self, inv_id: str, tb: Toolbox, goal: str):
        import anthropic  # imported here so the offline mode works without the package configured
        self.anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.inv_id, self.tb, self.goal = inv_id, tb, goal
        self.model = config.ANTHROPIC_MODEL
        self.tools = _tools_with_reason()
        self.tb.planner = f"claude:{self.model}"

    def _context(self) -> str:
        t = f"Investigation time (data cut-off): {self.tb.as_of:%Y-%m-%d %H:%M}" if self.tb.as_of else \
            "Live investigation of the lab rig (zone LAB); time = now"
        z = f"\nZone named by the operator: {self.tb.default_zone}" if self.tb.default_zone else ""
        return f"Operator goal: {self.goal}\n{t}{z}\nZones: A (main, metered), B (behind PRV-3, pressure only), C (tank T1 + pump), LAB (ESP32 rig)."

    def run(self) -> str:
        messages = [{"role": "user", "content": self._context()}]
        nudged = False
        rejections = 0
        for _turn in range(config.MAX_AGENT_STEPS):
            resp = self.client.messages.create(
                model=self.model, max_tokens=8000,
                system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                tools=self.tools, messages=messages,
            )
            u = resp.usage
            store.add_tokens(self.inv_id, u.input_tokens + (u.cache_read_input_tokens or 0), u.output_tokens)
            texts = [b.text for b in resp.content if b.type == "text" and b.text.strip()]
            for t in texts:
                store.add_step(self.inv_id, "thought", reason=t[:2000], planner=self.tb.planner)
            if resp.stop_reason == "refusal":
                store.add_step(self.inv_id, "error", reason="model refused the request", planner=self.tb.planner)
                return "refusal"
            messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason == "pause_turn":
                continue
            calls = [b for b in resp.content if b.type == "tool_use"]
            if not calls:
                if resp.stop_reason == "max_tokens":
                    messages.append({"role": "user", "content": "Continue."})
                    continue
                # Model ended. Make sure the mandatory steps happened once.
                if not nudged and (not self.tb.audits or not self.tb.alert_sent):
                    nudged = True
                    missing = "submit_findings and then send_alert" if not self.tb.audits else "send_alert"
                    messages.append({"role": "user", "content": f"Before finishing you must call {missing}."})
                    continue
                return "\n".join(texts) or "done"
            results = []
            for c in calls:
                args = dict(c.input or {})
                reason = args.pop("reason", None)
                out = self.tb.run(c.name, args, reason)
                if c.name == "submit_findings" and out.get("decision") in ("return_to_investigator",
                                                                           "downgrade_to_undetermined"):
                    rejections += 1
                results.append({"type": "tool_result", "tool_use_id": c.id,
                                "content": json.dumps(out, ensure_ascii=False, default=str)[:12000],
                                "is_error": "error" in out})
            messages.append({"role": "user", "content": results})
            if rejections >= 2 and self.model != config.ANTHROPIC_ESCALATION_MODEL:
                self.model = config.ANTHROPIC_ESCALATION_MODEL
                self.tb.planner = f"claude:{self.model}"
                store.add_step(self.inv_id, "note", reason=f"escalated to {self.model} after two auditor rejections",
                               planner="system")
                store.update_investigation(self.inv_id, model=self.model)
        store.add_step(self.inv_id, "error", reason="step limit reached", planner="system")
        return "step limit reached"


# =============================================================================== rule planner (offline)
class RulePlanner:
    """Deterministic fallback. Branches on tool outputs exactly like the decision table in the proposal."""

    def __init__(self, inv_id: str, tb: Toolbox, goal: str):
        self.inv_id, self.tb, self.goal = inv_id, tb, goal
        self.tb.planner = "rules"

    def call(self, name, reason, **args):
        return self.tb.run(name, args, reason)

    def run(self) -> str:
        zone = self.tb.default_zone or parse_zone(self.goal)
        if self.tb.as_of is not None and wants_pump_schedule(self.goal):
            pz = zone if zone in ("A", "B", "C") else "C"
            ps = self.call("suggest_pump_schedule", "الهدف يسأل عن الضخ؛ أقترح جدولاً مقيّداً بمستوى الخزان والطلب المتوقع "
                                                    "(اقتراح فقط، لا يُرسل للمضخة)", zone=pz, hours=24)
            if ps.get("available"):
                d = ps["difference_vs_current_control"]
                store.add_step(self.inv_id, "note", planner="rules",
                               reason=f"اقتراح ضخ للمنطقة {pz}: أدنى مستوى متوقع عند الطلب العالي "
                                      f"{ps['constraints']['min_level_p90_demand_m']} م (الحد {ps['constraints']['level_min_m']} م)، "
                                      f"الفرق عن التحكم الحالي {d['relative_cost_units']} وحدة سعر نسبية. "
                                      "قبل أي توصية بالضخ أتحقق من عدم وجود فاقد في المنطقة.")
            zone = zone or pz
        if zone is None or wants_ranking(self.goal):
            r = self.call("rank_zones", "الهدف لا يحدد منطقة واحدة أو يطلب الأولوية، فأقارن المناطق أولاً")
            if "ranking" in r:
                zone = r["ranking"][0]["zone"]
                store.add_step(self.inv_id, "note", planner="rules", reason=f"المنطقة الأعلى خطراً: {zone}، سأحقق فيها")
            zone = zone or ("LAB" if self.tb.as_of is None else "A")
        lab = zone == "LAB"
        hours = 0.25 if lab else 24.0

        al = self.call("list_alerts", "أبدأ بتنبيهات المراقبة لهذه المنطقة لتحديد نافذة التحقيق", zone=zone)
        alerts = al.get("alerts") or []
        if alerts and not lab:
            first = datetime.fromisoformat(alerts[-1]["start"])
            hours = max(12.0, min(72.0, (self.tb.as_of - first).total_seconds() / 3600 + 6))
            store.add_step(self.inv_id, "note", planner="rules", reason=f"آخر تنبيه بدأ {alerts[-1]['start']}؛ نافذة التحقيق {hours:.0f} ساعة")
        elif alerts and lab:
            first = datetime.fromisoformat(alerts[-1]["start"])
            hours = max(3 / 60, min(0.5, (datetime.now() - first).total_seconds() / 3600))
            store.add_step(self.inv_id, "note", planner="rules", reason=f"تنبيه المختبر بدأ {alerts[-1]['start']}؛ أحقق في آخر {hours * 60:.0f} دقيقة")

        q = self.call("check_sensor_quality", "قبل الاعتماد على أي قراءة أتحقق من جودة الحساسات", zone=zone, hours=hours)
        if "error" in q:
            return self._finish(zone, "undetermined", 0.2, "تعذر قراءة جودة الحساسات.", [], f"quality check failed: {q['error']}")
        bad_flow = not q.get("flow_balance_inputs_ok", True)
        flagged = (q.get("bad") or []) + (q.get("suspect") or [])
        if bad_flow:
            reason2 = "حساس تدفق/مستوى مشبوه؛ أفحص نافذة سابقة لأعرف إن كان العطل جديداً"
            if lab:
                q2 = self.call("check_sensor_quality", reason2, zone=zone, hours=1.0)
            else:
                prev_end = self.tb.as_of - timedelta(hours=hours)
                q2 = self.call("check_sensor_quality", reason2, zone=zone, hours=hours,
                               end=prev_end.strftime("%Y-%m-%d %H:%M"))
            store.add_step(self.inv_id, "note", planner="rules", reason="لا أبني ميزان التدفق على حساس معطوب؛ الحالة عطل حساس وتحتاج فحص الحساس")
            return self._finish(zone, "sensor_fault", 0.75,
                                f"قراءات الحساسات {', '.join(flagged)} غير موثوقة في نافذة التحقيق، لذلك لا يمكن الحكم على وجود تسرب. المطلوب فحص الحساس أولاً.",
                                [{"text": f"الحساسات المعلّمة: {flagged}", "evidence": [q["evidence_id"], q2["evidence_id"]]}],
                                None, wo=True)

        b = self.call("compare_flow_balance", "الحساسات سليمة؛ أقارن التدفق المقاس بالطلب المتوقع", zone=zone, hours=hours)
        if not b.get("available"):
            p = self.call("check_pressure_trend", "لا يوجد عداد تدفق؛ الضغط هو الدليل الوحيد المتاح", zone=zone, hours=hours,
                          exclude_sensors=flagged or None)
            return self._finish(zone, "undetermined", 0.3,
                                "لا يمكن قياس حجم الفاقد في هذه المنطقة لعدم وجود عداد تدفق؛ الضغط وحده لا يكفي للحكم.",
                                [{"text": "ميزان التدفق غير متاح", "evidence": [b["evidence_id"]]},
                                 {"text": "اتجاه الضغط", "evidence": [p["evidence_id"]]}],
                                b.get("reason", "no flow meter"))

        share, low = b["share_periods_above_p90"], b["unexplained_volume"]["low"]
        if share <= 0.3 and low <= 0:
            f = self.call("get_forecast", "التدفق داخل نطاق التوقع؛ أوثق نطاق الطلب المتوقع", zone=zone, hours=hours)
            return self._finish(zone, "explained_by_demand", 0.8,
                                "الارتفاع ضمن نطاق الطلب المتوقع ولا يتجاوزه بشكل مستمر؛ يُغلق التحقيق دون إنذار تسرب.",
                                [{"text": f"نسبة الفترات فوق p90 = {share}", "evidence": [b["evidence_id"]]},
                                 {"text": "نطاق التوقع", "evidence": [f["evidence_id"]]}], None)

        p = self.call("check_pressure_trend", "يوجد فائض تدفق؛ أبحث عن دليل مستقل في الضغط", zone=zone, hours=hours,
                      exclude_sensors=flagged or None)
        local = (p.get("strongest_local_drop") or {}).get("beyond_zone_median_m", 0) if not lab else p.get("median_delta", 0)
        night_z = (b.get("night_flow") or {}).get("z_score") or 0
        zone_drop = (not lab) and p.get("median_delta", 0) <= -0.10 and p.get("share_dropping", 0) >= 0.5
        indep = (local <= (-0.05 if lab else -0.15)) or zone_drop or night_z >= 2 or (lab and share >= 0.8)
        if not indep:
            return self._finish(zone, "undetermined", 0.35,
                                "يوجد فرق تدفق لكن الضغط وتدفق الليل لا يدعمانه؛ الأدلة متعارضة ولا أوصي بالفحص الآن.",
                                [{"text": "فائض تدفق", "evidence": [b["evidence_id"]]},
                                 {"text": "الضغط لا يدعم", "evidence": [p["evidence_id"]]}],
                                "no independent pressure drop or night-flow rise")
        units = "L" if lab else "m3"
        v = b["unexplained_volume"]
        e = self.call("estimate_energy_loss", "الأدلة متسقة؛ أقدّر الطاقة المرتبطة بالفاقد كنطاق", zone=zone,
                      volume_low=v["low"], volume_high=v["high"], volume_units=units)
        hint = (p.get("strongest_local_drop") or {}).get("sensor", "بين العدادين") if not lab else "المقطع بين حساسي التدفق"
        claims = [{"text": f"فائض مستمر: {share:.0%} من الفترات فوق p90، حجم غير مفسَّر {v['low']}..{v['high']} {units}",
                   "evidence": [b["evidence_id"]]},
                  {"text": f"دليل مستقل: هبوط ضغط موضعي {local} و/أو تدفق ليلي z={night_z}", "evidence": [p["evidence_id"], b["evidence_id"]]},
                  {"text": "حساسات التدفق سليمة", "evidence": [q["evidence_id"]]},
                  {"text": f"طاقة مرتبطة {e.get('energy_associated_kwh')} kWh (تقدير)", "evidence": [e["evidence_id"]]}]
        return self._finish(zone, "leak_suspected", 0.7,
                            f"فائض تدفق مستمر مع دليل مستقل على حساسات سليمة؛ يُشتبه بفاقد مادي. نقطة البدء المقترحة قرب {hint}.",
                            claims, None, wo=True, hint=hint, energy=e)

    def _finish(self, zone, verdict, conf, summary, claims, missing, wo=False, hint=None, energy=None) -> str:
        a = self.call("submit_findings", "أرسل الاستنتاج للمدقق المستقل", zone=zone, verdict=verdict, confidence=conf,
                      summary=summary, claims=claims, missing_evidence=missing)
        final_verdict = a.get("verdict", verdict)
        sev = {"leak_suspected": "high", "sensor_fault": "medium", "undetermined": "medium"}.get(final_verdict, "info")
        msg = f"[{zone}] {summary} | قرار المدقق: {a.get('decision')} | الثقة: {a.get('adjusted_confidence')}"
        self.call("send_alert", "إشعار المشغّل بالحالة والثقة (لا يغيّر الشبكة)", severity=sev, message=msg)
        if wo and a.get("may_draft_work_order"):
            if final_verdict == "leak_suspected":
                self.call("draft_work_order", "المدقق وافق؛ أصيغ مسودة أمر فحص تنتظر موافقة المشغّل",
                          title=f"فحص اشتباه فاقد مادي - المنطقة {zone}", priority="P1" if conf >= 0.7 else "P2",
                          location_hint=hint or "-",
                          actions=["فحص صوتي/ميداني حول نقطة البدء المقترحة", "مقارنة قراءة العداد قبل وبعد", "تسجيل نتيجة الفحص في النظام"],
                          justification=summary)
            else:
                self.call("draft_work_order", "المدقق أكد عطل الحساس؛ أصيغ أمر فحص الحساس",
                          title=f"فحص/معايرة حساس - المنطقة {zone}", priority="P2", location_hint="موقع الحساس المعلَّم",
                          actions=["فحص التوصيل والتغذية", "معايرة أو استبدال الحساس", "إعادة التحقيق بعد الإصلاح"],
                          justification=summary)
        return summary


# =============================================================================== entry point
PROVIDER_NAME = {"llm": "Claude", "gemini": "Gemini", "offline": "Offline rules"}


def run_investigation(inv_id: str, goal: str, as_of: datetime | None, zone: str | None, mode: str,
                      allow_fallback: bool = True) -> None:
    """mode 'gemini': Gemini plans; mode 'llm': Claude plans. If the API fails and allow_fallback is True, the offline rule planner finishes the
    investigation; the run is then labelled 'offline (fallback)', the reason is stored, and every step keeps the
    name of the planner that produced it, so rule-based decisions are never shown as Claude's."""
    tb = Toolbox(inv_id, as_of, zone or parse_zone(goal))
    provider = PROVIDER_NAME.get(mode, mode)
    try:
        if mode in ("llm", "gemini"):
            try:
                if mode == "gemini":
                    from .gemini_agent import GeminiInvestigator
                    final = GeminiInvestigator(inv_id, tb, goal).run()
                else:
                    final = LLMInvestigator(inv_id, tb, goal).run()
            except Exception as exc:  # API down, no credit, no internet, quota, invalid key
                if mode == "gemini":
                    from .gemini_agent import classify, redact
                    why = redact(str(classify(exc)))[:300]
                else:
                    why = f"{exc.__class__.__name__}: {str(exc)[:200]}"
                if not allow_fallback:
                    store.add_step(inv_id, "error", planner="system",
                                   reason=f"{provider} unavailable ({why}); fallback disabled for this run, investigation stopped")
                    store.update_investigation(inv_id, status="failed", finished_at=store.now(), fallback_reason=why)
                    return
                store.add_step(inv_id, "error", planner="system",
                               reason=f"{provider} unavailable ({why}); the offline RULE planner takes over. "
                                      f"Steps below are NOT {provider} decisions.")
                store.update_investigation(inv_id, mode="offline (fallback)", fallback_reason=why)
                tb.audits, tb.alert_sent = [], False
                final = RulePlanner(inv_id, tb, goal).run()
        else:
            final = RulePlanner(inv_id, tb, goal).run()
        status = "awaiting_approval" if tb.work_order_id else "closed"
        store.add_step(inv_id, "final", reason=final, planner=tb.planner)
        store.update_investigation(inv_id, status=status, finished_at=store.now())
    except Exception as exc:
        store.add_step(inv_id, "error", reason=f"{exc.__class__.__name__}: {exc}", output=traceback.format_exc()[-2000:],
                       planner="system")
        store.update_investigation(inv_id, status="failed", finished_at=store.now())
