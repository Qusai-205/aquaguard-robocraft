"""Pump-schedule SUGGESTION for a tank-fed zone (L-TOWN zone C: PUMP_1 fills tank T1).

Phase One proposal: "the proposed pump schedule is constrained by service, pressure, tank levels and expected
demand, and remains a suggestion only". Nothing here is sent to a pump; the agent can only show it.

Inputs, all available at the investigation time (no future data):
  - tank level T1 now and PUMP_1 flow over the past 7 days (SCADA)
  - hourly demand forecast for the next hours from the trained model; the weekly lag means every input
    of the forecast is at least 144 h old, so nothing after the investigation time is read
  - tank geometry and the network's own pump control levels (open below 2.4 m, close above 3.9 m) from L-TOWN.inp
  - pump head from the PUMP_1 curve in L-TOWN.inp, efficiency range as in the energy module

Service and pressure: node pressure in zone C follows the tank level metre for metre, so keeping the tank
inside the network's own control band (>= 2.4 m) under the HIGH (p90) demand keeps the service level the
network was designed for. The plan is checked against p90 demand, reported for p50.

Energy cost: the benchmark has no tariff. As the proposal states, tariffs are synthetic with declared
parameters: a two-period time-of-use tariff in RELATIVE price units (no currency). Energy in kWh comes from
physics (e = H / (367 * eta)); the cost difference only illustrates scheduling under that assumption.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from . import analytics, energy, forecasting

LEVEL_ON, LEVEL_OFF = 2.4, 3.9          # m, L-TOWN.inp [CONTROLS] for PUMP_1 / T1
TANK_MAX = 4.0                          # m, L-TOWN.inp [TANKS] MaxLevel
TARIFF = {"offpeak_hours": list(range(23, 24)) + list(range(0, 7)), "offpeak": 1.0, "peak": 1.5,
          "label": "فرضية معلنة (مصطنعة): تعرفة بفترتين بوحدات سعر نسبية، 23:00-07:00 = 1.0 وباقي اليوم = 1.5"}


def _price(ts: pd.Timestamp) -> float:
    return TARIFF["offpeak"] if ts.hour in TARIFF["offpeak_hours"] else TARIFF["peak"]


def forecast_ahead(zone: str, as_of: datetime, hours: int) -> pd.DataFrame:
    """p10/p50/p90 demand for the `hours` after as_of, using only data up to as_of."""
    bundle = forecasting.load_model(zone)
    y = analytics.zone_demand(zone, as_of - timedelta(days=9), as_of, "1h")
    y = y[y.index <= pd.Timestamp(as_of)]
    future = pd.date_range(pd.Timestamp(as_of).floor("1h") + pd.Timedelta(hours=1), periods=hours, freq="1h")
    full = pd.concat([y, pd.Series(np.nan, index=future)])
    full = full[~full.index.duplicated(keep="first")]
    X = forecasting.make_features(full).loc[future, bundle["features"]]
    out = pd.DataFrame(index=future)
    for q, m in bundle["models"].items():
        out[f"p{int(q * 100)}"] = m.predict(X) if not X.isna().any().any() else np.nan
    out["p10"], out["p90"] = np.minimum(out["p10"], out["p50"]), np.maximum(out["p90"], out["p50"])
    k = bundle.get("band_scale", 1.0)
    out["p90"] = out["p50"] + k * (out["p90"] - out["p50"])
    return out.clip(lower=0)


def _simulate(level0: float, demand: np.ndarray, duty: np.ndarray, q_pump: float, area: float) -> np.ndarray:
    lv, out = level0, []
    for d, u in zip(demand, duty):
        lv = min(TANK_MAX, max(0.0, lv + (u * q_pump - d) / area))
        out.append(lv)
    return np.array(out)


def plan(zone: str, as_of: datetime, hours: int = 24) -> dict:
    z = analytics.load_zones()[zone]
    e = z.get("energy") or {}
    if e.get("kind") != "pumped" or not z.get("level_sensors"):
        return {"zone": zone, "available": False,
                "reason": "pump scheduling applies to a pumped, tank-fed zone (zone C: PUMP_1 -> T1); this zone is gravity-fed"}
    hours = int(max(6, min(hours, 48)))
    area, tank, pump = z["tank_area_m2"], z["level_sensors"][0], e["pump"]
    scada = analytics.read_scada(as_of - timedelta(days=7), as_of, [pump, tank])
    level_now = float(scada[tank].dropna().iloc[-1])
    on = scada[pump][scada[pump] > 1.0]
    q_pump = float(on.median()) if len(on) else float(np.mean(energy.PUMP_FLOW_RANGE))
    fc = forecast_ahead(zone, as_of, hours)
    if fc["p50"].isna().any():
        return {"zone": zone, "available": False, "reason": "not enough history before this time to forecast demand"}
    p50, p90 = fc["p50"].to_numpy(), fc["p90"].to_numpy()

    # baseline: the network's current level control (hysteresis), on the same forecast
    base, lv, pumping = [], level_now, level_now < LEVEL_ON
    for d in p50:
        if lv < LEVEL_ON:
            pumping = True
        elif lv > LEVEL_OFF:
            pumping = False
        u = 1.0 if pumping else 0.0
        lv = min(TANK_MAX, max(0.0, lv + (u * q_pump - d) / area))
        base.append(u)
    base = np.array(base)

    # suggestion: fill in off-peak hours up to the upper control level; in peak hours pump only as much as
    # needed to keep the level >= the lower control level under p90 demand for the next 3 hours
    sug, lv = [], level_now
    for i, ts in enumerate(fc.index):
        room = max(0.0, (LEVEL_OFF - lv) * area)                      # m3 the tank can still take
        if _price(ts) == TARIFF["offpeak"]:
            u = min(1.0, (room + p50[i]) / q_pump)
        else:
            # pump only what keeps the level >= LEVEL_ON after this hour, plus the reserve needed to ride through
            # any later hours where p90 demand exceeds what the pump can deliver
            deficit, reserve = 0.0, 0.0
            for d in p90[i + 1:]:
                deficit = max(0.0, deficit + d - q_pump)
                reserve = max(reserve, deficit)
            target = min(LEVEL_OFF, LEVEL_ON + 0.05 + reserve / area)
            u = min(1.0, max(0.0, (target * area - lv * area + p90[i]) / q_pump), (room + p50[i]) / q_pump)
        u = round(min(1.0, max(0.0, u) + 0.005), 2)
        lv = min(TANK_MAX, max(0.0, lv + (u * q_pump - p90[i]) / area))   # step the plan on the conservative demand
        sug.append(u)
    sug = np.array(sug)

    lv50, lv90 = _simulate(level_now, p50, sug, q_pump, area), _simulate(level_now, p90, sug, q_pump, area)
    head_lo, head_hi = energy._pump_head_range(e["pump_curve_q_h"])
    eff_lo, eff_hi = energy.PUMP_EFF
    e_lo, e_hi = head_lo / (367 * eff_hi), head_hi / (367 * eff_lo)       # kWh/m3, wide range

    def summary(duty):
        vol = float((duty * q_pump).sum())
        cost = float(sum(u * q_pump * _price(t) for u, t in zip(duty, fc.index)))
        return {"pumped_m3": round(vol, 1), "pump_hours": round(float(duty.sum()), 1),
                "energy_kwh": [round(vol * e_lo, 1), round(vol * e_hi, 1)],
                "relative_cost_units_per_kwh_mid": round(cost * (e_lo + e_hi) / 2, 1),
                "offpeak_share": round(float(sum(u for u, t in zip(duty, fc.index) if _price(t) == 1.0) / max(duty.sum(), 1e-9)), 2)}

    s_sug, s_base = summary(sug), summary(base)
    return {
        "zone": zone, "available": True, "suggestion_only": True, "sent_to_pump": False,
        "as_of": str(as_of), "horizon_h": hours, "tank": tank, "pump": pump,
        "level_now_m": round(level_now, 2), "pump_flow_m3h_measured_median_7d": round(q_pump, 1),
        "constraints": {"level_min_m": LEVEL_ON, "level_max_m": LEVEL_OFF,
                        "source": "PUMP_1 control levels and T1 geometry from L-TOWN.inp",
                        "min_level_p90_demand_m": round(float(lv90.min()), 2),
                        "min_level_p50_demand_m": round(float(lv50.min()), 2),
                        "max_level_m": round(float(max(lv50.max(), lv90.max())), 2),
                        "service_kept_under_p90": bool(lv90.min() >= LEVEL_ON - 0.05)},
        "schedule": [{"hour": t.strftime("%Y-%m-%d %H:%M"), "pump_duty": float(u), "price": _price(t),
                      "demand_p50_m3h": round(float(d), 1), "level_p50_m": round(float(l), 2)}
                     for t, u, d, l in zip(fc.index, sug, p50, lv50)],
        "suggested": s_sug, "current_control_on_same_forecast": s_base,
        "difference_vs_current_control": {
            "pumped_m3": round(s_sug["pumped_m3"] - s_base["pumped_m3"], 1),
            "relative_cost_units": round(s_sug["relative_cost_units_per_kwh_mid"] - s_base["relative_cost_units_per_kwh_mid"], 1),
            "label": "تقدير على التوقع، وليس وفراً متحققاً: يحتاج تطبيقاً فعلياً وقراءات قبل وبعد"},
        "tariff": TARIFF["label"],
        "basis": "forecast p50/p90 of zone demand (trained on 2018, inputs >= 144 h old), measured tank level and pump "
                 "flow, network control levels; energy e = H/(367 eta) with the PUMP_1 curve head and efficiency range",
        "decision": "suggestion for the operator only; the agent cannot start or stop a pump",
    }
