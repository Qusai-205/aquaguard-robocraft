"""AquaGuard AI - Water Intelligence Command Center (Streamlit, port 8501).

Pages: Overview | AI Investigation (+ Judge Challenge) | Network Monitoring | Decision Center |
Digital Twin Lab | Evidence & Analytics | System Health.

The dashboard holds no decision logic. It calls the agent, telemetry and forecast services and
shows what they return or what the evidence log recorded. No KPI, chart or reasoning trace here is
invented: when a value is not available the page says so.
"""
from __future__ import annotations

import json
import platform
import subprocess
import sys
import time
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))
from ui import (AGENT, C, CSS, FC, STAGE_OF_TOOL, STAGES, TEL, TOOL_AR, VERDICT, ZONE_COLORS, api, card,  # noqa: E402
                dumps, esc, hero, kpi, pill, planner_pill, plot_layout, short, source_tag, verdict_pill)

SIM_STATE = ROOT / "data" / "sim_state.json"
EVAL_FILE = ROOT / "docs" / "evaluation_results.json"
DATA_MIN, DATA_MAX = date(2018, 1, 12), date(2019, 12, 31)

st.set_page_config(page_title="AquaGuard AI · Command Center", page_icon="💧", layout="wide",
                   initial_sidebar_state="auto")
st.markdown(CSS, unsafe_allow_html=True)

PAGES = [("overview", "🏠 الرئيسية"), ("investigate", "🔎 تحقيق ذكي"), ("decision", "✅ القرارات والموافقة"),
         ("network", "🌐 خريطة الشبكة"), ("lab", "🧪 المختبر"), ("evidence", "📊 الأدلة والنتائج"),
         ("health", "🩺 حالة النظام")]
PAGE_HINT = {"overview": "ملخص سريع ونقطة البداية", "investigate": "اكتب سؤالاً والوكيل يحقق بنفسه",
             "decision": "وافق أو ارفض أوامر العمل", "network": "المناطق والحساسات على الخريطة",
             "lab": "منصة ESP32 الحية أو المحاكي", "evidence": "كل خطوة ودليل ونتائج التقييم",
             "health": "الخدمات والنماذج والسجل"}
PAGE_KEYS = [p[0] for p in PAGES]


def go_to(page: str, **state):
    st.session_state["page"] = page
    st.session_state.update(state)


# =========================================================================================== sidebar
health, _ = api("GET", f"{AGENT}/health", timeout=4)
DEMO_ON = bool(health and (health.get("public_demo") or {}).get("enabled"))
OPEN_ADMIN = bool(health and (health.get("public_demo") or {}).get("open_admin"))
# Open access (team decision, AQUAGUARD_OPEN_ADMIN=1): everyone who opens the site gets the full session
# automatically - no login, no visitor/admin split. Every action is still checked and audited by the agent
# service. With open access off, visitors get the restricted demo session and admins use the login.
if st.session_state.get("token"):
    api("GET", f"{AGENT}/auth/me", timeout=4)       # an expired session is dropped by api() on 401 ...
    if not st.session_state.get("token"):           # ... and a fresh one is opened silently below
        for _k in ("user", "role"):
            st.session_state.pop(_k, None)
if not st.session_state.get("token") and OPEN_ADMIN and not st.session_state.get("open_refused"):
    _d, _e = api("POST", f"{AGENT}/auth/open_admin", timeout=6)
    if _d:
        st.session_state.update(token=_d["token"], user=_d["username"], role=_d["role"])
    else:
        st.session_state["open_refused"] = _e
if not st.session_state.get("token") and DEMO_ON and not st.session_state.get("demo_refused"):
    _d, _e = api("POST", f"{AGENT}/auth/demo", timeout=6)
    if _d:
        st.session_state.update(token=_d["token"], user=_d["username"], role="demo")
    else:
        st.session_state["demo_refused"] = _e
OPEN_SESSION = str(st.session_state.get("user", "")).startswith("guest-admin-")


def open_admin_button():
    """Password-free admin (team decision): one click gives a supervisor session, audited under guest-admin-*."""
    if st.button("🔓 دخول الإدارة (بدون كلمة مرور)", type="primary", width="stretch", key="open_admin"):
        res, err = api("POST", f"{AGENT}/auth/open_admin")
        if err:
            st.error(err)
        else:
            st.session_state.update(token=res["token"], user=res["username"], role=res["role"])
            st.rerun()
    st.caption("صلاحية مشرف كاملة: موافقة، وإرسال، وصمام المختبر، وأعطال. كل قرار يُسجَّل باسم الجلسة في سجل التدقيق.")


def admin_login_form():
    with st.form("login"):
        u = st.text_input("اسم المستخدم")
        pw = st.text_input("كلمة المرور", type="password")
        if st.form_submit_button("دخول", type="primary", width="stretch"):
            res, err = api("POST", f"{AGENT}/auth/login", json={"username": u, "password": pw})
            if err:
                st.error(err)
            else:
                st.session_state.update(token=res["token"], user=res["username"], role=res["role"])
                st.rerun()
    st.caption("للمشغّلين والمشرفين فقط. الحسابات محلية: `python scripts/manage_operators.py`")


with st.sidebar:
    st.markdown(f"<div class='ag-brand'><span>💧</span><div><b>AquaGuard AI</b><small>كشف فاقد المياه والطاقة بالذكاء "
                "الاصطناعي</small></div></div>", unsafe_allow_html=True)
    if OPEN_SESSION:
        pass                                   # open access: nothing to log into, everything is available
    elif st.session_state.get("role") == "demo":
        st.markdown(f"{pill('👁️ زائر · عرض عام', C['cyan'])}", unsafe_allow_html=True)
        st.caption("بدون كلمة مرور. يمكنك تشغيل تحقيقات محدودة ورؤية الأدوات والأدلة والمدقق، لا الموافقة ولا التحكم.")
        if OPEN_ADMIN:
            open_admin_button()
            with st.expander("🔐 دخول بحساب (اسم وكلمة مرور)"):
                admin_login_form()
        else:
            with st.expander("🔐 دخول الإدارة (مشغّل / مشرف)"):
                admin_login_form()
    elif st.session_state.get("token"):
        st.markdown(f"{pill('👤 ' + st.session_state['user'], C['cyan'])} {pill(st.session_state['role'], C['green'])}",
                    unsafe_allow_html=True)
        if st.button("تسجيل خروج" + (" (العودة للعرض العام)" if DEMO_ON else ""), width="stretch"):
            for k in ("token", "user", "role", "inv", "last_receipt"):
                st.session_state.pop(k, None)
            st.rerun()
    else:
        if OPEN_ADMIN:
            open_admin_button()
        st.markdown("**🔐 دخول الإدارة (مشغّل / مشرف)**")
        admin_login_form()
    if not OPEN_SESSION:
        st.divider()
    if "page" not in st.session_state:
        st.session_state["page"] = "overview"
    st.radio("التنقل", PAGE_KEYS, key="page", format_func=dict(PAGES).get, label_visibility="collapsed")
    st.caption("📍 " + PAGE_HINT.get(st.session_state["page"], ""))
    with st.expander("❓ كيف أستخدم الموقع؟"):
        st.markdown("1. **تحقيق ذكي:** اختر حالة جاهزة أو اكتب سؤالك واضغط «ابدأ التحقيق».\n"
                    "2. شاهد الوكيل يستدعي الأدوات خطوة بخطوة، والمدقق يراجع كل ادعاء.\n"
                    "3. **القرارات والموافقة:** وافق على أمر العمل أو عدّله أو ارفضه.\n"
                    "4. **المختبر:** شغّل تسرباً في المحاكي وشاهد الإنذار ثم أغلق الصمام.")
    st.divider()
    if health:
        mode = health["default_mode"]
        st.caption("المزوّد الافتراضي (تلقائي): " + {"gemini": "✨ Gemini", "llm": "🤖 Claude · " + health["model"]}.get(
            mode, "⚙️ مخطِّط قواعد (لا توجد بيانات اعتماد Gemini أو Claude)"))
        if not health.get("security", {}).get("device_control"):
            st.warning("التحكم بجهاز المختبر معطّل: رموز الجهاز غير مضبوطة في .env")
    else:
        st.error("خدمة الوكيل غير متاحة")

if not st.session_state.get("token"):
    hero("AquaGuard AI — مركز ذكاء المياه والطاقة",
         "وكيل تحقيق ذكي يخطط خطواته بنفسه، ويستدعي أدوات قياس وتوقع حقيقية، ويمر بمدقق مستقل، "
         "ثم يتوقف عند موافقة الإنسان قبل أي إجراء.")
    c = st.columns(3)
    card_txt = [("1 · هدف بلغة طبيعية", "المشغّل أو المحكّم يكتب هدفاً جديداً، والوكيل يختار الأدوات حسب ما يجده."),
                ("2 · أدلة ومدقق مستقل", "كل ادعاء يستند إلى دليل مسجَّل (E1، E2…)، ومدقق بقواعد يقبل أو يرفض."),
                ("3 · موافقة بشرية ثم أثر حقيقي", "لا يُرسل أمر عمل ولا يُغلق صمام المختبر إلا بموافقة حساب مخوَّل.")]
    for col, (t, d) in zip(c, card_txt):
        col.markdown(f'<div class="ag-kpi"><div class="val" style="font-size:1.05rem">{t}</div><div class="sub" style="font-size:0.85rem">{d}</div></div>',
                     unsafe_allow_html=True)
    why = st.session_state.get("demo_refused")
    st.info("العرض العام غير متاح الآن" + (f" ({why})" if why else "") + ". سجّل الدخول من الشريط الجانبي.")
    st.stop()

ROLE = st.session_state.get("role", "viewer")
IS_SUP, CAN_ACT = ROLE == "supervisor", ROLE in ("operator", "supervisor")
IS_DEMO = ROLE == "demo"
CAN_RUN = CAN_ACT or IS_DEMO          # demo sessions may start limited investigations (checked again by the server)
if IS_DEMO:  # only when open access is switched off
    st.markdown('<div class="ag-demo"><b>وضع العرض العام</b> · شغّل تحقيقاً حقيقياً بـ Gemini أو بالقواعد، وشاهد كل أداة '
                'ورقم دليل وقرار المدقق المستقل. أوامر العمل التي يصيغها الوكيل هنا <b>مسودات تدريبية</b>: لا يستطيع أحد '
                'الموافقة عليها أو إرسالها، لأن أي إجراء حقيقي يحتاج قرار إنسان مخوَّل بحسابه.</div>', unsafe_allow_html=True)


