# End-to-end check of the running system

Run 2026-12-07 20:51 with `python scripts/smoke_e2e.py --provider offline` against the live local services. Values below are what the system returned.

| Check | Result | Observed |
|---|---|---|
| service agent healthy | PASS | http://127.0.0.1:8100 |
| service telemetry healthy | PASS | http://127.0.0.1:8101 |
| service forecast healthy | PASS | http://127.0.0.1:8102 |
| no login -> 401 | PASS |  |
| leak case: verdict leak_suspected | PASS | INV-1207-205117-0662 mode=offline verdict=leak_suspected conf=0.7 audit=['approve'] tools=8 evidence=['E1', 'E2', 'E3', 'E4', 'E5', 'E6', 'E7', 'E8'] 1.0s |
| leak case: every tool step has an evidence id | PASS |  |
| leak case: independent audit ran and approved | PASS |  |
| leak case: labelled as rule planner (not an AI model) | PASS |  |
| leak case: draft waits for a human | PASS |  |
| zone B (no flow meter): undetermined, no work order | PASS | INV-1207-205118-0c0e mode=offline verdict=undetermined conf=0.3 audit=['approve'] tools=6 evidence=['E1', 'E2', 'E3', 'E4', 'E5', 'E6'] 1.0s |
| pump plan: suggestion only, tank kept in band under p90 demand | PASS | {'level_min_m': 2.4, 'level_max_m': 3.9, 'source': 'PUMP_1 control levels and T1 geometry from L-TOWN.inp', 'min_level_p90_demand_m': 2.45, 'min_level_p50_deman |
| inject dropout on p227 (supervisor) | PASS | {"ok":true} |
| missing flow data: not called a leak | PASS | INV-1207-205119-2782 mode=offline verdict=sensor_fault conf=0.75 audit=['approve'] tools=6 evidence=['E1', 'E2', 'E3', 'E4', 'E5', 'E6'] 1.1s |
| approve (edited) -> 200 | PASS | {"status":"dispatched","by":"operator","dispatch":{"outbox":{"sent":true,"file":"data\\outbox\\20261207-205120-work-order-WO-1207205117-eb8b.md"},"ntfy":{"sent" |
| receipt: status dispatched, decided by operator | PASS | decided_at=2026-12-07 20:51:20 |
| receipt: work-order file written outside the chat | PASS | data\outbox\20261207-205120-work-order-WO-1207205117-eb8b.md |
| replayed approval refused (409) | PASS |  |
| reject -> receipt, nothing dispatched | PASS |  |
| forged token cannot decide (401) | PASS |  |
| public demo session without password | PASS |  |
| demo run: tools + evidence + independent audit visible | PASS | DEMO-1207-205122-50ff mode=offline verdict=leak_suspected conf=0.7 audit=['approve'] tools=8 evidence=['E1', 'E2', 'E3', 'E4', 'E5', 'E6', 'E7', 'E8'] 1.2s |
| demo draft is practice-only (demo_draft) | PASS | DEMO-WO-1207205122-f128 |
| demo cannot approve (403) | PASS |  |
| operator cannot approve a demo draft (403) | PASS |  |
| demo cannot touch lab rig / faults / audit log (403) | PASS |  |
| demo cannot read operator investigations (404) | PASS |  |
| password-free admin: supervisor session, audited | PASS |  |
| operators' queue excludes demo runs | PASS |  |

**28 / 28 passed.**
