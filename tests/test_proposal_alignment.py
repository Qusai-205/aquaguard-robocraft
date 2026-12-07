"""Phase One proposal features: inspection ranking criteria and the pump-schedule suggestion.

All checks run on the real BattLeDIM data through the in-process services (no mocked results).
"""
from __future__ import annotations

from datetime import datetime

import pytest

from aquaguard import agent, tools


def test_network_reports_pipe_length_per_zone(system):
    km = system["tel"].get("/network").json()["zone_length_km"]
    assert set("ABC") <= set(km)
    assert all(km[z] > 0 for z in "ABC")
    assert km["A"] > km["C"] > km["B"]            # computed from L-TOWN.inp, not typed


def test_rank_zones_uses_the_four_proposal_criteria(system):
    tb = tools.Toolbox("T", datetime(2019, 4, 5, 6))
    r = tb.t_rank_zones()
    assert "inspection cost" in r["basis"] and "possible loss" in r["basis"] and "confidence" in r["basis"]
    rows = {x["zone"]: x for x in r["ranking"]}
    for z in "AC":
        assert {"risk_score", "possible_loss_m3", "data_confidence", "inspection_cost_km", "priority"} <= set(rows[z])
    # B has no flow meter: its loss cannot be sized, so its confidence is low (never presented as safe)
    assert rows["B"]["data_confidence"] == 0.3 and rows["B"]["possible_loss_m3"] == 0
    assert [x["rank"] for x in r["ranking"]] == [1, 2, 3]
    pr = [x["priority"] or 0 for x in r["ranking"]]
    assert pr == sorted(pr, reverse=True)


@pytest.mark.parametrize("when", ["2019-06-20 12:00", "2019-03-01 06:00", "2018-08-15 20:00"])
def test_pump_plan_is_a_suggestion_that_keeps_the_tank_in_band(system, when):
    r = system["fc"].get("/pump_plan/C", params={"end": when, "hours": 24}).json()
    assert r["available"] and r["suggestion_only"] is True and r["sent_to_pump"] is False
    c = r["constraints"]
    assert c["service_kept_under_p90"], c
    assert c["min_level_p90_demand_m"] >= c["level_min_m"] - 0.05
    assert c["max_level_m"] <= 4.0
    assert len(r["schedule"]) == 24 and all(0 <= s["pump_duty"] <= 1 for s in r["schedule"])
    assert "مصطنعة" in r["tariff"]                 # declared synthetic tariff, relative units
    assert "ليس وفراً متحققاً" in r["difference_vs_current_control"]["label"]


def test_pump_plan_reads_no_future_data(system, monkeypatch):
    from aquaguard import analytics, pumping
    real = analytics.zone_demand
    seen = []

    def spy(zone, start, end, freq="15min"):
        seen.append(end)
        return real(zone, start, end, freq)

    monkeypatch.setattr(analytics, "zone_demand", spy)
    as_of = datetime(2019, 6, 20, 12)
    pumping.forecast_ahead("C", as_of, 24)
    assert seen and max(seen) <= as_of


def test_pump_plan_refuses_gravity_zone_and_bad_window(system):
    r = system["fc"].get("/pump_plan/A", params={"end": "2019-06-20 12:00"}).json()
    assert r["available"] is False and "gravity" in r["reason"]
    assert system["fc"].get("/pump_plan/C").status_code == 422
    assert system["fc"].get("/pump_plan/C", params={"end": "2021-01-01 00:00"}).status_code == 422


def test_pump_tool_is_exposed_to_the_agent_and_never_actuates(system):
    names = [t["name"] for t in tools.TOOL_SPECS]
    assert "suggest_pump_schedule" in names
    spec = next(t for t in tools.TOOL_SPECS if t["name"] == "suggest_pump_schedule")
    assert "SUGGESTION ONLY" in spec["description"]
    tb = tools.Toolbox("T", datetime(2019, 6, 20, 12))
    out = tb.run("suggest_pump_schedule", {"zone": "C", "hours": 12})
    assert out["available"] and out["sent_to_pump"] is False and out["evidence_id"].startswith("E")
    assert agent.wants_pump_schedule("اقترح جدول ضخ للمنطقة C") and not agent.wants_pump_schedule("حقق في المنطقة A")
