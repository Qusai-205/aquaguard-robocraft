"""Energy module: energy and CO2 associated with lost water, always as a range.

    e = H / (367 * eta)        kWh/m3   (367 = unit conversion for water, H in m)
    E = V_loss * e             kWh
    CO2 = E * EF               kg

Three quantities are kept separate and never merged:
  (a) energy associated with the lost water   -> computed here as a range
  (b) expected saving after repair             -> conditional, depends on how pumping changes
  (c) realized saving                          -> only from before/after meter readings, never estimated
"""
from __future__ import annotations

import numpy as np

from . import analytics

# Declared assumptions (labelled 'hypothesis' in every output).
EMISSION_FACTOR = (0.40, 0.60)        # kg CO2 / kWh - placeholder range, replace with the official grid factor
CONTEXT_HEAD = (60.0, 150.0)           # m - hypothesis for a pumped supply (gravity zones in the benchmark)
CONTEXT_EFF = (0.55, 0.75)
PUMP_EFF = (0.65, 0.75)                # model global efficiency is 0.75; wire-to-water is usually lower
PUMP_FLOW_RANGE = (20.0, 35.0)         # m3/h, typical PUMP_1 operating flow in the SCADA data


def _pump_head_range(curve: list[list[float]]) -> tuple[float, float]:
    q = np.array([p[0] for p in curve])
    h = np.array([p[1] for p in curve])
    coef = np.polyfit(q, h, 2)
    heads = np.polyval(coef, np.array(PUMP_FLOW_RANGE))
    return float(min(heads)), float(max(heads))


def specific_energy(head_m: float, eff: float) -> float:
    if not (0 < eff <= 1):
        raise ValueError("efficiency must be a decimal between 0 and 1 (e.g. 0.65, not 65)")
    return head_m / (367.0 * eff)


def estimate(zone: str, volume_low: float, volume_high: float, volume_units: str = "m3") -> dict:
    zones = analytics.load_zones()
    if zone not in zones:
        raise ValueError(f"unknown zone {zone}")
    if volume_units not in ("m3", "L"):
        raise ValueError("volume_units must be m3 or L")
    if volume_high < volume_low:
        volume_low, volume_high = volume_high, volume_low
    to_m3 = 0.001 if volume_units == "L" else 1.0
    v_lo, v_hi = max(0.0, volume_low) * to_m3, max(0.0, volume_high) * to_m3
    cfg = zones[zone]["energy"]
    labels = {"volume": "estimate (from flow balance)", "emission_factor": "hypothesis"}

    if cfg["kind"] == "pumped":
        h_lo, h_hi = _pump_head_range(cfg["pump_curve_q_h"])
        eff = PUMP_EFF
        basis = f"منحنى المضخة PUMP_1 من ملف L-TOWN.inp عند تدفق {PUMP_FLOW_RANGE[0]:.0f}-{PUMP_FLOW_RANGE[1]:.0f} m3/h؛ كفاءة {eff}"
        labels["head"] = "model (pump curve)"
    elif cfg["kind"] == "lab_pump":
        h_lo, h_hi = cfg["head_m"]
        eff = tuple(cfg["efficiency"])
        basis = "مضخة مختبر صغيرة؛ ارتفاع وكفاءة مُعلنان (فرضية)"
        labels["head"] = "hypothesis (lab rig)"
    else:
        h_lo, h_hi = CONTEXT_HEAD
        eff = CONTEXT_EFF
        basis = ("المنطقة تُغذّى بالجاذبية في النموذج المرجعي (طاقة النموذج = 0). النطاق المعروض يفترض أن الماء "
                 "ضُخّ كما في معظم أنظمة التزويد في الأردن (فرضية سياق).")
        labels["head"] = "hypothesis (context)"

    e_lo = specific_energy(h_lo, eff[1])   # lowest head, best efficiency
    e_hi = specific_energy(h_hi, eff[0])   # highest head, worst efficiency
    kwh_lo, kwh_hi = v_lo * e_lo, v_hi * e_hi
    co2_lo, co2_hi = kwh_lo * EMISSION_FACTOR[0], kwh_hi * EMISSION_FACTOR[1]
    return {
        "zone": zone,
        "formula": "e = H/(367*eta); E = V*e; CO2 = E*EF",
        "inputs": {"volume_m3": [round(v_lo, 3), round(v_hi, 3)], "head_m": [round(h_lo, 1), round(h_hi, 1)],
                   "efficiency": list(eff), "emission_factor_kg_per_kwh": list(EMISSION_FACTOR)},
        "specific_energy_kwh_per_m3": [round(e_lo, 3), round(e_hi, 3)],
        "energy_associated_kwh": [round(kwh_lo, 2), round(kwh_hi, 2)],
        "co2_kg": [round(co2_lo, 2), round(co2_hi, 2)],
        "model_energy_kwh": 0.0 if cfg["kind"] == "gravity_in_model" else None,
        "basis": basis, "labels": labels,
        "expected_saving_after_repair": "conditional: equals (a) only if pumping drops by the lost volume; not computed",
        "realized_saving": "not available - requires before/after meter readings",
        "status": "estimate",
    }
