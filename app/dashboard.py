"""AquaGuard operator dashboard (Streamlit) - port 8501.

Tabs: investigation (live agent trace) | approval gate | ESP32 lab rig | log & outcomes | system.
The dashboard holds no logic of its own: it calls the agent, telemetry and forecast services.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import date, datetime, time as dtime
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from aquaguard import config  # noqa: E402

AGENT, TEL, FC = config.AGENT_URL, config.TELEMETRY_URL, config.FORECAST_URL
SIM_STATE = ROOT / "data" / "sim_state.json"

st.set_page_config(page_title="AI AquaGuard", page_icon="💧", layout="wide")
st.markdown("""
<style>
html, body, [class*="css"], .stMarkdown, .stText, p, li, label, h1, h2, h3, h4 { direction: rtl; text-align: right; }
code, pre, .stCode, .stJson, [data-testid="stDataFrame"] { direction: ltr; text-align: left; }
.step {border-right: 4px solid #1f77b4; padding: 6px 12px; margin: 6px 0; background: rgba(31,119,180,0.06); border-radius: 6px;}
.step.audit {border-color: #b8860b; background: rgba(184,134,11,0.08);}
.step.err {border-color: #c0392b; background: rgba(192,57,43,0.08);}
.step.decision {border-color: #27ae60; background: rgba(39,174,96,0.08);}
.badge {display:inline-block; padding:2px 10px; border-radius: 10px; color: white; font-weight: 600;}
.who {display:inline-block; padding:0 8px; border-radius: 8px; font-size: 0.8em; font-weight: 600; margin-left: 6px;}
.who.claude {background:#ede7f6; color:#5e35b1;} .who.rules {background:#eceff1; color:#455a64;}
.who.auditor {background:#fff3e0; color:#b8860b;} .who.operator {background:#e8f5e9; color:#2e7d32;}
.who.system {background:#ffebee; color:#c0392b;}
</style>""", unsafe_allow_html=True)

VERDICT_AR = {"leak_suspected": ("اشتباه فاقد مادي", "#c0392b"), "explained_by_demand": ("مفسَّر بالطلب", "#27ae60"),
              "sensor_fault": ("عطل حساس", "#e67e22"), "undetermined": ("غير محسوم", "#7f8c8d"), None: ("قيد التحقيق", "#2980b9")}
TOOL_AR = {"list_zones": "استعراض المناطق", "list_alerts": "تنبيهات المراقبة", "read_telemetry": "قراءة القياسات",
           "check_sensor_quality": "فحص جودة الحساسات", "get_forecast": "توقع الطلب", "compare_flow_balance": "ميزان التدفق",
           "check_pressure_trend": "اتجاه الضغط", "estimate_energy_loss": "وحدة الطاقة", "rank_zones": "ترتيب المناطق",
           "submit_findings": "إرسال للمدقق", "send_alert": "تنبيه المشغّل", "draft_work_order": "مسودة أمر فحص",
           "audit_evidence": "المدقق المستقل", "operator": "قرار المشغّل", "log_outcome": "نتيجة الفحص"}


def api(method: str, url: str, **kw):
    """Call a service. Calls to the agent carry the operator's session token."""
    try:
        if url.startswith(AGENT) and st.session_state.get("token"):
            kw.setdefault("headers", {})["Authorization"] = f"Bearer {st.session_state['token']}"
        r = requests.request(method, url, timeout=kw.pop("timeout", 20), **kw)
        if r.status_code == 401 and url.startswith(AGENT) and st.session_state.get("token"):
            st.session_state.pop("token", None)   # expired session -> show the login form again
        if r.status_code >= 400:
            try:
                return None, r.json().get("detail", r.text)
            except ValueError:
                return None, r.text
        return r.json(), None
    except requests.RequestException as exc:
        return None, f"الخدمة غير متاحة: {exc.__class__.__name__}"


def badge(verdict):
    text, color = VERDICT_AR.get(verdict, (verdict, "#555"))
    return f'<span class="badge" style="background:{color}">{text}</span>'


def short(out) -> str:
    """One-line human summary of a tool output."""
    if not isinstance(out, dict):
        return ""
    if out.get("error"):
        return f"❌ {out['error']}"
    if "alerts" in out:
        a = out["alerts"]
        if not a:
            return "لا توجد تنبيهات"
        dur = f"{a[-1]['hours']} ساعة" if "hours" in a[-1] else f"{a[-1].get('minutes')} دقيقة"
        return f"{len(a)} تنبيه — آخرها بدأ {a[-1]['start']} ({dur})"
    if "flow_balance_inputs_ok" in out:
        return f"{out['summary']} — مدخلات الميزان {'سليمة' if out['flow_balance_inputs_ok'] else 'غير موثوقة'}" + \
               (f" — مشبوه: {out['bad'] + out['suspect']}" if out['bad'] or out['suspect'] else "")
    if "unexplained_volume" in out:
        v = out["unexplained_volume"]
        nf = out.get("night_flow", {})
        return (f"حجم غير مفسَّر {v['low']} .. {v['high']} {out['units']['volume']} — {out['share_periods_above_p90']:.0%} من الفترات فوق p90"
                + (f" — تدفق الليل Δ={nf.get('delta')} (z={nf.get('z_score')})" if nf.get("available") else ""))
    if out.get("available") is False:
        return f"غير متاح: {out.get('reason')}"
    if "strongest_local_drop" in out:
        s = out["strongest_local_drop"]
        return f"تغير الضغط الوسيط {out['median_delta']} م — أقوى هبوط موضعي {s['sensor']} ({s['beyond_zone_median_m']} م)"
    if "energy_associated_kwh" in out:
        return f"طاقة مرتبطة {out['energy_associated_kwh']} kWh — CO₂ {out['co2_kg']} kg (تقدير)"
    if "ranking" in out:
        return " > ".join(f"{r['zone']} ({r['risk_score']})" for r in out["ranking"])
    if "decision" in out and "checks" in out:
        return f"قرار المدقق: {out['decision']} — الثقة المعدلة {out['adjusted_confidence']}"
    if "work_order_id" in out:
        return f"مسودة {out['work_order_id']} — بانتظار موافقة المشغّل"
    if "channels" in out:
        return "أرسل عبر: " + ", ".join(k for k, v in out["channels"].items() if v)
    if "mean_p50" in out:
        return f"الطلب المتوقع {out['mean_p50']} ({out['mean_band'][0]}..{out['mean_band'][1]}) — المقاس {out['mean_actual']}"
    if "sensors" in out and "rows" in out:
        return f"{out['rows']} قراءة"
    return ""


def who(planner: str | None) -> str:
    """Label saying who produced a step, so rule-planner output is never mistaken for Claude's."""
    p = planner or ""
    if p.startswith("claude:"):
        return f'<span class="who claude">🤖 Claude · {p.split(":", 1)[1]}</span>'
    label = {"rules": "⚙️ مخطِّط قواعد (احتياطي)", "auditor": "🛡️ المدقق", "operator": "👤 المشغّل",
             "system": "⚠️ النظام"}.get(p)
    return f'<span class="who {p}">{label}</span>' if label else ""


def render_steps(inv: dict):
    for s in inv["steps"]:
        kind, tool = s["kind"], s["tool"]
        w = who(s.get("planner"))
        if kind == "goal":
            st.markdown(f'<div class="step"><b>🎯 الهدف:</b> {s["reason"]} <br><small>{s["input"]}</small></div>', unsafe_allow_html=True)
            continue
        if kind in ("thought", "note"):
            st.markdown(f'<div class="step">{w}<b>🧭 تخطيط:</b> {s["reason"]}</div>', unsafe_allow_html=True)
            continue
        if kind == "final":
            st.markdown(f'<div class="step decision">{w}<b>🏁 الخلاصة:</b> {s["reason"]}</div>', unsafe_allow_html=True)
            continue
        if kind == "error":
            st.markdown(f'<div class="step err">{w}<b>⚠️</b> {s["reason"]}</div>', unsafe_allow_html=True)
            continue
        if kind == "audit":
            o = s["output"]
            rows = "".join(f"<li>{'✅' if c['passed'] else '❌'} {c['rule']} — <small>{c['detail']}</small></li>" for c in o["checks"])
            st.markdown(f'<div class="step audit">{w}<b>🛡️ المدقق المستقل:</b> {o["decision"]} → {badge(o["verdict"])} '
                        f'— الثقة {o["stated_confidence"]} ← {o["adjusted_confidence"]}<ul>{rows}</ul></div>', unsafe_allow_html=True)
            continue
        cls = "decision" if kind in ("decision", "outcome") else ("err" if s["error"] else "")
        label = TOOL_AR.get(tool, tool)
        st.markdown(f'<div class="step {cls}">{w}<b>{s["evidence_id"] or ""} 🔧 {label}</b> <code>{tool}</code> '
                    f'<small>({s["duration_ms"] or 0} ms)</small><br>💭 {s["reason"] or ""}<br>📊 {short(s["output"])}</div>',
                    unsafe_allow_html=True)
        with st.expander(f"المدخلات والمخرجات الخام {s['evidence_id'] or ''}", expanded=False):
            st.json({"input": s["input"], "output": s["output"]})


def forecast_chart(zone: str, as_of: str | None, hours: float):
    params = {"hours": hours}
    if zone != "LAB" and as_of:
        params["end"] = as_of
    data, err = api("GET", f"{FC}/forecast/{zone}", params=params)
    if err or not data or not data.get("available"):
        return
    s = data["series"]
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=s["ts"], y=s["p90"], line=dict(width=0), showlegend=False, hoverinfo="skip"))
    fig.add_trace(go.Scatter(x=s["ts"], y=s["p10"], fill="tonexty", fillcolor="rgba(31,119,180,0.18)", line=dict(width=0),
                             name="نطاق التوقع p10–p90"))
    fig.add_trace(go.Scatter(x=s["ts"], y=s["p50"], line=dict(color="#1f77b4", dash="dash"), name="الطلب المتوقع p50"))
    fig.add_trace(go.Scatter(x=s["ts"], y=s["actual"], line=dict(color="#c0392b", width=2), name="التدفق المقاس"))
    fig.update_layout(height=300, margin=dict(l=10, r=10, t=30, b=10), title=f"المنطقة {zone} — المقاس مقابل المتوقع ({data['units']})",
                      legend=dict(orientation="h"))
    st.plotly_chart(fig, width="stretch")


# ===================================================================================== header
st.title("💧 AI AquaGuard — نظام تحقيق ذكي بإشراف بشري للماء والطاقة")
health, herr = api("GET", f"{AGENT}/health", timeout=4)
cols = st.columns(4)
for c, (name, url) in zip(cols, [("الوكيل", AGENT), ("القياسات", TEL), ("التوقع", FC)]):
    ok, _ = api("GET", f"{url}/health", timeout=4)
    c.metric(name, "يعمل ✅" if ok else "متوقف ❌")
if health:
    cols[3].metric("وضع الوكيل", "Claude (LLM)" if health["default_mode"] == "llm" else "احتياطي بدون إنترنت",
                   health["model"] if health["default_mode"] == "llm" else "مخطط قواعد")

# ----------------------------------------------------------------------------------- operator login
with st.sidebar:
    st.subheader("🔐 دخول المشغّل")
    if st.session_state.get("token"):
        st.success(f"{st.session_state['user']} · الدور: {st.session_state['role']}")
        if st.button("تسجيل خروج"):
            for k in ("token", "user", "role"):
                st.session_state.pop(k, None)
            st.rerun()
    else:
        with st.form("login"):
            u = st.text_input("اسم المستخدم")
            pw = st.text_input("كلمة المرور", type="password")
            if st.form_submit_button("دخول", type="primary"):
                res, err = api("POST", f"{AGENT}/auth/login", json={"username": u, "password": pw})
                if err:
                    st.error(err)
                else:
                    st.session_state.update(token=res["token"], user=res["username"], role=res["role"])
                    st.rerun()
        st.caption("الحسابات تُنشأ محلياً: python scripts/manage_operators.py — كلمات مرور العرض في data/demo_credentials.txt")
    if health and not health.get("security", {}).get("device_control"):
        st.warning("التحكم بجهاز المختبر معطّل: رموز الجهاز غير مضبوطة في .env")

if not st.session_state.get("token"):
    st.info("سجّل الدخول من الشريط الجانبي. بدون دخول لا يمكن بدء تحقيق ولا الموافقة على أي أمر.")
    st.stop()
ROLE = st.session_state.get("role", "viewer")
IS_SUP = ROLE == "supervisor"

tab_inv, tab_appr, tab_lab, tab_log, tab_sys = st.tabs(["🔎 التحقيق", "✅ الموافقة البشرية", "🔧 المختبر ESP32", "📒 السجل والنتائج", "ℹ️ النظام"])

# ===================================================================================== investigation
PRESETS = {
    "تسرب في المنطقة A (بعد بدء تسرب p523)": ("حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", date(2019, 1, 17), dtime(6, 0)),
    "ارتفاع طبيعي (فترة هادئة)": ("حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", "A", date(2019, 1, 10), dtime(12, 0)),
    "منطقة بلا عداد تدفق (B)": ("حقق في المنطقة B وحدد إن كانت تحتاج فحصاً", "B", date(2019, 7, 12), dtime(12, 0)),
    "أي منطقة أولاً؟": ("أي منطقة يجب فحصها أولاً؟ رتب المناطق وحقق في الأعلى خطراً", None, date(2019, 4, 5), dtime(6, 0)),
    "منصة المختبر (قراءات ESP32 حية)": ("حقق في منصة المختبر وحدد إن كان هناك تسرب يستحق إرسال فريق", "LAB", date.today(), dtime(0, 0)),
}
with tab_inv:
    left, right = st.columns([1, 2])
    with left:
        st.subheader("هدف المشغّل")
        preset = st.selectbox("حالة جاهزة (اختياري)", ["—"] + list(PRESETS))
        p = PRESETS.get(preset)
        goal = st.text_area("الهدف", value=p[0] if p else "حقق في تنبيهات المنطقة A وحدد إن كانت تستحق إرسال فريق صيانة", height=80)
        zone_opt = ["تلقائي من النص", "A", "B", "C", "LAB"]
        zsel = st.selectbox("المنطقة", zone_opt, index=zone_opt.index(p[1]) if p and p[1] else 0)
        is_lab = zsel == "LAB"
        d = st.date_input("تاريخ التحقيق (بيانات BattLeDIM 2019)", value=p[2] if p else date(2019, 1, 17),
                          min_value=date(2018, 1, 12), max_value=date.today(), disabled=is_lab)
        t = st.time_input("الساعة", value=p[3] if p else dtime(6, 0), disabled=is_lab)
        mode = st.radio("المخطِّط", ["auto", "llm", "offline"], horizontal=True,
                        format_func={"auto": "تلقائي", "llm": "Claude", "offline": "احتياطي (بدون إنترنت)"}.get)
        allow_fb = st.checkbox("إذا فشل Claude أكمل بالمخطِّط الاحتياطي (يُوسم بوضوح)", value=True,
                               help="أطفئه لإثبات أن القرار من Claude فقط: عند فشل الـ API يتوقف التحقيق بدل التحويل.")
        if st.button("▶️ ابدأ التحقيق", type="primary", width="stretch", disabled=ROLE == "viewer"):
            body = {"goal": goal, "mode": mode, "allow_fallback": allow_fb}
            if zsel != "تلقائي من النص":
                body["zone"] = zsel
            if not is_lab:
                body["as_of"] = f"{d} {t.strftime('%H:%M')}"
            res, err = api("POST", f"{AGENT}/investigations", json=body)
            if err:
                st.error(err)
            else:
                st.session_state["inv"] = res["id"]
                st.success(f"بدأ التحقيق {res['id']} — الوضع: {res['mode']}")
        invs, _ = api("GET", f"{AGENT}/investigations", params={"limit": 15})
        if invs:
            ids = [i["id"] for i in invs]
            cur = st.session_state.get("inv")
            pick = st.selectbox("عرض تحقيق", ids, index=ids.index(cur) if cur in ids else 0,
                                format_func=lambda i: next(f"{x['id']} · {x['zone'] or '?'} · {VERDICT_AR.get(x['verdict'], (x['verdict'],))[0]}" for x in invs if x["id"] == i))
            st.session_state["inv"] = pick

    with right:
        @st.fragment(run_every=2)
        def live_trace():
            inv_id = st.session_state.get("inv")
            if not inv_id:
                st.info("اختر حالة وابدأ التحقيق. سيظهر هنا كل قرار يتخذه الوكيل وسببه.")
                return
            inv, err = api("GET", f"{AGENT}/investigations/{inv_id}")
            if err:
                st.error(err)
                return
            st.markdown(f"### {inv['id']} {badge(inv['verdict'])}  ·  الثقة: **{inv['confidence'] if inv['confidence'] is not None else '-'}**"
                        f"  ·  الحالة: `{inv['status']}`  ·  الوضع: `{inv['mode']}` {inv['model'] or ''}", unsafe_allow_html=True)
            if str(inv["mode"]).startswith("offline (fallback)"):
                st.error(f"⚠️ Claude لم يكمل هذا التحقيق ({inv.get('fallback_reason') or 'API غير متاح'}). "
                         "الخطوات الموسومة «مخطِّط قواعد» ليست قرارات Claude.")
            elif inv["mode"] == "offline":
                st.caption("⚙️ هذا التحقيق نفّذه المخطِّط الاحتياطي القائم على القواعد، وليس Claude.")
            elif inv["mode"] == "llm":
                st.caption(f"🤖 خطط هذا التحقيق Claude ({inv['model']}). كل أداة استدعاها وسببها موسومان أدناه.")
            if inv.get("requested_by"):
                st.caption(f"طلبه: {inv['requested_by']}")
            if inv["summary"]:
                st.info(inv["summary"])
            if inv["status"] == "awaiting_approval":
                st.warning("⏸️ الوكيل توقف عند نقطة الموافقة البشرية — افتح تبويب «الموافقة البشرية».")
            if inv["zone"]:
                as_of = None if inv["as_of"] == "live" else inv["as_of"][:16]
                forecast_chart(inv["zone"] if inv["zone"] != "B" else "A", as_of, 0.5 if inv["zone"] == "LAB" else 72)
            if inv.get("tokens_in"):
                st.caption(f"رموز النموذج: إدخال {inv['tokens_in']:,} · إخراج {inv['tokens_out']:,}")
            render_steps(inv)
        live_trace()

# ===================================================================================== approval gate
with tab_appr:
    st.subheader("نقطة الموافقة البشرية")
    st.caption("لا يُرسل أي أمر فحص ولا يُغلق أي صمام قبل قرار المشغّل. الوكيل يصيغ المسودة فقط.")
    pend, err = api("GET", f"{AGENT}/work_orders", params={"status": "pending_approval"})
    if err:
        st.error(err)
    elif not pend:
        st.success("لا توجد مسودات بانتظار الموافقة.")
    for wo in pend or []:
        b = wo["body"]
        with st.container(border=True):
            st.markdown(f"### {wo['id']} — {wo['title']}  {badge(b.get('verdict'))}", unsafe_allow_html=True)
            c1, c2, c3 = st.columns(3)
            c1.metric("المنطقة", wo["zone"])
            c2.metric("الثقة بعد التدقيق", b.get("confidence"))
            c3.metric("الأولوية المقترحة", wo["priority"])
            st.write("**الخلاصة:**", b.get("summary"))
            st.write("**المبرر:**", b.get("justification"))
            st.write("**نقطة البدء المقترحة:**", b.get("location_hint"))
            st.write("**قرار المدقق:**", b.get("auditor_decision"), "—", b.get("auditor_issues") or "لا ملاحظات")
            if b.get("energy"):
                e = b["energy"]
                st.write(f"**الطاقة المرتبطة بالفاقد (تقدير):** {e['energy_associated_kwh']} kWh · CO₂ {e['co2_kg']} kg · "
                         f"الأساس: {e['basis']}")
                st.caption("الوفر المتحقق غير متاح: يحتاج قراءات قبل وبعد الإصلاح.")
            st.write("**الأدلة المستند إليها:**", ", ".join(b.get("evidence_ids", [])), f"(التحقيق {wo['inv_id']})")
            actions = st.text_area("الإجراءات (يمكن تعديلها، سطر لكل إجراء)", "\n".join(b.get("actions", [])), key=f"a{wo['id']}")
            pr = st.selectbox("الأولوية", ["P1", "P2", "P3"], index=["P1", "P2", "P3"].index(wo["priority"]), key=f"p{wo['id']}")
            st.caption(f"سيُسجَّل القرار باسم الحساب الداخل: **{st.session_state['user']}** ({ROLE})")
            note = st.text_input("ملاحظة", key=f"n{wo['id']}")
            iso = st.checkbox("عزل المقطع: إغلاق صمام منصة المختبر (قرار بشري، للمشرف فقط)", key=f"i{wo['id']}",
                              disabled=not IS_SUP) if wo["zone"] == "LAB" else False
            b1, b2, b3 = st.columns(3)

            def decide(kind):
                edited = [x.strip() for x in actions.splitlines() if x.strip()]
                res, e2 = api("POST", f"{AGENT}/work_orders/{wo['id']}/decision",
                              json={"decision": kind, "note": note, "priority": pr, "actions": edited, "isolate_valve": iso})
                if e2:
                    st.error(e2)
                else:
                    st.success(f"تم: {res['status']}")
                    st.json(res.get("dispatch") or {})
                    time.sleep(1.5)
                    st.rerun()
            ro = ROLE == "viewer"
            if b1.button("✅ موافقة وإرسال", key=f"ok{wo['id']}", type="primary", disabled=ro):
                decide("approve")
            if b2.button("✏️ تعديل ثم موافقة", key=f"ed{wo['id']}", disabled=ro):
                decide("edit_and_approve")
            if b3.button("⛔ رفض", key=f"rj{wo['id']}", disabled=ro):
                decide("reject")

    st.divider()
    st.subheader("أوامر أُرسلت")
    done, _ = api("GET", f"{AGENT}/work_orders", params={"status": "dispatched"})
    for wo in done or []:
        with st.expander(f"{wo['id']} · {wo['zone']} · {wo['priority']} · اعتمده {wo['operator']} {wo['decided_at']}"):
            st.json(wo["dispatch"])

# ===================================================================================== lab
with tab_lab:
    st.subheader("منصة المختبر: ESP32 + حساسا تدفق (دخول/خروج) + حساس ضغط + صمام")

    @st.fragment(run_every=2)
    def lab_live():
        rows, err = api("GET", f"{TEL}/lab/latest", params={"limit": 240}, timeout=5)
        if err:
            st.error(err)
            return
        if not rows:
            st.warning("لا توجد قراءات بعد. شغّل لوحة ESP32 أو المحاكي: python tools/esp32_simulator.py")
            return
        df = pd.DataFrame(rows)
        df["ts"] = pd.to_datetime(df["ts"])
        last = df.iloc[-1]
        age = (datetime.now() - last["ts"].to_pydatetime()).total_seconds()
        c = st.columns(5)
        c[0].metric("الحالة", "متصل 🟢" if age < 10 else f"منقطع 🔴 ({age:.0f}s)")
        c[1].metric("المصدر", "عتاد حقيقي" if last["source"] == "esp32" else "محاكي")
        c[2].metric("تدفق الدخول L/min", f"{last['flow_in']:.2f}")
        c[3].metric("تدفق الخروج L/min", f"{last['flow_out']:.2f}")
        c[4].metric("الفرق L/min", f"{last['flow_in'] - last['flow_out']:.2f}", help="فرق موجب مستمر = ماء يُفقد بين العدادين")
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=df["ts"], y=df["flow_in"], name="دخول"))
        fig.add_trace(go.Scatter(x=df["ts"], y=df["flow_out"], name="خروج"))
        fig.add_trace(go.Scatter(x=df["ts"], y=df["flow_in"] - df["flow_out"], name="الفرق", line=dict(dash="dot")))
        fig.update_layout(height=280, margin=dict(l=10, r=10, t=10, b=10), legend=dict(orientation="h"), yaxis_title="L/min")
        st.plotly_chart(fig, width="stretch")
        c1, c2 = st.columns(2)
        c1.metric("الضغط (bar)", f"{last['pressure']:.2f}" if last["pressure"] is not None else "-")
        c2.metric("الصمام", "مفتوح" if last["valve_open"] else "مغلق 🔒")
        hist, _ = api("GET", f"{TEL}/device/lab-01/history", timeout=5)
        if hist:
            st.caption("أوامر الجهاز (تُرسل فقط بعد موافقة المشغّل):")
            st.dataframe(pd.DataFrame(hist), hide_index=True, width="stretch")
    lab_live()

    c1, c2, c3 = st.columns(3)
    with c1:
        st.markdown("**معايرة العدادين** (أغلق صنبور التسرب واترك الماء يجري دقيقتين)")
        if st.button("📏 معايرة الآن", disabled=not IS_SUP, help="للمشرف فقط"):
            res, err = api("POST", f"{AGENT}/lab/calibrate")
            st.error(err) if err else st.success(f"النسبة {res['ratio']} · الضجيج {res['noise']} L/min")
        cal, _ = api("GET", f"{FC}/lab/calibration")
        st.caption(f"المعايرة الحالية: {cal}")
    with c2:
        st.markdown("**المحاكي** (عند غياب العتاد)")
        try:
            cur = json.loads(SIM_STATE.read_text()).get("scenario", "normal")
        except (OSError, ValueError):
            cur = "normal"
        sc_opts = ["normal", "leak", "demand_up", "sensor_stuck", "sensor_dead"]
        sc = st.selectbox("سيناريو المحاكي", sc_opts, index=sc_opts.index(cur),
                          format_func={"normal": "طبيعي", "leak": "تسرب بين العدادين", "demand_up": "ارتفاع طلب",
                                       "sensor_stuck": "حساس متجمد", "sensor_dead": "حساس مفصول"}.get)
        if sc != cur:
            SIM_STATE.write_text(json.dumps({"scenario": sc}))
            st.success("تم تغيير السيناريو")
    with c3:
        st.markdown("**تحكم يدوي بالصمام (المشرف فقط، يُسجَّل في سجل التدقيق)**")
        for label, cmd in (("🔓 فتح الصمام", "open_valve"), ("🧹 إطفاء مؤشر أمر العمل", "clear")):
            if st.button(label, disabled=not IS_SUP):
                res, err = api("POST", f"{AGENT}/lab/command", json={"command": cmd})
                st.error(err) if err else st.success(f"أُرسل الأمر #{res.get('id')} — ينتهي إن لم يُستلم {res.get('expires_at')}")

    with st.expander("🧪 حقن عطل حساس في بيانات BattLeDIM (لاختبار حالة «حساس مشبوه»)"):
        st.caption("الحقن مُعلن هنا للشفافية. أداة فحص الجودة لا ترى هذا الجدول؛ عليها اكتشاف العطل من القراءات نفسها.")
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

# ===================================================================================== log
with tab_log:
    st.subheader("سجل التحقيقات")
    invs, _ = api("GET", f"{AGENT}/investigations", params={"limit": 50})
    if invs:
        st.dataframe(pd.DataFrame(invs), hide_index=True, width="stretch")
    st.subheader("تسجيل نتيجة الفحص الميداني (متوقع مقابل متحقق)")
    disp, _ = api("GET", f"{AGENT}/work_orders", params={"status": "dispatched"})
    if disp:
        w = st.selectbox("أمر العمل", [x["id"] for x in disp])
        fr = st.selectbox("النتيجة", ["leak_found", "no_leak", "sensor_fault_confirmed", "other"],
                          format_func={"leak_found": "وُجد تسرب", "no_leak": "لا يوجد تسرب", "sensor_fault_confirmed": "عطل حساس مؤكد",
                                       "other": "أخرى"}.get)
        nt = st.text_input("ملاحظات الفريق")
        if st.button("حفظ النتيجة", disabled=ROLE == "viewer"):
            _, err = api("POST", f"{AGENT}/work_orders/{w}/outcome", json={"field_result": fr, "notes": nt})
            st.error(err) if err else st.success("حُفظت")
    outs, _ = api("GET", f"{AGENT}/outcomes")
    if outs:
        st.dataframe(pd.DataFrame(outs), hide_index=True, width="stretch")
    if IS_SUP:
        st.subheader("سجل التدقيق الأمني (دخول، قرارات، أوامر الجهاز، محاولات مرفوضة)")
        aud, _ = api("GET", f"{AGENT}/audit_log", params={"limit": 100})
        if aud:
            st.dataframe(pd.DataFrame(aud), hide_index=True, width="stretch")

# ===================================================================================== system
with tab_sys:
    fh, _ = api("GET", f"{FC}/health")
    if fh and fh.get("test_metrics"):
        st.subheader("نموذج توقع الطلب (اختبار 1–14 كانون الثاني 2019)")
        st.dataframe(pd.DataFrame(fh["test_metrics"]).T, width="stretch")
    ev = ROOT / "docs" / "evaluation_results.json"
    if ev.exists():
        st.subheader("التقييم على أحداث BattLeDIM 2019")
        st.json(json.loads(ev.read_text(encoding="utf-8"))["summary"])
    st.caption("البيانات: BattLeDIM (محاكاة معيارية مفتوحة) + قراءات منصة المختبر. لا توجد بيانات شخصية.")