# =========================================================================================== shared
def service_health() -> dict:
    out = {}
    for name, url in (("agent", AGENT), ("telemetry", TEL), ("forecast", FC)):
        t0 = time.perf_counter()
        data, err = api("GET", f"{url}/health", timeout=4)
        out[name] = {"ok": bool(data) and not err, "ms": round((time.perf_counter() - t0) * 1000), "data": data, "err": err}
    return out


def forecast_figure(zone: str, end: str | None, hours: float, show_alerts: bool = True, height: int = 320):
    """Measured vs forecast with the p10-p90 band and the recorded alert windows shaded."""
    params = {"hours": hours}
    if zone != "LAB" and end:
        params["end"] = end
    data, err = api("GET", f"{FC}/forecast/{zone}", params=params)
    if err or not data or not data.get("available"):
        return None, err or (data or {}).get("reason", "لا يوجد توقع لهذه المنطقة")
    s = data["series"]
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=s["ts"], y=s["p90"], line=dict(width=0), showlegend=False, hoverinfo="skip"))
    fig.add_trace(go.Scatter(x=s["ts"], y=s["p10"], fill="tonexty", fillcolor="rgba(68,212,241,0.16)", line=dict(width=0),
                             name="نطاق التوقع p10–p90"))
    fig.add_trace(go.Scatter(x=s["ts"], y=s["p50"], line=dict(color=C["cyan"], dash="dash"), name="الطلب المتوقع p50"))
    fig.add_trace(go.Scatter(x=s["ts"], y=s["actual"], line=dict(color=C["red"], width=2.4), name="التدفق المقاس"))
    if show_alerts and zone != "LAB" and s["ts"]:
        al, _ = api("GET", f"{FC}/alerts/{zone}", params={"start": s["ts"][0], "end": s["ts"][-1]})
        for a in (al or {}).get("alerts", []):
            fig.add_vrect(x0=a["start"], x1=a["end"], fillcolor=C["amber"], opacity=0.10, line_width=0,
                          annotation_text="نافذة شذوذ", annotation_position="top left",
                          annotation_font_color=C["amber"])
    if zone != "LAB" and end:
        fig.add_vline(x=end, line_color=C["green"], line_dash="dot")
    return plot_layout(fig, height, f"المنطقة {zone} — المقاس مقابل المتوقع ({data['units']})"), None


def stage_bar(inv: dict):
    steps = inv["steps"]
    reached = {"goal"}
    for s in steps:
        if s["kind"] in ("thought", "note"):
            reached.add("plan")
        if s["kind"] == "tool":
            reached.add(STAGE_OF_TOOL.get(s["tool"], "tools"))
            reached.add("plan")
        if s["kind"] == "audit":
            reached.update({"evidence", "audit"})
        if s["kind"] == "decision":
            reached.add("approval")
    html_ = ""
    for key, label in STAGES:
        cls = "done" if key in reached else ""
        if key == "approval" and inv["status"] == "awaiting_approval":
            cls, label = "wait", "⏸️ بانتظار الموافقة البشرية"
        html_ += f'<div class="ag-stage {cls}">{label}</div>'
    st.markdown(f'<div class="ag-stages">{html_}</div>', unsafe_allow_html=True)


def render_timeline(inv: dict, key_prefix: str = "t"):
    n = 0
    for s in inv["steps"]:
        kind, tool, who = s["kind"], s["tool"], planner_pill(s.get("planner"))
        if kind == "goal":
            st.markdown(f'<div class="ag-step"><span class="num">🎯</span>{who}<b>الهدف</b>'
                        f'<div class="why">{esc(s["reason"])}</div><div class="meta">{esc(s["input"])}</div></div>',
                        unsafe_allow_html=True)
            continue
        if kind in ("thought", "note"):
            label = "خطة / ملاحظة مسجّلة" if kind == "note" else "نص صريح من النموذج"
            st.markdown(f'<div class="ag-step note"><span class="num">🧭</span>{who}<b>{label}</b>'
                        f'<div class="why">{esc(s["reason"])}</div></div>', unsafe_allow_html=True)
            continue
        if kind == "final":
            st.markdown(f'<div class="ag-step decision"><span class="num">🏁</span>{who}<b>الخلاصة</b>'
                        f'<div class="why">{esc(s["reason"])}</div></div>', unsafe_allow_html=True)
            continue
        if kind == "error":
            st.markdown(f'<div class="ag-step err"><span class="num">⚠️</span>{who}<b>خطأ / تحويل</b>'
                        f'<div class="why">{esc(s["reason"])}</div></div>', unsafe_allow_html=True)
            continue
        if kind == "audit":
            o = s["output"]
            rows = "".join(f"<li>{'✅' if c['passed'] else '❌'} {esc(c['rule'])} — <small>{esc(c['detail'])}</small></li>"
                           for c in o["checks"])
            st.markdown(f'<div class="ag-step audit"><span class="num">🛡️</span>{who}<b>المدقق المستقل</b> '
                        f'{pill(o["decision"], C["amber"])} {verdict_pill(o["verdict"])}'
                        f'<div class="meta">الثقة المعلنة {o["stated_confidence"]} ← المعدَّلة {o["adjusted_confidence"]}</div>'
                        f'<ul style="margin:4px 0 0">{rows}</ul></div>', unsafe_allow_html=True)
            continue
        n += 1
        cls = "decision" if kind in ("decision", "outcome") else ("err" if s["error"] else "")
        status = pill("فشل", C["red"]) if s["error"] else pill("نجح", C["green"])
        dur = f' · {s["duration_ms"]} ms' if s.get("duration_ms") is not None else ""
        eid = pill(s["evidence_id"], C["cyan"]) if s.get("evidence_id") else ""
        st.markdown(f'<div class="ag-step {cls}"><span class="num">{n}</span>{who}{eid}<b>{esc(TOOL_AR.get(tool, tool))}</b> '
                    f'<code>{esc(tool)}</code> {status}<span class="meta">{dur}</span>'
                    f'<div class="why">💬 {esc(s["reason"] or "—")}</div>'
                    f'<div class="out">📊 {esc(short(s["output"]))}</div></div>', unsafe_allow_html=True)
        with st.expander(f"المدخلات والاستجابة الخام · {s.get('evidence_id') or tool}", expanded=False):
            st.json({"input": s["input"], "output": s["output"]}, expanded=False)


def result_panel(inv: dict):
    v = inv["verdict"]
    if v is None:
        return
    t, color, meaning = VERDICT.get(v, (v, C["muted"], ""))
    audits = [s for s in inv["steps"] if s["kind"] == "audit"]
    last = audits[-1] if audits else None
    conf = inv["confidence"]
    conf_txt = ("مرتفعة" if conf >= 0.7 else "متوسطة" if conf >= 0.45 else "منخفضة") if conf is not None else "—"
    c1, c2, c3 = st.columns([1.2, 1, 1])
    kpi(c1, "الحكم بعد التدقيق", t, meaning, color)
    kpi(c2, "الثقة", conf if conf is not None else "—",
        f"{conf_txt} · ثقة بعد تعديل المدقق، وليست احتمال تسرب مُعايَراً")
    kpi(c3, "قرار المدقق", last["output"]["decision"] if last else "—",
        "approve = الأدلة تكفي · return/downgrade = ناقصة")
    if last:
        f = last["input"]
        claims = "".join(f"<li>{esc(c['text'])} {' '.join(pill(e, C['cyan']) for e in c['evidence'])}</li>" for c in f.get("claims", []))
        issues = last["output"].get("issues") or []
        missing = f.get("missing_evidence")
        failed = [c for c in last["output"]["checks"] if not c["passed"]]
        unc = "".join(f"<li>{esc(x)}</li>" for x in ([missing] if missing else []) + list(issues) +
                      [f"{c['rule']}: {c['detail']}" for c in failed])
        energy = next((s["output"] for s in inv["steps"] if s["kind"] == "tool" and s["tool"] == "estimate_energy_loss"
                       and not s["error"]), None)
        assumptions = ""
        if energy:
            assumptions = (f"<li>الطاقة {esc(energy['energy_associated_kwh'])} kWh و CO₂ {esc(energy['co2_kg'])} kg: <b>تقدير كنطاق</b>. "
                           f"{esc(energy.get('basis'))}</li><li>الوفر المتحقق غير متاح قبل قراءات ما بعد الإصلاح.</li>")
        a, b = st.columns(2)
        a.markdown(f'<div class="ag-card"><b>✅ الأدلة الداعمة</b><ul>{claims or "<li>لا ادعاءات</li>"}</ul></div>',
                   unsafe_allow_html=True)
        b.markdown(f'<div class="ag-card"><b>❔ عدم اليقين والأدلة الناقصة</b><ul>{unc or "<li>لم يسجّل المدقق نقصاً</li>"}'
                   f'{assumptions}<li>نتائج على بيانات محاكاة BattLeDIM، وليست تحققاً ميدانياً.</li></ul></div>',
                   unsafe_allow_html=True)
    nxt = {"leak_suspected": "راجع مسودة أمر الفحص في «مركز القرار»: موافقة أو تعديل أو رفض.",
           "sensor_fault": "فحص الحساس المعلَّم ومعايرته، ثم إعادة التحقيق.",
           "explained_by_demand": "لا إجراء. يُغلق التحقيق ويبقى مسجَّلاً.",
           "undetermined": "اجمع الدليل الناقص المذكور أعلاه، أو أعد التحقيق بنافذة أطول. لا يُرسل فريق على أدلة غير كافية."}.get(v, "")
    st.markdown(f'<div class="ag-card"><b>➡️ الإجراء التالي المقترح:</b> {esc(nxt)}</div>', unsafe_allow_html=True)
    if inv["status"] == "awaiting_approval":
        st.button("الانتقال إلى مركز القرار ←", type="primary", on_click=go_to, args=("decision",), key=f"to_dec_{inv['id']}")


PROVIDER_LABEL = {"gemini": "✨ Gemini", "llm": "🤖 Claude", "offline": "⚙️ قواعد", "offline (fallback)": "⚙️ قواعد (بعد تعذّر النموذج)"}


