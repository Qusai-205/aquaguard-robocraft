"""Shared UI pieces for the AquaGuard command center: theme CSS, API client, labels, charts.

Every number shown in the dashboard comes from the services or the evidence log. Helpers here
format data; they never invent values.
"""
from __future__ import annotations

import html
import json

import plotly.graph_objects as go
import requests
import streamlit as st

from aquaguard import config

AGENT, TEL, FC = config.AGENT_URL, config.TELEMETRY_URL, config.FORECAST_URL

C = {"bg": "#0B1424", "side": "#101D30", "card": "#14243A", "line": "#22395A", "cyan": "#44D4F1",
     "green": "#45D5AC", "amber": "#F4AD65", "red": "#EF6666", "text": "#F4FAFF", "muted": "#9DB3C9",
     "violet": "#A78BFA"}

ZONE_COLORS = {"A": "#44D4F1", "B": "#A78BFA", "C": "#45D5AC", "SRC": "#9DB3C9", "LAB": "#F4AD65"}

VERDICT = {
    "leak_suspected": ("اشتباه فاقد مادي", C["red"], "فائض تدفق مستمر مدعوم بدليل مستقل على حساسات سليمة. يحتاج فحصاً ميدانياً، وليس تأكيداً لتسرب."),
    "explained_by_demand": ("مفسَّر بالطلب", C["green"], "التدفق داخل نطاق الطلب المتوقع أو لا يتجاوزه باستمرار. لا يوجد ما يستدعي إرسال فريق."),
    "sensor_fault": ("عطل حساس", C["amber"], "قراءة حساس غير موثوقة. لا يُبنى عليها حكم تسرب، والإجراء الصحيح فحص الحساس."),
    "undetermined": ("غير محسوم", C["muted"], "الأدلة غير كافية أو متعارضة. هذا حكم مقصود: النظام يرفض التخمين ويذكر ما ينقصه."),
    None: ("قيد التحقيق", C["cyan"], "التحقيق ما زال يعمل."),
}

TOOL_AR = {"list_zones": "استعراض المناطق", "list_alerts": "تنبيهات المراقبة", "read_telemetry": "قراءة القياسات",
           "check_sensor_quality": "فحص جودة الحساسات", "get_forecast": "توقع الطلب", "compare_flow_balance": "ميزان التدفق",
           "check_pressure_trend": "اتجاه الضغط", "estimate_energy_loss": "وحدة الطاقة", "rank_zones": "ترتيب المناطق",
           "suggest_pump_schedule": "اقتراح جدول ضخ (اقتراح فقط)",
           "submit_findings": "إرسال للمدقق", "send_alert": "تنبيه المشغّل", "draft_work_order": "مسودة أمر فحص",
           "audit_evidence": "المدقق المستقل", "operator": "قرار المشغّل", "log_outcome": "نتيجة الفحص"}

STAGE_OF_TOOL = {"list_zones": "plan", "rank_zones": "plan", "suggest_pump_schedule": "evidence", "list_alerts": "tools", "read_telemetry": "tools",
                 "check_sensor_quality": "tools", "get_forecast": "tools", "compare_flow_balance": "tools",
                 "check_pressure_trend": "tools", "estimate_energy_loss": "evidence", "submit_findings": "audit",
                 "send_alert": "audit", "draft_work_order": "approval"}
STAGES = [("goal", "الهدف"), ("plan", "التخطيط"), ("tools", "اختيار الأدوات ونتائجها"), ("evidence", "الأدلة"),
          ("audit", "التدقيق المستقل"), ("approval", "الموافقة البشرية")]

