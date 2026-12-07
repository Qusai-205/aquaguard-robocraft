"""Agent service - port 8100.

Starts investigations (each runs in its own thread, no chat window needed),
exposes the evidence log, and holds the human approval gate: a drafted work
order is dispatched only through POST /work_orders/{id}/decision.

Run:  uvicorn services.agent_api:app --port 8100
"""
from __future__ import annotations

import sys
import threading
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from aquaguard import agent, config, notify, store  # noqa: E402

store.init()
app = FastAPI(title="AquaGuard Agent API", version="1.0")


def resolve_mode(requested: str | None) -> str:
    m = (requested or config.AGENT_MODE or "auto").lower()
    if m == "auto":
        return "llm" if config.has_llm_credentials() else "offline"
    if m not in ("llm", "offline"):
        raise HTTPException(422, "mode must be auto | llm | offline")
    return m


class InvestigationRequest(BaseModel):
    goal: str = Field(..., min_length=3, max_length=500)
    as_of: str | None = Field(None, description="Investigation time 'YYYY-MM-DD HH:MM' for BattLeDIM zones")
    zone: str | None = None
    mode: str | None = None


@app.get("/health")
def health():
    return {"status": "ok", "service": "agent", "default_mode": resolve_mode(None),
            "model": config.ANTHROPIC_MODEL, "llm_credentials": config.has_llm_credentials()}


@app.post("/investigations")
def start(req: InvestigationRequest):
    zone = (req.zone or agent.parse_zone(req.goal) or "").upper() or None
    if zone and zone not in ("A", "B", "C", "LAB"):
        raise HTTPException(422, "zone must be A, B, C or LAB")
    as_of = None
    if zone != "LAB":
        if not req.as_of:
            raise HTTPException(422, "as_of (investigation time) is required for BattLeDIM zones, e.g. 2019-04-05 12:00")
        try:
            as_of = datetime.fromisoformat(req.as_of.replace("T", " ")[:16])
        except ValueError as exc:
            raise HTTPException(422, "as_of must look like 2019-04-05 12:00") from exc
        if not (datetime(2018, 1, 12) <= as_of <= datetime(2019, 12, 31, 23, 0)):
            raise HTTPException(422, "as_of must be between 2018-01-12 and 2019-12-31 (BattLeDIM data range)")
    mode = resolve_mode(req.mode)
    inv_id = store.create_investigation(req.goal, zone, str(as_of) if as_of else "live", mode,
                                        config.ANTHROPIC_MODEL if mode == "llm" else None)
    store.add_step(inv_id, "goal", reason=req.goal, input={"as_of": str(as_of) if as_of else "live", "zone": zone, "mode": mode})
    threading.Thread(target=agent.run_investigation, args=(inv_id, req.goal, as_of, zone, mode), daemon=True).start()
    return {"id": inv_id, "mode": mode, "status": "running"}


@app.get("/investigations")
def list_inv(limit: int = 30):
    return store.list_investigations(limit)


@app.get("/investigations/{inv_id}")
def get_inv(inv_id: str):
    inv = store.get_investigation(inv_id)
    if not inv:
        raise HTTPException(404, "not found")
    return inv


@app.get("/work_orders")
def work_orders(status: str | None = None):
    return store.list_work_orders(status)


class Decision(BaseModel):
    decision: str  # approve | reject | edit_and_approve
    operator: str = Field(..., min_length=2, max_length=60)
    note: str = ""
    priority: str | None = None
    actions: list[str] | None = None
    isolate_valve: bool = False


@app.post("/work_orders/{wo_id}/decision")
def decide(wo_id: str, d: Decision):
    wo = store.get_work_order(wo_id)
    if not wo:
        raise HTTPException(404, "work order not found")
    if wo["status"] != "pending_approval":
        raise HTTPException(409, f"work order already {wo['status']}")
    if d.decision not in ("approve", "reject", "edit_and_approve"):
        raise HTTPException(422, "decision must be approve | reject | edit_and_approve")
    body = None
    if d.decision == "edit_and_approve":
        body = dict(wo["body"])
        if d.actions:
            body["actions"] = d.actions
        if d.priority:
            wo["priority"] = d.priority
        wo["body"] = body
    if d.decision == "reject":
        store.decide_work_order(wo_id, "rejected", d.operator, d.note, None, False, None)
        store.add_step(wo["inv_id"], "decision", tool="operator", reason=f"رفض المشغّل {d.operator}: {d.note}",
                       output={"work_order": wo_id, "decision": "rejected"})
        store.update_investigation(wo["inv_id"], status="closed")
        return {"status": "rejected"}
    dispatch = notify.dispatch_work_order(wo, d.operator, d.isolate_valve and wo["zone"] == "LAB")
    store.decide_work_order(wo_id, "dispatched", d.operator, d.note, body, d.isolate_valve, dispatch)
    store.add_step(wo["inv_id"], "decision", tool="operator",
                   reason=f"وافق المشغّل {d.operator} على {wo_id}" + (" مع عزل صمام المختبر" if d.isolate_valve else ""),
                   output={"work_order": wo_id, "decision": d.decision, "dispatch": dispatch})
    store.update_investigation(wo["inv_id"], status="dispatched")
    return {"status": "dispatched", "dispatch": dispatch}


class Outcome(BaseModel):
    field_result: str  # leak_found | no_leak | sensor_fault_confirmed | other
    notes: str = ""


@app.post("/work_orders/{wo_id}/outcome")
def outcome(wo_id: str, o: Outcome):
    wo = store.get_work_order(wo_id)
    if not wo:
        raise HTTPException(404, "work order not found")
    if wo["status"] != "dispatched":
        raise HTTPException(409, "outcome can be logged only for a dispatched work order")
    predicted = {"verdict": wo["body"].get("verdict"), "confidence": wo["body"].get("confidence"),
                 "energy_kwh": (wo["body"].get("energy") or {}).get("energy_associated_kwh")}
    store.add_outcome(wo_id, wo["inv_id"], predicted, o.field_result, o.notes)
    store.add_step(wo["inv_id"], "outcome", tool="log_outcome", reason=f"نتيجة الفحص الميداني: {o.field_result}",
                   output={"predicted": predicted, "verified": o.field_result, "notes": o.notes})
    return {"ok": True}


@app.get("/outcomes")
def outcomes():
    return store.list_outcomes()