def failed_provider(inv: dict) -> str:
    for s in inv["steps"]:
        r = s.get("reason") or ""
        if s["kind"] == "error" and s.get("planner") == "system" and " unavailable (" in r:
            return r.split(" unavailable (")[0]
    return "النموذج"


def mode_banner(inv: dict):
    if str(inv["mode"]).startswith("offline (fallback)"):
        who = failed_provider(inv)
        st.error(f"⚠️ {who} لم يكمل هذا التحقيق ({inv.get('fallback_reason') or 'API غير متاح'}). "
                 f"الخطوات الموسومة «مخطِّط قواعد» ليست قرارات {who}.")
    elif inv["status"] == "failed" and inv.get("fallback_reason"):
        st.error(f"⛔ تعذّر تشغيل {failed_provider(inv)} والاحتياطي مطفأ، فتوقف التحقيق. السبب: {inv['fallback_reason']}")
    elif inv["mode"] == "offline":
        st.caption("⚙️ نفّذ هذا التحقيقَ المخطِّطُ الاحتياطي القائم على القواعد، وليس نموذج ذكاء اصطناعي.")
    elif inv["mode"] == "gemini":
        st.caption(f"✨ خطط هذا التحقيقَ Gemini ({inv['model']}) عبر استدعاء دوال حقيقي. كل أداة استدعاها ومدخلاتها والسبب الذي كتبه موسومة أدناه.")
    elif inv["mode"] == "llm":
        st.caption(f"🤖 خطط هذا التحقيقَ Claude ({inv['model']}). كل أداة استدعاها والسبب الذي كتبه موسومان أدناه.")


def latest_investigations(limit=50):
    data, _ = api("GET", f"{AGENT}/investigations", params={"limit": limit})
    return data or []


def inv_label(x: dict) -> str:
    return f"{x['id']} · {x['zone'] or '?'} · {VERDICT.get(x['verdict'], (x['verdict'],))[0]} · {x['mode']}"


# =========================================================================================== OVERVIEW
def page_overview():
    hero("💧 أهلاً بك في AquaGuard AI", "نظام يكتشف فاقد المياه في الشبكة: وكيل ذكي يحقق بنفسه بأدوات قياس وتوقع "
         "حقيقية، ومدقق مستقل يراجع كل ادعاء، وأنت تقرر في النهاية. كل رقم هنا محسوب من البيانات، لا شيء مكتوب يدوياً.")
    steps = [("1", "🔎 شغّل تحقيقاً", "اختر حالة جاهزة أو اكتب سؤالك، والوكيل يختار الأدوات بنفسه.", "investigate", "ابدأ تحقيقاً ←"),
             ("2", "✅ قرّر", "راجع الأدلة ووافق على أمر العمل أو عدّله أو ارفضه.", "decision", "اذهب إلى القرارات ←"),
             ("3", "🧪 جرّب المختبر", "افتح تسرباً في المحاكي وشاهد الإنذار وإغلاق الصمام.", "lab", "افتح المختبر ←")]
    cols = st.columns(3)
    for col, (n, t, d, page, label) in zip(cols, steps):
        with col:
            st.markdown(f'<div class="ag-start"><div class="n">{n}</div><div class="t">{t}</div><div class="d">{d}</div></div>',
                        unsafe_allow_html=True)
            st.button(label, key=f"start_{page}", on_click=go_to, args=(page,), width="stretch",
                      type="primary" if n == "1" else "secondary")
    st.write("")
    sh = service_health()
    stats, _ = api("GET", f"{AGENT}/stats")
    zones, _ = api("GET", f"{TEL}/zones")
    ok = sum(v["ok"] for v in sh.values())
    c = st.columns(6)
    kpi(c[0], "الخدمات العاملة", f"{ok}/3", " · ".join(f"{k} {v['ms']}ms" for k, v in sh.items() if v["ok"]),
        C["green"] if ok == 3 else C["red"])
    if zones:
        net_zones = [z for z in zones if z != "LAB"]
        n_sensors = sum(len(zones[z].get("pressure_sensors", [])) + len(zones[z].get("flow_sensors", [])) +
                        len(zones[z].get("level_sensors", [])) for z in net_zones)
        kpi(c[1], "المناطق المراقبة", len(net_zones), f"+ منصة المختبر · {n_sensors} حساساً في الشبكة")
    else:
        kpi(c[1], "المناطق المراقبة", "—", "خدمة القياسات غير متاحة")
    if stats:
        open_n = stats["by_status"].get("running", 0) + stats["by_status"].get("awaiting_approval", 0)
        kpi(c[2], "التحقيقات المسجلة", stats["investigations"], f"مفتوحة الآن: {open_n}")
        kpi(c[3], "بانتظار الموافقة", stats["pending_approvals"], "أوامر عمل لم يقررها إنسان",
            C["amber"] if stats["pending_approvals"] else C["text"])
        kpi(c[4], "استدعاءات الأدوات", stats["tool_calls"], f"منها فاشلة: {stats['tool_errors']}")
        modes = stats["by_mode"]
        kpi(c[5], "بواسطة Gemini / Claude", f"{modes.get('gemini', 0)} / {modes.get('llm', 0)}",
            f"احتياطي: {modes.get('offline', 0)} · تحويل: {modes.get('offline (fallback)', 0)}", C["violet"])
    st.write("")
    left, right = st.columns([1.6, 1])
    with left:
        st.markdown("#### 📈 مراقبة الشبكة")
        latest = [x for x in (stats or {}).get("latest", []) if x["zone"] in ("A", "C")]
        if latest:
            inv, _ = api("GET", f"{AGENT}/investigations/{latest[0]['id']}")
            end, zone = inv["as_of"][:16], inv["zone"]
            note = f"نافذة آخر تحقيق مكتمل {inv['id']}"
        else:
            end, zone, note = "2019-01-17 06:00", "A", "لا توجد تحقيقات بعد · نافذة عرض افتراضية"
        fig, err = forecast_figure(zone, end, 72, height=300)
        st.markdown(source_tag("historical") + f'<span class="ag-src">{esc(note)}</span>', unsafe_allow_html=True)
        if fig:
            st.plotly_chart(fig, width="stretch")
        else:
            st.info(err)
        st.button("▶️ ابدأ تحقيقاً جديداً", type="primary", on_click=go_to, args=("investigate",), width="stretch")
    with right:
        st.markdown("#### 🧾 آخر النتائج بعد التدقيق")
        for x in (stats or {}).get("latest", []):
            st.markdown(f'<div class="ag-card">{verdict_pill(x["verdict"])} <b>{esc(x["id"])}</b> · المنطقة {esc(x["zone"])}'
                        f'<div class="ag-step meta" style="border:0;padding:0;margin:0;background:none">الثقة {esc(x["confidence"])} · '
                        f'{esc(x["mode"])} · {esc(x["finished_at"])}</div></div>', unsafe_allow_html=True)
        if not (stats or {}).get("latest"):
            st.caption("لا توجد نتائج مكتملة بعد.")
        st.markdown("#### 🛰️ صحة الحساسات")
        qinv = next((x for x in (stats or {}).get("latest", []) if x["zone"] in ("A", "B", "C")), None)
        if qinv:
            inv, _ = api("GET", f"{AGENT}/investigations/{qinv['id']}")
            q = None
            if inv and inv.get("as_of") and inv["as_of"] != "live":
                q, _ = api("GET", f"{TEL}/quality/{qinv['zone']}", params={"end": inv["as_of"][:16], "hours": 24})
            if q and isinstance(q.get("sensors"), list):
                cnt = pd.Series([x["status"] for x in q["sensors"]]).value_counts().to_dict()
                st.markdown(f'{pill("سليم " + str(cnt.get("ok", 0)), C["green"])}{pill("مشبوه " + str(cnt.get("suspect", 0)), C["amber"])}'
                            f'{pill("معطوب " + str(cnt.get("bad", 0)), C["red"])}', unsafe_allow_html=True)
                st.caption(f"المنطقة {q['zone']} · النافذة {q['window'][0]} → {q['window'][1]} · من التحقيق {qinv['id']}")
        else:
            st.caption("تظهر بعد أول تحقيق في منطقة شبكة.")
    with st.expander("🤖 نشاط الوكيل الأخير (تفاصيل تقنية)"):
        act, _ = api("GET", f"{AGENT}/activity", params={"limit": 10})
        if act:
            df = pd.DataFrame(act)[["created_at", "inv_id", "seq", "kind", "tool", "evidence_id", "planner", "error"]]
            st.dataframe(df, hide_index=True, width="stretch")
        else:
            st.caption("لا يوجد نشاط بعد.")


# =========================================================================================== INVESTIGATION
PRESETS = {
    "تسرب في المنطقة A (بعد بدء تسرب p523)": ("حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", date(2019, 1, 17), dtime(6, 0)),
    "ارتفاع طبيعي في الطلب (فترة هادئة)": ("حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", date(2019, 1, 10), dtime(12, 0)),
    "منطقة بلا عداد تدفق (B) ← غير محسوم": ("حقق في المنطقة B وحدد إن كانت تحتاج فحصاً", "B", date(2019, 7, 12), dtime(12, 0)),
    "أي منطقة أولاً؟ (ترتيب ثم تحقيق)": ("أي منطقة يجب فحصها أولاً؟ رتب المناطق وحقق في الأعلى خطراً", None, date(2019, 4, 5), dtime(6, 0)),
    "اقتراح جدول ضخ للمنطقة C (اقتراح فقط)": ("اقترح جدول ضخ للمنطقة C لليوم القادم وتحقق من عدم وجود فاقد فيها", "C", date(2019, 6, 20), dtime(12, 0)),
    "منصة المختبر (قراءات ESP32 حية أو محاكي)": ("حقق في منصة المختبر وحدد إن كان هناك تسرب يستحق إرسال فريق", "LAB", None, None),
}
ZONE_OPTS = ["تلقائي من النص", "A", "B", "C", "LAB"]


