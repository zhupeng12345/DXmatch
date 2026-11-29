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

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if not self._check_auth_and_record(path):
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
                self._send_envelope(
                    0,
                    "ok",
                    {
                        "services": [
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
                    },
                )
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


if __name__ == "__main__":
    unittest.main()
