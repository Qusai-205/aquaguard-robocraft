"""Gemini planner: Google Gemini (Google AI Studio, free tier) drives the same Toolbox as Claude.

Genuine function calling: Gemini receives the tool declarations, returns function calls, the
Toolbox executes them against the real HTTP services, and the results go back to Gemini as
function responses. Automatic function calling in the SDK is disabled: every call passes through
our argument validation, the evidence log and the independent auditor. Gemini cannot dispatch
anything; the strongest action available to it is a work-order draft that waits for a human.

Only text parts that Gemini shows (not internal "thought" parts) are logged.
The API key is read from the environment by the SDK and never logged or stored.
"""
from __future__ import annotations

import json
import re
import threading
import time

from . import config, store
from .agent import SYSTEM_PROMPT, LLMInvestigator
from .tools import TOOL_SPECS, Toolbox

MODEL_LOCK = threading.Lock()
_RESOLVED: dict = {}
_PACE = {"last": 0.0}
_PACE_LOCK = threading.Lock()


class GeminiUnavailable(Exception):
    """Gemini cannot be used for this run. `category` is a short machine label, message is safe to show."""

    def __init__(self, category: str, message: str):
        super().__init__(f"{category}: {message}")
        self.category = category


# ---------------------------------------------------------------------------- helpers
def redact(text: str) -> str:
    """Remove anything that looks like a Google API key (and the configured key itself)."""
    text = re.sub(r"(AIza[0-9A-Za-z_\-]{20,}|AQ\.[0-9A-Za-z_\-]{20,})", "[redacted]", str(text))  # old and new key formats
    key = config.gemini_api_key()
    if key:
        text = text.replace(key, "[redacted]")
    return text


def _retry_delay_s(exc) -> float | None:
    for d in (getattr(exc, "details", None) or {}).get("error", {}).get("details", []) if isinstance(getattr(exc, "details", None), dict) else []:
        delay = d.get("retryDelay") if isinstance(d, dict) else None
        if delay:
            m = re.match(r"([\d.]+)s", str(delay))
            if m:
                return float(m.group(1))
    m = re.search(r"retry in ([\d.]+)s", str(exc), re.IGNORECASE)
    return float(m.group(1)) if m else None


def classify(exc: Exception) -> GeminiUnavailable:
    """Turn any SDK / network failure into a clear, key-free cause."""
    if isinstance(exc, GeminiUnavailable):
        return exc
    code = getattr(exc, "code", None)
    msg = redact(getattr(exc, "message", None) or str(exc))[:240]
    name = exc.__class__.__name__
    if "Timeout" in name or "timed out" in msg.lower():
        return GeminiUnavailable("timeout", f"Gemini request timed out ({name})")
    if code == 429:
        per_day = "PerDay" in str(exc) or "per day" in msg.lower()
        return GeminiUnavailable("quota_daily" if per_day else "rate_limited", f"429 RESOURCE_EXHAUSTED: {msg}")
    if code in (401, 403) or "API_KEY_INVALID" in str(exc) or "API key not valid" in msg:
        return GeminiUnavailable("invalid_key", f"{code}: API key rejected or not permitted for this model")
    if code == 400 and "key" in msg.lower():
        return GeminiUnavailable("invalid_key", f"400: {msg}")
    if code == 404:
        return GeminiUnavailable("model_unavailable", f"404: {msg}")
    if code and int(code) >= 500:
        return GeminiUnavailable("server_error", f"{code}: {msg}")
    if "Connect" in name or "Network" in name:
        return GeminiUnavailable("network", f"no connection to Gemini API ({name})")
    return GeminiUnavailable("api_error", f"{name} {code or ''}: {msg}".strip())


def make_client():
    from google import genai
    from google.genai import types
    key = config.gemini_api_key()
    if not key:
        raise GeminiUnavailable("no_key", "GEMINI_API_KEY is not set in .env")
    return genai.Client(api_key=key, http_options=types.HttpOptions(timeout=config.GEMINI_TIMEOUT_S * 1000))