def start_investigation(goal, zsel, d, t, mode, allow_fb):
    body = {"goal": goal.strip(), "mode": mode, "allow_fallback": allow_fb}
    if zsel != "تلقائي من النص":
        body["zone"] = zsel
    if zsel != "LAB":
        body["as_of"] = f"{d} {t.strftime('%H:%M')}"
    res, err = api("POST", f"{AGENT}/investigations", json=body)
    if err:
        msg = str(err)
        ar = next((v for k, v in (
            ("still running", "تحقيقك السابق ما زال يعمل. انتظر حتى ينتهي."),
            ("this demo session has used", "استنفدت هذه الجلسة تحقيقاتها. حدّث الصفحة لبدء جلسة جديدة."),
            ("per visitor per hour", "وصلت حد التحقيقات لكل زائر في الساعة. حاول لاحقاً."),
            ("already running", "عدد التحقيقات الجارية الآن لكل الزوار وصل الحد. حاول بعد دقيقة."),
            ("today's investigation limit", "وصل العرض العام حد التحقيقات اليومي."),
            ("Gemini quota", "نفدت حصة Gemini اليومية للعرض العام. اختر «قواعد (بدون إنترنت)»، وهي موسومة بوضوح."),
            ("Claude is not offered", "Claude غير متاح في العرض العام لأنه مدفوع. اختر Gemini أو القواعد."),
        ) if k in msg), None)
        st.error(f"لم يبدأ التحقيق: {ar or msg}" + (f" ({msg})" if ar else ""))
    else:
        st.session_state["inv"] = res["id"]
        st.success(f"بدأ التحقيق {res['id']} — المخطِّط: {res['mode']}")


def investigation_inputs(prefix: str, preset=None, blank=False):
    p = PRESETS.get(preset) if preset else None
    goal = st.text_area("الهدف بلغة طبيعية", key=f"{prefix}_goal", height=90,
                        value="" if blank else (p[0] if p else "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة"),
                        placeholder="مثال: هل استهلاك المنطقة C الليلة طبيعي أم يحتاج فحصاً؟")
    zsel = st.selectbox("المنطقة", ZONE_OPTS, key=f"{prefix}_zone",
                        index=ZONE_OPTS.index(p[1]) if p and p[1] else 0,
                        help="A رئيسية بعداد · B بلا عداد تدفق (ضغط فقط) · C خزان ومضخة · LAB منصة ESP32")
    is_lab = zsel == "LAB"
    c1, c2 = st.columns(2)
    d = c1.date_input("تاريخ التحقيق", key=f"{prefix}_date", value=(p[2] if p and p[2] else date(2019, 1, 17)),
                      min_value=DATA_MIN, max_value=DATA_MAX, disabled=is_lab, help="بيانات BattLeDIM التاريخية: 2018-01-12 → 2019-12-31")
    t = c2.time_input("الساعة", key=f"{prefix}_time", value=(p[3] if p and p[3] else dtime(6, 0)), disabled=is_lab)
    mode = st.radio("مزوّد الوكيل", ["gemini", "offline", "auto"] if IS_DEMO else ["gemini", "llm", "offline", "auto"],
                    horizontal=True, key=f"{prefix}_mode",
                    format_func={"gemini": "✨ Gemini (Free Tier)", "llm": "🤖 Claude", "offline": "⚙️ قواعد (بدون إنترنت)",
                                 "auto": "تلقائي"}.get,
                    help="تلقائي = Gemini إن وُجد مفتاحه، ثم Claude، ثم القواعد. المزوّد والنموذج الفعليان يظهران على كل تحقيق.")
    allow_fb = st.checkbox("إذا تعذّر النموذج أكمل بالمخطِّط الاحتياطي (موسوم بوضوح)", value=mode != "gemini", key=f"{prefix}_fb",
                           disabled=mode == "offline",
                           help="أطفئه لإثبات أن القرار من النموذج وحده: عند فشل الـ API يتوقف التحقيق ويُعرض السبب بدل التحويل.")
    if is_lab:
        st.markdown(source_tag("simulator") + source_tag("live") + " المصدر يظهر على كل قراءة", unsafe_allow_html=True)
    else:
        st.markdown(source_tag("historical"), unsafe_allow_html=True)
    return goal, zsel, d, t, mode, allow_fb


def page_investigate():
    hero("🔎 تحقيق ذكي",
         "اكتب هدفاً، وشاهد الوكيل يختار الأدوات واحدة تلو الأخرى من الأحداث المسجلة فعلاً، ثم المدقق المستقل، ثم نقطة الموافقة.")
    left, right = st.columns([1, 2.1])
    with left:
        tab_guided, tab_judge = st.tabs(["🧭 حالات موجّهة", "⚖️ تحدّي المحكّم"])
        with tab_guided:
            preset = st.selectbox("حالة جاهزة (للتسهيل فقط)", list(PRESETS), key="preset")
            vals = investigation_inputs("g", preset)
            if st.button("▶️ ابدأ التحقيق", type="primary", width="stretch", disabled=not CAN_RUN, key="g_go"):
                if len(vals[0].strip()) < 3:
                    st.error("اكتب هدفاً من 3 أحرف على الأقل")
                else:
                    start_investigation(*vals)
        with tab_judge:
            st.caption("أدخل هدفاً جديداً بالكامل. يعمل الوكيل الحقيقي على البيانات المسجلة، ولا تُعرض أي نتيجة جاهزة. "
                       "النطاق المدعوم: المناطق A وB وC (2018-01-12 → 2019-12-31) أو منصة المختبر الحية.")
            if st.button("🆕 تحدٍّ جديد", width="stretch"):
                for k in [k for k in st.session_state if k.startswith("j_")] + ["inv"]:
                    st.session_state.pop(k, None)
                st.rerun()
            vals_j = investigation_inputs("j", blank=True)
            if st.button("⚖️ شغّل الوكيل على هذا التحدي", type="primary", width="stretch", disabled=not CAN_RUN, key="j_go"):
                g = vals_j[0].strip()
                if len(g) < 3:
                    st.error("الهدف فارغ أو قصير جداً.")
                elif len(g) > 500:
                    st.error("الهدف أطول من 500 حرف.")
                else:
                    start_investigation(*vals_j)
        if IS_DEMO:
            lim, _ = api("GET", f"{AGENT}/demo/limits")
            if lim:
                L, U = lim["limits"], lim.get("usage", {})
                st.caption(f"حدود العرض العام (يفرضها الخادم): {U.get('session_total', 0)} من {L['per_session']} تحقيقات لهذه الجلسة · "
                           f"{L['per_visitor_per_hour']} لكل زائر في الساعة · {L['max_running_all_visitors']} في الوقت نفسه لكل الزوار · "
                           f"Gemini اليوم {U.get('day_gemini_runs', 0)} من {L['daily_gemini_runs']}. "
                           "عند نفاد حصة Gemini يبقى مخطِّط القواعد متاحاً وموسوماً.")
        elif not CAN_ACT:
            st.warning("دورك viewer: يمكنك المشاهدة فقط.")
        invs = latest_investigations(20)
        if invs:
            ids = [i["id"] for i in invs]
            cur = st.session_state.get("inv")
            pick = st.selectbox("عرض تحقيق سابق", ids, index=ids.index(cur) if cur in ids else 0,
                                format_func=lambda i: next(inv_label(x) for x in invs if x["id"] == i))
            st.session_state["inv"] = pick

    with right:
        @st.fragment(run_every=2)
        def live():
            inv_id = st.session_state.get("inv")
            if not inv_id:
                st.info("ابدأ تحقيقاً، وسيظهر هنا كل حدث يسجله الوكيل: الأداة، والسبب الذي كتبه، والمدخلات، والنتيجة، ورقم الدليل.")
                return
            inv, err = api("GET", f"{AGENT}/investigations/{inv_id}")
            if err:
                st.error(err)
                return
            running = inv["status"] == "running"
            st.markdown(f"### {esc(inv['id'])} {verdict_pill(inv['verdict'])} {pill(inv['status'], C['cyan'])}"
                        + (" ⏳" if running else ""), unsafe_allow_html=True)
            mode_banner(inv)
            st.caption(f"الهدف: {inv['goal']} · المنطقة {inv['zone'] or 'تلقائي'} · الوقت {inv['as_of']} · طلبه {inv.get('requested_by') or '-'}"
                       + f" · المزوّد: {PROVIDER_LABEL.get(inv['mode'], inv['mode'])}" + (f" · النموذج: {inv['model']}" if inv.get("model") else "")
                       + (f" · الرموز (دخل/خرج): {inv['tokens_in']:,}/{inv['tokens_out']:,}" if inv.get("tokens_in") else ""))
            stage_bar(inv)
            if not running:
                result_panel(inv)
            if inv["zone"] and inv["zone"] != "B":
                fig, _ = forecast_figure(inv["zone"], None if inv["as_of"] == "live" else inv["as_of"][:16],
                                         0.5 if inv["zone"] == "LAB" else 72, height=280)
                if fig:
                    st.plotly_chart(fig, width="stretch", key=f"fc_{inv['id']}")
            st.markdown("#### الخط الزمني للتنفيذ (من الأحداث المسجلة)")
            render_timeline(inv)
        live()


# =========================================================================================== NETWORK
def network_map(highlight: str | None, selected: str):
    net, err = api("GET", f"{TEL}/network", timeout=30)
    if err:
        st.info(f"الخريطة غير متاحة: {err}")
        return
    fig = go.Figure()
    for z in ("SRC", "A", "B", "C"):
        xs, ys = [], []
        for p in net["pipes"]:
            if p["zone"] == z:
                xs += p["x"] + [None]
                ys += p["y"] + [None]
        width = 3.2 if z == highlight else (2.0 if z == selected else 1.1)
        color = C["red"] if z == highlight else ZONE_COLORS.get(z, C["muted"])
        fig.add_trace(go.Scatter(x=xs, y=ys, mode="lines", line=dict(color=color, width=width), hoverinfo="skip",
                                 name={"SRC": "خطوط المصدر", "A": "المنطقة A", "B": "المنطقة B", "C": "المنطقة C"}[z]
                                 + (" ⚠️ مشتبه بها" if z == highlight else "")))
    sens = pd.DataFrame(net["sensors"])
    for kind, sym, lab in (("pressure", "circle", "حساس ضغط"), ("flow", "diamond", "عداد تدفق"), ("level", "square", "مستوى خزان")):
        d = sens[sens["kind"] == kind]
        if len(d):
            fig.add_trace(go.Scatter(x=d["x"], y=d["y"], mode="markers", name=lab, text=d["id"] + " · " + d["zone"],
                                     hovertemplate="%{text}<extra></extra>",
                                     marker=dict(symbol=sym, size=8 if kind == "pressure" else 12, color=C["text"],
                                                 line=dict(color=C["bg"], width=1))))
    sp = pd.DataFrame(net["special"])
    fig.add_trace(go.Scatter(x=sp["x"], y=sp["y"], mode="markers+text", text=sp["id"], textposition="top center",
                             name="خزانات ومصادر", marker=dict(symbol="star", size=15, color=C["amber"])))
    plot_layout(fig, 470)
    fig.update_xaxes(visible=False)
    fig.update_yaxes(visible=False, scaleanchor="x")
    st.plotly_chart(fig, width="stretch")
    st.caption(f"المصدر: {net['source']}. التحديد على مستوى المنطقة فقط: الخريطة لا تحدد أنبوباً متسرباً بعينه. "
               "أقرب حساس ضغط هبط هو «نقطة بدء» للفحص الميداني، وليس موقع التسرب.")


