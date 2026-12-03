"""Measure local A2A diagnosis latency using the supplied offline scenario."""

import argparse
from collections import Counter
from http.server import ThreadingHTTPServer
from itertools import groupby
import json
from math import ceil
from pathlib import Path
from threading import Thread
from time import perf_counter
from unittest.mock import patch

from b03_offline import teammate_ops
from b03_offline.capacity import CapacityController, service_priority_key
from b03_offline.data_loader import load_scenario, parse_added_service_from_event
from b03_offline.remote_ops import OpsRequestHandler, RemoteOpsAgent
from b03_offline.replay import ReplayConfig, TimelineReplayer


def benchmark(scenario_dir, script, repeats):
    scenario = load_scenario(scenario_dir, f"scripts/{script}")
    replay = TimelineReplayer(scenario, ReplayConfig(
        categories=("all",), enable_capacity=True,
        capacity_mode="directional", priority_policy="test_first",
    ))
    # Seed observed paths with the project's offline allocator. Freeze those
    # paths while replaying events so both revisions get the same snapshots.
    replay.initialize()
    controller = CapacityController(
        replay.graph, replay.services,
        capacity_mode="directional", priority_policy="test_first", bandwidth_headroom=0.03,
    )
    controller.active_paths.update(replay.active_paths)
    rows = []
    timings = Counter()

    def timed(name, search):
        def run(*args, **kwargs):
            started = perf_counter()
            try:
                return search(*args, **kwargs)
            finally:
                timings[name] += (perf_counter() - started) * 1000
        return run

    with (
        patch.object(teammate_ops.TeammateNetwork, "route", timed("individualMs", teammate_ops.TeammateNetwork.route)),
        patch.object(teammate_ops, "search_feasible_paths", timed("capacityMs", teammate_ops.search_feasible_paths)),
        ThreadingHTTPServer(("127.0.0.1", 0), OpsRequestHandler) as server,
    ):
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        client = RemoteOpsAgent(f"http://127.0.0.1:{server.server_port}")
        try:
            events = sorted(scenario.events, key=lambda event: (event.time, event.index))
            for time_sec, batch in groupby(events, key=lambda event: event.time):
                batch = list(batch)
                new_ids = set()
                changed_links = set()
                restored = False
                for event in batch:
                    controller.graph.apply_event(event)
                    if event.event_type == "service_adjust" and event.attrs.get("op") == "add":
                        service = parse_added_service_from_event(event, set(controller.graph.nodes))
                        controller.services[service.service_id] = service
                        controller.active_paths[service.service_id] = None
                        new_ids.add(service.service_id)
                    if event.event_type in {"link_param_change", "link_state"}:
                        changed_links.add(event.attrs["linkId"])
                        restored |= event.attrs.get("state") == "up"

                controller.state_version += 1
                targets = sorted(
                    (
                        service.service_id for service in controller.services.values()
                        if (
                            service.category == "test"
                            and service.start_at_sec <= time_sec
                            and (
                                service.service_id in new_ids
                                or changed_links.intersection(controller.active_paths[service.service_id] or ())
                                or (restored and controller.active_paths[service.service_id] is None)
                            )
                        )
                    ),
                    key=lambda sid: service_priority_key(controller.services[sid], controller.priority_policy),
                )[:2]
                if not targets:
                    continue
                for repeat in range(repeats):
                    timings.clear()
                    started = perf_counter()
                    order = client.diagnose(
                        controller, work_order_id=f"bench-{time_sec}-{repeat}", time_sec=time_sec,
                        events=batch, target_service_ids=targets, newly_added_ids=new_ids,
                    )
                    rows.append({
                        "timeSec": time_sec,
                        "eventTypes": [
                            f"link_state:{event.attrs['state']}" if event.event_type == "link_state"
                            else event.event_type
                            for event in batch
                        ],
                        "targets": targets,
                        "httpMs": (perf_counter() - started) * 1000,
                        **timings,
                        "assessments": [item.get("teammateRouteAssessment") for item in order.affected_services],
                    })
        finally:
            server.shutdown()
            worker.join()

    if not rows:
        raise ValueError("No affected test services found in the selected script")
    latency = sorted(row["httpMs"] for row in rows)
    timeouts = sum(
        any(
            assessment is not None and assessment["individualQosSearch"].get("limitReason") == "A2A_TIMEOUT"
            for assessment in row["assessments"]
        )
        for row in rows
    )
    return {
        "scenario": scenario.scenario_id,
        "script": script,
        "nodes": len(scenario.nodes),
        "links": len(scenario.links),
        "initialServices": len(scenario.services),
        "requests": len(rows),
        "transportTimeouts": timeouts,
        "p95Ms": latency[ceil(0.95 * len(latency)) - 1],
        "maxMs": latency[-1],
        "rows": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", type=Path)
    parser.add_argument("--script", default="script-08.json")
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    print(json.dumps(benchmark(args.scenario, args.script, args.repeats), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