CSS = f"""
<style>
html, body, [data-testid="stAppViewContainer"], .stMarkdown, p, li, label, h1, h2, h3, h4, h5 {{ direction: rtl; text-align: right; }}
[data-testid="stAppViewContainer"] {{ background: radial-gradient(1200px 600px at 85% -10%, #12304d 0%, {C['bg']} 55%); }}
[data-testid="stSidebar"] {{ background: {C['side']}; border-left: 1px solid {C['line']}; }}
[data-testid="stHeader"] {{ background: transparent; }}
code, pre, .stCode, [data-testid="stJson"], [data-testid="stDataFrame"] {{ direction: ltr; text-align: left; }}
.block-container {{ padding-top: 1.6rem; max-width: 1400px; }}
h1, h2, h3 {{ letter-spacing: -0.2px; }}
.ag-card {{ background: {C['card']}; border: 1px solid {C['line']}; border-radius: 14px; padding: 14px 16px; margin-bottom: 10px; }}
.ag-kpi {{ background: {C['card']}; border: 1px solid {C['line']}; border-radius: 14px; padding: 14px 16px; min-height: 104px; }}
.ag-kpi .lbl {{ color: {C['muted']}; font-size: 0.82rem; }}
.ag-kpi .val {{ color: {C['text']}; font-size: 1.75rem; font-weight: 700; line-height: 1.35; }}
.ag-kpi .sub {{ color: {C['muted']}; font-size: 0.75rem; }}
.ag-pill {{ display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 0.78rem; font-weight: 600; margin: 0 0 0 6px; border: 1px solid transparent; }}
.ag-dot {{ display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-left: 6px; }}
.ag-step {{ background: {C['card']}; border: 1px solid {C['line']}; border-right: 4px solid {C['cyan']}; border-radius: 12px; padding: 10px 14px; margin: 8px 0 2px; }}
.ag-step.audit {{ border-right-color: {C['amber']}; }} .ag-step.err {{ border-right-color: {C['red']}; }}
.ag-step.decision {{ border-right-color: {C['green']}; }} .ag-step.note {{ border-right-color: {C['violet']}; }}
.ag-step .num {{ display:inline-block; min-width: 26px; height: 26px; line-height: 26px; text-align:center; border-radius: 50%; background: #0e1b2d; color: {C['cyan']}; font-weight: 700; margin-left: 8px; font-size: 0.8rem; }}
.ag-step .meta {{ color: {C['muted']}; font-size: 0.8rem; }}
.ag-step .why {{ color: {C['text']}; margin-top: 4px; }}
.ag-step .out {{ color: #cfe6f7; margin-top: 2px; }}
.ag-stages {{ display: flex; gap: 6px; flex-wrap: wrap; margin: 6px 0 12px; }}
.ag-stage {{ flex: 1; min-width: 120px; text-align: center; padding: 8px 6px; border-radius: 10px; font-size: 0.8rem; border: 1px solid {C['line']}; color: {C['muted']}; background: #0f1d31; }}
.ag-stage.done {{ color: {C['bg']}; background: {C['cyan']}; border-color: {C['cyan']}; font-weight: 700; }}
.ag-stage.wait {{ color: {C['amber']}; border-color: {C['amber']}; font-weight: 700; }}
.ag-hero {{ background: linear-gradient(135deg, #12304d 0%, {C['card']} 60%); border: 1px solid {C['line']}; border-radius: 16px; padding: 18px 22px; margin-bottom: 14px; }}
.ag-hero h1 {{ margin: 0; font-size: 1.7rem; }} .ag-hero p {{ color: {C['muted']}; margin: 4px 0 0; }}
.ag-src {{ font-size: 0.72rem; color: {C['muted']}; border: 1px dashed {C['line']}; border-radius: 6px; padding: 1px 7px; margin-right: 6px; }}
.stButton > button {{ border-radius: 10px; }}
div[data-testid="stExpander"] {{ border-radius: 12px; border-color: {C['line']}; background: #0f1d31; }}
/* no developer chrome for visitors (the toolbar itself stays: it holds the sidebar button on mobile): actions, deploy button, main menu, footer, top decoration */
[data-testid="stToolbarActions"], [data-testid="stAppDeployButton"], [data-testid="stMainMenu"], #MainMenu, footer,
[data-testid="stDecoration"], [data-testid="stStatusWidget"] {{ display: none !important; }}
/* RTL: sidebar, widget labels, radios/checkboxes, inputs and alerts read right-to-left */
[data-testid="stSidebar"] *, [data-testid="stWidgetLabel"], [data-testid="stAlert"], .stRadio, .stCheckbox,
[data-testid="stExpander"] summary, [data-testid="stTabs"] [role="tablist"] {{ direction: rtl; text-align: right; }}
.stTextInput input, .stTextArea textarea, [data-baseweb="select"] {{ direction: rtl; text-align: right; }}
.stDateInput input, .stTimeInput input, input[type="password"] {{ direction: ltr; text-align: right; }}
[data-testid="stSidebarCollapseButton"], [data-testid="stExpandSidebarButton"] {{ direction: ltr; }}
/* RTL: a collapsed sidebar is shifted the wrong way and stays as a squeezed strip - hide it outright */
[data-testid="stSidebar"][data-collapsed="true"] {{ display: none !important; }}
/* ---- look & feel: brand block, sidebar menu, start cards, softer buttons */
.ag-brand {{ display:flex; gap:10px; align-items:center; padding: 4px 2px 12px; border-bottom: 1px solid {C['line']}; margin-bottom: 10px; }}
.ag-brand span {{ font-size: 2rem; }} .ag-brand b {{ font-size: 1.15rem; color: {C['text']}; display:block; }}
.ag-brand small {{ color: {C['muted']}; font-size: 0.78rem; }}
[data-testid="stSidebar"] .stRadio [role="radiogroup"] {{ gap: 4px; }}
[data-testid="stSidebar"] .stRadio label {{ width: 100%; padding: 9px 12px; border-radius: 10px; border: 1px solid transparent;
  transition: background .15s, border-color .15s; cursor: pointer; font-size: 0.98rem; }}
[data-testid="stSidebar"] .stRadio label:hover {{ background: #13263d; border-color: {C['line']}; }}
[data-testid="stSidebar"] .stRadio label:has(input:checked) {{ background: linear-gradient(90deg, rgba(68,212,241,0.16), rgba(68,212,241,0.05));
  border-color: {C['cyan']}; font-weight: 700; }}
[data-testid="stSidebar"] .stRadio label[data-baseweb="radio"] > div:first-child {{ display: none !important; }}
.ag-start {{ background: {C['card']}; border: 1px solid {C['line']}; border-radius: 16px; padding: 16px 18px 12px; min-height: 128px;
  transition: transform .15s, border-color .15s; margin-bottom: 8px; }}
.ag-start:hover {{ transform: translateY(-2px); border-color: {C['cyan']}; }}
.ag-start .n {{ width: 30px; height: 30px; line-height: 30px; text-align: center; border-radius: 50%; background: {C['cyan']};
  color: {C['bg']}; font-weight: 800; margin-bottom: 8px; }}
.ag-start .t {{ font-size: 1.1rem; font-weight: 700; color: {C['text']}; }}
.ag-start .d {{ color: {C['muted']}; font-size: 0.88rem; margin-top: 4px; }}
.stButton > button {{ border-radius: 12px; padding: 0.5rem 1rem; font-weight: 600; transition: transform .1s; }}
.stButton > button:hover {{ transform: translateY(-1px); }}
.ag-card, .ag-kpi {{ transition: border-color .15s; }} .ag-card:hover, .ag-kpi:hover {{ border-color: #2b4a6b; }}
.ag-demo {{ background: linear-gradient(90deg, rgba(68,212,241,0.14), rgba(167,139,250,0.10)); border: 1px solid {C['cyan']};
           border-radius: 12px; padding: 10px 14px; margin-bottom: 12px; font-size: 0.9rem; }}
.ag-demo b {{ color: {C['cyan']}; }}
/* small screens: tighter spacing, smaller type, stacked stage chips, no fixed card heights */
@media (max-width: 768px) {{
  .block-container {{ padding: 0.8rem 0.7rem 2rem; }}
  .ag-hero {{ padding: 12px 14px; }} .ag-hero h1 {{ font-size: 1.2rem; }} .ag-hero p {{ font-size: 0.85rem; }}
  .ag-kpi {{ min-height: 0; padding: 10px 12px; }} .ag-kpi .val {{ font-size: 1.25rem; }}
  .ag-stage {{ min-width: 46%; font-size: 0.72rem; }}
  .ag-step {{ padding: 8px 10px; }}
  [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap; gap: 0.5rem; }}
  [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{ min-width: 100% !important; flex: 1 1 100% !important; }}
}}
</style>
"""


