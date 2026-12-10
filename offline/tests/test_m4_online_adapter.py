"""M4-2 官方仿真环境公开 HTTP API 适配层与本地 Mock 仿真服务器端到端单元测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs, urlparse

from b03_offline.agents import (
    MockLLMBackend,
    OpenAICompatibleLLMBackend,
    RuleDecisionBackend,
)
from b03_offline.data_loader import (
    find_project_root,
    load_case_spec,
    load_scenario,
)
from b03_offline.graph import NetworkGraph
from b03_offline.online_adapter import (
    OfficialSimulatorClient,
    OnlineClosedLoopRunner,
    OnlineRunnerConfig,
    SimulatorAPIError,
)
from b03_offline.qos import evaluate_path
from b03_offline.remote_ops import OpsRequestHandler, RemoteOpsAgent


class _MockOfficialSimulatorState:
    """按 `仿真软件接口.md` 实现的内存版官方仿真平台状态（采用真实 sce01/script-01 拓扑与 180s 事件）。"""

    def __init__(self, project_root: Path, *, token: str = "test-open-token-01") -> None:
        self.token = token
        sce_dir = project_root / "data/data/scenarios/sce20261010-conf02/sce01"
        scenario = load_scenario(sce_dir, "scripts/script-01.json")
        self.graph = NetworkGraph.from_scenario(scenario)
        self.svc = scenario.services["TSV0001"]
        case_spec = load_case_spec(project_root / "offline/cases/tsv0001_link_degrade.json")
        # 初始采用参考候选第 3 条路（经过 L00003，180 秒劣化触发换路）
        self.current_path: list[str] = list(case_spec.initial_path_link_ids)
        self.path_id_seq = 1
        self.current_path_id = "P00001"
        self.actual_metrics: dict[str, Any] = {
            "avgDelayMs": 22.0,
            "jitterMs": 3.0,
            "effBwBps": self.svc.requirement.bandwidth_bps,
            "errPct": 0.0,
            "packetLossRate": 0.002,
        }

        self.degrade_event = [
            e for e in scenario.events if e.time == 180 and e.event_type == "link_param_change"
        ][0]
        self.t0_ts_us = 1800237782000000
        self.events_emitted: list[dict[str, Any]] = []
        self.degrade_applied = False
        self.start_receipts: dict[str, dict[str, Any]] = {}
        self.path_receipts: dict[str, dict[str, Any]] = {}
        self.seen_headers: list[dict[str, Any]] = []
        self.inject_rate_limit_once = False
        self._rate_limit_fired = False
        self.poll_count = 0
        self.vanished_service: str | None = None
        self.path_cooldown_errors = 0
        self.path_requests: list[dict[str, Any]] = []
        self.environment_errors: dict[tuple[str, str], list[int]] = {}
        self.path_adjustment_reads = 0
        self.reported_path_id: str | None = None

    def trigger_degrade_event(self) -> None:
        if self.degrade_applied:
            return
        self.graph.apply_event(self.degrade_event)
        self.degrade_applied = True
        lid = str(self.degrade_event.attrs["linkId"])
        link = self.graph.links[lid]
        self.events_emitted.append(
            {
                "eventId": "EVT001",
                "type": "link_state_changed",
                "time": "10:06:02.000000",
                "tsUs": self.t0_ts_us + 180 * 1_000_000,
                "payload": {
                    "event": "param_change",
                    "linkId": lid,
                    "params": link.params.to_dict(),
                    "scenarioId": "sce01",
                    "instanceId": "20261129-220000",
                },
            }
        )


def _start_mock_simulator(
    state: _MockOfficialSimulatorState,
) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_envelope(self, code: int, msg: str, data: Any, status: int = 200) -> None:
            body = json.dumps(
                {
                    "code": code,
                    "msg": msg,
                    "data": data,
                    "time": "10:06:02.125480",
                    "tsUs": state.t0_ts_us + 180_125_480,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth_and_record(self, path: str) -> bool:
            token = self.headers.get("X-Open-Token", "")
            state.seen_headers.append(
                {
                    "path": path,
                    "token": token,
                    "agentId": self.headers.get("X-Agent-Id"),
                    "retryOf": self.headers.get("X-Retry-Of"),
                }
            )
            if state.token and token != state.token:
                self._send_envelope(1002, "invalid token", {})
                return False
            if state.inject_rate_limit_once and not state._rate_limit_fired:
                state._rate_limit_fired = True
                self._send_envelope(1005, "rate limit exceeded", {})
                return False
            return True

        def _environment_wait(self, path: str) -> bool:
            codes = state.environment_errors.get((self.command, path))
            if codes:
                self._send_envelope(codes.pop(0), "scene is not ready", None, status=503)
                return True
            return False

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if not self._check_auth_and_record(path):
                return
            if self._environment_wait(path):
                return

            if path == "/api/open/v1/time":
                self._send_envelope(0, "ok", {"time": "10:06:02.000000", "tsUs": state.t0_ts_us})
                return

            if path == "/api/open/v1/topology":
                self._send_envelope(
                    0,
                    "ok",
                    {
                        "nodes": [
                            {
                                "nodeId": n.node_id,
                                "name": n.name,
                                "nodeType": n.node_type,
                                "ip": n.ip,
                                "mask": n.mask,
                                "position": {"x": n.position.x, "y": n.position.y},
                                "status": n.status,
                            }
                            for n in state.graph.nodes.values()
                        ],
                        "links": [
                            {
                                "linkId": l.link_id,
                                "linkType": l.link_type,
                                "srcNodeId": l.src_node_id,
                                "dstNodeId": l.dst_node_id,
                                "status": l.status,
                            }
                            for l in state.graph.links.values()
                        ],
                    },
                )
                return

            if path == "/api/open/v1/links":
                self._send_envelope(
                    0,
                    "ok",
                    {
                        "links": [
                            {
                                "linkId": l.link_id,
                                "linkType": l.link_type,
                                "srcNodeId": l.src_node_id,
                                "dstNodeId": l.dst_node_id,
                                "status": l.status,
                                "params": l.params.to_dict(),
                            }
                            for l in state.graph.links.values()
                        ]
                    },
                )
                return

            if path == "/api/open/v1/services":
                services = [
                    {
                        "serviceId": state.svc.service_id,
                        "category": state.svc.category,
                        "serviceType": state.svc.service_type,
                        "srcNodeId": state.svc.src_node_id,
                        "dstNodeId": state.svc.dst_node_id,
                        "priority": state.svc.priority,
                        "status": "running",
                    }
                ]
                if state.vanished_service:
                    services.insert(0, {"serviceId": state.vanished_service, "status": "running"})
                self._send_envelope(
                    0,
                    "ok",
                    {"services": services},
                )
                return

            if state.vanished_service and path == f"/api/open/v1/services/{state.vanished_service}":
                self._send_envelope(1003, "service not found", None, status=404)
                return

            if path == f"/api/open/v1/services/{state.svc.service_id}/path":
                data = {
                    "serviceId": state.svc.service_id,
                    "pathId": state.reported_path_id or state.current_path_id,
                    "segments": [{"type": "link", "id": lid} for lid in state.current_path],
                    "effectiveTime": "10:06:03.510000",
                }
                if state.path_adjustment_reads:
                    state.path_adjustment_reads -= 1
                    self._send_envelope(2003, "path adjustment in progress", data)
                else:
                    self._send_envelope(0, "ok", data)
                return

            if path == f"/api/open/v1/services/{state.svc.service_id}":
                self._send_envelope(
                    0,
                    "ok",
                    {
                        "serviceId": state.svc.service_id,
                        "category": state.svc.category,
                        "serviceType": state.svc.service_type,
                        "srcNodeId": state.svc.src_node_id,
                        "dstNodeId": state.svc.dst_node_id,
                        "requirement": state.svc.requirement.to_dict(),
                        "priority": state.svc.priority,
                        "status": "running",
                        "path": {
                            "pathId": state.current_path_id,
                            "segments": [{"type": "link", "id": lid} for lid in state.current_path],
                        },
                        "actual": state.actual_metrics,
                    },
                )
                return

            if path == "/api/open/v1/events":
                state.poll_count += 1
                # 第 2 次轮询时触发 180 秒链路参数劣化事件
                if state.poll_count >= 2:
                    state.trigger_degrade_event()
                since = int((qs.get("sinceTsUs") or ["0"])[0])
                evs = [e for e in state.events_emitted if int(e["tsUs"]) > since]
                next_ts = max((int(e["tsUs"]) for e in state.events_emitted), default=since)
                self._send_envelope(0, "ok", {"events": evs, "nextSinceTsUs": next_ts})
                return

            self._send_envelope(1003, f"not found: {path}", {})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if not self._check_auth_and_record(path):
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            body = json.loads(raw)

            if path == "/api/open/v1/simulation/start":
                req_id = str(body.get("requestId") or "")
                if req_id in state.start_receipts:
                    self._send_envelope(0, "ok", state.start_receipts[req_id])
                    return
                if not (body.get("suiteId") and body.get("scenarioId") and body.get("scriptId")):
                    self._send_envelope(1001, "missing suiteId/scenarioId/scriptId", {})
                    return
                receipt = {
                    "result": "started",
                    "suiteId": body["suiteId"],
                    "scenarioId": body["scenarioId"],
                    "scriptId": body["scriptId"],
                    "instanceId": "20261129-220000",
                    "t0Time": "10:03:02.000000",
                    "t0TsUs": state.t0_ts_us,
                }
                state.start_receipts[req_id] = receipt
                self._send_envelope(0, "ok", receipt)
                return

            if path == f"/api/open/v1/services/{state.svc.service_id}/path":
                state.path_requests.append(body)
                if self._environment_wait(path):
                    return
                if state.path_cooldown_errors:
                    state.path_cooldown_errors -= 1
                    self._send_envelope(
                        1004, "操作过于频繁：同一路径 1 秒内只允许变更一次", None, status=409,
                    )
                    return
                req_id = str(body.get("requestId") or "")
                if req_id in state.path_receipts:
                    self._send_envelope(0, "ok", state.path_receipts[req_id])
                    return
                segs = body.get("segments") or []
                link_ids = [s["id"] for s in segs if s.get("type") == "link"]
                ev = evaluate_path(state.graph, state.svc, link_ids, require_simple=True)
                if not ev.passed:
                    self._send_envelope(
                        1004,
                        "path does not meet QoS or connectivity",
                        {"result": "rejected", "reason": "; ".join(ev.failure_reasons())},
                        status=409,
                    )
                    return
                state.current_path = list(link_ids)
                state.path_id_seq += 1
                state.current_path_id = f"P{state.path_id_seq:05d}"
                receipt = {
                    "result": "accepted",
                    "pathId": state.current_path_id,
                    "effectiveTime": "10:06:03.010000",
                    "effectiveTsUs": state.t0_ts_us + 181_010_000,
                }
                state.path_receipts[req_id] = receipt
                self._send_envelope(0, "ok", receipt)
                return

            self._send_envelope(1003, f"not found: {path}", {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


class TestM4OnlineAdapter(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.project_root = find_project_root(Path(__file__).resolve().parent)

    def _mock_client(self, state: _MockOfficialSimulatorState, **kwargs: Any) -> OfficialSimulatorClient:
        server, _, base_url = _start_mock_simulator(state)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return OfficialSimulatorClient(base_url=base_url, open_token=state.token, **kwargs)

    def test_sync_snapshot_skips_vanished_service_404_1003(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        state.vanished_service = "BGV0006"
        client = self._mock_client(state)
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())

        ctrl = runner.sync_snapshot()

        self.assertEqual(set(ctrl.services), {state.svc.service_id})
        self.assertEqual(runner.service_status[state.vanished_service], "finished")
        self.assertNotIn(state.vanished_service, runner.service_actuals)
        vanished_call = next(log for log in client.call_log if log["path"].endswith("/BGV0006"))
        self.assertEqual((vanished_call["httpStatus"], vanished_call["code"]), (404, 1003))

    def test_parallel_snapshot_preserves_running_and_disappeared_services(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        state.vanished_service = "BGV0006"
        client = self._mock_client(state)
        read_detail = client.get_service_detail
        simultaneous_reads = threading.Barrier(2, timeout=5)

        def read_together(service_id, *, agent_id):
            simultaneous_reads.wait()
            return read_detail(service_id, agent_id=agent_id)

        runner = OnlineClosedLoopRunner(
            client, RuleDecisionBackend(), config=OnlineRunnerConfig(parallel_service_details=True),
        )
        with patch.object(client, "get_service_detail", side_effect=read_together):
            ctrl = runner.sync_snapshot()

        self.assertEqual(set(ctrl.services), {state.svc.service_id})
        self.assertEqual(runner.service_status["BGV0006"], "finished")
        self.assertEqual(ctrl.active_paths[state.svc.service_id], tuple(state.current_path))
        self.assertEqual(client.api_call_count, len(client.call_log))

    def test_waits_for_scene_start_and_snapshot_initialization(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        state.trigger_degrade_event()
        state.environment_errors[("GET", "/api/open/v1/events")] = [2001]
        state.environment_errors[("GET", "/api/open/v1/topology")] = [2002]
        client = self._mock_client(state)
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())

        for tick, code in ((1, 2001), (2, 2002)):
            record = runner.run_once(tick_idx=tick)
            self.assertEqual(record["waitCode"], code)
            self.assertFalse(record["acted"])
            self.assertEqual(runner.since_ts_us, 0)
            self.assertIsNone(runner.controller)
            self.assertEqual(state.path_requests, [])

        record = runner.run_once(tick_idx=3)
        self.assertEqual(record["eventIds"], ["EVT001"])
        self.assertEqual(record["submissions"][0]["confirmation"]["status"], "confirmed")

    def test_defers_mutation_if_scene_is_initializing(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        state.trigger_degrade_event()
        endpoint = f"/api/open/v1/services/{state.svc.service_id}/path"
        state.environment_errors[("POST", endpoint)] = [2002]
        client = self._mock_client(state)
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())

        first = runner.run_once(tick_idx=1)
        self.assertEqual(first["waitCode"], 2002)
        self.assertEqual(first["submissions"][0]["result"], "deferred")
        self.assertEqual(len(state.path_requests), 1)
        self.assertEqual(state.path_receipts, {})

        with patch("b03_offline.online_adapter.time.sleep"):
            second = runner.run_once(tick_idx=2)
        self.assertEqual(second["eventsCount"], 0)
        self.assertEqual(second["submissions"][0]["confirmation"]["status"], "confirmed")
        self.assertEqual(len(state.path_requests), 2)
        self.assertEqual(len(state.path_receipts), 1)

    def test_pending_path_is_confirmed_later_without_reposting(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        state.trigger_degrade_event()
        state.path_adjustment_reads = 2
        client = self._mock_client(state, max_retries=1)
        with tempfile.TemporaryDirectory() as tmpdir:
            runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(
                poll_interval_sec=0, max_ticks=2, out_dir=Path(tmpdir),
            ))
            with patch("b03_offline.online_adapter.time.sleep") as sleep:
                summary = runner.run()
            trace = [json.loads(line) for line in Path(summary["traceFile"]).read_text().splitlines()]

        self.assertEqual(len(state.path_requests), 1)
        self.assertEqual(trace[0]["submissions"][0]["confirmation"], {"status": "pending", "code": 2003})
        self.assertFalse(trace[1]["acted"])
        self.assertEqual(trace[1]["pathConfirmation"]["status"], "confirmed")
        self.assertEqual(trace[1]["pathConfirmation"]["effectiveTime"], "10:06:03.510000")
        self.assertEqual(summary["confirmedSubmissions"], 1)
        self.assertEqual(summary["unconfirmedAcceptedSubmissions"], 0)
        reads = [c for c in client.call_log if c["method"] == "GET" and c["path"].endswith("/path")]
        self.assertEqual([c["code"] for c in reads], [2003, 2003, 0])
        self.assertIsNotNone(reads[1]["retryOf"])
        self.assertEqual(sleep.call_args_list, [call(0.5), call(0.5)])

    def test_events_are_buffered_during_path_confirmation_and_processed_once(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        state.trigger_degrade_event()
        state.path_adjustment_reads = 2
        client = self._mock_client(state, max_retries=0)
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(
            poll_events_during_confirmation=True,
        ))
        first = runner.run_once(tick_idx=1)
        self.assertEqual(first["submissions"][0]["confirmation"]["status"], "pending")

        state.events_emitted.append({
            "eventId": "EVT002", "type": "service_state_changed",
            "tsUs": state.t0_ts_us + 181_000_000,
            "payload": {"serviceId": state.svc.service_id, "status": "running"},
        })
        waiting = runner.run_once(tick_idx=2)
        self.assertEqual(waiting["bufferedEventIds"], ["EVT002"])
        self.assertFalse(waiting["acted"])
        self.assertEqual(len(state.path_requests), 1)

        confirmed = runner.run_once(tick_idx=3)
        self.assertEqual(confirmed["pathConfirmation"]["status"], "confirmed")
        self.assertEqual(confirmed["eventsCount"], 1)
        self.assertEqual(runner.run_once(tick_idx=4)["eventsCount"], 0)
        self.assertEqual(len(state.path_requests), 1)

    def test_path_confirmation_recovers_from_transport_timeouts_without_reposting(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        state.trigger_degrade_event()
        client = self._mock_client(state, max_retries=1)
        open_request = client._opener.open
        confirmation_failures = 0

        def open_with_confirmation_timeouts(request, **kwargs):
            nonlocal confirmation_failures
            if (
                state.path_requests
                and request.get_method() == "GET"
                and urlparse(request.full_url).path.endswith(f"/{state.svc.service_id}/path")
                and confirmation_failures < 4
            ):
                confirmation_failures += 1
                raise TimeoutError("simulator path read timed out")
            return open_request(request, **kwargs)

        with tempfile.TemporaryDirectory() as tmpdir:
            runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(
                poll_interval_sec=0, max_ticks=3, out_dir=Path(tmpdir),
            ))
            with (
                patch.object(client._opener, "open", side_effect=open_with_confirmation_timeouts),
                patch("b03_offline.online_adapter.time.sleep"),
            ):
                summary = runner.run()
            trace = [json.loads(line) for line in Path(summary["traceFile"]).read_text().splitlines()]

        self.assertEqual(len(state.path_requests), 1)
        self.assertEqual(trace[0]["submissions"][0]["confirmation"]["status"], "pending")
        self.assertIn("simulator path read timed out", trace[1]["pathConfirmation"]["error"])
        self.assertEqual(trace[2]["pathConfirmation"]["status"], "confirmed")
        self.assertEqual(summary["confirmedSubmissions"], 1)
        self.assertEqual(summary["unconfirmedAcceptedSubmissions"], 0)

    def test_observed_path_id_must_match_the_accepted_path(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        state.trigger_degrade_event()
        state.reported_path_id = "P99999"
        client = self._mock_client(state)
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(max_ticks=1))

        summary = runner.run()

        self.assertEqual(summary["acceptedSubmissions"], 1)
        self.assertEqual(summary["confirmedSubmissions"], 0)
        self.assertEqual(summary["unconfirmedAcceptedSubmissions"], 1)
        self.assertEqual(summary["submissions"][0]["confirmation"]["status"], "mismatch")
        self.assertEqual(len(state.path_requests), 1)

    def test_set_service_path_retries_on_1004_cooldown(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        client = self._mock_client(state, max_retries=2)
        service = state.svc
        link_ids = list(state.current_path)
        post_args = dict(
            service_id=service.service_id,
            src_node_id=service.src_node_id,
            dst_node_id=service.dst_node_id,
            link_ids=link_ids,
        )

        state.path_cooldown_errors = 1
        with patch("b03_offline.online_adapter.time.sleep") as sleep:
            receipt = client.set_service_path(**post_args, request_id="retry-cooldown")
        sleep.assert_called_once_with(1.05)
        self.assertEqual(receipt["result"], "accepted")
        self.assertEqual(state.path_requests[0], state.path_requests[1])
        self.assertEqual([h["retryOf"] for h in state.seen_headers], [None, "retry-cooldown"])
        self.assertEqual([log["code"] for log in client.call_log], [1004, 0])
        self.assertEqual(client.retry_count, 1)
        self.assertEqual(client.rate_limit_hits, 0)

        state.path_cooldown_errors = 3
        with patch("b03_offline.online_adapter.time.sleep") as sleep:
            with self.assertRaises(SimulatorAPIError) as exhausted:
                client.set_service_path(**post_args, request_id="exhausted-cooldown")
        self.assertEqual(sleep.call_args_list, [call(1.05), call(1.05)])
        self.assertEqual((exhausted.exception.http_status, exhausted.exception.code), (409, 1004))

        state.trigger_degrade_event()
        with patch("b03_offline.online_adapter.time.sleep") as sleep:
            with self.assertRaises(SimulatorAPIError) as permanent:
                client.set_service_path(**post_args, request_id="path-qos-conflict")
        sleep.assert_not_called()
        self.assertEqual((permanent.exception.http_status, permanent.exception.code), (409, 1004))
        self.assertEqual(permanent.exception.data["result"], "rejected")

    def _multi_service_client(self) -> Mock:
        client = Mock(spec=OfficialSimulatorClient)
        client.poll_events.return_value = {"events": []}
        client.get_topology.return_value = {"nodes": [{"nodeId": "N1"}, {"nodeId": "N2"}]}
        client.get_links.return_value = [
            {"linkId": "L1", "srcNodeId": "N1", "dstNodeId": "N2", "params": {"bandwidthBps": 10}}
        ]
        services = {
            sid: {
                "serviceId": sid,
                "srcNodeId": "N1",
                "dstNodeId": "N2",
                "priority": priority,
                "requirement": {"bandwidthBps": 2},
            }
            for sid, priority in (("TSV0001", 1), ("TSV0002", 9), ("TSV0003", 5))
        }
        client.get_services.return_value = list(services.values())
        client.get_service_detail.side_effect = lambda sid, *, agent_id: services[sid]
        client.get_service_path.return_value = {"segments": [{"type": "link", "id": "L1"}]}
        client.next_request_id.side_effect = ["request-1", "request-2", "request-3"]
        client.set_service_path.return_value = {"result": "accepted"}
        return client

    def _queued_services_client(self) -> Mock:
        client = self._multi_service_client()
        services = {
            service["serviceId"]: {
                **service, "path": {"segments": [{"id": f"L{index}", "type": "link"}]},
            }
            for index, service in enumerate(client.get_services.return_value, 1)
        }
        client.get_service_detail.side_effect = lambda sid, **_: services[sid]
        client.get_links.return_value = [
            {"linkId": f"L{index}", "srcNodeId": "N1", "dstNodeId": "N2", "status": "down",
             "params": {"bandwidthBps": 10}}
            for index in range(1, 4)
        ]
        return client

    def test_work_queue_uses_remaining_server_window_and_ignores_routine_notices(self) -> None:
        client = self._queued_services_client()
        server_us = 1_000_000_000
        client.poll_events.return_value = {
            "pollServerTsUs": server_us,
            "events": [
                {"eventId": "missed", "type": "link_state_changed", "tsUs": server_us - 65_000_000,
                 "payload": {"linkId": "L1"}},
                {"eventId": "urgent", "type": "link_state_changed", "tsUs": server_us - 40_000_000,
                 "payload": {"linkId": "L1"}},
                {"eventId": "open", "type": "link_state_changed", "tsUs": server_us - 8_000_000,
                 "payload": {"linkId": "L3"}},
                {"eventId": "staged", "type": "link_state_changed", "tsUs": server_us - 5_000_000,
                 "effectiveTsUs": server_us + 20_000_000, "payload": {"linkId": "L2"}},
                {"eventId": "routine", "type": "service_state_changed", "tsUs": server_us - 2_000_000,
                 "payload": {"serviceId": "TSV0002", "status": "running"}},
            ],
        }
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(
            max_work_orders_per_tick=1, prioritize_topology_events=True,
        ))
        with (
            patch("b03_offline.online_adapter.time.monotonic_ns", return_value=100_000_000_000) as clock,
            patch("b03_offline.online_adapter.time.time_ns", return_value=1_700_000_000_000_000_000),
        ):
            def finish_snapshot(**_):
                clock.return_value = 112_000_000_000
                return client.get_topology.return_value

            client.get_topology.side_effect = finish_snapshot
            record = runner.run_once(tick_idx=1)

        self.assertEqual(record["targetServiceIds"], ["TSV0001", "TSV0003", "TSV0002"])
        self.assertEqual(record["workOrders"][0]["serviceIds"], ["TSV0001"])
        self.assertEqual(record["queueWindows"], {
            "TSV0001": {"status": "OPEN", "eventId": "urgent", "remainingUs": 8_000_000},
            "TSV0003": {"status": "OPEN", "eventId": "open", "remainingUs": 40_000_000},
            "TSV0002": {"status": "STAGED", "eventId": "staged", "remainingUs": 68_000_000},
        })

    def test_work_queue_ages_pending_low_priority_service_without_using_tick_count(self) -> None:
        client = self._queued_services_client()
        client.get_services.return_value = client.get_services.return_value[:2]
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(
            max_work_orders_per_tick=1, prioritize_topology_events=True,
        ))
        with patch("b03_offline.online_adapter.time.monotonic_ns", return_value=10_000_000_000) as clock:
            first = runner.run_once(tick_idx=1)
            self.assertEqual(first["workOrders"][0]["serviceIds"], ["TSV0002"])
            self.assertEqual(first["queueWindows"]["TSV0001"], {"status": "UNRELATED"})

            server_us = 1_000_000_000
            client.poll_events.return_value = {
                "pollServerTsUs": server_us,
                "events": [
                    {"eventId": "urgent-high", "type": "link_state_changed", "tsUs": server_us - 55_000_000,
                     "payload": {"linkId": "L2"}},
                    {"eventId": "old-low", "type": "link_state_changed", "tsUs": server_us - 60_000_000,
                     "payload": {"linkId": "L1"}},
                ],
            }
            clock.return_value = 70_000_000_000
            aged = runner.run_once(tick_idx=2)

        self.assertEqual(aged["targetServiceIds"], ["TSV0001", "TSV0002"])
        self.assertEqual(aged["workOrders"][0]["serviceIds"], ["TSV0001"])
        self.assertEqual(aged["queueWindows"]["TSV0001"], {
            "status": "MISSED", "eventId": "old-low", "remainingUs": 0,
        })
        self.assertEqual(aged["queueWindows"]["TSV0002"]["status"], "OPEN")

    def test_rx_review_uses_server_readback_time_when_effective_time_is_unknown(self) -> None:
        client = self._multi_service_client()
        client.get_services.return_value = client.get_services.return_value[:1]
        client.set_service_path.side_effect = SimulatorAPIError("submit transport timeout")
        http_client = OfficialSimulatorClient(base_url="http://127.0.0.1:10100")
        client.get_service_path.side_effect = http_client.get_service_path
        readback = {"data": {"segments": [{"type": "link", "id": "L1"}]}, "tsUs": 5_000_000}
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())
        with (
            patch.object(http_client, "_request", return_value=readback),
            patch("b03_offline.online_adapter.time.monotonic", return_value=10.0) as clock,
        ):
            submission, = runner.run_once(tick_idx=1)["submissions"]
            self.assertEqual(submission["result"], "transport_uncertain")
            self.assertEqual(submission["confirmation"]["status"], "confirmed")
            self.assertEqual(submission["confirmation"]["readbackTsUs"], 5_000_000)

            sid = submission["serviceId"]
            runner.service_actuals[sid] = {"avgDelayMs": 0, "jitterMs": 0, "packetLossRate": 0, "effBwBps": 2}
            runner._service_detail_ts[sid] = 5_999_999
            clock.return_value = 12
            runner._review_confirmed_rx(runner.controller)
            self.assertEqual(submission["rxReview"]["status"], "AWAITING_FRESH_RX")

            runner._service_detail_ts[sid] = 6_000_000
            clock.return_value = 22
            runner._review_confirmed_rx(runner.controller)
            review = submission["rxReview"]
            self.assertEqual(review["status"], "RX_SAMPLE_MEETS_THRESHOLDS")
            self.assertIsNone(review["effectiveTsUs"])
            self.assertEqual(review["windowAnchorTsUs"], 5_000_000)
            self.assertEqual(review["windowAnchorSource"], "path_readback")
        client.set_service_path.assert_called_once()

    def test_chunked_work_order_dispatch(self) -> None:
        for size, expected_chunks in (
            (1, [["TSV0002"], ["TSV0003"], ["TSV0001"]]),
            (2, [["TSV0002", "TSV0003"], ["TSV0001"]]),
        ):
            with self.subTest(chunk_size=size):
                client = self._multi_service_client()
                runner = OnlineClosedLoopRunner(
                    client, MockLLMBackend(), fallback_backend=RuleDecisionBackend(),
                    config=OnlineRunnerConfig(chunk_size=size),
                )
                with (
                    patch("b03_offline.online_adapter.time.monotonic", return_value=10.0),
                    patch("b03_offline.online_adapter.time.sleep") as sleep,
                ):
                    record = runner.run_once(tick_idx=1)

                orders = record["workOrders"]
                self.assertEqual([order["serviceIds"] for order in orders], expected_chunks)
                self.assertEqual(len({order["workOrderId"] for order in orders}), len(expected_chunks))
                self.assertEqual([s["serviceId"] for s in record["submissions"]], ["TSV0002", "TSV0003", "TSV0001"])
                self.assertTrue(all(s["result"] == "accepted" for s in record["submissions"]))
                self.assertEqual(sleep.call_args_list, [call(1.05), call(1.05)])
                self.assertEqual(record["toolCallCount"], 6)
                self.assertEqual(record["backendStats"]["llmCalls"], sum(o["backendStats"]["llmCalls"] for o in orders))
                self.assertFalse(record["backendStats"]["fallbackTriggered"])
                self.assertEqual(record["executedIllegalMutations"], 0)

    def test_topology_event_work_orders_stay_ahead_of_unrelated_pending_work(self) -> None:
        client = self._multi_service_client()
        client.get_links.return_value.append({
            "linkId": "L2", "srcNodeId": "N1", "dstNodeId": "N2",
            "status": "down", "params": {"bandwidthBps": 10},
        })
        paths = {"TSV0001": ["L2"], "TSV0002": [], "TSV0003": ["L2"]}
        client.get_service_path.side_effect = lambda sid, *, agent_id: {
            "segments": [{"type": "link", "id": lid} for lid in paths[sid]],
        }
        get_service_detail = client.get_service_detail.side_effect
        client.get_service_detail.side_effect = lambda sid, *, agent_id: {
            **get_service_detail(sid, agent_id=agent_id),
            "path": client.get_service_path(sid, agent_id=agent_id),
        }
        client.poll_events.side_effect = [
            {"events": [{"eventId": "link-down", "type": "link_state_changed", "tsUs": 10,
                         "payload": {"linkId": "L2", "event": "link_down"}}], "nextSinceTsUs": 10},
            {"events": []},
            {"events": []},
        ]

        def apply_path(*, service_id, link_ids, **_):
            paths[service_id] = list(link_ids)
            return {"result": "accepted"}

        client.set_service_path.side_effect = apply_path
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(
            max_work_orders_per_tick=1, prioritize_topology_events=True,
        ))
        with patch("b03_offline.online_adapter.time.sleep"):
            orders = [runner.run_once(tick_idx=tick)["workOrders"][0] for tick in range(1, 4)]

        self.assertEqual([order["serviceIds"] for order in orders], [["TSV0003"], ["TSV0001"], ["TSV0002"]])
        self.assertEqual([order["eventIds"] for order in orders], [["link-down"], ["link-down"], []])

    def test_chunked_dispatch_replans_unsubmitted_paths_after_rejection(self) -> None:
        client = self._multi_service_client()
        client.set_service_path.side_effect = [
            {"result": "rejected"}, {"result": "accepted"}, {"result": "accepted"},
        ]
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(chunk_size=2))
        with patch("b03_offline.online_adapter.time.sleep"):
            record = runner.run_once(tick_idx=1)

        self.assertEqual(client.get_topology.call_count, 2)
        self.assertEqual([o["serviceIds"] for o in record["workOrders"]], [["TSV0002", "TSV0003"], ["TSV0003", "TSV0001"]])
        self.assertEqual([s["result"] for s in record["submissions"]], ["rejected", "accepted", "accepted"])
        self.assertEqual(runner.controller.active_paths, {"TSV0001": ("L1",), "TSV0002": None, "TSV0003": ("L1",)})

    def test_idle_snapshot_refreshes_only_when_rx_check_is_due(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        state.actual_metrics = {}
        client = self._mock_client(state)
        runner = OnlineClosedLoopRunner(
            client, RuleDecisionBackend(), config=OnlineRunnerConfig(
                enable_rx_trigger=True, rx_check_interval_sec=10,
                rx_confirmation_windows=1, rx_reroute_cooldown_sec=0,
            ),
        )
        with (
            patch.object(client, "get_service_detail", wraps=client.get_service_detail) as get_detail,
            patch("b03_offline.online_adapter.time.monotonic", return_value=0.0) as clock,
        ):
            runner.run_once(tick_idx=1)
            self.assertEqual(get_detail.call_count, 1)
            clock.return_value = 2.0
            record = runner.run_once(tick_idx=2)
            self.assertEqual(record["eventsCount"], 1)
            self.assertEqual(get_detail.call_count, 2)
            submission, = record["submissions"]
            clock.return_value = 4.0
            record = runner.run_once(tick_idx=3)
            self.assertFalse(record["acted"])
            self.assertEqual(get_detail.call_count, 2)
            self.assertEqual(client.call_log[-1]["path"], "/events")
            clock.return_value = 10.0
            state.actual_metrics = {"effBwBps": 0}
            record = runner.run_once(tick_idx=4)
            self.assertEqual(get_detail.call_count, 3)
            self.assertFalse(record["acted"])
            self.assertEqual(submission["rxReview"]["status"], "AWAITING_FRESH_RX")

    def test_work_order_contains_only_recent_relevant_events(self) -> None:
        client = self._multi_service_client()
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())
        ctrl = runner.sync_snapshot()
        events = runner._convert_online_events([
            {"eventId": f"E{index}", "type": "service_state_changed", "payload": {
                "serviceId": "TSV0001" if index % 2 else "TSV0002", "extra": "x" * 1000,
            }} for index in range(100)
        ])

        selected = runner._work_order_events(events, ctrl, ["TSV0001"])

        self.assertEqual([event.attrs["eventId"] for event in selected], ["E93", "E95", "E97", "E99"])
        self.assertTrue(all("extra" not in event.attrs for event in selected))

    def test_remote_ops_returns_same_work_order_as_local_ops(self) -> None:
        client = self._multi_service_client()
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(bandwidth_headroom=0.03))
        ctrl = runner.sync_snapshot()
        ctrl.allow_shared_bottleneck_relief = True
        ctrl.exclude_current_path = True
        ctrl.failed_paths["TSV0002"] = {("L1",)}
        self.assertEqual(ctrl.max_hops, 20)
        self.assertEqual(ctrl.max_expansions, 12000)
        server = ThreadingHTTPServer(("127.0.0.1", 0), OpsRequestHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        remote = RemoteOpsAgent(f"http://127.0.0.1:{server.server_port}")
        order = dict(work_order_id="trial", time_sec=180, events=[], target_service_ids=["TSV0002"])
        with remote.http.open(f"http://127.0.0.1:{server.server_port}/contract") as response:
            contract = json.load(response)
        self.assertEqual(contract["contractVersion"], "b03.ops.v1")
        self.assertEqual(contract["diagnosePath"], "/diagnose")

        local = runner.ops_agent.diagnose(ctrl, **order).to_dict()
        remote_order = remote.diagnose(ctrl, **order).to_dict()
        assessments = [item.pop("teammateRouteAssessment") for item in remote_order["affectedServices"]]
        self.assertEqual(remote_order, local)
        self.assertTrue(all(item["engine"] == "teammate.qos_route" for item in assessments))
        self.assertEqual(assessments[0]["capacitySearch"]["status"], ctrl.find_paths("TSV0002")["searchStatus"])

    def test_rx_confirmation_and_cooldown_preserve_an_active_path(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        client = self._mock_client(state)
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(enable_rx_trigger=True))
        ctrl = runner.sync_snapshot()
        sid = state.svc.service_id
        stable_path = ctrl.active_paths[sid]
        runner.service_actuals[sid] = {"effBwBps": 0, "packetsExpected": 0}
        self.assertEqual(runner._sample_rx(ctrl, [sid]), {})
        runner.service_actuals[sid]["packetsExpected"] = 5
        self.assertEqual(runner._sample_rx(ctrl, [sid]), {})
        with patch("b03_offline.online_adapter.time.monotonic", return_value=100):
            runner._last_reroute_at[sid] = 90
            self.assertEqual(runner._sample_rx(ctrl, [sid]), {})
        with patch("b03_offline.online_adapter.time.monotonic", return_value=110):
            self.assertIn(sid, runner._sample_rx(ctrl, [sid]))
        candidates = ctrl.find_paths(sid)["candidates"]
        self.assertTrue(candidates)
        self.assertTrue(all(tuple(c["linkIds"]) != stable_path for c in candidates))
        self.assertEqual(ctrl.active_paths[sid], stable_path)

    def test_online_headroom_rebalances_without_releasing_existing_paths(self) -> None:
        client = self._multi_service_client()
        client.get_links.return_value[0]["params"]["bandwidthBps"] = 6
        for service in client.get_services.return_value:
            service["path"] = {"segments": [{"type": "link", "id": "L1"}]}
        client.get_services.return_value[0]["category"] = "background"
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(
            bandwidth_headroom=0.03, priority_policy="test_first",
        ))

        ctrl = runner.sync_snapshot()
        targets, _, _ = runner._select_target_services(ctrl, [], is_initial_tick=True, check_rx=False)

        self.assertEqual(targets, [])
        self.assertEqual(set(ctrl.active_paths.values()), {("L1",)})
        slot, = ctrl.ledger.find_overloaded_slots(ctrl.graph)
        self.assertEqual((slot["capacityBps"], slot["usedBps"]), (5, 6))
        self.assertTrue(ctrl.ledger.independent_verify(ctrl.graph, ctrl.services, ctrl.active_paths, ctrl.active_nodes)["ledgerMatchesActivePaths"])

    def test_only_observed_path_is_never_submitted_again(self) -> None:
        client = self._multi_service_client()
        client.get_links.return_value[0]["params"]["bandwidthBps"] = 5
        for service in client.get_services.return_value:
            service["path"] = {"segments": [{"type": "link", "id": "L1"}]}
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())

        record = runner.run_once(tick_idx=1)

        self.assertTrue(record["acted"])
        self.assertEqual({d["action"] for d in record["decisions"].values()}, {"DEFER"})
        self.assertEqual(runner.controller.active_paths, dict.fromkeys(record["targetServiceIds"], ("L1",)))
        client.set_service_path.assert_not_called()

    def test_client_headers_auth_rate_limit_retry_and_idempotency(self) -> None:
        """核验鉴权失败 1002、频控 1005 退避重试附带 X-Retry-Of 与路径下发 requestId 幂等。"""
        state = _MockOfficialSimulatorState(self.project_root, token="sec-token-42")
        server, _, base_url = _start_mock_simulator(state)
        try:
            # 1) 错误令牌返回 1002
            bad_client = OfficialSimulatorClient(base_url=base_url, open_token="wrong", max_retries=0)
            with self.assertRaises(SimulatorAPIError) as ctx:
                bad_client.get_time()
            self.assertEqual(ctx.exception.code, 1002)

            # 2) 注入一次 1005 频控，客户端自动退避重试并带 X-Retry-Of
            state.inject_rate_limit_once = True
            good_client = OfficialSimulatorClient(
                base_url=base_url,
                open_token="sec-token-42",
                retry_backoff_sec=0.05,
                max_retries=2,
            )
            t_resp = good_client.get_time(agent_id="ops-agent")
            self.assertIn("tsUs", t_resp)
            self.assertEqual(good_client.rate_limit_hits, 1)
            self.assertEqual(good_client.retry_count, 1)
            retry_headers = [h for h in state.seen_headers if h["retryOf"] is not None]
            self.assertEqual(len(retry_headers), 1)
            self.assertEqual(retry_headers[0]["agentId"], "ops-agent")

            # 3) 相同 requestId 重复提交路径保持幂等，返回同一 pathId
            valid_links = list(state.current_path)
            r1 = good_client.set_service_path(
                service_id="TSV0001",
                src_node_id=state.svc.src_node_id,
                dst_node_id=state.svc.dst_node_id,
                link_ids=valid_links,
                request_id="resctl-idemp-001",
                agent_id="resctl-agent",
            )
            r2 = good_client.set_service_path(
                service_id="TSV0001",
                src_node_id=state.svc.src_node_id,
                dst_node_id=state.svc.dst_node_id,
                link_ids=valid_links,
                request_id="resctl-idemp-001",
                agent_id="resctl-agent",
            )
            self.assertEqual(r1["pathId"], r2["pathId"])
            self.assertEqual(r1["result"], "accepted")
        finally:
            server.shutdown()
            server.server_close()

    def test_path_submission_can_wait_longer_than_path_queries(self) -> None:
        state = _MockOfficialSimulatorState(self.project_root)
        client = self._mock_client(state, timeout_sec=6, path_submit_timeout_sec=10)
        service = state.svc
        with patch.object(client._opener, "open", wraps=client._opener.open) as open_request:
            receipt = client.set_service_path(
                service_id=service.service_id,
                src_node_id=service.src_node_id,
                dst_node_id=service.dst_node_id,
                link_ids=state.current_path,
            )
            path = client.get_service_path(service.service_id)

        self.assertEqual(receipt["pathId"], path["pathId"])
        self.assertEqual(
            [(req.args[0].get_method(), req.kwargs["timeout"]) for req in open_request.call_args_list],
            [("POST", 10), ("GET", 6)],
        )

    def test_online_closed_loop_with_mock_llm_reroutes_and_verifies(self) -> None:
        """端到端在线闭环：启动仿真 → 轮询 180s 劣化事件 → 双智能体决策 → POST 路径生效且五项 QoS 达标。"""
        state = _MockOfficialSimulatorState(self.project_root)
        server, _, base_url = _start_mock_simulator(state)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                client = OfficialSimulatorClient(base_url=base_url, open_token=state.token)
                runner = OnlineClosedLoopRunner(
                    client=client,
                    backend=MockLLMBackend(),
                    fallback_backend=RuleDecisionBackend(),
                    config=OnlineRunnerConfig(
                        poll_interval_sec=0.0,
                        max_ticks=3,
                        out_dir=Path(tmpdir),
                    ),
                )
                summary = runner.run(
                    start_suite_id="sce20261010-conf02",
                    start_scenario_id="sce01",
                    start_script_id="script-01",
                )
                self.assertEqual(summary["instanceId"], "20261129-220000")
                self.assertEqual(summary["acceptedSubmissions"], 1)
                self.assertEqual(summary["rejectedOrErrorSubmissions"], 0)
                self.assertEqual(summary["fallbackTriggerCount"], 0)
                self.assertEqual(summary["totalExecutedIllegalMutations"], 0)
                self.assertTrue((Path(tmpdir) / "online_trace.jsonl").is_file())

                # 独立复核仿真器端最终生效路径必须避开 L00003 且五项 QoS 全部达标
                self.assertNotIn("L00003", state.current_path)
                final_ev = evaluate_path(state.graph, state.svc, state.current_path, require_simple=True)
                self.assertTrue(final_ev.passed, msg=f"最终在线路径未达标: {final_ev.failure_reasons()}")
        finally:
            server.shutdown()
            server.server_close()

    def test_online_closed_loop_llm_timeout_triggers_rule_fallback_and_submits(self) -> None:
        """在线故障注入：主 LLM 超时时自动降级规则引擎，照常向仿真器提交合法达标新路。"""

        class _BrokenOnlineLLM(OpenAICompatibleLLMBackend):
            backend_name = "broken-online-llm"

            def __init__(self) -> None:
                super().__init__(base_url="http://127.0.0.1:1/v1", model="broken-qwen", max_retries=0)

            def _chat_completion(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
                raise TimeoutError("simulated online gateway timeout")

        state = _MockOfficialSimulatorState(self.project_root)
        server, _, base_url = _start_mock_simulator(state)
        try:
            client = OfficialSimulatorClient(base_url=base_url, open_token=state.token)
            runner = OnlineClosedLoopRunner(
                client=client,
                backend=_BrokenOnlineLLM(),
                fallback_backend=RuleDecisionBackend(),
                config=OnlineRunnerConfig(poll_interval_sec=0.0, max_ticks=3),
            )
            summary = runner.run()
            self.assertEqual(summary["acceptedSubmissions"], 1)
            self.assertGreaterEqual(summary["fallbackTriggerCount"], 1)
            self.assertEqual(summary["rejectedOrErrorSubmissions"], 0)
            final_ev = evaluate_path(state.graph, state.svc, state.current_path, require_simple=True)
            self.assertTrue(final_ev.passed)
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_run_online_subprocess(self) -> None:
        """命令行验证 `python3 -m b03_offline run-online` 子命令端到端通过。"""
        state = _MockOfficialSimulatorState(self.project_root)
        server, _, base_url = _start_mock_simulator(state)
        offline_dir = self.project_root / "offline"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(offline_dir)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "b03_offline",
                        "run-online",
                        "--sim-url",
                        base_url,
                        "--token",
                        state.token,
                        "--mode",
                        "rule",
                        "--start-suite",
                        "sce20261010-conf02",
                        "--start-scenario",
                        "sce01",
                        "--start-script",
                        "script-01",
                        "--poll-interval",
                        "0",
                        "--max-ticks",
                        "3",
                        "--chunk-size",
                        "2",
                        "--rx-check-interval",
                        "7",
                        "--out-dir",
                        tmpdir,
                    ],
                    cwd=str(offline_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=f"CLI 失败: {proc.stderr}")
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["acceptedSubmissions"], 1)
                self.assertEqual(payload["rejectedOrErrorSubmissions"], 0)
                self.assertNotIn("L00003", state.current_path)
        finally:
            server.shutdown()
            server.server_close()

    def test_client_bypasses_proxy_for_host_containers_internal_and_retries_http_exception(self) -> None:
        import http.client
        import io

        client = OfficialSimulatorClient(
            base_url="http://host.containers.internal:10100",
            open_token="tok",
            max_retries=1,
            retry_backoff_sec=0.01,
        )
        ok_body = json.dumps({"code": 0, "msg": "ok", "data": {"nodes": [], "links": []}}).encode("utf-8")

        class _FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return ok_body

        with (
            patch.object(
                client._opener,
                "open",
                side_effect=[http.client.BadStatusLine("reset"), _FakeResp()],
            ) as open_mock,
            patch("urllib.request.urlopen", side_effect=AssertionError("must bypass proxy for host.containers.internal")),
        ):
            topo = client.get_topology()
        self.assertEqual(topo, {"nodes": [], "links": []})
        self.assertEqual(open_mock.call_count, 2)

    def test_congestion_relief_prevents_high_priority_defer_starvation(self) -> None:
        """高优先级业务因无路 DEFER 后进入 defer_cooldown，下一 tick 立即放行低优先级拥塞业务减压。"""
        client = Mock()
        client.get_time.return_value = {"tsUs": 1_000_000}
        client.poll_events.return_value = {"events": []}
        client.get_topology.return_value = {
            "nodes": [
                {"nodeId": "N1", "nodeType": "uav", "x": 0, "y": 0},
                {"nodeId": "N2", "nodeType": "ground", "x": 1, "y": 0},
                {"nodeId": "N3", "nodeType": "ground", "x": 2, "y": 0},
                {"nodeId": "N4", "nodeType": "uav", "x": 3, "y": 0},
            ],
            "links": [
                {"linkId": "L_STUCK", "srcNodeId": "N1", "dstNodeId": "N2", "status": "up", "params": {"bandwidthBps": 10}},
                {"linkId": "L_HOT", "srcNodeId": "N2", "dstNodeId": "N3", "status": "up", "params": {"bandwidthBps": 10}},
                {"linkId": "L_ALT", "srcNodeId": "N2", "dstNodeId": "N3", "status": "up", "params": {"bandwidthBps": 30}},
                {"linkId": "L_OUT", "srcNodeId": "N3", "dstNodeId": "N4", "status": "up", "params": {"bandwidthBps": 30}},
            ],
        }
        client.get_links.return_value = list(client.get_topology.return_value["links"])
        paths = {
            "BG0001": ["L_STUCK", "L_HOT", "L_OUT"],
            "TSV0008": ["L_STUCK"],
            "TSV0009": ["L_HOT", "L_OUT"],
        }
        services = [
            {"serviceId": "BG0001", "category": "background", "status": "running", "priority": 1,
             "srcNodeId": "N1", "dstNodeId": "N4", "requirement": {"bandwidthBps": 8}},
            {"serviceId": "TSV0008", "category": "test", "status": "running", "priority": 8,
             "srcNodeId": "N1", "dstNodeId": "N2", "requirement": {"bandwidthBps": 6}},
            {"serviceId": "TSV0009", "category": "test", "status": "running", "priority": 4,
             "srcNodeId": "N2", "dstNodeId": "N4", "requirement": {"bandwidthBps": 6}},
        ]
        client.get_services.return_value = services
        client.get_service_path.side_effect = lambda sid, *, agent_id: {
            "segments": [{"type": "link", "id": lid} for lid in paths[sid]],
        }
        client.get_service_detail.side_effect = lambda sid, *, agent_id: {
            **next(s for s in services if s["serviceId"] == sid),
            "path": client.get_service_path(sid, agent_id=agent_id),
        }

        def apply_path(*, service_id, link_ids, **_):
            paths[service_id] = list(link_ids)
            return {"result": "accepted"}

        client.set_service_path.side_effect = apply_path
        runner = OnlineClosedLoopRunner(
            client,
            RuleDecisionBackend(),
            config=OnlineRunnerConfig(
                max_work_orders_per_tick=1,
                congestion_relief=True,
                defer_cooldown_sec=90.0,
                priority_policy="test_first",
                detail_workers=4,
                enable_rx_trigger=True,
                rx_check_interval_sec=1.0,
            ),
        )
        with (
            patch("b03_offline.online_adapter.time.sleep"),
            patch("b03_offline.online_adapter.time.monotonic", return_value=10.0) as clock,
        ):
            r1 = runner.run_once(tick_idx=1)
            clock.return_value = 15.0
            r2 = runner.run_once(tick_idx=2)
            clock.return_value = 20.0
            r3 = runner.run_once(tick_idx=3)

        self.assertEqual([o["serviceIds"] for o in r1["workOrders"]], [["TSV0008"]])
        self.assertEqual(r1["decisions"]["TSV0008"]["action"], "DEFER")
        self.assertEqual([o["serviceIds"] for o in r2["workOrders"]], [["TSV0009"]])
        self.assertEqual(r2["decisions"]["TSV0009"]["action"], "APPLY_PATH")
        self.assertEqual(paths["TSV0009"], ["L_ALT", "L_OUT"])
        # tick 3 仍在 defer_cooldown=90s 内，TSV0008 不得重复触发无意义 DEFER 饥饿
        self.assertFalse(r3["acted"])

    def test_set_service_path_never_retries_transport_timeout_to_avoid_duplicate_request_id(self) -> None:
        """POST /path 遇到传输超时不得用同一 requestId 重试，防止评测机判定 ISSUE_REQUEST_ID_DUPLICATE。"""
        client = OfficialSimulatorClient(
            base_url="http://127.0.0.1:10100",
            open_token="tok",
            max_retries=2,
            retry_backoff_sec=0.01,
            path_submit_timeout_sec=30.0,
        )
        with patch.object(client._opener, "open", side_effect=TimeoutError("read timed out")) as open_mock:
            with self.assertRaises(SimulatorAPIError):
                client.set_service_path(
                    service_id="TSV0008",
                    src_node_id="N1",
                    dst_node_id="N2",
                    link_ids=("L1",),
                    request_id="req-no-dup-1",
                )
        self.assertEqual(open_mock.call_count, 1)

    def test_ops_diagnose_directional_overload_ignores_reverse_bgv_congestion(self) -> None:
        """directional 模式下仅反向 BGV 超载时，正向合法的 TSV 不得被 OpsAgent 误判为 CAPACITY_OVERLOAD。"""
        client = Mock()
        client.get_topology.return_value = {
            "nodes": [
                {"nodeId": "N1", "nodeType": "uav"},
                {"nodeId": "N2", "nodeType": "ground"},
            ],
        }
        client.get_links.return_value = [
            {"linkId": "L1", "srcNodeId": "N1", "dstNodeId": "N2", "status": "up", "params": {"bandwidthBps": 10}},
        ]
        services = [
            {"serviceId": "BG0001", "category": "background", "status": "running", "priority": 1,
             "srcNodeId": "N2", "dstNodeId": "N1", "requirement": {"bandwidthBps": 15}},
            {"serviceId": "TSV0003", "category": "test", "status": "running", "priority": 5,
             "srcNodeId": "N1", "dstNodeId": "N2", "requirement": {"bandwidthBps": 6}},
        ]
        client.get_services.return_value = services
        client.get_service_detail.side_effect = lambda sid, *, agent_id: {
            **next(s for s in services if s["serviceId"] == sid),
            "path": {"segments": [{"type": "link", "id": "L1"}]},
        }
        runner = OnlineClosedLoopRunner(
            client,
            RuleDecisionBackend(),
            config=OnlineRunnerConfig(capacity_mode="directional"),
        )
        ctrl = runner.sync_snapshot()
        wo = runner.ops_agent.diagnose(
            ctrl, work_order_id="wo-dir", time_sec=1, events=[], target_service_ids=["TSV0003"],
        )
        self.assertEqual(len(wo.affected_services), 1)
        self.assertTrue(wo.affected_services[0]["currentPathValid"])
        self.assertEqual(wo.affected_services[0]["impactRole"], "HEALTHY_NO_ACTION_NEEDED")

    def test_rx_refresh_never_evicts_non_rx_pending_services_and_caches_bgv_details(self) -> None:
        """静默 RX 刷新不重拉 BGV 详情、且不会误删因容量超载排队的非 RX 待办业务。"""
        client = Mock()
        client.poll_events.side_effect = [
            {"events": []},
            {"events": []},
            {"events": [{"eventId": "EVT1", "type": "link_param_change", "tsUs": 2000, "payload": {"linkId": "L1"}}]},
        ]
        client.get_topology.return_value = {
            "nodes": [
                {"nodeId": "N1", "nodeType": "uav"},
                {"nodeId": "N2", "nodeType": "ground"},
            ],
        }
        client.get_links.return_value = [
            {"linkId": "L1", "srcNodeId": "N1", "dstNodeId": "N2", "status": "up", "params": {"bandwidthBps": 20}},
        ]
        services = [
            {"serviceId": "BG0001", "category": "background", "status": "running", "priority": 1,
             "srcNodeId": "N1", "dstNodeId": "N2", "requirement": {"bandwidthBps": 5}},
            {"serviceId": "TSV0010", "category": "test", "status": "running", "priority": 6,
             "srcNodeId": "N1", "dstNodeId": "N2", "requirement": {"bandwidthBps": 5}},
        ]
        services.append(services[0] | {"serviceId": "BGV0002"})
        client.get_services.return_value = services
        client.get_service_detail.side_effect = lambda sid, *, agent_id: {
            **next(s for s in services if s["serviceId"] == sid),
            "path": {"segments": [{"type": "link", "id": "L1"}]},
        }
        runner = OnlineClosedLoopRunner(
            client,
            RuleDecisionBackend(),
            config=OnlineRunnerConfig(
                capacity_mode="directional",
                enable_rx_trigger=True,
                rx_check_interval_sec=10.0,
                congestion_relief=True,
            ),
        )
        with patch("b03_offline.online_adapter.time.monotonic", return_value=0.0) as clock:
            runner.run_once(tick_idx=1)
            self.assertEqual(client.get_service_detail.call_count, 3)
            # 模拟 TSV0010 因非 RX（容量超载）在 _pending_services 排队，同时曾进入 _pending_rx
            runner._pending_services.add("TSV0010")
            runner._pending_rx["TSV0010"] = ["RX_DELAY"]
            clock.return_value = 12.0
            r2 = runner.run_once(tick_idx=2)
            # 静默 RX 刷新只读取 TSV0010，且不丢弃等待中的容量工单。
            self.assertEqual(client.get_service_detail.call_count, 4)
            self.assertTrue(r2["acted"])
            self.assertEqual(r2["targetServiceIds"], ["TSV0010"])
            # 拓扑变化时刷新所有在运行业务的路径。
            clock.return_value = 15.0
            runner.run_once(tick_idx=3)
            self.assertEqual(client.get_service_detail.call_count, 7)

            client.poll_events.side_effect = [
                {"events": [{"type": "service_state_changed", "payload": {"serviceId": "TSV0010", "pathChanged": True}}]},
                {"events": [{"type": "service_state_changed", "payload": {"serviceId": "BG0001"}}]},
            ]
            runner._snapshot_required = True
            before_path_change = client.get_service_detail.call_count
            runner.run_once(tick_idx=4)
            # 路径变更通知可能改变同端点业务的容量占用，刷新发出通知的业务及其同端点业务。
            self.assertCountEqual(
                [entry.args[0] for entry in client.get_service_detail.call_args_list[before_path_change:]],
                ["TSV0010", "BG0001", "BGV0002"],
            )
            before_status_notice = client.get_service_detail.call_count
            runner.run_once(tick_idx=5)
            # 单纯状态通知且路径未变，无需再次刷新同端点业务。
            self.assertEqual(
                [entry.args[0] for entry in client.get_service_detail.call_args_list[before_status_notice:]],
                ["BG0001"],
            )

    def test_daemon_drains_startup_pages_and_polls_during_snapshot_and_decision(self) -> None:
        client = self._multi_service_client()
        background = {
            **client.get_services.return_value[0],
            "serviceId": "BGV0001", "category": "background", "status": "running",
        }
        client.get_services.return_value.append(background)
        read_service = client.get_service_detail.side_effect
        client.get_service_detail.side_effect = lambda sid, **kw: (
            background if sid == background["serviceId"] else read_service(sid, **kw)
        )
        client.base_url = "http://simulator.test"
        client.api_call_count = client.retry_count = client.rate_limit_hits = 0
        snapshot_started, event_during_snapshot = threading.Event(), threading.Event()
        decision_started, event_during_decision = threading.Event(), threading.Event()
        startup = [{"eventId": f"start-{i}", "tsUs": i} for i in range(1, 270)]
        polls = []
        original_topology = client.get_topology.return_value

        def poll(*, since_ts_us, limit, **_):
            polls.append((since_ts_us, threading.current_thread().name))
            if since_ts_us < 269:
                rows = startup[since_ts_us : since_ts_us + limit]
                return {"events": rows, "nextSinceTsUs": rows[-1]["tsUs"]}
            if since_ts_us == 269 and snapshot_started.is_set():
                event_during_snapshot.set()
                return {"events": [{
                    "eventId": "during-snapshot", "tsUs": 270, "type": "service_state_changed",
                    "payload": {"serviceId": "BGV0001", "status": "running", "pathChanged": False},
                }]}
            if since_ts_us == 270 and decision_started.is_set():
                event_during_decision.set()
                return {"events": [{
                    "eventId": "during-decision", "tsUs": 271, "type": "service_state_changed",
                    "payload": {"serviceId": "BGV0001", "status": "running", "pathChanged": False},
                }]}
            return {"events": []}

        def topology(**_):
            snapshot_started.set()
            self.assertTrue(event_during_snapshot.wait(2))
            return original_topology

        test = self

        class BlockingBackend(RuleDecisionBackend):
            def run(self, work_order, runtime):
                decision_started.set()
                test.assertTrue(event_during_decision.wait(2))
                return super().run(work_order, runtime)

        client.poll_events.side_effect = poll
        client.get_topology.side_effect = topology
        runner = OnlineClosedLoopRunner(
            client, BlockingBackend(), config=OnlineRunnerConfig(max_ticks=3, poll_interval_sec=0.02),
        )
        with patch("b03_offline.online_adapter.EVENT_POLL_INTERVAL_SEC", 0.05):
            runner.run()
        self.assertEqual([cursor for cursor, _ in polls[:3]], [0, 100, 200])
        self.assertTrue(all(name == "b03-events" for _, name in polls))
        self.assertEqual(runner.tick_logs[0]["eventsCount"], 269)
        self.assertEqual(runner.since_ts_us, 271)
        self.assertIsNone(runner._event_thread)

    def test_mismatch_and_reject_cool_down_without_retrying_the_same_node_sequence(self) -> None:
        for result in ("mismatch", "rejected"):
            with self.subTest(result=result):
                client = self._multi_service_client()
                client.get_topology.return_value["nodes"].append({"nodeId": "N3", "nodeType": "ground"})
                for lid, start, end in (("L2", "N1", "N2"), ("L3", "N1", "N3"), ("L4", "N3", "N2")):
                    client.get_links.return_value.append({
                        "linkId": lid, "srcNodeId": start, "dstNodeId": end,
                        "params": {"bandwidthBps": 10},
                    })
                services = {s["serviceId"]: s for s in client.get_services.return_value}
                paths = {}

                def get_path(sid, **_):
                    return {"segments": [{"type": "link", "id": lid} for lid in paths.get(sid, ())]}

                client.get_service_detail.side_effect = lambda sid, **_: {
                    **services[sid], "path": get_path(sid),
                }
                client.get_service_path.side_effect = get_path
                client.next_request_id.side_effect = (f"req-{i}" for i in range(10))

                def submit(*, service_id, link_ids, **_):
                    if service_id == "TSV0002" and tuple(link_ids) == ("L1",):
                        return {"result": "accepted" if result == "mismatch" else "rejected"}
                    paths[service_id] = list(link_ids)
                    return {"result": "accepted"}

                client.set_service_path.side_effect = submit
                runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(
                    max_work_orders_per_tick=1, defer_cooldown_sec=10, enable_rx_trigger=True,
                    rx_check_interval_sec=1, congestion_relief=True,
                ))
                with patch("b03_offline.online_adapter.time.monotonic", return_value=0) as clock:
                    first = runner.run_once(tick_idx=1)
                    self.assertEqual(first["workOrders"][0]["serviceIds"], ["TSV0002"])
                    self.assertEqual(runner._rx_failed_paths["TSV0002"], {("L1",)})
                    self.assertEqual(runner._rx_failed_node_seqs["TSV0002"], {("N1", "N2")})
                    clock.return_value = 2
                    next_tick = runner.run_once(tick_idx=2)
                    self.assertEqual(next_tick["workOrders"][0]["serviceIds"], ["TSV0003"])
                    clock.return_value = 11
                    retry = runner.run_once(tick_idx=3)
                    self.assertEqual(retry["workOrders"][0]["serviceIds"], ["TSV0002"])
                    self.assertEqual(retry["submissions"][0]["linkIds"], ["L3", "L4"])


if __name__ == "__main__":
    unittest.main()
