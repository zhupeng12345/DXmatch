# Ops Agent Integration

This document describes the runtime contract for the teammate's operations-agent implementation and the existing ResCtl service.

## Runtime Components

The deployed `ops-agent` image runs `b03_offline.remote_ops`. It accepts the existing live snapshot request from `RemoteOpsAgent`, builds the current `CapacityController` snapshot, and uses `TeammateOpsAgent` to create the A2A work order.

`TeammateOpsAgent` preserves the existing work-order fields and adds `teammateRouteAssessment` to each affected service. The assessment runs the teammate's `qos_route.Network.route` against the current topology. It separates per-service QoS-feasible routes from capacity-feasible routes and reports the system capacity search status. The teammate route output is diagnostic evidence. ResCtl remains responsible for candidate selection, `apply_path`, and hard validation against the current capacity ledger.

`ops_replay.py` remains an offline replay tool that assumes reference path number 1 is active. `resource_scheduler.py` remains an offline joint 110-slot MILP planner and requires NumPy and SciPy. Neither module reads or writes live simulator state. The runtime image includes only `qos_route.py` from the teammate directory.

## HTTP Contract

The Compose service name is `ops-agent` and its internal port is `8080`. The ResCtl container calls `http://ops-agent:8080/diagnose`. No host port is published.

`GET /health` returns HTTP 204 when ready. `GET /contract` returns the `b03.ops.v1` version, request fields, and response extension name.

`POST /diagnose` accepts `application/json`. The request uses the current Python dataclass field names serialized by `RemoteOpsAgent`.

| Field | Meaning |
| --- | --- |
| `scenario` | Live scenario identifier |
| `nodes` | Current nodes, status, position, and addressing |
| `links` | Current links, link status, and QoS parameters |
| `services` | Current active service requirements and priorities |
| `paths` | Simulator-read active paths by service ID |
| `capacity_mode` | `directional` or `undirected_shared` |
| `priority_policy` | `test_first` or `priority_only` |
| `bandwidth_headroom` | Reserved bandwidth fraction |
| `state_version` | Current snapshot version |
| `work_order_id`, `time_sec` | Work-order identity and simulation time |
| `events` | Recent relevant events in `ScriptEvent` form |
| `targets`, `new` | Target service IDs and newly added service IDs |

`GET /contract` lists the optional search settings in `optionalSnapshotFields`. The client sends the current controller settings so the remote assessment uses the same search limits and path policy.

| Optional field | Default when omitted |
| --- | --- |
| `max_candidates` | 3 |
| `max_expansions` | 5000 |
| `max_hops` | 16 |
| `transit_node_types` | `["ground"]`. An empty list allows any transit node type. |
| `exclude_current_path` | `false` |

The response keeps the existing `A2AWorkOrder` top-level snake-case fields. Each `affected_services` item keeps the existing ResCtl fields and adds this object.

```json
{
  "teammateRouteAssessment": {
    "engine": "teammate.qos_route",
    "individualQosSearch": {
      "status": "FOUND",
      "routeCount": 3
    },
    "alternatives": [],
    "capacitySearch": {
      "status": "NO_PATH",
      "failureCode": "BANDWIDTH_UNSATISFIED",
      "candidateCount": 0,
      "budgetExhausted": false
    }
  }
}
```

`individualQosSearch` only checks topology and the service's five QoS limits. Each route also carries `pathPolicyEligible`, `capacityFeasible`, and `capacityShortfalls`. `capacitySearch` uses the live shared ledger, configured headroom, transit-node policy, current-path exclusion, and the same search budget used by ResCtl.

The runtime extension is compact for the model's 4096-token context. It returns up to two alternative link sequences with summary QoS metrics and capacity-shortfall details. Full topology and service state already travel in the request snapshot.

## Build and Package

Run the build from `offline/` so Docker can see the teammate source file.

```bash
docker build --target ops -t ops-agent-b03-local:latest -f deploy/Dockerfile.agents .
```

The image copies `teammate/运维agent/qos_route.py` alongside `b03_offline`. `package_b03.py` stages the same source file in the code archive before saving the agent images. ResCtl and model service settings remain unchanged.

Before replacing an existing image, tag it with a dated rollback tag. Check `/health` and `/contract`, then run the standard scenario with the same ResCtl, model, capacity mode, priority policy, headroom, and RX trigger setting used by the baseline. Keep the previous image under a dated rollback tag until the full-chain and model-context checks pass.

## Evidence

For a live comparison, keep the same script, scenario, ResCtl image, model digest, trigger setting, and simulator images. Compare event coverage, A2A work-order counts, affected services, QoS route candidates, capacity-feasible candidates, accepted submissions, effective paths, illegal mutation count, and per-service RX metrics. Record both image IDs and the work-order contract version in the project memory. The 2026-12-01 integration results, including the first context-overflow run and the final compact-payload run, are recorded in `B03_PROJECT_MEMORY.md`.

## Search budgets and local benchmark

The individual QoS search expands up to 5,000 states per service. Individual and capacity searches share a 2-second monotonic deadline across all services in a work order. Both searches check the deadline during their topology prechecks and main search loops. The 2-second setting is a cooperative search deadline. Request parsing, snapshot reconstruction, and response delivery also contribute to the A2A round trip.

An interrupted search with no candidate reports `SEARCH_LIMITED`. If the search already found a verified candidate, it keeps `FOUND` and reports that the budget was exhausted. The `limitReason` is `MAX_EXPANSIONS` for an individual search expansion limit or `DEADLINE` for a work-order deadline. An exhaustive search can still report `NO_PATH`. If the client encounters its 5-second HTTP timeout, it returns the basic local diagnosis with `A2A_TIMEOUT` and empty route evidence. ResCtl can still use that work order and its own path search.

Run from `offline/` with the official offline scenario directory supplied separately.

```bash
python -m scripts.benchmark_ops_diagnosis "<scenarios>/sce20261012-conf01/sce10" --script script-08.json --repeats 5
```

The local comparison used Windows and Python 3.11.14, 300 nodes, 500 links, and 500 initial services. The harness seeds initial paths with the offline allocator, keeps those paths fixed, and measures the loopback HTTP round trip on work orders for affected test services. Six event batches covered QoS degradation, link down and recovery, and additions. Each batch ran five times. No live simulator or official scoring service was involved.

| Metric | Before (`eae1df4`) | With search protection |
| --- | ---: | ---: |
| Local HTTP requests | 30 | 30 |
| p95 HTTP latency | 163.5 ms | 157.4 ms |
| Maximum HTTP latency | 183.8 ms | 160.0 ms |
| Individual QoS search time, summed | 153.7 ms | 158.2 ms |
| Capacity search time, summed | 230.0 ms | 229.8 ms |
| Individual QoS assessments reporting `FOUND` | 45 | 45 |
| HTTP timeouts | 0 | 0 |

The normal workload stayed below the deadline in both revisions. A separate synthetic stress check used a clique of nine nodes, with the only link to a tenth node failing the service's BER threshold. The exhaustive individual search took 998 ms. The bounded run stopped after exactly 5,000 expansions in 116 ms and reported the incomplete search to the Ops adapter. These local samples characterize the tested workload and the budget's behavior.