# ------------------------------------------------------------------ API
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _clean(ip) -> str | None:
    return ip if isinstance(ip, str) and ip and len(ip) <= 64 and all(ch.isalnum() or ch in ".:_-" for ch in ip) else None


def resolve_visitor(ip, forwarded_for) -> str | None:
    """Visitor id for the public-demo limits.
    - browser on this machine (loopback, no proxy in front)  -> 'local' (the presenter; exempt from the per-visitor
      hourly limit, still bound by the session and daily caps)
    - behind a local tunnel / reverse proxy (loopback + X-Forwarded-For) -> the LAST forwarded address, i.e. the one the
      nearest proxy saw; earlier entries can be forged by the client and are ignored
    - directly exposed -> the socket address; X-Forwarded-For from the internet is ignored"""
    ip = _clean(ip)
    if ip in LOOPBACK:
        last = (forwarded_for or "").split(",")[-1].strip() if isinstance(forwarded_for, str) else ""
        last = _clean(last)
        if last and last not in LOOPBACK:
            return last
        return None if forwarded_for else "local"   # a proxy that forwards only loopback: no reliable id
    return ip


def visitor_id() -> str | None:
    try:
        ip = st.context.ip_address
        fwd = st.context.headers.get("X-Forwarded-For")
    except Exception:  # noqa: BLE001 - older Streamlit / no script context
        return None
    return resolve_visitor(ip, fwd)


