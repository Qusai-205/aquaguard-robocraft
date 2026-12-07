"""Command-center regression tests: the new read endpoints, role limits, and every dashboard page
rendered headless (Streamlit AppTest) against the real services running in-process."""
from __future__ import annotations

import sys
import time
import tomllib
from pathlib import Path
from urllib.parse import urlparse

import pytest

from aquaguard import config

ROOT = Path(__file__).resolve().parent.parent
PAGES = ["overview", "investigate", "network", "decision", "lab", "evidence", "health"]


# ===================================================================== new API endpoints
def test_network_topology_is_zone_level(system):
    net = system["tel"].get("/network").json()
    zones = {p["zone"] for p in net["pipes"]}
    assert {"A", "B", "C"} <= zones
    assert all(s["zone"] in ("A", "B", "C") for s in net["sensors"])
    assert {"R1", "R2", "T1"} <= {s["id"] for s in net["special"]}
    assert "simulated" in net["source"]          # the map labels its data as simulated
    assert all("leak" not in k for p in net["pipes"] for k in p)   # no pipe-level leak claims


def test_read_endpoints_need_login(system):
    a = system["agent"]
    for path in ("/stats", "/activity", "/errors"):
        assert a.get(path).status_code == 401, path
    assert a.post("/llm/check").status_code == 401


def test_stats_match_evidence_log(system):
    h = system["login"]("view")
    s = system["agent"].get("/stats", headers=h).json()
    invs = system["agent"].get("/investigations", params={"limit": 1000}, headers=h).json()
    assert s["investigations"] == len(invs)
    wos = system["agent"].get("/work_orders", headers=h).json()
    assert s["pending_approvals"] == sum(w["status"] == "pending_approval" for w in wos)
    assert isinstance(system["agent"].get("/errors", headers=h).json(), list)
    assert isinstance(system["agent"].get("/activity", headers=h).json(), list)


def test_llm_check_is_supervisor_only_and_never_claims_without_credentials(system, monkeypatch):
    a = system["agent"]
    assert a.post("/llm/check", headers=system["login"]("op")).status_code == 403
    monkeypatch.setattr(config, "has_llm_credentials", lambda: False)
    r = a.post("/llm/check", headers=system["login"]("sup")).json()
    assert r["verified"] is False


# ===================================================================== theme / RTL
def test_theme_and_rtl():
    theme = tomllib.loads((ROOT / ".streamlit" / "config.toml").read_text(encoding="utf-8"))["theme"]
    assert theme["backgroundColor"] == "#0B1424" and theme["primaryColor"] == "#44D4F1"
    sys.path.insert(0, str(ROOT / "app"))
    import ui
    assert "direction: rtl" in ui.CSS
    assert ui.C["red"] == "#EF6666" and ui.C["green"] == "#45D5AC" and ui.C["amber"] == "#F4AD65"
    assert "undetermined" in ui.VERDICT                       # first-class outcome with its own meaning


# ===================================================================== dashboard pages headless
@pytest.fixture
def dash(system, monkeypatch):
    """AppTest of the dashboard with every HTTP call routed to the in-process services."""
    from streamlit.testing.v1 import AppTest
    sys.path.insert(0, str(ROOT / "app"))
    import ui
    by_base = {config.AGENT_URL: system["agent"], config.TELEMETRY_URL: system["tel"],
               config.FORECAST_URL: system["fc"]}

    def route(method, url, **kw):
        u = urlparse(url)
        kw.pop("timeout", None)
        return by_base[f"{u.scheme}://{u.netloc}"].request(method, u.path, **kw)
    monkeypatch.setattr(ui.requests, "request", route)

    def make(user=None, page="overview"):
        at = AppTest.from_file(str(ROOT / "app" / "dashboard.py"), default_timeout=120)
        if user:
            tok = system["login"](user)["Authorization"].split()[1]
            role = {"sup": "supervisor", "op": "operator", "view": "viewer"}[user]
            at.session_state["token"], at.session_state["user"], at.session_state["role"] = tok, user, role
        at.session_state["page"] = page
        return at
    return make


def open_login(at, user="anything", pw="x"):
    at.text_input[0].set_value(user)
    at.text_input[1].set_value(pw)
    next(b for b in at.button if b.label in ("دخول", "دخول تجريبي")).click()
    return at.run()


def test_open_access_login_accepts_any_name_and_password(dash, monkeypatch):
    """AQUAGUARD_OPEN_ADMIN=1 (local opt-in): the login form opens a supervisor session for any input."""
    monkeypatch.setattr(config, "OPEN_ADMIN", True)
    at = dash().run()
    assert not at.exception and at.session_state["role"] == "demo"
    at = open_login(at, "45434", "whatever")
    assert not at.exception
    assert at.session_state["role"] == "supervisor" and at.session_state["user"].startswith("guest-admin-")
    at.session_state["page"] = "lab"
    at.run()
    sup = [b for b in at.button if any(k in b.label for k in ("معايرة الآن", "حقن"))]
    assert sup and not any(b.disabled for b in sup)


def test_without_open_access_a_wrong_password_is_refused(dash):
    assert config.OPEN_ADMIN is False
    at = open_login(dash().run(), "45434", "whatever")
    assert not at.exception and at.session_state["role"] == "demo"
    assert any("wrong" in e.value or "خاطئ" in e.value for e in at.error)