def page_network():
    hero("🌐 خريطة الشبكة", "قياسات BattLeDIM التاريخية ومخرجات نموذج التوقع الحقيقية لأي نافذة تختارها.")
    zones, _ = api("GET", f"{TEL}/zones")
    c1, c2, c3, c4 = st.columns(4)
    zone = c1.selectbox("المنطقة", ["A", "C", "B"], format_func=lambda z: (zones or {}).get(z, {}).get("name_ar", z))
    d = c2.date_input("حتى تاريخ", value=date(2019, 1, 17), min_value=DATA_MIN, max_value=DATA_MAX)
    t = c3.time_input("الساعة", value=dtime(6, 0))
    hours = c4.select_slider("النافذة (ساعة)", [24, 48, 72, 168], value=72)
    end = f"{d} {t.strftime('%H:%M')}"
    st.markdown(source_tag("historical"), unsafe_allow_html=True)

    stats, _ = api("GET", f"{AGENT}/stats")
    suspect = next((x for x in (stats or {}).get("latest", []) if x["verdict"] == "leak_suspected" and x["zone"] in ("A", "B", "C")), None)
    m1, m2 = st.columns([1.5, 1])
    with m1:
        st.markdown("#### 🗺️ مخطط شبكة L-TOWN")
        network_map(suspect["zone"] if suspect else None, zone)
        if suspect:
            st.caption(f"المنطقة المظللة بالأحمر: آخر حكم «اشتباه فاقد» في {suspect['id']}.")
    with m2:
        st.markdown("#### تفاصيل المنطقة")
        z = (zones or {}).get(zone, {})
        card(f"<b>{esc(z.get('name_ar', zone))}</b><br>العقد: {esc(z.get('nodes'))}<br>التغذية: <code>{esc(z.get('feed'))}</code><br>"
             f"معادلة التدفق الداخل: <code>{esc(z.get('inflow_formula'))}</code><br>"
             f"عدادات التدفق: {esc(', '.join(z.get('flow_sensors', [])) or 'لا يوجد')}<br>"
             f"حساسات الضغط: {len(z.get('pressure_sensors', []))}"
             + (f"<br>حساس مستوى: {esc(', '.join(z.get('level_sensors', [])))}" if z.get("level_sensors") else ""))
        q, qerr = api("GET", f"{TEL}/quality/{zone}", params={"end": end, "hours": min(hours, 72)})
        if q:
            df = pd.DataFrame(q["sensors"])[["sensor", "family", "status", "missing_pct", "longest_flat_min", "flags"]]
            st.markdown("**صحة الحساسات في النافذة**")
            st.dataframe(df, hide_index=True, width="stretch", height=230)
        else:
            st.caption(qerr)

    st.markdown("#### التدفق المقاس مقابل التوقع")
    if zone == "B":
        st.info("المنطقة B بلا عداد تدفق خاص بها، فلا يوجد ميزان أو توقع لها. تدفقها داخل في ميزان المنطقة A، والضغط هو الدليل الوحيد هنا.")
    else:
        fig, err = forecast_figure(zone, end, hours)
        if fig:
            st.plotly_chart(fig, width="stretch")
            st.caption("الشريط السماوي نطاق التوقع (p10–p90) من نموذج LightGBM المدرَّب على 2018. الخط الأحمر هو المقاس. "
                       "المناطق الكهرمانية نوافذ تجاوز فيها المقاس حد p90 لثلاث ساعات أو أكثر، وهي إشارة أولى فقط وليست حكماً.")
        else:
            st.info(err)

    st.markdown("#### اتجاه الضغط")
    p, perr = api("GET", f"{TEL}/pressure_trend/{zone}", params={"end": end, "hours": min(hours, 72)})
    if p and p.get("available", True) and p.get("sensors"):
        pdf = pd.DataFrame(p["sensors"]).sort_values("delta_m").head(15)
        fig = go.Figure(go.Bar(x=pdf["delta_m"], y=pdf["sensor"], orientation="h",
                               marker_color=[C["red"] if v <= -0.15 else C["cyan"] for v in pdf["delta_m"]]))
        a, b = st.columns(2)
        with a:
            st.plotly_chart(plot_layout(fig, 340, "تغير الضغط مقارنة بنفس الساعات في 7 أيام سابقة (م)"), width="stretch")
        top = list(pdf["sensor"].head(3))
        tl, _ = api("GET", f"{TEL}/telemetry/{zone}", params={"end": end, "hours": min(hours, 72), "sensors": ",".join(top)})
        with b:
            if tl and tl.get("series"):
                s = tl["series"]
                fig2 = go.Figure([go.Scatter(x=s["ts"], y=s[k], name=k) for k in top if k in s])
                st.plotly_chart(plot_layout(fig2, 340, "الضغط لأكثر 3 حساسات هبوطاً (م)"), width="stretch")
        st.caption(f"الوسيط {p.get('median_delta')} م · نسبة الحساسات الهابطة {p.get('share_dropping')} · "
                   f"أقوى هبوط موضعي: {(p.get('strongest_local_drop') or {}).get('sensor')} "
                   f"({(p.get('strongest_local_drop') or {}).get('beyond_zone_median_m')} م تحت وسيط المنطقة)"
                   + (" · طُرح مستوى الخزان T1 أولاً" if p.get("tank_level_removed") else ""))
    else:
        st.caption(perr or (p or {}).get("reason"))

    st.markdown("#### مقارنة المنطقتين A وC")
    rows = []
    for zz in ("A", "C"):
        data, _ = api("GET", f"{FC}/forecast/{zz}", params={"end": end, "hours": hours})
        if data and data.get("available"):
            s = pd.DataFrame(data["series"])
            s["ratio"] = s["actual"] / s["p50"]
            rows.append((zz, s))
    if rows:
        fig = go.Figure([go.Scatter(x=s["ts"], y=s["ratio"], name=f"المنطقة {zz}", line=dict(color=ZONE_COLORS[zz]))
                         for zz, s in rows])
        fig.add_hline(y=1, line_dash="dot", line_color=C["muted"])
        st.plotly_chart(plot_layout(fig, 260, "المقاس ÷ المتوقع (1 = مطابق للتوقع)"), width="stretch")


# =========================================================================================== DECISION CENTER
def device_status_map() -> dict:
    hist, _ = api("GET", f"{TEL}/device/lab-01/history", params={"limit": 100})
    return {h["id"]: h for h in hist or []}


def receipt(wo: dict):
    d = wo.get("dispatch") or {}
    dev = device_status_map()
    rows = [("أمر العمل", wo["id"]), ("القرار", wo["status"]), ("بواسطة", wo.get("operator")), ("وقت القرار", wo.get("decided_at"))]
    lines = "".join(f"<li><b>{esc(k)}:</b> {esc(v)}</li>" for k, v in rows)
    ch = ""
    for name, label in (("outbox", "ملف أمر العمل"), ("ntfy", "إشعار الهاتف (ntfy)"), ("telegram", "Telegram"),
                        ("device_indicator", "أمر مؤشر الجهاز"), ("device_valve", "أمر عزل الصمام")):
        if name not in d:
            continue
        x = d[name]
        if name.startswith("device"):
            resp = x.get("response") or {}
            cid = resp.get("id") if isinstance(resp, dict) else None
            status = dev.get(cid, {}).get("status") if cid else None
            if not x.get("sent"):
                state = pill("فشل الإرسال", C["red"])
            else:
                state = {"executed": pill("نُفِّذ وأكّده الجهاز", C["green"]), "delivered": pill("سُلِّم، بانتظار تأكيد التنفيذ", C["amber"]),
                         "pending": pill("في الطابور، لم يستلمه الجهاز بعد", C["amber"]), "expired": pill("انتهت صلاحيته دون تسليم", C["red"]),
                         "rejected": pill("رفضه الجهاز", C["red"])}.get(status, pill(f"الحالة: {status}", C["muted"]))
            ch += f"<li>{label} #{esc(cid)} {state}</li>"
        elif name == "outbox":
            ch += f"<li>{label}: {pill('كُتب', C['green']) if x.get('sent') else pill('لم يُكتب', C['red'])} <code>{esc(x.get('file'))}</code></li>"
        else:
            ch += f"<li>{label}: " + (pill("أُرسل", C["green"]) if x.get("sent") else pill(f"لم يُرسل ({x.get('reason') or x.get('status')})", C["muted"])) + "</li>"
    card(f"<b>🧾 إيصال الإجراء</b><ul>{lines}</ul><b>القنوات</b><ul>{ch or '<li>لا قنوات (رُفض الأمر)</li>'}</ul>")