def api(method: str, url: str, **kw):
    """Call a service. Calls to the agent carry the operator's session token. Returns (data, error)."""
    try:
        if url.startswith(AGENT):
            if st.session_state.get("token"):
                kw.setdefault("headers", {})["Authorization"] = f"Bearer {st.session_state['token']}"
            vis = visitor_id()
            if vis:   # per-visitor public-demo limits (the agent trusts this header only from this machine)
                kw.setdefault("headers", {})["X-AquaGuard-Visitor"] = vis
        r = requests.request(method, url, timeout=kw.pop("timeout", 20), **kw)
        if r.status_code == 401 and url.startswith(AGENT) and st.session_state.get("token"):
            st.session_state.pop("token", None)
        if r.status_code >= 400:
            try:
                return None, r.json().get("detail", r.text)
            except ValueError:
                return None, r.text
        return r.json(), None
    except requests.RequestException as exc:
        return None, f"الخدمة غير متاحة: {exc.__class__.__name__}"


# ------------------------------------------------------------------ small components
def esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


def pill(text: str, color: str, solid: bool = False) -> str:
    if solid:
        return f'<span class="ag-pill" style="background:{color};color:#0B1424">{esc(text)}</span>'
    return f'<span class="ag-pill" style="color:{color};border-color:{color}55;background:{color}18">{esc(text)}</span>'


def verdict_pill(v) -> str:
    t, c, _ = VERDICT.get(v, (v, C["muted"], ""))
    return pill(t, c, solid=True)


def planner_pill(p: str | None) -> str:
    p = p or ""
    if p.startswith("claude:"):
        return pill(f"🤖 Claude · {p.split(':', 1)[1]}", C["violet"])
    if p.startswith("gemini:"):
        return pill(f"✨ Gemini · {p.split(':', 1)[1]}", C["cyan"])
    return {"rules": pill("⚙️ مخطِّط قواعد (احتياطي)", C["muted"]), "auditor": pill("🛡️ المدقق", C["amber"]),
            "operator": pill("👤 المشغّل", C["green"]), "system": pill("⚠️ النظام", C["red"])}.get(p, "")


def source_tag(kind: str) -> str:
    return {"historical": '<span class="ag-src">📚 بيانات تاريخية · BattLeDIM 2019 (محاكاة)</span>',
            "simulator": '<span class="ag-src">🧪 محاكي ESP32</span>',
            "live": '<span class="ag-src">📡 عتاد حي · ESP32</span>'}.get(kind, "")


