# End-to-end check of the running system

Run 2026-12-07 18:57 with `python scripts/smoke_e2e.py --provider offline` against the live local services. Values below are what the system returned.

| Check | Result | Observed |
|---|---|---|
| service agent healthy | PASS | http://127.0.0.1:8100 |
| service telemetry healthy | PASS | http://127.0.0.1:8101 |
| service forecast healthy | PASS | http://127.0.0.1:8102 |
| no login -> 401 | PASS |  |
| leak case: verdict leak_suspected | PASS | INV-1207-185656-a80a mode=offline verdict=leak_suspected conf=0.7 audit=['approve'] tools=8 evidence=['E1', 'E2', 'E3', 'E4', 'E5', 'E6', 'E7', 'E8'] 1.1s |
| leak case: every tool step has an evidence id | PASS |  |
| leak case: independent audit ran and approved | PASS |  |
| leak case: labelled as rule planner (not an AI model) | PASS |  |
| leak case: draft waits for a human | PASS |  |
| zone B (no flow meter): undetermined, no work order | PASS | INV-1207-185657-c890 mode=offline verdict=undetermined conf=0.3 audit=['approve'] tools=6 evidence=['E1', 'E2', 'E3', 'E4', 'E5', 'E6'] 1.0s |
| inject dropout on p227 (supervisor) | PASS | {"ok":true} |
| missing flow data: not called a leak | PASS | INV-1207-185658-1dad mode=offline verdict=sensor_fault conf=0.75 audit=['approve'] tools=6 evidence=['E1', 'E2', 'E3', 'E4', 'E5', 'E6'] 1.0s |
| approve (edited) -> 200 | PASS | {"status":"dispatched","by":"operator","dispatch":{"outbox":{"sent":true,"file":"data\\outbox\\20261207-185659-work-order-WO-1207185656-53ae.md"},"ntfy":{"sent" |
| receipt: status dispatched, decided by operator | PASS | decided_at=2026-12-07 18:56:59 |
| receipt: work-order file written outside the chat | PASS | data\outbox\20261207-185659-work-order-WO-1207185656-53ae.md |
| replayed approval refused (409) | PASS |  |
| reject -> receipt, nothing dispatched | PASS |  |
| forged token cannot decide (401) | PASS |  |
| public demo session without password | PASS |  |
| demo run: tools + evidence + independent audit visible | PASS | DEMO-1207-185701-1464 mode=offline verdict=leak_suspected conf=0.7 audit=['approve'] tools=8 evidence=['E1', 'E2', 'E3', 'E4', 'E5', 'E6', 'E7', 'E8'] 1.0s |
| demo draft is practice-only (demo_draft) | PASS | DEMO-WO-1207185701-d2f4 |
| demo cannot approve (403) | PASS |  |
| operator cannot approve a demo draft (403) | PASS |  |
| demo cannot touch lab rig / faults / audit log (403) | PASS |  |
| demo cannot read operator investigations (404) | PASS |  |
| password-free admin: supervisor session, audited | PASS |  |
| operators' queue excludes demo runs | PASS |  |

**27 / 27 passed.**
