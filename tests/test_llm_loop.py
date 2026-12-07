"""Claude tool-use loop, tested with a scripted fake client (no network, no key, no cost).

What is checked: the loop executes the tools the model picks with the model's own inputs,
returns tool results correctly paired, logs every step as Claude's, handles auditor rejection
and retry, escalates after two rejections, nudges when the model stops early, and when the
API fails either hands over to the clearly-labelled rule planner or stops (strict mode).
Real-API trials are a separate script: scripts/llm_trials.py.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace as NS

import anthropic
import pytest

from aquaguard import agent, config, store

AS_OF = datetime(2019, 1, 17, 6)


def tool(name, **inp):
    return NS(type="tool_use", id=f"tu_{name}_{len(inp)}_{id(inp)}", name=name, input=inp)


def text(t):
    return NS(type="text", text=t)


class FakeClient:
    """Plays back a script of assistant turns and records every request."""

    def __init__(self, script):
        self.script, self.requests = list(script), []
        self.messages = self

    def create(self, **kw):
        self.requests.append(kw)
        step = self.script.pop(0) if self.script else [text("انتهيت.")]
        if isinstance(step, Exception):
            raise step
        stop = "tool_use" if any(b.type == "tool_use" for b in step) else "end_turn"
        return NS(content=step, stop_reason=stop,
                  usage=NS(input_tokens=900, output_tokens=80, cache_read_input_tokens=0))


def run(monkeypatch, script, allow_fallback=True, zone="A"):
    fake = FakeClient(script)
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: fake)
    inv = store.create_investigation("حقق في تنبيهات المنطقة A", zone, str(AS_OF), "llm", config.ANTHROPIC_MODEL)
    agent.run_investigation(inv, "حقق في تنبيهات المنطقة A", AS_OF, zone, "llm", allow_fallback)
    return store.get_investigation(inv), fake


def leak_claims():
    return [{"text": "فائض", "evidence": ["E2"]}, {"text": "ضغط", "evidence": ["E3"]},
            {"text": "حساسات سليمة", "evidence": ["E1"]}, {"text": "طاقة", "evidence": ["E4"]}]


def test_model_picks_tools_and_inputs(system, monkeypatch):
    script = [
        [text("أبدأ بالجودة"), tool("check_sensor_quality", zone="A", hours=30, reason="جودة")],
        [tool("compare_flow_balance", zone="A", hours=30, reason="ميزان")],
        [tool("check_pressure_trend", zone="A", hours=30, reason="ضغط")],
        [tool("estimate_energy_loss", zone="A", volume_low=500, volume_high=900, volume_units="m3", reason="طاقة")],
        [tool("submit_findings", zone="A", verdict="leak_suspected", confidence=0.75, summary="اشتباه",
              claims=leak_claims(), reason="للمدقق")],
        [tool("send_alert", severity="high", message="تنبيه", reason="إبلاغ")],
        [tool("draft_work_order", title="فحص", priority="P1", location_hint="n506", actions=["فحص"],
              justification="أدلة", reason="مسودة")],
        [text("الخلاصة: اشتباه فاقد، بانتظار المشغّل.")],
    ]
    inv, fake = run(monkeypatch, script)
    tools_steps = [s for s in inv["steps"] if s["kind"] == "tool"]
    assert [s["tool"] for s in tools_steps][:4] == ["check_sensor_quality", "compare_flow_balance",
                                                    "check_pressure_trend", "estimate_energy_loss"]
    assert tools_steps[0]["input"]["hours"] == 30            # the model's own argument reached the tool
    assert all(s["planner"] == f"claude:{config.ANTHROPIC_MODEL}" for s in tools_steps)
    assert tools_steps[0]["reason"] == "جودة"                 # mandatory reason logged
    assert inv["mode"] == "llm" and inv["status"] == "awaiting_approval" and inv["verdict"] == "leak_suspected"
    assert inv["tokens_in"] > 0
    # each tool_result answers the tool_use ids of the previous assistant turn
    for req in fake.requests[1:]:
        prev, last = req["messages"][-2], req["messages"][-1]
        asked = {b.id for b in prev["content"] if getattr(b, "type", "") == "tool_use"}
        if asked:
            assert {r["tool_use_id"] for r in last["content"]} == asked
    # every tool schema requires a reason
    assert all("reason" in t["input_schema"]["required"] for t in fake.requests[0]["tools"])


def test_auditor_rejection_retry_and_escalation(system, monkeypatch):
    bad = dict(zone="A", verdict="leak_suspected", confidence=0.9, summary="تسرب", reason="محاولة")
    script = [
        [tool("submit_findings", claims=[{"text": "فائض", "evidence": ["E9"]}], **bad)],   # cites nothing real
        [tool("submit_findings", claims=[{"text": "فائض", "evidence": ["E8"]}], **bad)],   # rejected again
        [tool("check_sensor_quality", zone="A", hours=24, reason="أجمع الأدلة الناقصة")],
        [tool("send_alert", severity="medium", message="غير محسوم", reason="إبلاغ")],
        [text("لم تكتمل الأدلة.")],
    ]
    inv, fake = run(monkeypatch, script)
    audits = [s for s in inv["steps"] if s["kind"] == "audit"]
    assert len(audits) == 2 and all(a["output"]["decision"] != "approve" for a in audits)
    assert all(a["output"]["verdict"] != "leak_suspected" or a["output"]["decision"] == "return_to_investigator"
               for a in audits)
    assert any(s["kind"] == "note" and "escalated" in (s["reason"] or "") for s in inv["steps"])
    assert fake.requests[0]["model"] == config.ANTHROPIC_MODEL
    assert fake.requests[2]["model"] == config.ANTHROPIC_ESCALATION_MODEL      # after two rejections
    after = [s for s in inv["steps"] if s["kind"] == "tool" and s["tool"] == "check_sensor_quality"][0]
    assert after["planner"] == f"claude:{config.ANTHROPIC_ESCALATION_MODEL}"
    assert not inv["work_orders"]                                                # nothing drafted without approval


def test_model_stopping_early_is_nudged(system, monkeypatch):
    script = [[text("يبدو طبيعياً.")],
              [tool("submit_findings", zone="A", verdict="undetermined", confidence=0.3, summary="غير محسوم",
                    claims=[], missing_evidence="لم أفحص", reason="للمدقق")],
              [tool("send_alert", severity="info", message="غير محسوم", reason="إبلاغ")],
              [text("تم.")]]
    inv, fake = run(monkeypatch, script)
    nudges = [m for r in fake.requests for m in r["messages"]
              if m["role"] == "user" and isinstance(m["content"], str) and "must call" in m["content"]]
    assert nudges and any(s["kind"] == "audit" for s in inv["steps"])


def test_api_failure_falls_back_with_clear_label(system, monkeypatch):
    err = anthropic.APIConnectionError(request=NS(method="POST", url="https://api.anthropic.com/v1/messages"))
    script = [[tool("check_sensor_quality", zone="A", hours=24, reason="جودة")], err]
    inv, _ = run(monkeypatch, script)
    assert inv["mode"] == "offline (fallback)" and "APIConnectionError" in inv["fallback_reason"]
    seq = [(s["kind"], s["planner"]) for s in inv["steps"]]
    switch = next(i for i, (k, p) in enumerate(seq) if k == "error" and p == "system")
    assert all(p != "rules" for _, p in seq[:switch])          # before: Claude's steps only
    tool_after = [p for k, p in seq[switch:] if k == "tool"]
    assert tool_after and all(p == "rules" for p in tool_after)  # after: labelled as rule planner
    assert inv["verdict"] == "leak_suspected"                  # the fallback still completes the job


def test_strict_mode_stops_instead_of_falling_back(system, monkeypatch):
    err = anthropic.APIConnectionError(request=NS(method="POST", url="https://api.anthropic.com/v1/messages"))
    inv, _ = run(monkeypatch, [err], allow_fallback=False)
    assert inv["status"] == "failed" and inv["mode"] == "llm"
    assert not any(s["planner"] == "rules" for s in inv["steps"])
    assert inv["verdict"] is None and not inv["work_orders"]


def test_model_cannot_read_the_future_or_skip_the_auditor(system, monkeypatch):
    script = [[tool("read_telemetry", zone="A", hours=6, end="2019-02-01 00:00", reason="أريد بيانات لاحقة")],
              [tool("draft_work_order", title="x", priority="P1", location_hint="-", actions=["x"],
                    justification="x", reason="تجاوز المدقق")],
              [tool("submit_findings", zone="A", verdict="undetermined", confidence=0.2, summary="x",
                    claims=[], missing_evidence="-", reason="r")],
              [tool("send_alert", severity="info", message="x", reason="r")],
              [text("تم.")]]
    inv, _ = run(monkeypatch, script)
    steps = {s["tool"]: s for s in inv["steps"] if s["kind"] == "tool"}
    assert "future data is not available" in steps["read_telemetry"]["output"]["error"]
    assert "no audited findings" in steps["draft_work_order"]["output"]["error"]
    assert not inv["work_orders"]


@pytest.mark.parametrize("stop", ["refusal"])
def test_refusal_is_logged(system, monkeypatch, stop):
    class Refuser(FakeClient):
        def create(self, **kw):
            self.requests.append(kw)
            return NS(content=[], stop_reason=stop, usage=NS(input_tokens=10, output_tokens=0, cache_read_input_tokens=0))
    fake = Refuser([])
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: fake)
    inv_id = store.create_investigation("x", "A", str(AS_OF), "llm", config.ANTHROPIC_MODEL)
    agent.run_investigation(inv_id, "حقق في المنطقة A", AS_OF, "A", "llm")
    inv = store.get_investigation(inv_id)
    assert any(s["kind"] == "error" and "refused" in (s["reason"] or "") for s in inv["steps"])
