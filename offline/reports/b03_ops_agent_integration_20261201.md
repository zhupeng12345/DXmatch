# Ops Agent Integration Results

Date: 2026-12-01 (Asia/Shanghai)

## Integrated Contract

- Ops image: `85209e71724b` (`b03.ops.v1`), based on teammate `qos_route.py` from Enz-B / lllxinyu's operations-agent delivery.
- ResCtl image: `efec393c5370`, unchanged.
- Model: `qwen2.5-0.5b-b03-sft-v2`, unchanged.
- Runtime settings: `script-01`, `directional`, `test_first`, 3% headroom, RX trigger enabled.
- Simulator: `sce20261031-conf02 / sce01`.
- Full request/response contract and deployment instructions: [ops_agent_integration.md](../docs/ops_agent_integration.md).

The adapter preserves the existing `A2AWorkOrder` fields. It adds `affected_services[].teammateRouteAssessment` with individual QoS alternatives, current capacity feasibility, shortfalls, and the existing capacity search result. ResCtl still owns model decisions, path submission, and hard validation.

## Before and After

| Metric | Existing Ops | Teammate Ops, final compact payload |
| --- | ---: | ---: |
| Trace rows | 48 | 24 |
| Acted ticks | 6 | 12 |
| Work orders | 6 | 12 |
| Model calls | 18 | 36 |
| Work orders with route assessment | 0 | 12 |
| Individual QoS routes reported | 0 | 36 |
| Capacity search outcomes | Not reported by Ops | 9 `NO_PATH`, 3 `FOUND` |
| Capacity-feasible candidates | Not reported by Ops | 9 |
| Accepted and confirmed path submissions | 1 confirmed, 1 pending/deferred | 3 confirmed |
| Model fallback | 0 | 0 |
| Illegal attempts / executed illegal mutations | 0 / 0 | 0 / 0 |

The final replacement run read both the 180-second and 213-second events. It confirmed path changes for `TSV0010/P01001` and `TSV0003/P01002`, `TSV0003/P01003`. The teammate assessment reported `TSV0008` without a capacity-feasible path and `TSV0006` without one in its assessments.

## Model Context Check

The first verbose assessment format caused one 0.5B request to exceed the 4096-token context, and the existing rule fallback handled that work order. The payload was shortened to at most two alternative link sequences with QoS summaries and capacity shortfalls. The final 12-work-order run had no context errors and no fallback.

## RX Result

Both the existing-Ops reference and final teammate-Ops run used the same RX-trigger setting and simulator configuration. `TSV0008` met QoS in 0 of 280 valid reference samples and 0 of 256 final-run samples. In `[0,180)`, its mean packet loss was 30.78% with 1039.7 ms mean delay before, and 29.50% with 1051.3 ms mean delay after. There was no `TSV0008` path change, so the run shows no RX improvement attributable to the Ops replacement.

## Verification and Evidence

- Full unit suite: 60 tests passed.
- `GET /health`, `GET /contract`, A2A diagnosis, simulator path submission, and effective-path confirmation passed.
- The old image remains available as `ops-agent-b03-20261115-0016:before-teammate-20261201`.
- The verbose context-overflow image remains available as `ops-agent-b03-20261115-0016:teammate-context-overflow-20261201`.
- Raw simulator logs and controller traces are retained in the team's external experiment archive under `b03-ops-teammate-integration-20261201-163621/` and are not part of this repository report.
- The simulator returned to `idle`; temporary Ops and ResCtl containers were stopped.

This was a roughly 240-second integration run, not the 1800-second baseline and not a scoring-platform evaluation.
