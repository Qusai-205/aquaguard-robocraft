"""Shared test setup: an isolated copy of the system.

- evidence DB, operators file and outbox in a temp folder
- a temp COPY of telemetry.db (device commands and fault injections never touch the real one)
- strong random secrets for this run only
- the three services run in-process (FastAPI TestClient); the toolbox and the dispatcher are
  routed to them, so the tests need no running servers and no network.
"""
from __future__ import annotations

import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from aquaguard import config  # noqa: E402

HAS_DATA = config.TELEMETRY_DB.exists() and (config.MODELS_DIR / "forecast_A.joblib").exists()
TMP = Path(tempfile.mkdtemp(prefix="aquaguard-test-"))

config.EVIDENCE_DB = TMP / "evidence.db"
config.OPERATORS_FILE = TMP / "operators.json"
config.OUTBOX_DIR = TMP / "outbox"
config.OUTBOX_DIR.mkdir()
config.SECRET_KEY = secrets.token_urlsafe(48)
config.OPS_TOKEN = secrets.token_urlsafe(32)
config.DEVICE_TOKEN = secrets.token_urlsafe(24)
config.NTFY_TOPIC = ""
config.TELEGRAM_BOT_TOKEN = ""
config.AGENT_MODE = "offline"
config.OPEN_ADMIN = False          # tests start from the shipped default, whatever the local .env says
if HAS_DATA:
    shutil.copy(config.TELEMETRY_DB, TMP / "telemetry.db")
    config.TELEMETRY_DB = TMP / "telemetry.db"

PASSWORDS = {"sup": "supervisor-pass-1", "op": "operator-pass-1", "view": "viewer-pass-1"}


@pytest.fixture(scope="session")
def system():
    """Clients for the three services + helpers, with operators created."""
    if not HAS_DATA:
        pytest.skip("needs prepared data (scripts/prepare_data.py + train_forecast.py)")
    from fastapi.testclient import TestClient

    from aquaguard import auth, notify, store, tools
    from services import agent_api, forecast_api, telemetry_api

    store.init()
    auth.add_operator("sup", "supervisor", PASSWORDS["sup"])
    auth.add_operator("op", "operator", PASSWORDS["op"])
    auth.add_operator("view", "viewer", PASSWORDS["view"])
    clients = {"agent": TestClient(agent_api.app), "telemetry": TestClient(telemetry_api.app),
               "forecast": TestClient(forecast_api.app)}
    by_base = {config.TELEMETRY_URL: clients["telemetry"], config.FORECAST_URL: clients["forecast"]}

    def route(method, url, **kw):
        u = urlparse(url)
        base = f"{u.scheme}://{u.netloc}"
        kw.pop("timeout", None)
        resp = by_base[base].request(method, u.path, **kw)
        resp.ok = resp.status_code < 400          # requests.Response API used by the callers
        return resp

    def tb_get(self, base, path, params=None):
        r = by_base[base].get(path, params=params)
        if r.status_code >= 400:
            raise tools.ToolError(f"{r.status_code}: {r.json().get('detail')}")
        return r.json()

    tools.Toolbox._get = tb_get
    notify.requests.post = lambda url, **kw: route("POST", url, **kw)        # dispatcher -> telemetry
    agent_api.requests.request = route                                       # agent proxy -> telemetry/forecast

    def login(user):
        r = clients["agent"].post("/auth/login", json={"username": user, "password": PASSWORDS[user]})
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}

    return {"agent": clients["agent"], "tel": clients["telemetry"], "fc": clients["forecast"], "login": login,
            "store": store, "auth": auth}