def _probe(client, model: str):
    """One tiny real request that includes a function declaration: proves this key may call this
    model now AND that the model accepts tool declarations. Per-minute limits are retried briefly."""
    from google.genai import types
    cfg = types.GenerateContentConfig(
        max_output_tokens=64, temperature=0,
        tools=[types.Tool(function_declarations=[types.FunctionDeclaration(
            name="ping", description="Connectivity check. Do not call.",
            parameters_json_schema={"type": "object", "properties": {}})])],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
    for attempt in range(3):
        _pace()
        try:
            return client.models.generate_content(model=model, contents="Reply with the single word: ok", config=cfg)
        except Exception as exc:  # noqa: BLE001
            err = classify(exc)
            if err.category not in ("rate_limited", "server_error", "timeout") or attempt == 2:
                raise
            time.sleep(min(_retry_delay_s(exc) or 5 * 2 ** attempt, 30))


def resolve_model(client) -> str:
    """Pick the first preferred model that this key can see AND successfully call.
    A model can be listed yet refused (e.g. "no longer available to new users", 404): such models are
    skipped and the reason recorded. The result is cached per process."""
    with MODEL_LOCK:
        if "model" in _RESOLVED:
            return _RESOLVED["model"]
        prefs = config.gemini_model_preferences()
        try:
            available = {}
            for m in client.models.list():
                name = (m.name or "").removeprefix("models/")
                actions = m.supported_actions or []
                if not actions or "generateContent" in actions:
                    available[name] = m
        except Exception as exc:  # noqa: BLE001
            raise classify(exc) from exc
        skipped = []
        _RESOLVED["visible"] = sorted(n for n in available if n.startswith("gemini"))
        for p in prefs:
            if p not in available:
                continue
            try:
                r = _probe(client, p)
            except Exception as exc:  # noqa: BLE001
                err = classify(exc)
                # 404 (retired / not for new users) or 400 that is not about the key (e.g. tools not
                # supported by this model): try the next preference. Anything else stops with its cause.
                if err.category == "model_unavailable" or (getattr(exc, "code", None) == 400 and err.category == "api_error"):
                    skipped.append(f"{p}: {redact(str(err))[:160]}")
                    continue
                raise err from exc
            _RESOLVED.update(model=p, skipped=skipped, probe_usage=getattr(r, "usage_metadata", None))
            return p
        raise GeminiUnavailable("model_unavailable",
                                f"no preferred model is callable with this key. Preferences {prefs}; "
                                f"{len(available)} models visible; refused: {skipped or 'none listed'}. "
                                "Set GEMINI_MODEL in .env to a model your key can use.")


def reset_model_cache():
    _RESOLVED.clear()


def _pace():
    """Space requests to respect the free-tier requests-per-minute limit (shared by all investigations)."""
    with _PACE_LOCK:
        wait = config.GEMINI_MIN_INTERVAL_S - (time.monotonic() - _PACE["last"])
        if wait > 0:
            time.sleep(wait)
        _PACE["last"] = time.monotonic()


def _clean_schema(schema):
    """Tool JSON schemas without keywords Gemini's function declarations do not accept."""
    if isinstance(schema, dict):
        return {k: _clean_schema(v) for k, v in schema.items() if k != "additionalProperties"}
    if isinstance(schema, list):
        return [_clean_schema(x) for x in schema]
    return schema


def function_declarations():
    from google.genai import types
    out = []
    for t in TOOL_SPECS:
        params = _clean_schema(json.loads(json.dumps(t["input_schema"])))
        params.setdefault("properties", {})["reason"] = {
            "type": "string", "description": "Why this call, now: one short Arabic sentence based on what you saw"}
        params["required"] = list(dict.fromkeys(params.get("required", []) + ["reason"]))
        out.append(types.FunctionDeclaration(name=t["name"], description=t["description"], parameters_json_schema=params))
    return out


SPEC_BY_NAME = {t["name"]: t["input_schema"] for t in TOOL_SPECS}
_PY_TYPES = {"string": str, "number": (int, float), "integer": int, "array": list, "object": dict, "boolean": bool}


def validate_args(name: str, args: dict) -> str | None:
    """Check a model-produced call against the tool schema. Returns an error message, or None if valid."""
    if name not in SPEC_BY_NAME:
        return f"unknown tool '{name}'"
    if not isinstance(args, dict):
        return "arguments must be an object"
    spec = SPEC_BY_NAME[name]
    props = spec.get("properties", {})
    missing = [r for r in spec.get("required", []) if r not in args]
    if missing:
        return f"missing required argument(s): {', '.join(missing)}"
    unknown = [k for k in args if k not in props]
    if unknown:
        return f"unknown argument(s): {', '.join(unknown)}"
    for k, v in args.items():
        p = props[k]
        t = p.get("type")
        if v is None:
            continue
        if t and (not isinstance(v, _PY_TYPES.get(t, object)) or (t in ("number", "integer") and isinstance(v, bool))):
            return f"argument '{k}' must be {t}"
        if "enum" in p and v not in p["enum"]:
            return f"argument '{k}' must be one of {p['enum']}"
    return None


# ---------------------------------------------------------------------------- planner
class GeminiInvestigator:
    def __init__(self, inv_id: str, tb: Toolbox, goal: str, client=None):
        from google.genai import types
        self.types = types
        self.client = client or make_client()
        self.inv_id, self.tb, self.goal = inv_id, tb, goal
        self.model = resolve_model(self.client)
        self.tb.planner = f"gemini:{self.model}"
        store.update_investigation(inv_id, model=self.model)
        self.config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT + "\n- Call tools only through function calls. Never invent tool results or evidence ids.",
            tools=[types.Tool(function_declarations=function_declarations())],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="AUTO")),
            temperature=0.2, max_output_tokens=8192)

    _context = LLMInvestigator._context

    def _generate(self, contents):
        """One request with free-tier handling: pacing, bounded retries on per-minute 429 and 5xx."""
        waited = 0.0
        for attempt in range(4):
            _pace()
            try:
                return self.client.models.generate_content(model=self.model, contents=contents, config=self.config)
            except Exception as exc:  # noqa: BLE001
                err = classify(exc)
                retryable = err.category in ("rate_limited", "server_error", "timeout")
                if not retryable or attempt == 3:
                    raise err from exc
                delay = min(_retry_delay_s(exc) or (5 * 2 ** attempt), 60)
                if waited + delay > config.GEMINI_MAX_RETRY_WAIT_S:
                    raise err from exc
                store.add_step(self.inv_id, "note", planner="system",
                               reason=f"Gemini {err.category}; retry {attempt + 1}/3 in {delay:.0f}s")
                time.sleep(delay)
                waited += delay
        raise GeminiUnavailable("api_error", "retries exhausted")

    def run(self) -> str:
        t = self.types
        contents = [t.Content(role="user", parts=[t.Part(text=self._context())])]
        nudged, malformed = False, 0
        for _turn in range(config.MAX_AGENT_STEPS):
            resp = self._generate(contents)
            u = resp.usage_metadata
            if u:
                store.add_tokens(self.inv_id, u.prompt_token_count or 0,
                                 (u.candidates_token_count or 0) + (u.thoughts_token_count or 0))
            cand = (resp.candidates or [None])[0]
            if cand is None or cand.content is None:
                block = getattr(getattr(resp, "prompt_feedback", None), "block_reason", None)
                finish = getattr(cand, "finish_reason", None) if cand else None
                if str(finish).endswith("MALFORMED_FUNCTION_CALL") and malformed < 2:
                    malformed += 1
                    store.add_step(self.inv_id, "error", planner=self.tb.planner,
                                   reason="Gemini produced a malformed function call; asked to retry")
                    contents.append(t.Content(role="user", parts=[t.Part(
                        text="Your last function call could not be parsed. Call the tool again with valid arguments.")]))
                    continue
                store.add_step(self.inv_id, "error", planner=self.tb.planner,
                               reason=f"Gemini returned no content (block={block}, finish={finish})")
                return f"no content from Gemini (finish={finish})"
            parts = cand.content.parts or []
            texts = [p.text for p in parts if p.text and not p.thought and p.text.strip()]
            for x in texts:
                store.add_step(self.inv_id, "thought", reason=x[:2000], planner=self.tb.planner)
            contents.append(cand.content)              # keeps thought signatures intact for the next turn
            calls = [p.function_call for p in parts if p.function_call]
            if not calls:
                if str(cand.finish_reason).endswith("MAX_TOKENS"):
                    contents.append(t.Content(role="user", parts=[t.Part(text="Continue.")]))
                    continue
                if not nudged and (not self.tb.audits or not self.tb.alert_sent):
                    nudged = True
                    missing = "submit_findings and then send_alert" if not self.tb.audits else "send_alert"
                    contents.append(t.Content(role="user", parts=[t.Part(text=f"Before finishing you must call {missing}.")]))
                    continue
                return "\n".join(texts) or "done"
            responses = []
            for c in calls:
                args = dict(c.args or {})
                reason = args.pop("reason", None)
                problem = validate_args(c.name, args)
                if problem:
                    out = {"error": f"invalid call rejected before execution: {problem}"}
                    store.add_step(self.inv_id, "error", tool=c.name, input=args, output=out, reason=reason,
                                   planner=self.tb.planner)
                else:
                    out = self.tb.run(c.name, args, reason)
                raw = json.dumps(out, ensure_ascii=False, default=str)
                payload = json.loads(raw) if len(raw) <= 12000 else {"truncated_json": raw[:12000]}
                responses.append(t.Part.from_function_response(name=c.name, response=payload, id=c.id) if c.id
                                 else t.Part.from_function_response(name=c.name, response=payload))
            contents.append(t.Content(role="user", parts=responses))
        store.add_step(self.inv_id, "error", reason="step limit reached", planner="system")
        return "step limit reached"


# ---------------------------------------------------------------------------- live check
LAST_CHECK: dict = {}


def check_connection() -> dict:
    """A real request against the configured key: list models, then call the preferred ones until one
    answers. Free-tier requests cost nothing; billing is never enabled by this code."""
    res = {"verified": False, "checked_at": store.now()}
    try:
        client = make_client()
        reset_model_cache()
        model = resolve_model(client)
        u = _RESOLVED.get("probe_usage")
        res.update(verified=True, model=model, skipped_models=_RESOLVED.get("skipped") or [],
                   visible_gemini_models=_RESOLVED.get("visible") or [],
                   tokens={"in": getattr(u, "prompt_token_count", None), "out": getattr(u, "candidates_token_count", None)})
    except Exception as exc:  # noqa: BLE001
        e = classify(exc)
        res.update(category=e.category, reason=redact(str(e))[:400])
    LAST_CHECK.clear()
    LAST_CHECK.update(res)
    return res