def page_decision():
    hero("✅ القرارات والموافقة", "الوكيل يجهّز مسودة أمر العمل فقط. أنت من يوافق أو يعدّل أو يرفض، ولا يُرسل شيء قبل قرارك.")
    if IS_DEMO:
        card("<b>لماذا يتوقف الوكيل هنا؟</b><br>الوكيل يجمع الأدلة والمدقق المستقل يراجعها، لكن إرسال فريق أو إغلاق صمام "
             "له كلفة وأثر حقيقي، والأدلة من SCADA ونموذج توقع وليست فحصاً ميدانياً. لذلك القرار لإنسان مسؤول بحسابه، "
             "ويُسجَّل باسمه ووقته ولا يمكن تكراره. في العرض العام تظهر مسودات تحقيقاتك هنا للاطلاع فقط: "
             "الخادم يرفض الموافقة عليها أو إرسالها من أي حساب.")
    pend, err = api("GET", f"{AGENT}/work_orders", params={"status": "demo_draft" if IS_DEMO else "pending_approval"})
    if err:
        st.error(err)
    if not pend:
        st.success("لا توجد مسودات من تحقيقاتك بعد. شغّل تحقيقاً من صفحة التحقيق الذكي." if IS_DEMO
                   else "لا توجد حوادث بانتظار القرار.")
    for wo in pend or []:
        b = wo["body"]
        with st.container(border=True):
            st.markdown(f"### 🚨 {esc(wo['id'])} — {esc(wo['title'])} {verdict_pill(b.get('verdict'))} {pill(wo['priority'], C['amber'])}",
                        unsafe_allow_html=True)
            c = st.columns(5)
            kpi(c[0], "المنطقة", wo["zone"], "مختبر ESP32" if wo["zone"] == "LAB" else "BattLeDIM (محاكاة)")
            kpi(c[1], "الثقة بعد التدقيق", b.get("confidence"), "بعد تعديل المدقق")
            kpi(c[2], "قرار المدقق", b.get("auditor_decision"), esc("; ".join(b.get("auditor_issues") or [])) or "لا ملاحظات")
            kpi(c[3], "الدور المطلوب", "operator", "supervisor إذا اخترت عزل الصمام" if wo["zone"] == "LAB" else "")
            kpi(c[4], "الأدلة", len(b.get("evidence_ids", [])), " ".join(b.get("evidence_ids", [])) + f" · {wo['inv_id']}")
            a1, a2 = st.columns(2)
            with a1:
                card(f"<b>الخلاصة</b><br>{esc(b.get('summary'))}<br><br><b>المبرر</b><br>{esc(b.get('justification'))}"
                     f"<br><br><b>نقطة البدء المقترحة</b> (تقريبية، ليست موقعاً مؤكداً): {esc(b.get('location_hint'))}")
            with a2:
                e = b.get("energy")
                if e:
                    card(f"<b>⚡ الطاقة المرتبطة بالفاقد (تقدير كنطاق)</b><br>{esc(e['energy_associated_kwh'])} kWh · CO₂ {esc(e['co2_kg'])} kg"
                         f"<br><small>الأساس: {esc(e.get('basis'))}</small><br><small>الافتراضات: {esc(' · '.join(f'{k}: {v}' for k, v in (e.get('labels') or {}).items()) if isinstance(e.get('labels'), dict) else e.get('labels'))}</small>"
                         "<br><small>الوفر المتحقق غير متاح: يحتاج قراءات قبل الإصلاح وبعده.</small>")
                else:
                    card("<b>⚡ الطاقة</b><br>لا يوجد تقدير طاقة لهذا الأمر.")
            if IS_DEMO:
                card("<b>الإجراءات المقترحة</b><br>" + "<br>".join("• " + esc(x) for x in b.get("actions", []))
                     + "<br><br>🔒 <b>مسودة تدريبية:</b> زر الموافقة غير متاح هنا، والخادم يرفض أي قرار على هذه المسودة (403).")
                st.button("✅ موافقة وإرسال (يتطلب حساب مشغّل)", key=f"ok{wo['id']}", disabled=True, width="stretch")
                continue
            actions = st.text_area("الإجراءات الموصى بها (يمكن تعديلها، سطر لكل إجراء)", "\n".join(b.get("actions", [])), key=f"a{wo['id']}")
            x1, x2 = st.columns(2)
            pr = x1.selectbox("الأولوية", ["P1", "P2", "P3"], index=["P1", "P2", "P3"].index(wo["priority"]), key=f"p{wo['id']}")
            note = x2.text_input("ملاحظة", key=f"n{wo['id']}")
            iso = confirm = False
            if wo["zone"] == "LAB":
                iso = st.checkbox("🔒 عزل المقطع: إغلاق صمام منصة المختبر (للمشرف فقط)", key=f"i{wo['id']}", disabled=not IS_SUP)
                if iso:
                    confirm = st.checkbox("أؤكد أن هذا صمام منصة المختبر المعزولة فقط، وأن الإغلاق قراري", key=f"c{wo['id']}")
            st.caption(("يُسجَّل قرارك في سجل التدقيق باسم جلستك. " if OPEN_SESSION else
                        f"سيُسجَّل القرار باسم الحساب الداخل: {st.session_state['user']} ({ROLE}). ")
                       + "الخادم يرفض أي موافقة مكررة أو متزامنة على الأمر نفسه.")

            def decide(kind, wo=wo, actions=actions, pr=pr, note=note, iso=iso, confirm=confirm):
                if iso and not confirm:
                    st.error("أكّد عزل الصمام أولاً، أو ألغِ خيار العزل.")
                    return
                edited = [x.strip() for x in actions.splitlines() if x.strip()]
                res, e2 = api("POST", f"{AGENT}/work_orders/{wo['id']}/decision",
                              json={"decision": kind, "note": note, "priority": pr, "actions": edited, "isolate_valve": iso})
                if e2:
                    st.error(e2)
                else:
                    st.session_state["last_receipt"] = wo["id"]
                    st.rerun()
            b1, b2, b3 = st.columns(3)
            if b1.button("✅ موافقة وإرسال", key=f"ok{wo['id']}", type="primary", disabled=not CAN_ACT, width="stretch"):
                decide("approve")
            if b2.button("✏️ تعديل ثم موافقة", key=f"ed{wo['id']}", disabled=not CAN_ACT, width="stretch"):
                decide("edit_and_approve")
            if b3.button("⛔ رفض", key=f"rj{wo['id']}", disabled=not CAN_ACT, width="stretch"):
                decide("reject")

    last = st.session_state.get("last_receipt")
    if last:
        wos, _ = api("GET", f"{AGENT}/work_orders")
        w = next((x for x in wos or [] if x["id"] == last), None)
        if w:
            st.markdown("### آخر قرار")
            receipt(w)
    st.divider()
    st.markdown("### سجل القرارات")
    allw, _ = api("GET", f"{AGENT}/work_orders")
    for w in [x for x in allw or [] if x["status"] not in ("pending_approval", "demo_draft")][:15]:
        with st.expander(f"{w['id']} · {w['zone']} · {w['status']} · {w.get('operator') or '-'} · {w.get('decided_at') or ''}"):
            receipt(w)


# =========================================================================================== LAB
def page_lab():
    hero("🧪 المختبر", "منصة ESP32 حقيقية (أو محاكيها) بين عدادَي تدفق: أي ماء يختفي بينهما هو «فاقد» يمكن قياسه.")

    @st.fragment(run_every=2)
    def live():
        rows, err = api("GET", f"{TEL}/lab/latest", params={"limit": 300}, timeout=5)
        if err:
            st.error(err)
            return
        if not rows:
            st.warning("لا توجد قراءات بعد. شغّل لوحة ESP32 أو المحاكي: `start.bat --sim`")
            return
        df = pd.DataFrame(rows)
        df["ts"] = pd.to_datetime(df["ts"])
        last = df.iloc[-1]
        age = (datetime.now() - last["ts"].to_pydatetime()).total_seconds()
        src = "live" if last["source"] == "esp32" else "simulator"
        st.markdown(source_tag(src) + (" وضع المحاكاة: القراءات مولّدة برمجياً، وليست من عتاد." if src == "simulator" else ""),
                    unsafe_allow_html=True)
        c = st.columns(6)
        kpi(c[0], "الاتصال", "متصل" if age < 10 else "منقطع", f"آخر قراءة قبل {age:.0f} ث", C["green"] if age < 10 else C["red"])
        kpi(c[1], "تدفق الدخول", f"{last['flow_in']:.2f}", "L/min")
        kpi(c[2], "تدفق الخروج", f"{last['flow_out']:.2f}", "L/min")
        diff = last["flow_in"] - last["flow_out"]
        kpi(c[3], "الفرق", f"{diff:.2f}", "فرق موجب مستمر = ماء يُفقد بين العدادين", C["amber"] if diff > 0.5 else C["text"])
        kpi(c[4], "الضغط", f"{last['pressure']:.2f}" if last["pressure"] is not None else "—", "bar")
        kpi(c[5], "الصمام", "مفتوح" if last["valve_open"] else "مغلق 🔒", "المضخة: غير مقاسة في المنصة")
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=df["ts"], y=df["flow_in"], name="دخول", line=dict(color=C["cyan"])))
        fig.add_trace(go.Scatter(x=df["ts"], y=df["flow_out"], name="خروج", line=dict(color=C["green"])))
        fig.add_trace(go.Scatter(x=df["ts"], y=df["flow_in"] - df["flow_out"], name="الفرق", line=dict(color=C["amber"], dash="dot")))
        closed = df[df["valve_open"] == 0]
        if len(closed):
            fig.add_vrect(x0=closed["ts"].min(), x1=closed["ts"].max(), fillcolor=C["red"], opacity=0.08, line_width=0,
                          annotation_text="الصمام مغلق", annotation_font_color=C["red"])
        st.plotly_chart(plot_layout(fig, 300), width="stretch")
        q, _ = api("GET", f"{TEL}/quality/LAB", params={"hours": 0.1}, timeout=5)
        if q:
            st.markdown("**مؤشرات أعطال الحساسات (آخر 6 دقائق):** " + " ".join(
                pill(f"{x['sensor']}: {x['status']}", {"ok": C["green"], "suspect": C["amber"], "bad": C["red"]}.get(x["status"], C["muted"]))
                for x in q["sensors"]), unsafe_allow_html=True)
        hist, _ = api("GET", f"{TEL}/device/lab-01/history", params={"limit": 15}, timeout=5)
        if hist:
            st.markdown("**أوامر الجهاز وتأكيداتها** (تُرسل فقط بعد موافقة مخوَّلة؛ «executed» = أكّد الجهاز التنفيذ)")
            st.dataframe(pd.DataFrame(hist), hide_index=True, width="stretch", height=220)
        # guided sequence, derived only from recorded state
        cal, _ = api("GET", f"{FC}/lab/calibration")
        invs = [x for x in latest_investigations(30) if x["zone"] == "LAB"]
        wos, _ = api("GET", f"{AGENT}/work_orders")
        lab_wo = next((w for w in wos or [] if w["zone"] == "LAB"), None)
        steps = [("قراءات تصل", age < 10), ("معايرة العدادين", bool(cal and cal.get("ratio"))),
                 ("فرق تدفق ظاهر (تسرب)", diff > 0.5), ("تحقيق LAB مكتمل", bool(invs and invs[0]["status"] != "running")),
                 ("قرار بشري على أمر LAB", bool(lab_wo and lab_wo["status"] != "pending_approval")),
                 ("الجهاز أكّد تنفيذ أمر", any(h["status"] == "executed" for h in hist or []))]
        st.markdown('<div class="ag-stages">' + "".join(f'<div class="ag-stage {"done" if ok else ""}">{esc(t)}</div>' for t, ok in steps)
                    + "</div>", unsafe_allow_html=True)
    live()

    c1, c2, c3 = st.columns(3)
    with c1:
        st.markdown("**📏 معايرة العدادين** (أغلق صنبور التسرب واترك الماء يجري دقيقتين)")
        if st.button("معايرة الآن", disabled=not IS_SUP, help="للمشرف فقط"):
            res, err = api("POST", f"{AGENT}/lab/calibrate")
            st.error(err) if err else st.success(f"النسبة {res['ratio']} · الضجيج {res['noise']} L/min")
        cal, _ = api("GET", f"{FC}/lab/calibration")
        st.caption(f"المعايرة الحالية: {cal}")
    with c2:
        st.markdown("**🧪 سيناريو المحاكي** (يؤثر على المحاكي فقط، لا على العتاد)")
        try:
            cur = json.loads(SIM_STATE.read_text()).get("scenario", "normal")
        except (OSError, ValueError):
            cur = "normal"
        opts = ["normal", "leak", "demand_up", "sensor_stuck", "sensor_dead"]
        sc = st.selectbox("السيناريو", opts, index=opts.index(cur), disabled=not CAN_ACT,
                          format_func={"normal": "طبيعي", "leak": "تسرب بين العدادين", "demand_up": "ارتفاع طلب",
                                       "sensor_stuck": "حساس متجمد", "sensor_dead": "حساس مفصول"}.get)
        if sc != cur and CAN_ACT:
            SIM_STATE.write_text(json.dumps({"scenario": sc}))
            st.success("تم تغيير السيناريو")
    with c3:
        st.markdown("**🔧 أوامر يدوية** (للمشرف، تُسجَّل في سجل التدقيق)")
        for label, cmd in (("🔓 فتح الصمام", "open_valve"), ("🧹 إطفاء مؤشر أمر العمل", "clear")):
            if st.button(label, disabled=not IS_SUP):
                res, err = api("POST", f"{AGENT}/lab/command", json={"command": cmd})
                st.error(err) if err else st.success(f"في الطابور #{res.get('id')} · ينتهي إن لم يُستلم {res.get('expires_at')}")

    with st.expander("💉 حقن عطل حساس في بيانات BattLeDIM (لاختبار حالة «عطل حساس»)"):
        st.caption("الحقن مُعلن هنا للشفافية. أداة فحص الجودة لا ترى هذا الجدول، وعليها اكتشاف العطل من القراءات نفسها.")
        f1, f2, f3, f4 = st.columns(4)
        sensor = f1.selectbox("الحساس", ["p227", "p235", "PUMP_1", "T1", "n54", "n105", "n1"])
        kind = f2.selectbox("النوع", ["stuck", "spike", "dropout", "offset"])
        fs = f3.text_input("من", "2019-01-16 00:00")
        fe = f4.text_input("إلى", "2019-01-17 06:00")
        if st.button("حقن", disabled=not IS_SUP):
            _, err = api("POST", f"{AGENT}/faults", json={"sensor": sensor, "kind": kind, "start": fs, "end": fe})
            st.error(err) if err else st.success("تم الحقن")
        faults, _ = api("GET", f"{TEL}/faults")
        if faults:
            st.dataframe(pd.DataFrame(faults), hide_index=True)
            if st.button("إزالة كل الأعطال المحقونة", disabled=not IS_SUP):
                api("DELETE", f"{AGENT}/faults")
                st.rerun()


