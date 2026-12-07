"""Outbound actions: operator notifications and approved dispatches.

Channels (each reports whether it actually delivered):
  - dashboard : always (evidence DB)
  - outbox    : always, a Markdown file under data/outbox/ (verifiable on disk)
  - ntfy      : push notification to a phone, if NTFY_TOPIC is set in .env
  - telegram  : if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set
  - device    : command to the ESP32 lab rig (only after operator approval)
"""
from __future__ import annotations

import json
from datetime import datetime

import requests

from . import config


def _outbox(name: str, text: str) -> str:
    path = config.OUTBOX_DIR / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{name}.md"
    path.write_text(text, encoding="utf-8")
    try:
        return str(path.relative_to(config.ROOT))
    except ValueError:   # outbox configured outside the project folder
        return str(path)


def _ntfy(title: str, text: str, priority: str = "default", tags: str = "droplet") -> dict:
    if not config.NTFY_TOPIC:
        return {"sent": False, "reason": "NTFY_TOPIC not set"}
    try:
        r = requests.post(f"{config.NTFY_SERVER}/{config.NTFY_TOPIC}", data=text.encode("utf-8"), timeout=8,
                          headers={"Title": title.encode("utf-8"), "Priority": priority, "Tags": tags})
        return {"sent": r.ok, "status": r.status_code}
    except requests.RequestException as exc:
        return {"sent": False, "reason": str(exc)[:120]}


def _telegram(text: str) -> dict:
    if not (config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID):
        return {"sent": False, "reason": "telegram not configured"}
    try:
        r = requests.post(f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
                          json={"chat_id": config.TELEGRAM_CHAT_ID, "text": text}, timeout=8)
        return {"sent": r.ok, "status": r.status_code}
    except requests.RequestException as exc:
        return {"sent": False, "reason": str(exc)[:120]}


def send_operator_alert(inv_id: str, severity: str, message: str, details: dict) -> dict:
    title = f"AquaGuard [{severity.upper()}] {inv_id}"
    md = f"# {title}\n\n{message}\n\n```json\n{json.dumps(details, ensure_ascii=False, indent=2, default=str)}\n```\n"
    prio = {"high": "high", "medium": "default", "low": "low", "info": "min"}.get(severity, "default")
    return {"dashboard": {"sent": True}, "outbox": {"sent": True, "file": _outbox(f"alert-{inv_id}", md)},
            "ntfy": _ntfy(title, message, prio, "warning" if severity == "high" else "droplet"),
            "telegram": _telegram(f"{title}\n{message}")}


def queue_device_command(device_id: str, command: str, payload: dict, request_id: str, requested_by: str) -> dict:
    """Queue a lab-rig command. request_id makes it idempotent: a retried or replayed call is queued once."""
    try:
        r = requests.post(f"{config.TELEMETRY_URL}/device/{device_id}/commands", timeout=8,
                          headers={"X-Ops-Token": config.OPS_TOKEN},
                          json={"command": command, "payload": payload, "request_id": request_id, "requested_by": requested_by})
        return {"sent": r.ok, "status": r.status_code, "response": r.json() if r.ok else r.text[:200]}
    except requests.RequestException as exc:
        return {"sent": False, "reason": str(exc)[:120]}


def dispatch_work_order(wo: dict, operator: str, isolate_valve: bool) -> dict:
    body = wo["body"]
    lines = [f"# أمر عمل معتمد {wo['id']}", "", f"- النوع: {wo['kind']}", f"- المنطقة: {wo['zone']}",
             f"- الأولوية: {wo['priority']}", f"- اعتمده: {operator} ({datetime.now():%Y-%m-%d %H:%M})", "",
             f"## {wo['title']}", "", body.get("justification", ""), "", "## الإجراءات المطلوبة"]
    lines += [f"- {a}" for a in body.get("actions", [])]
    lines += ["", f"موقع البدء المقترح: {body.get('location_hint', '-')}", "",
              "> أمر فحص فقط. أي تشغيل للمضخات أو الصمامات يبقى قرار المشغّل."]
    out = {"outbox": {"sent": True, "file": _outbox(f"work-order-{wo['id']}", "\n".join(lines))},
           "ntfy": _ntfy(f"Work order {wo['id']} approved", f"{wo['title']} - zone {wo['zone']} - {wo['priority']}",
                         "high", "construction"),
           "telegram": _telegram(f"أمر عمل معتمد {wo['id']}: {wo['title']} ({wo['zone']}, {wo['priority']})")}
    if wo["zone"] == "LAB":
        out["device_indicator"] = queue_device_command("lab-01", "dispatch_indicator",
                                                       {"wo": wo["id"], "priority": wo["priority"]},
                                                       f"{wo['id']}:dispatch_indicator", operator)
        if isolate_valve:
            out["device_valve"] = queue_device_command("lab-01", "close_valve", {"wo": wo["id"], "by": operator},
                                                       f"{wo['id']}:close_valve", operator)
    return out
