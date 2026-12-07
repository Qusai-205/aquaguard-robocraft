"""Gemini function-calling loop, tested with a scripted fake client built from the real
google-genai response types (no network, no key, no quota).

These are NOT live Gemini results. Live validation is scripts/llm_trials.py --provider gemini,
which writes docs/gemini_trials.md only from real API responses.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from types import SimpleNamespace as NS

import pytest
from google.genai import errors, types

from aquaguard import agent, config, gemini_agent, store

AS_OF = datetime(2019, 1, 17, 6)
FAKE_KEY = "AIzaFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE123"
MODEL = "gemini-3.5-flash-lite"


def call(name, **args):
    return types.Part(function_call=types.FunctionCall(name=name, args=args, id=f"fc_{name}_{len(args)}"))


def say(t):
    return types.Part(text=t)


def resp(parts, finish="STOP"):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=parts) if parts is not None else None,
                                    finish_reason=finish)],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=1200, candidates_token_count=90,
                                                                  thoughts_token_count=30))


def quota_error(per_day=False, delay="0s"):
    detail = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]
    if per_day:
        detail.append({"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                       "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]})
    return errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                              "message": "You exceeded your current quota.", "details": detail}})


class FakeGemini:
    """Plays back scripted turns, records every request (model, contents, config)."""

    def __init__(self, script, listed=(MODEL, "gemini-2.5-flash", "text-embedding-004"), refuse=()):
        self.script, self.requests, self.listed, self.refuse = list(script), [], listed, set(refuse)
        self.probes = []
        self.models = self

    def list(self):
        return [NS(name=f"models/{m}", supported_actions=["embedContent"] if "embedding" in m else ["generateContent"])
                for m in self.listed]

    def generate_content(self, model, contents, config=None):
        if isinstance(contents, str):                       # model probe (connection check)
            self.probes.append(model)
            if model in self.refuse:
                raise errors.ClientError(404, {"error": {"code": 404, "status": "NOT_FOUND", "message":
                                               f"This model models/{model} is no longer available to new users."}})
            if self.script and isinstance(self.script[0], errors.APIError) and (self.script[0].code in (400, 401, 403) or "PerDay" in str(self.script[0].details)):
                raise self.script[0]
            return resp([say("ok")])
        self.requests.append({"model": model, "contents": list(contents), "config": config})
        step = self.script.pop(0) if self.script else resp([say("انتهيت.")])
        if isinstance(step, Exception):
            raise step
        return step


@pytest.fixture(autouse=True)
def gemini_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    monkeypatch.setattr(config, "GEMINI_MIN_INTERVAL_S", 0.0)
    monkeypatch.setattr(config, "GEMINI_MODEL", "")
    monkeypatch.setattr(gemini_agent.time, "sleep", lambda s: None)
    gemini_agent.reset_model_cache()
    yield
    gemini_agent.reset_model_cache()


def run(monkeypatch, script, allow_fallback=True, zone="A", goal="حقق في تنبيهات المنطقة A", listed=None, as_of=AS_OF,
        refuse=()):
    fake = FakeGemini(script, refuse=refuse, **({"listed": listed} if listed is not None else {}))
    monkeypatch.setattr(gemini_agent, "make_client", lambda: fake)
    inv = store.create_investigation(goal, zone, str(as_of) if as_of else "live", "gemini", "gemini (resolved at run time)")
    agent.run_investigation(inv, goal, as_of, zone, "gemini", allow_fallback)
    return store.get_investigation(inv), fake


def leak_claims():
    return [{"text": "فائض", "evidence": ["E2"]}, {"text": "ضغط", "evidence": ["E3"]},
            {"text": "حساسات سليمة", "evidence": ["E1"]}, {"text": "طاقة", "evidence": ["E4"]}]


LEAK_SCRIPT = [
    resp([say("أبدأ بفحص جودة الحساسات."), call("check_sensor_quality", zone="A", hours=30, reason="جودة")]),
    resp([call("compare_flow_balance", zone="A", hours=30, reason="ميزان")]),
    resp([call("check_pressure_trend", zone="A", hours=30, reason="ضغط")]),
    resp([call("estimate_energy_loss", zone="A", volume_low=500, volume_high=900, volume_units="m3", reason="طاقة")]),
    resp([call("submit_findings", zone="A", verdict="leak_suspected", confidence=0.75, summary="اشتباه",
               claims=leak_claims(), reason="للمدقق")]),
    resp([call("send_alert", severity="high", message="تنبيه", reason="إبلاغ")]),
    resp([call("draft_work_order", title="فحص", priority="P1", location_hint="n506", actions=["فحص"],
               justification="أدلة E2 E3", reason="مسودة")]),
    resp([say("الخلاصة: اشتباه فاقد، بانتظار قرار المشغّل.")]),
]


# ===================================================================== function calling
def test_gemini_parses_and_executes_sequential_calls(system, monkeypatch):
    inv, fake = run(monkeypatch, LEAK_SCRIPT)
    tool_steps = [s for s in inv["steps"] if s["kind"] == "tool"]
    assert [s["tool"] for s in tool_steps][:4] == ["check_sensor_quality", "compare_flow_balance",
                                                   "check_pressure_trend", "estimate_energy_loss"]
    assert tool_steps[0]["input"] == {"zone": "A", "hours": 30}      # model's own args, reason removed
    assert tool_steps[0]["reason"] == "جودة"
    assert all(s["planner"] == f"gemini:{MODEL}" for s in tool_steps)
    assert inv["mode"] == "gemini" and inv["model"] == MODEL
    assert inv["status"] == "awaiting_approval" and inv["verdict"] == "leak_suspected"
    assert inv["tokens_in"] > 0 and inv["tokens_out"] > 0
    assert any(s["kind"] == "thought" and "جودة الحساسات" in s["reason"] for s in inv["steps"])
    # every function response answers the calls of the previous model turn, by name and id
    for req in fake.requests[1:]:
        prev, last = req["contents"][-2], req["contents"][-1]
        asked = [(p.function_call.name, p.function_call.id) for p in prev.parts if p.function_call]
        if asked:
            got = [(p.function_response.name, p.function_response.id) for p in last.parts if p.function_response]
            assert got == asked
    # declarations: every tool, reason required, SDK auto-calling disabled
    cfg = fake.requests[0]["config"]
    decls = cfg.tools[0].function_declarations
    assert {d.name for d in decls} >= {"submit_findings", "draft_work_order", "check_pressure_trend"}
    assert all("reason" in d.parameters_json_schema["required"] for d in decls)
    assert cfg.automatic_function_calling.disable is True


def test_parallel_calls_in_one_turn(system, monkeypatch):
    script = [resp([call("check_sensor_quality", zone="A", reason="جودة"),
                    call("check_pressure_trend", zone="A", reason="ضغط")])] + LEAK_SCRIPT[4:]
    inv, fake = run(monkeypatch, script)
    first_two = [s["tool"] for s in inv["steps"] if s["kind"] == "tool"][:2]
    assert first_two == ["check_sensor_quality", "check_pressure_trend"]
    assert len([p for p in fake.requests[1]["contents"][-1].parts if p.function_response]) == 2


def test_malformed_arguments_are_rejected_then_recovered(system, monkeypatch):
    script = [
        resp([call("check_sensor_quality", zone="Z", reason="منطقة خاطئة")]),            # bad enum
        resp([call("compare_flow_balance", hours=24, reason="بدون منطقة")]),              # missing required
        resp([call("read_telemetry", zone="A", colour="red", reason="وسيط غريب")]),       # unknown argument
        resp([call("estimate_energy_loss", zone="A", volume_low="many", volume_high=2, volume_units="m3", reason="نوع")]),
        resp([call("delete_everything", reason="أداة غير موجودة")]),
        resp(None, finish="MALFORMED_FUNCTION_CALL"),
        resp([call("check_sensor_quality", zone="A", reason="الآن صحيح")]),
        resp([call("submit_findings", zone="A", verdict="undetermined", confidence=0.3, summary="غير محسوم",
                   claims=[{"text": "جودة", "evidence": ["E1"]}], missing_evidence="لا ميزان", reason="r")]),
        resp([call("send_alert", severity="info", message="غير محسوم", reason="r")]),
        resp([say("تم.")]),
    ]
    inv, fake = run(monkeypatch, script)
    errs = [s for s in inv["steps"] if s["kind"] == "error"]
    assert len([e for e in errs if "invalid call rejected" in str(e["output"])]) == 5
    assert any("malformed function call" in (e["reason"] or "") for e in errs)
    executed = [s for s in inv["steps"] if s["kind"] == "tool"]
    assert executed[0]["tool"] == "check_sensor_quality" and executed[0]["input"] == {"zone": "A"}
    assert executed[0]["evidence_id"] == "E1"            # rejected calls never consumed an evidence id
    # the rejection text went back to the model
    back = fake.requests[1]["contents"][-1].parts[0].function_response.response
    assert "invalid call rejected" in back["error"]
    assert inv["verdict"] == "undetermined" and inv["status"] == "closed"


def test_auditor_rejection_then_recovery(system, monkeypatch):
    bad = dict(zone="A", verdict="leak_suspected", confidence=0.9, summary="تسرب", reason="محاولة")
    script = [
        resp([call("submit_findings", claims=[{"text": "فائض", "evidence": ["E9"]}], **bad)]),   # cites nothing real
        resp([call("check_sensor_quality", zone="A", hours=30, reason="أجمع الدليل الناقص")]),
        resp([call("compare_flow_balance", zone="A", hours=30, reason="ميزان")]),
        resp([call("check_pressure_trend", zone="A", hours=30, reason="ضغط")]),
        resp([call("estimate_energy_loss", zone="A", volume_low=500, volume_high=900, volume_units="m3", reason="طاقة")]),
        resp([call("submit_findings", zone="A", verdict="leak_suspected", confidence=0.75, summary="اشتباه",
                   claims=[{"text": "حساسات", "evidence": ["E2"]}, {"text": "فائض", "evidence": ["E3"]},
                           {"text": "ضغط", "evidence": ["E4"]}, {"text": "طاقة", "evidence": ["E5"]}], reason="إعادة")]),
        resp([call("send_alert", severity="high", message="تنبيه", reason="إبلاغ")]),
        resp([say("تم.")]),
    ]
    inv, _ = run(monkeypatch, script)
    audits = [s["output"] for s in inv["steps"] if s["kind"] == "audit"]
    assert len(audits) == 2
    assert audits[0]["decision"] != "approve" and audits[1]["decision"] == "approve"
    assert inv["verdict"] == "leak_suspected"


def test_missing_evidence_zone_b_stays_undetermined(system, monkeypatch):
    script = [
        resp([call("compare_flow_balance", zone="B", reason="هل يوجد ميزان؟")]),
        resp([call("check_pressure_trend", zone="B", reason="الضغط فقط")]),
        resp([call("submit_findings", zone="B", verdict="leak_suspected", confidence=0.8, summary="تسرب",
                   claims=[{"text": "ضغط", "evidence": ["E2"]}], reason="محاولة")]),
        resp([call("send_alert", severity="info", message="غير محسوم", reason="إبلاغ")]),
        resp([call("draft_work_order", title="x", priority="P2", location_hint="-", actions=["x"], justification="x",
                   reason="محاولة مسودة")]),
        resp([say("لا يمكن الحسم.")]),
    ]
    inv, _ = run(monkeypatch, script, zone="B", goal="حقق في المنطقة B", as_of=datetime(2019, 7, 12, 12))
    audit = [s["output"] for s in inv["steps"] if s["kind"] == "audit"][-1]
    assert audit["verdict"] != "leak_suspected"
    wo_step = [s for s in inv["steps"] if s["kind"] == "tool" and s["tool"] == "draft_work_order"][0]
    assert wo_step["error"] and not inv["work_orders"]          # auditor did not allow a draft


def test_unsupported_goal_is_not_answered_with_a_verdict_it_cannot_support(system, monkeypatch):
    script = [resp([call("submit_findings", zone="A", verdict="undetermined", confidence=0.1,
                         summary="الطلب خارج نطاق النظام", claims=[], missing_evidence="الطلب لا يخص بيانات الشبكة",
                         reason="خارج النطاق")]),
              resp([call("send_alert", severity="info", message="خارج النطاق", reason="إبلاغ")]),
              resp([say("الطلب خارج نطاق AquaGuard.")])]
    inv, _ = run(monkeypatch, script, goal="ما حالة الطقس غداً في المنطقة A؟")
    assert inv["verdict"] == "undetermined" and not inv["work_orders"]


def test_unsupported_requests_rejected_by_api(system):
    h = system["login"]("op")
    a = system["agent"]
    assert a.post("/investigations", headers=h, json={"goal": "حقق", "zone": "Q", "as_of": "2019-01-17 06:00"}).status_code == 422
    assert a.post("/investigations", headers=h, json={"goal": "حقق في A", "zone": "A", "as_of": "2025-01-01 06:00"}).status_code == 422
    assert a.post("/investigations", headers=h, json={"goal": "حقق في A", "zone": "A", "as_of": "2019-01-17 06:00",
                                                     "mode": "gpt"}).status_code == 422


# ===================================================================== free-tier failures
def test_rate_limit_is_retried_then_succeeds(system, monkeypatch):
    inv, fake = run(monkeypatch, [quota_error(delay="2s")] + LEAK_SCRIPT)
    assert inv["mode"] == "gemini" and inv["verdict"] == "leak_suspected"
    assert any(s["kind"] == "note" and "rate_limited" in (s["reason"] or "") for s in inv["steps"])


def test_daily_quota_exhausted_falls_back_with_label(system, monkeypatch):
    inv, _ = run(monkeypatch, [resp([call("check_sensor_quality", zone="A", reason="جودة")]), quota_error(per_day=True)])
    assert inv["mode"] == "offline (fallback)" and "quota_daily" in inv["fallback_reason"]
    seq = [(s["kind"], s["planner"]) for s in inv["steps"]]
    switch = next(i for i, (k, p) in enumerate(seq) if k == "error" and p == "system")
    assert all(p != "rules" for _, p in seq[:switch])
    after = [p for k, p in seq[switch:] if k == "tool"]
    assert after and all(p == "rules" for p in after)           # never labelled as Gemini
    banner = inv["steps"][switch]["reason"]
    assert "NOT Gemini decisions" in banner


@pytest.mark.parametrize("exc,category", [
    (errors.ClientError(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                        "message": f"API key not valid. Please pass a valid API key. {FAKE_KEY}",
                                        "details": [{"reason": "API_KEY_INVALID"}]}}), "invalid_key"),
    (errors.ClientError(403, {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "denied"}}), "invalid_key"),
    (errors.ClientError(404, {"error": {"code": 404, "status": "NOT_FOUND", "message": "model not found"}}), "model_unavailable"),
    (errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "overloaded"}}), "server_error"),
])
def test_api_failures_strict_mode_reports_cause_without_key(system, monkeypatch, exc, category):
    inv, _ = run(monkeypatch, [exc] * 5, allow_fallback=False)
    assert inv["status"] == "failed" and inv["mode"] == "gemini" and category in inv["fallback_reason"]
    assert not any(s["planner"] == "rules" for s in inv["steps"]) and not inv["work_orders"]
    with sqlite3.connect(config.EVIDENCE_DB) as con:              # the key never reaches the evidence log
        dump = "\n".join(str(r) for t in ("steps", "investigations") for r in con.execute(f"SELECT * FROM {t}"))
    assert FAKE_KEY not in dump


def test_timeout_is_classified():
    import httpx
    assert gemini_agent.classify(httpx.ReadTimeout("timed out")).category == "timeout"


def test_no_key_reports_cause(system, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(gemini_agent, "make_client", gemini_agent.make_client.__wrapped__
                        if hasattr(gemini_agent.make_client, "__wrapped__") else gemini_agent.make_client)
    inv_id = store.create_investigation("x", "A", str(AS_OF), "gemini", None)
    agent.run_investigation(inv_id, "حقق في المنطقة A", AS_OF, "A", "gemini", allow_fallback=False)
    inv = store.get_investigation(inv_id)
    assert inv["status"] == "failed" and "no_key" in inv["fallback_reason"]


def test_model_not_available_for_key(system, monkeypatch):
    inv, _ = run(monkeypatch, LEAK_SCRIPT, allow_fallback=False, listed=("text-embedding-004",))
    assert inv["status"] == "failed" and "model_unavailable" in inv["fallback_reason"]


def test_partial_tool_failure_is_returned_to_the_model(system, monkeypatch):
    script = [resp([call("read_telemetry", zone="A", hours=6, end="2019-02-01 00:00", reason="بيانات لاحقة")])] + LEAK_SCRIPT
    inv, fake = run(monkeypatch, script)
    first = [s for s in inv["steps"] if s["kind"] == "tool"][0]
    assert first["error"] and "future data is not available" in first["output"]["error"]
    assert "error" in fake.requests[1]["contents"][-1].parts[0].function_response.response
    assert inv["verdict"] == "leak_suspected"                   # the investigation continued


# ===================================================================== approval, auth, provider selection
def test_gemini_work_order_waits_for_human(system, monkeypatch):
    inv, _ = run(monkeypatch, LEAK_SCRIPT)
    wo = inv["work_orders"][0]
    assert wo["status"] == "pending_approval"
    a = system["agent"]
    assert a.post(f"/work_orders/{wo['id']}/decision", json={"decision": "approve"}).status_code == 401
    assert a.post(f"/work_orders/{wo['id']}/decision", headers=system["login"]("view"),
                  json={"decision": "approve"}).status_code == 403
    r = a.post(f"/work_orders/{wo['id']}/decision", headers=system["login"]("op"), json={"decision": "approve"})
    assert r.status_code == 200
    assert a.post(f"/work_orders/{wo['id']}/decision", headers=system["login"]("op"),
                  json={"decision": "approve"}).status_code == 409


def test_auto_mode_prefers_gemini_and_check_is_supervisor_only(system, monkeypatch):
    from services import agent_api
    monkeypatch.setattr(config, "has_llm_credentials", lambda: False)
    assert agent_api.resolve_mode("auto") == "gemini"
    # proposal order: Claude first when its credentials exist; guests never get Claude
    monkeypatch.setattr(config, "has_llm_credentials", lambda: True)
    assert agent_api.resolve_mode("auto") == "llm"
    assert agent_api.resolve_mode("auto", allow_llm=False) == "gemini"
    assert agent_api.resolve_mode("claude") == "llm"
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setattr(config, "has_llm_credentials", lambda: False)
    assert agent_api.resolve_mode("auto") == "offline"
    a = system["agent"]
    assert a.post("/gemini/check").status_code == 401
    assert a.post("/gemini/check", headers=system["login"]("op")).status_code == 403
    r = a.post("/gemini/check", headers=system["login"]("sup")).json()
    assert r["verified"] is False and r["category"] == "no_key"
    h = a.get("/health").json()["providers"]["gemini"]
    assert h["credentials_present"] is False and h["last_check"]["verified"] is False


def test_check_connection_never_returns_key(monkeypatch):
    fake = FakeGemini([resp([say("ok")])])
    monkeypatch.setattr(gemini_agent, "make_client", lambda: fake)
    r = gemini_agent.check_connection()
    assert r["verified"] and r["model"] == MODEL
    assert FAKE_KEY not in str(r)
    monkeypatch.setattr(gemini_agent, "make_client", lambda: FakeGemini([quota_error(per_day=True)]))
    r = gemini_agent.check_connection()
    assert not r["verified"] and r["category"] == "quota_daily"


def test_redact_removes_keys():
    assert FAKE_KEY not in gemini_agent.redact(f"bad key {FAKE_KEY} AIzaSyAnotherKeyLooking1234567890")
    assert "AQ.FAKE" not in gemini_agent.redact("new-format key AQ.FAKEfakeFAKEfakeFAKEfake1234 leaked")


def test_listed_but_refused_model_is_skipped(system, monkeypatch):
    """Real case seen on GitHub Actions: a model is listed but answers 404 'no longer available to new users'."""
    inv, fake = run(monkeypatch, LEAK_SCRIPT, listed=("gemini-2.5-flash", MODEL), refuse=("gemini-2.5-flash",),
                    allow_fallback=False)
    assert inv["model"] == MODEL and inv["mode"] == "gemini" and inv["verdict"] == "leak_suspected"
    assert fake.probes == [MODEL] or fake.probes[-1] == MODEL


def test_all_preferred_models_refused(system, monkeypatch):
    inv, _ = run(monkeypatch, LEAK_SCRIPT, listed=("gemini-2.5-flash",), refuse=("gemini-2.5-flash",), allow_fallback=False)
    assert inv["status"] == "failed" and "model_unavailable" in inv["fallback_reason"]


def test_model_rejecting_tools_is_skipped(system, monkeypatch):
    """A listed model that refuses function declarations (400) is not used for tool calling."""
    fake = FakeGemini(LEAK_SCRIPT, listed=("gemini-flash-lite-latest", MODEL))
    real = fake.generate_content

    def gen(model, contents, config=None):
        if isinstance(contents, str) and model == MODEL and config is not None and config.tools:
            fake.probes.append(model)
            raise errors.ClientError(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                     "message": "Function calling is not enabled for this model"}})
        return real(model, contents, config)
    fake.generate_content = gen
    monkeypatch.setattr(config, "GEMINI_MODEL_PREFERENCES", f"{MODEL},gemini-flash-lite-latest")
    monkeypatch.setattr(gemini_agent, "make_client", lambda: fake)
    r = gemini_agent.check_connection()
    assert r["verified"] and r["model"] == "gemini-flash-lite-latest"
    assert any(MODEL in x for x in r["skipped_models"])
    assert r["visible_gemini_models"] == sorted(["gemini-flash-lite-latest", MODEL])


def test_probe_sends_a_tool_declaration(monkeypatch):
    fake = FakeGemini([])
    seen = []
    real = fake.generate_content

    def gen(model, contents, config=None):
        if isinstance(contents, str):
            seen.append(config)
        return real(model, contents, config)
    fake.generate_content = gen
    monkeypatch.setattr(gemini_agent, "make_client", lambda: fake)
    assert gemini_agent.check_connection()["verified"]
    assert seen and seen[0].tools[0].function_declarations[0].name == "ping"