# =========================================================================================== EVIDENCE
def ci(x: dict) -> str:
    return f"{x['count']}/{x['of']} ({x['rate']:.0%}, CI95 {x['ci95'][0]:.0%}–{x['ci95'][1]:.0%})" if x and x.get("ci95") else "—"


def tool_digest(inv: dict) -> dict:
    """Key recorded numbers per tool, for side-by-side comparison."""
    out = {}
    for s in inv["steps"]:
        if s["kind"] != "tool" or s["error"]:
            continue
        o, t = s["output"] or {}, s["tool"]
        if t == "check_sensor_quality":
            out["جودة الحساسات"] = o.get("summary")
        elif t == "compare_flow_balance" and o.get("available") is not False:
            out["نسبة الفترات فوق p90"] = o.get("share_periods_above_p90")
            out["الحجم غير المفسَّر"] = (o.get("unexplained_volume") or {}).get("point")
            out["تدفق الليل z"] = (o.get("night_flow") or {}).get("z_score")
        elif t == "check_pressure_trend":
            out["تغير الضغط الوسيط"] = o.get("median_delta")
            out["أقوى هبوط موضعي"] = (o.get("strongest_local_drop") or {}).get("beyond_zone_median_m")
        elif t == "estimate_energy_loss":
            out["الطاقة kWh"] = o.get("energy_associated_kwh")
        elif t == "list_alerts":
            out["عدد التنبيهات"] = len(o.get("alerts", []))
    return out


def page_evidence():
    hero("📊 الأدلة والنتائج", "الأدلة التشغيلية المسجلة منفصلة عن التقييم العلمي على بيانات المحاكاة.")
    t_ops, t_sci, t_cmp = st.tabs(["🗂️ الأدلة التشغيلية", "🔬 التقييم العلمي", "⚖️ مقارنة تحقيقين"])
    invs = latest_investigations(100)
    with t_ops:
        if invs:
            st.dataframe(pd.DataFrame(invs), hide_index=True, width="stretch", height=260)
            pick = st.selectbox("افتح تحقيقاً", [i["id"] for i in invs], format_func=lambda i: next(inv_label(x) for x in invs if x["id"] == i))
            inv, _ = api("GET", f"{AGENT}/investigations/{pick}")
            if inv:
                ev = [{"دليل": s["evidence_id"], "الأداة": s["tool"], "المخطِّط": s["planner"], "خطأ": bool(s["error"]),
                       "الخلاصة": short(s["output"]), "ms": s["duration_ms"]} for s in inv["steps"] if s["evidence_id"]]
                st.dataframe(pd.DataFrame(ev), hide_index=True, width="stretch")
                for s in [s for s in inv["steps"] if s["kind"] == "audit"]:
                    st.markdown("**نتيجة المدقق**")
                    st.dataframe(pd.DataFrame(s["output"]["checks"]), hide_index=True, width="stretch")
                if inv["work_orders"]:
                    st.markdown("**أوامر العمل**")
                    st.dataframe(pd.DataFrame(inv["work_orders"])[["id", "status", "priority", "operator", "decided_at"]], hide_index=True)
        st.markdown("#### النتائج الميدانية (المتوقع مقابل المتحقق)")
        disp, _ = api("GET", f"{AGENT}/work_orders", params={"status": "dispatched"})
        if disp:
            w = st.selectbox("أمر العمل", [x["id"] for x in disp])
            fr = st.selectbox("النتيجة", ["leak_found", "no_leak", "sensor_fault_confirmed", "other"],
                              format_func={"leak_found": "وُجد تسرب", "no_leak": "لا يوجد تسرب", "sensor_fault_confirmed": "عطل حساس مؤكد",
                                           "other": "أخرى"}.get)
            nt = st.text_input("ملاحظات الفريق")
            if st.button("حفظ النتيجة", disabled=not CAN_ACT):
                _, err = api("POST", f"{AGENT}/work_orders/{w}/outcome", json={"field_result": fr, "notes": nt})
                st.error(err) if err else st.success("حُفظت")
        outs, _ = api("GET", f"{AGENT}/outcomes")
        if outs:
            st.dataframe(pd.DataFrame(outs), hide_index=True, width="stretch")
        else:
            st.caption("لا توجد نتائج ميدانية مسجلة بعد.")

    with t_sci:
        if not EVAL_FILE.exists():
            st.info("لا يوجد ملف تقييم. شغّل: python scripts/evaluate.py")
        else:
            ev = json.loads(EVAL_FILE.read_text(encoding="utf-8"))
            s = ev["summary"]
            st.warning("⚠️ نتائج على محاكاة BattLeDIM (L-TOWN)، وليست تحققاً ميدانياً. عتبات المدقق ضُبطت أثناء فحص نوافذ من 2019، "
                       "فهذا ليس اختباراً مستقلاً بالكامل.")
            st.caption(f"آخر تشغيل: {ev.get('run_at')} · المخطِّط: {s.get('planner')}")
            st.markdown(f"**المنهجية:** {s.get('detection_protocol')}. **الحساب المنقّى:** {s.get('clean_baseline_rule')}.")
            raw, clean, old = s.get("detection_raw", {}), s.get("detection_clean_baseline", {}), s.get("old_model_reference_raw", {})
            tbl = pd.DataFrame({"النافذة": ["12 ساعة", "24 ساعة", "72 ساعة"],
                                "النموذج القديم (خام، من 19)": [f"{old.get(k)}/19" for k in ("within_12h", "within_24h", "within_72h")],
                                "خام (19 تسرباً)": [ci(raw.get(k)) for k in ("within_12h", "within_24h", "within_72h")],
                                "منقّى (بلا تلوث سابق)": [ci(clean.get(k)) for k in ("within_12h", "within_24h", "within_72h")]})
            st.dataframe(tbl, hide_index=True, width="stretch")
            fig = go.Figure()
            for name, src, col in (("القديم", None, C["muted"]), ("خام", raw, C["cyan"]), ("منقّى", clean, C["green"])):
                ys = [(old.get(k) / 19 if src is None else (src.get(k) or {}).get("rate")) for k in ("within_12h", "within_24h", "within_72h")]
                fig.add_trace(go.Bar(x=["12 س", "24 س", "72 س"], y=ys, name=name, marker_color=col))
            fig.update_yaxes(tickformat=".0%")
            st.plotly_chart(plot_layout(fig, 280, "نسبة الاكتشاف (لا تخلط الخام بالمنقّى)"), width="stretch")
            sc = s.get("scan", {})
            st.markdown(f"**الإنذارات الخاطئة:** {sc.get('design')}. «فاقد» على نوافذ مستقرة: **{ci(sc.get('false_leak_verdicts_on_stable'))}**. "
                        + " · ".join(f"المنطقة {z}: {ci(v['false_leak_verdicts'])}" for z, v in sc.get("per_zone", {}).items()))
            st.markdown(f"**أثناء تسرب ينمو:** {ci(sc.get('leak_verdicts_on_growing'))}، أي أن التسريبات التدريجية الصغيرة تفوت النظام غالباً.")
            if s.get("contaminated_leaks"):
                st.markdown("**تسريبات استُبعدت من الحساب المنقّى** (كانت المنطقة «فاقد» قبل بدئها):")
                st.dataframe(pd.DataFrame(s["contaminated_leaks"]), hide_index=True)
            st.markdown("**ضوابط ضد تسرب بيانات الاختبار:** " + "؛ ".join(s.get("leakage_controls", [])))
            st.markdown("**حدود معروفة:**\n" + "\n".join(f"- {x}" for x in s.get("known_limitations", [])))

    with t_cmp:
        done = [x for x in invs if x["status"] not in ("running",)]
        if len(done) < 2:
            st.info("تحتاج تحقيقين مكتملين على الأقل للمقارنة.")
        else:
            ids = [x["id"] for x in done]
            c1, c2 = st.columns(2)
            a_id = c1.selectbox("التحقيق الأول", ids, index=0, format_func=lambda i: next(inv_label(x) for x in done if x["id"] == i))
            b_id = c2.selectbox("التحقيق الثاني", ids, index=1, format_func=lambda i: next(inv_label(x) for x in done if x["id"] == i))
            A, _ = api("GET", f"{AGENT}/investigations/{a_id}")
            B, _ = api("GET", f"{AGENT}/investigations/{b_id}")
            if A and B:
                def seq(i):
                    return " → ".join(s["tool"] for s in i["steps"] if s["kind"] == "tool")

                def audit(i):
                    a = [s for s in i["steps"] if s["kind"] == "audit"]
                    return {c["rule"].split()[0]: c["passed"] for c in a[-1]["output"]["checks"]} if a else {}
                da, db = tool_digest(A), tool_digest(B)
                rows = [("الهدف", A["goal"], B["goal"]), ("المنطقة / الوقت", f"{A['zone']} · {A['as_of']}", f"{B['zone']} · {B['as_of']}"),
                        ("المخطِّط", A["mode"], B["mode"]), ("الحكم", VERDICT.get(A["verdict"], (A["verdict"],))[0],
                                                              VERDICT.get(B["verdict"], (B["verdict"],))[0]),
                        ("الثقة", A["confidence"], B["confidence"]), ("تسلسل الأدوات", seq(A), seq(B))]
                rows += [(k, da.get(k, "—"), db.get(k, "—")) for k in dict.fromkeys(list(da) + list(db))]
                st.dataframe(pd.DataFrame(rows, columns=["البند", a_id, b_id]).astype(str), hide_index=True, width="stretch")
                aa, ab = audit(A), audit(B)
                diff = [r for r in sorted(set(aa) | set(ab)) if aa.get(r) != ab.get(r)]
                st.markdown("**لماذا اختلف القرار؟** هذه الاختلافات مأخوذة من قواعد المدقق المسجلة فقط، دون أي استنتاج إضافي:")
                if diff:
                    for r in diff:
                        st.markdown(f"- القاعدة **{r}**: {('✅' if aa.get(r) else '❌' if r in aa else '—')} في الأول، "
                                    f"{('✅' if ab.get(r) else '❌' if r in ab else '—')} في الثاني")
                else:
                    st.markdown("- لا اختلاف في نتائج قواعد المدقق المسجلة.")