def kpi(col, label: str, value, sub: str = "", color: str | None = None):
    col.markdown(f'<div class="ag-kpi"><div class="lbl">{esc(label)}</div>'
                 f'<div class="val" style="color:{color or C["text"]}">{esc(value)}</div>'
                 f'<div class="sub">{sub}</div></div>', unsafe_allow_html=True)


def card(body_html: str):
    st.markdown(f'<div class="ag-card">{body_html}</div>', unsafe_allow_html=True)


def hero(title: str, subtitle: str):
    st.markdown(f'<div class="ag-hero"><h1>{esc(title)}</h1><p>{subtitle}</p></div>', unsafe_allow_html=True)


def plot_layout(fig: go.Figure, height: int = 320, title: str | None = None) -> go.Figure:
    fig.update_layout(height=height, margin=dict(l=55, r=10, t=40 if title else 14, b=10), title=title,
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                      font=dict(color=C["text"], size=12), legend=dict(orientation="h", y=-0.18),
                      xaxis=dict(gridcolor="#1c3150", zeroline=False), yaxis=dict(gridcolor="#1c3150", zeroline=False))
    return fig


def short(out) -> str:
    """One-line human summary of a recorded tool output (only fields that are present)."""
    if not isinstance(out, dict):
        return ""
    if out.get("error"):
        return f"❌ {out['error']}"
    if "alerts" in out:
        a = out["alerts"]
        if not a:
            return "لا توجد تنبيهات في النافذة"
        dur = f"{a[-1]['hours']} ساعة" if "hours" in a[-1] else f"{a[-1].get('minutes')} دقيقة"
        return f"{len(a)} تنبيه — آخرها بدأ {a[-1]['start']} ({dur})"
    if "flow_balance_inputs_ok" in out:
        flagged = (out.get("bad") or []) + (out.get("suspect") or [])
        return f"{out['summary']} — مدخلات الميزان {'سليمة' if out['flow_balance_inputs_ok'] else 'غير موثوقة'}" + \
               (f" — مشبوه: {flagged}" if flagged else "")
    if "unexplained_volume" in out:
        v, nf = out["unexplained_volume"], out.get("night_flow", {})
        return (f"حجم غير مفسَّر {v['low']} .. {v['high']} {out['units']['volume']} — {out['share_periods_above_p90']:.0%} من الفترات فوق p90"
                + (f" — تدفق الليل Δ={nf.get('delta')} (z={nf.get('z_score')})" if nf.get("available") else ""))
    if out.get("available") is False:
        return f"غير متاح: {out.get('reason')}"
    if "strongest_local_drop" in out:
        s = out["strongest_local_drop"] or {}
        return f"تغير الضغط الوسيط {out.get('median_delta')} م — أقوى هبوط موضعي {s.get('sensor')} ({s.get('beyond_zone_median_m')} م)"
    if "energy_associated_kwh" in out:
        return f"طاقة مرتبطة {out['energy_associated_kwh']} kWh — CO₂ {out['co2_kg']} kg (تقدير)"
    if "ranking" in out:
        return " > ".join(f"{r['zone']} ({r['risk_score']})" for r in out["ranking"])
    if "decision" in out and "checks" in out:
        return f"قرار المدقق: {out['decision']} — الثقة المعدلة {out['adjusted_confidence']}"
    if "work_order_id" in out:
        return f"مسودة {out['work_order_id']} — بانتظار موافقة المشغّل"
    if "channels" in out:
        return "أُرسل عبر: " + ", ".join(k for k, v in out["channels"].items() if v)
    if "mean_p50" in out:
        return f"الطلب المتوقع {out['mean_p50']} ({out['mean_band'][0]}..{out['mean_band'][1]}) — المقاس {out['mean_actual']}"
    if "sensors" in out and "rows" in out:
        return f"{out['rows']} قراءة"
    return ""


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False, indent=1, default=str)
