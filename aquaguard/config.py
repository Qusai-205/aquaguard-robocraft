"""Central settings. Everything secret comes from the environment (.env), never from code."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
RAW_DIR = DATA_DIR / "raw" / "battledim"
PROCESSED_DIR = DATA_DIR / "processed"
MODELS_DIR = ROOT / "models"
OUTBOX_DIR = DATA_DIR / "outbox"

TELEMETRY_DB = DATA_DIR / "telemetry.db"   # owned by the telemetry service
EVIDENCE_DB = DATA_DIR / "evidence.db"     # owned by the agent service
ZONES_FILE = PROCESSED_DIR / "zones.json"
GROUND_TRUTH_FILE = PROCESSED_DIR / "ground_truth_2019.json"  # evaluation only, never served to the agent

TELEMETRY_URL = os.getenv("TELEMETRY_URL", "http://127.0.0.1:8101")
FORECAST_URL = os.getenv("FORECAST_URL", "http://127.0.0.1:8102")
AGENT_URL = os.getenv("AGENT_URL", "http://127.0.0.1:8100")

ANTHROPIC_MODEL = os.getenv("AQUAGUARD_MODEL", "claude-haiku-5-5")
ANTHROPIC_ESCALATION_MODEL = os.getenv("AQUAGUARD_ESCALATION_MODEL", "claude-sonnet-5-5")
AGENT_MODE = os.getenv("AQUAGUARD_AGENT_MODE", "auto")  # auto | gemini | llm (Claude) | offline
# auto order. Phase One proposal: Claude is the reasoning core; Gemini (free tier) and the offline rules are fallbacks.
# The first provider whose credentials are present is used; without a Claude key, auto = Gemini.
AUTO_ORDER = [m.strip() for m in os.getenv("AQUAGUARD_AUTO_ORDER", "llm,gemini,offline").split(",") if m.strip()]

# Google Gemini (Google AI Studio). The key is read from the environment only, never logged or stored.
# GEMINI_MODEL empty = pick the first model in GEMINI_MODEL_PREFERENCES that the key can actually see.
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "").strip()
GEMINI_MODEL_PREFERENCES = os.getenv("GEMINI_MODEL_PREFERENCES", "gemini-3.5-flash-lite,gemini-3.5-flash,gemini-flash-lite-latest,gemini-flash-latest,gemini-2.5-flash-lite,gemini-2.5-flash")
GEMINI_TIMEOUT_S = int(os.getenv("GEMINI_TIMEOUT_S", "60"))
GEMINI_MIN_INTERVAL_S = float(os.getenv("GEMINI_MIN_INTERVAL_S", "6.5"))   # free tier: about 10 requests per minute
GEMINI_MAX_RETRY_WAIT_S = float(os.getenv("GEMINI_MAX_RETRY_WAIT_S", "120"))
MAX_AGENT_STEPS = int(os.getenv("AQUAGUARD_MAX_STEPS", "24"))

# Public demo (judges open the dashboard without a password). A demo session is an anonymous, signed,
# short-lived token with the lowest role: it can read its OWN investigations and start a limited number
# of new ones; it can never decide work orders, touch the lab rig, faults, provider checks or the audit log.
# The limits below are enforced by the agent service and protect the Gemini free-tier quota.
PUBLIC_DEMO = os.getenv("AQUAGUARD_PUBLIC_DEMO", "1").strip().lower() not in ("0", "false", "no", "off")
# Open admin: password-free SUPERVISOR sessions. OFF by default - anonymous visitors only ever get the restricted
# 'demo' role; approvals, dispatch, the lab rig, faults and the audit log need a password account. Setting
# AQUAGUARD_OPEN_ADMIN=1 is an explicit opt-in for a closed, supervised presentation only (audited under
# guest-admin-*); setting it back to 0 revokes every guest-admin session at once.
OPEN_ADMIN = os.getenv("AQUAGUARD_OPEN_ADMIN", "0").strip().lower() in ("1", "true", "yes", "on")
GUEST_ADMIN_SECONDS = int(os.getenv("GUEST_ADMIN_SECONDS", "7200"))
DEMO_SESSION_SECONDS = int(os.getenv("DEMO_SESSION_SECONDS", "7200"))
DEMO_SESSIONS_PER_CLIENT_HOUR = int(os.getenv("DEMO_SESSIONS_PER_CLIENT_HOUR", "20"))
DEMO_MAX_RUNNING = int(os.getenv("DEMO_MAX_RUNNING", "2"))              # demo investigations running at once (all visitors)
DEMO_MAX_PER_SESSION = int(os.getenv("DEMO_MAX_PER_SESSION", "3"))      # per demo session (2 h)
DEMO_MAX_PER_CLIENT_HOUR = int(os.getenv("DEMO_MAX_PER_CLIENT_HOUR", "4"))  # per visitor address, any session
DEMO_DAILY_RUNS = int(os.getenv("DEMO_DAILY_RUNS", "150"))              # all demo investigations per day
DEMO_GEMINI_DAILY_RUNS = int(os.getenv("DEMO_GEMINI_DAILY_RUNS", "25"))  # demo Gemini investigations per day
DEMO_GEMINI_DAILY_TOKENS = int(os.getenv("DEMO_GEMINI_DAILY_TOKENS", "1500000"))  # demo Gemini input+output tokens per day

# Secrets have NO defaults. Missing or weak values disable the feature (fail closed).
# setup.bat / `python scripts/manage_operators.py init` generate random values into .env.
DEVICE_TOKEN = os.getenv("AQUAGUARD_DEVICE_TOKEN", "").strip()   # shared with the ESP32 (firmware config.h)
OPS_TOKEN = os.getenv("AQUAGUARD_OPS_TOKEN", "").strip()         # agent service -> telemetry command queue only
SECRET_KEY = os.getenv("AQUAGUARD_SECRET_KEY", "").strip()       # signs operator session tokens
OPERATORS_FILE = Path(os.getenv("AQUAGUARD_OPERATORS_FILE", str(DATA_DIR / "operators.json")))
COMMAND_TTL_SECONDS = int(os.getenv("AQUAGUARD_COMMAND_TTL", "120"))  # undelivered device commands expire
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

for d in (PROCESSED_DIR, MODELS_DIR, OUTBOX_DIR):
    d.mkdir(parents=True, exist_ok=True)


def has_llm_credentials() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN") or os.getenv("ANTHROPIC_PROFILE"))


def gemini_api_key() -> str:
    return (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()


def has_gemini_credentials() -> bool:
    return bool(gemini_api_key())


def gemini_model_preferences() -> list[str]:
    if GEMINI_MODEL:
        return [GEMINI_MODEL]
    return [m.strip() for m in GEMINI_MODEL_PREFERENCES.split(",") if m.strip()]
