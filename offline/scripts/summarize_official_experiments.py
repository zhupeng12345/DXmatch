#!/usr/bin/env python3
"""Summarize immutable official evidence without changing or filling its logs."""

import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def read_records(path):
    if path.is_file():
        with path.open(encoding="utf-8") as source:
            for line in source:
                if line.strip():
                    yield json.loads(line)


def rx_window(rows, t0, lower, upper):
    samples = [row for row in rows if lower <= (row["tsUs"] - t0) / 1e6 < upper and row["packetsExpected"] > 0]
    if not samples:
        return None
    observed = sum(row["packetsRecv"] for row in samples)
    expected = sum(row["packetsExpected"] for row in samples)
    return {
        "serviceSecondSamples": len(samples),
        "servicesWithExpectedPackets": len({row["serviceId"] for row in samples}),
        "packetsReceived": observed,
        "packetsExpected": expected,
        "qosSampleFraction": sum(bool(row["qosMeet"]) for row in samples) / len(samples),
        "medianEffectiveBps": median(row["effBwBps"] for row in samples),
        "medianDelayMsWithPackets": median(row["avgDelayMs"] for row in samples if row["packetsRecv"] > 0) if observed else None,
    }


def summarize(run, logs, lower, upper):
    instance = read_json(run / "instance.json")
    identity = {key: instance[key] for key in ("suiteId", "scenarioId", "scriptId", "instanceId", "t0TsUs")}
    evidence = logs.joinpath(*(identity[key] for key in ("suiteId", "scenarioId", "scriptId", "instanceId")))
    t0 = instance["t0TsUs"]
    rx_rows = list(read_records(evidence / "rx/rx_stat.log"))
    test_rows = [row for row in rx_rows if row["serviceId"].startswith("TSV")]
    path_rows = [row for row in read_records(evidence / "netsim/path_event_stat.log") if row.get("source") == "agent"]
    events = list(read_records(evidence / "netsim/scenario_event_stat.log"))
    trace = list(read_records(run / "online_trace.jsonl"))
    summary = read_json(run / "summary.json")
    metrics = read_json(run / "official-metrics.json")
    task = read_json(run / "official-task.json")
    run_window = read_json(run / "run-window.json")
    return {
        "arm": run.name,
        "instance": identity,
        "secondsSinceRunning": run_window.get("secondsSinceRunning"),
        "runStopReason": run_window.get("reason"),
        "runnerExitCode": run_window.get("exitCode"),
        "rxRows": len(rx_rows),
        "rxPacketsReceived": sum(row["packetsRecv"] for row in rx_rows),
        "rxTestPreFault": rx_window(test_rows, t0, lower, 180),
        "rxTestPostFault": rx_window(test_rows, t0, 180, upper),
        "officialPathResults": dict(Counter(row.get("result") for row in path_rows)),
        "officialAcceptedTestPaths": sum(row.get("result") == "accepted" and row["serviceId"].startswith("TSV") for row in path_rows),
        "officialScriptEvents": [
            {key: event.get(key) for key in ("eventId", "eventType", "plannedTime", "result")}
            for event in events
        ],
        "runnerSummary": {key: summary.get(key) for key in (
            "capacityMode", "priorityPolicy", "bandwidthHeadroom", "totalSubmissions", "acceptedSubmissions",
            "fallbackTriggerCount", "totalIllegalAttempts", "totalExecutedIllegalMutations", "rxTriggerCount",
        )} if summary else None,
        "traceTicks": len(trace),
        "recordedTraceFallbacks": sum(
            bool(order["backendStats"].get("fallbackTriggered")) for row in trace for order in row["workOrders"]
        ),
        "officialEvaluation": {
            "taskId": metrics.get("taskId"), "status": metrics.get("status"),
            "resultClass": metrics.get("resultClass"), "total": metrics.get("totalScore"),
            "publishable": task.get("publishState", {}).get("publishable"),
            "publishReason": task.get("publishState", {}).get("reason"),
            "metrics": [{key: item.get(key) for key in (
                "metricCode", "status", "rawValue", "contribution", "reason",
            )} for item in metrics.get("items", [])],
        } if metrics else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--begin", type=float, default=10)
    parser.add_argument("--end", type=float, default=210)
    parser.add_argument("runs", type=Path, nargs="+")
    args = parser.parse_args()
    if not 0 <= args.begin < 180 < args.end:
        parser.error("comparison bounds must include the first fault at 180 s")
    result = {
        "preFaultWindowSec": [args.begin, 180], "postFaultWindowSec": [180, args.end],
        "windowConvention": "left closed, right open; expected packets > 0; TSV test services only",
        "runs": [summarize(run, args.logs, args.begin, args.end) for run in args.runs],
    }
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
