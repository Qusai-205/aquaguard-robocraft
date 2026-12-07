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
AGENT_MODE = os.getenv("AQUAGUARD_AGENT_MODE", "auto")  # auto | llm | offline
MAX_AGENT_STEPS = int(os.getenv("AQUAGUARD_MAX_STEPS", "24"))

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