# =========================================================================================== HEALTH
def page_health():
    hero("🩺 حالة النظام", "حالة كل خدمة كما قيست الآن. لا يُعلَّم أي شيء «سليماً» دون تحقق.")
    sh = service_health()
    c = st.columns(3)
    for col, (name, label) in zip(c, (("telemetry", "خدمة القياسات · 8101"), ("forecast", "خدمة التوقع · 8102"), ("agent", "خدمة الوكيل · 8100"))):
        v = sh[name]
        kpi(col, label, "تعمل" if v["ok"] else "متوقفة", f"زمن الاستجابة {v['ms']} ms" if v["ok"] else esc(v["err"]),
            C["green"] if v["ok"] else C["red"])
    h = sh["agent"]["data"] or {}
    st.markdown("#### مزوّدو الذكاء الاصطناعي")
    st.caption("لا يُعرض أي مفتاح ولا يُسجَّل. «متصل» لا يظهر إلا بعد نجاح طلب فعلي على حسابك.")
    pg, pc, po = st.columns(3)
    gem = (h.get("providers") or {}).get("gemini") or {}
    gchk = gem.get("last_check") or {}
    gstatus = ("متصل ✅" if gchk.get("verified") else f"فشل: {gchk.get('category')}" if gchk else
               "مفتاح موجود · غير متحقق" if gem.get("credentials_present") else "لا يوجد مفتاح")
    with pg:
        kpi(st, "✨ Gemini API (Free Tier)", gstatus,
            (f"النموذج {gchk.get('model')} · طلب حقيقي نجح {gchk.get('checked_at')}" if gchk.get("verified") else
             f"النماذج المرشحة: {', '.join(gem.get('model_preferences', []))}"),
            C["green"] if gchk.get("verified") else C["red"] if gchk else C["amber"] if gem.get("credentials_present") else C["muted"])
        if IS_SUP and st.button("✨ تحقّق من اتصال Gemini", help="طلب حقيقي صغير بالمفتاح المحلي (مجاني على Free Tier)"):
            api("POST", f"{AGENT}/gemini/check", timeout=90)
            st.rerun()
        if gchk and not gchk.get("verified"):
            st.caption(f"السبب: {gchk.get('reason')}")
        if not gem.get("credentials_present"):
            st.caption("الإعداد: ضع GEMINI_API_KEY في ملف .env المحلي فقط (المفتاح من aistudio.google.com/apikey)، ثم أعد تشغيل start.bat.")
    cred = h.get("llm_credentials")
    chk = st.session_state.get("llm_check")
    status = ("متحقق ✅" if chk and chk.get("verified") else "فشل التحقق" if chk else
              "بيانات اعتماد موجودة · غير متحقق" if cred else "لا توجد بيانات اعتماد")
    with pc:
        kpi(st, "🤖 Claude API", status, f"النموذج {h.get('model')}" + (f" · فُحص {chk.get('checked_at')}" if chk else ""),
            C["green"] if chk and chk.get("verified") else C["amber"] if cred else C["muted"])
        if IS_SUP and st.button("🔍 تحقّق من Claude API", help="يستدعي endpoint النماذج دون توليد رموز"):
            res, err = api("POST", f"{AGENT}/llm/check")
            st.session_state["llm_check"] = res or {"verified": False, "reason": err}
            st.rerun()
        if chk and not chk.get("verified"):
            st.caption(f"سبب الفشل: {chk.get('reason')}")
    with po:
        mode = h.get("default_mode")
        kpi(st, "⚙️ مخطِّط القواعد (احتياطي)", "متاح دائماً", "بدون إنترنت. كل خطوة منه موسومة «قواعد»، ولا يُعرض أبداً كـ Gemini أو Claude.")
        st.caption("المزوّد في الوضع التلقائي الآن: " + {"gemini": "✨ Gemini", "llm": "🤖 Claude"}.get(mode, "⚙️ قواعد"))
    st.markdown(f"**وضع التنفيذ الافتراضي:** `{h.get('default_mode')}` · **الأمان:** "
                f"دخول المشغّل {'مفعّل' if h.get('security', {}).get('operator_login') else 'غير مضبوط'} · "
                f"التحكم بالجهاز {'مفعّل' if h.get('security', {}).get('device_control') else 'معطّل (رموز ناقصة)'}")
    lab, _ = api("GET", f"{TEL}/lab/latest", params={"limit": 1})
    if lab:
        age = (datetime.now() - datetime.fromisoformat(lab[-1]["ts"])).total_seconds()
        st.markdown(f"**منصة المختبر:** المصدر `{lab[-1]['source']}` · آخر قراءة قبل {age:.0f} ث "
                    + (pill("متصل", C["green"]) if age < 10 else pill("منقطع", C["red"])), unsafe_allow_html=True)
    else:
        st.markdown("**منصة المختبر:** لا توجد قراءات.")

    a, b = st.columns(2)
    with a:
        st.markdown("#### أخطاء حديثة (من سجل الأدلة)")
        errs, _ = api("GET", f"{AGENT}/errors", params={"limit": 20})
        if errs:
            st.dataframe(pd.DataFrame(errs), hide_index=True, width="stretch", height=260)
        else:
            st.caption("لا أخطاء مسجلة.")
    with b:
        st.markdown("#### سجل التدقيق الأمني")
        if IS_SUP:
            aud, _ = api("GET", f"{AGENT}/audit_log", params={"limit": 100})
            if aud:
                st.dataframe(pd.DataFrame(aud)[["ts", "event", "actor", "role", "target", "ok", "client"]], hide_index=True,
                             width="stretch", height=260)
        else:
            st.caption("متاح للمشرف فقط.")
    st.markdown("#### مصدر البيانات والنماذج")
    fh = sh["forecast"]["data"] or {}
    if fh.get("test_metrics"):
        st.markdown("نموذج توقع الطلب: LightGBM كمّي، مدرَّب على BattLeDIM 2018، ومختبر على 1–14 كانون الثاني 2019:")
        st.dataframe(pd.DataFrame(fh["test_metrics"]).T, width="stretch")
    st.caption("البيانات: BattLeDIM / L-TOWN (Zenodo doi:10.5281/zenodo.4017659)، محاكاة معيارية مفتوحة، وقراءات منصة المختبر. "
               "لا توجد بيانات شخصية. التفاصيل في docs/DATA_STATEMENT.md.")
    try:
        rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=5).stdout.strip()
        br = subprocess.run(["git", "branch", "--show-current"], cwd=ROOT, capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        rev = br = "?"
    st.markdown("#### الإصدار والبيئة")
    st.code(f"commit {rev} ({br}) · Python {platform.python_version()} · Streamlit {st.__version__} · {platform.system()} {platform.release()}",
            language=None)


# =========================================================================================== router
{"overview": page_overview, "investigate": page_investigate, "network": page_network, "decision": page_decision,
 "lab": page_lab, "evidence": page_evidence, "health": page_health}[st.session_state["page"]]()
_ = timedelta  # kept for future window arithmetic