def test_default_visitor_is_restricted_demo_and_cannot_act(dash, system):
    """Default (open admin OFF): the site opens as the restricted demo role; privileged controls stay disabled."""
    assert config.OPEN_ADMIN is False
    at = dash().run()
    assert not at.exception
    assert at.session_state["role"] == "demo" and at.session_state["user"].startswith("demo-")
    assert not any("بدون كلمة مرور" in b.label for b in at.button)        # no password-free admin entry
    lab = dash(page="lab").run()
    assert not lab.exception
    priv = [b for b in lab.button if any(k in b.label for k in ("فتح الصمام", "معايرة الآن", "حقن"))]
    assert all(b.disabled for b in priv)
    assert any("وضع العرض العام" in m.value for m in at.markdown)


def test_dashboard_without_public_demo_shows_login(dash, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_DEMO", False)
    monkeypatch.setattr(config, "OPEN_ADMIN", False)
    at = dash().run()
    assert not at.exception
    assert not at.session_state["token"] if "token" in at.session_state else True
    assert any("دخول" in b.label for b in at.button)


@pytest.mark.parametrize("page", PAGES)
def test_every_page_renders_for_demo_visitor(dash, page, monkeypatch):
    monkeypatch.setattr(config, "OPEN_ADMIN", False)
    at = dash(page=page).run()
    assert not at.exception, [e.value for e in at.exception]


def test_demo_visitor_runs_investigation_but_cannot_decide(dash, system, monkeypatch):
    monkeypatch.setattr(config, "OPEN_ADMIN", False)
    at = dash(page="investigate").run()
    assert list(at.radio(key="g_mode").options) == ["تلقائي (مُوصى به)", "✨ Gemini (Free Tier)", "⚙️ قواعد (بدون إنترنت)"]
    assert at.radio(key="g_mode").value == "auto"  # default never stops for a missing key
    at.selectbox(key="preset").set_value(list(at.selectbox(key="preset").options)[0])
    at.radio(key="g_mode").set_value("offline")
    go = next(b for b in at.button if "ابدأ التحقيق" in b.label)
    assert not go.disabled
    go.click()
    at.run()
    assert not at.exception and not at.error, [e.value for e in at.error]
    inv_id = at.session_state["inv"]
    assert inv_id.startswith("DEMO-")
    tok = {"Authorization": "Bearer " + at.session_state["token"]}
    t0 = time.time()
    while system["agent"].get(f"/investigations/{inv_id}", headers=tok).json()["status"] == "running" and time.time() - t0 < 120:
        time.sleep(0.3)
    at.session_state["page"] = "decision"
    at.run()
    assert not at.exception
    act = [b for b in at.button if "موافقة" in b.label or "رفض" in b.label]
    assert act and all(b.disabled for b in act)


@pytest.mark.parametrize("page", PAGES)
def test_every_page_renders_for_supervisor(dash, page):
    at = dash("sup", page).run()
    assert not at.exception, [e.value for e in at.exception]


def test_viewer_cannot_start_or_decide(dash, system):
    # make sure a pending work order exists
    h = system["login"]("op")
    r = system["agent"].post("/investigations", headers=h, json={"goal": "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة",
                                                                "zone": "A", "as_of": "2019-01-17 06:00", "mode": "offline"})
    inv_id = r.json()["id"]
    t0 = time.time()
    while system["agent"].get(f"/investigations/{inv_id}", headers=h).json()["status"] == "running" and time.time() - t0 < 120:
        time.sleep(0.3)
    at = dash("view", "investigate").run()
    assert not at.exception
    assert all(b.disabled for b in at.button if "ابدأ التحقيق" in b.label or "شغّل الوكيل" in b.label)
    at = dash("view", "decision").run()
    assert not at.exception
    act = [b for b in at.button if any(k in b.label for k in ("موافقة", "رفض"))]
    assert act and all(b.disabled for b in act)


def test_judge_challenge_rejects_empty_goal(dash):
    at = dash("op", "investigate").run()
    at.text_area(key="j_goal").set_value("  ")
    next(b for b in at.button if "شغّل الوكيل" in b.label).click()
    at.run()
    assert not at.exception
    assert any("فارغ" in e.value or "قصير" in e.value for e in at.error)


def test_operator_cannot_isolate_valve_from_ui(dash, system):
    at = dash("op", "lab").run()
    assert not at.exception
    sup_only = [b for b in at.button if any(k in b.label for k in ("فتح الصمام", "معايرة الآن", "حقن"))]
    assert sup_only and all(b.disabled for b in sup_only)


def test_provider_selector_offers_all_four(dash):
    at = dash("op", "investigate").run()
    assert not at.exception
    radio = at.radio(key="g_mode")
    assert list(radio.options) == ["تلقائي (مُوصى به)", "✨ Gemini (Free Tier)", "🤖 Claude", "⚙️ قواعد (بدون إنترنت)"]


def test_health_page_shows_gemini_status_without_claiming_connection(dash, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    from aquaguard import gemini_agent
    gemini_agent.LAST_CHECK.clear()
    at = dash("sup", "health").run()
    assert not at.exception
    html = " ".join(m.value for m in at.markdown)
    assert "Gemini API (Free Tier)" in html and "لا يوجد مفتاح" in html
    assert "متصل ✅" not in html


@pytest.mark.parametrize("page", PAGES)
def test_every_page_renders_with_open_access(dash, page, monkeypatch):
    monkeypatch.setattr(config, "OPEN_ADMIN", True)
    at = open_login(dash(page=page).run())
    assert not at.exception, [e.value for e in at.exception]
