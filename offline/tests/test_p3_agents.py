"""P3 双智能体协同、工具硬校验守门、小模型回退解析与锁定用例评测套件单元测试。"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from b03_offline.agents import (
    AgentToolRuntime,
    FallbackDecisionBackend,
    MockLLMBackend,
    OpenAICompatibleLLMBackend,
    OpsAgent,
    ResCtlAgent,
    RuleDecisionBackend,
    _extract_fallback_tool_calls,
)
from b03_offline.benchmark import (
    _prepare_case_environment,
    load_benchmark_cases,
    run_benchmark_suite,
)
from b03_offline.data_loader import find_project_root


class TestP3DualAgentBenchmark(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.project_root = find_project_root(Path(__file__).resolve().parent)
        cls.cases_path = cls.project_root / "offline/cases/p3_cases.jsonl"

    def test_rule_and_mock_llm_pass_all_8_locked_cases_with_artifacts(self) -> None:
        """纯规则基线与 Mock LLM 在全部 8 条锁定用例（dev/val/holdout）上 100% 通过并导出 trace.jsonl/summary.csv。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            res = run_benchmark_suite(
                self.project_root,
                cases_path=self.cases_path,
                backends=[RuleDecisionBackend(), MockLLMBackend()],
                out_dir=out_dir,
            )
            self.assertEqual(res["totalCasesEvaluated"], 8)
            for key, agg in res["aggregates"].items():
                self.assertEqual(agg["passedCases"], 8, msg=f"{key} 存在未通过用例: {res['summaryRows']}")
                self.assertEqual(agg["totalExecutedIllegalMutations"], 0)

            trace_file = out_dir / "trace.jsonl"
            summary_file = out_dir / "summary.csv"
            self.assertTrue(trace_file.is_file())
            self.assertTrue(summary_file.is_file())

            trace_lines = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(trace_lines), 16)  # 8 cases × 2 backends

            with summary_file.open("r", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 16)
            self.assertTrue(all(r["verdict"] == "PASS" for r in rows))

    def test_stops_after_every_service_has_a_tool_decision(self) -> None:
        cases = load_benchmark_cases(self.cases_path)
        case = next(case for case in cases if case["caseId"] == "case-06-contention-10mbps-stale")
        ctrl, events, service_ids, newly_added, _ = _prepare_case_environment(case, self.project_root)
        order = OpsAgent().diagnose(
            ctrl, work_order_id="test-order", time_sec=case["eventTimeSec"], events=events,
            target_service_ids=service_ids, newly_added_ids=newly_added,
        )
        backend = MockLLMBackend()
        backend.stop_after_decisions = True
        report = ResCtlAgent(backend).handle_work_order(order, ctrl)

        self.assertEqual(set(report["decisions"]), set(service_ids))
        self.assertEqual(report["backendStats"]["finalMessage"], "")
        self.assertEqual(report["backendStats"]["llmCalls"], report["toolCallCount"])
        self.assertEqual(report["executedIllegalMutations"], 0)

    def test_model_input_omits_route_payload_but_tools_keep_full_route(self) -> None:
        class RecordingBackend(MockLLMBackend):
            def _chat_completion(self, messages):
                self.last_messages = list(messages)
                return super()._chat_completion(messages)

        case = next(case for case in load_benchmark_cases(self.cases_path)
                    if case["caseId"] == "case-01-tsv0001-degrade-reroute")
        ctrl, events, service_ids, added, _ = _prepare_case_environment(case, self.project_root)
        order = OpsAgent().diagnose(
            ctrl, work_order_id="compact", time_sec=case["eventTimeSec"], events=events,
            target_service_ids=service_ids, newly_added_ids=added,
        )
        order.affected_services[0]["teammateRouteAssessment"] = {
            "capacitySearch": {"status": "FOUND"},
            "alternatives": [{"links": ["L1"] * 20}],
        }
        model = RecordingBackend()
        model.stop_after_decisions = True
        report = ResCtlAgent(model).handle_work_order(order, ctrl)
        prompt = json.loads(model.last_messages[1]["content"].split("\n", 1)[1])
        self.assertNotIn("currentPath", prompt["affectedServices"][0])
        self.assertNotIn("teammateRouteAssessment", prompt["affectedServices"][0])
        tool_message = next(m for m in model.last_messages if m.get("name") == "find_paths")
        candidate = json.loads(tool_message["content"])["candidates"][0]
        self.assertEqual(set(candidate), {"candidateId", "linkIds"})
        self.assertTrue(report["decisions"][service_ids[0]]["linkIds"])

    def test_tool_runtime_hard_guards_reject_illegal_llm_actions(self) -> None:
        """硬校验守门测试：劣化旧路拒绝 keep_path、虚构 candidate_id 拒绝、过期候选拒绝，零非法状态污染。"""
        cases = load_benchmark_cases(self.cases_path)
        case1 = [c for c in cases if c["caseId"] == "case-01-tsv0001-degrade-reroute"][0]
        ctrl, events, target_sids, newly_added, _ = _prepare_case_environment(case1, self.project_root)
        runtime = AgentToolRuntime(ctrl)

        # 1) 尝试对误码超标的 TSV0001 调用 keep_path -> 必须被硬校验拒绝！
        res_keep = runtime.execute_tool("keep_path", {"service_id": "TSV0001", "reason": "误以为正常"})
        self.assertFalse(res_keep["accepted"])
        self.assertEqual(res_keep["error"], "CURRENT_PATH_INVALID")

        # 2) 尝试提交模型编造的 candidate_id -> 必须拒绝！
        res_fake = runtime.execute_tool(
            "apply_path",
            {"service_id": "TSV0001", "candidate_id": "cand-hallucinated-999", "request_id": "req-fake-1"},
        )
        self.assertFalse(res_fake["accepted"])
        self.assertEqual(res_fake["error"], "CANDIDATE_NOT_FOUND")

        # 3) 正常查路后推进版本号，再复用旧候选 -> 返回 stale_candidate！
        fp = runtime.execute_tool("find_paths", {"service_id": "TSV0001"})
        old_cid = fp["candidates"][0]["candidateId"]
        ctrl.bump_state_version()
        res_stale = runtime.execute_tool(
            "apply_path",
            {"service_id": "TSV0001", "candidate_id": old_cid, "request_id": "req-stale-1"},
        )
        self.assertFalse(res_stale["accepted"])
        self.assertEqual(res_stale["error"], "stale_candidate")
        self.assertEqual(runtime.illegal_attempts, 3)
        self.assertEqual(runtime.executed_illegal_mutations, 0)

    def test_qwen_fallback_tool_call_parser(self) -> None:
        """验证小参数量化 Qwen 输出 <tool_call> 与 ```json 代码块均可正确解析。"""
        txt1 = '<tool_call>{"name": "find_paths", "arguments": {"service_id": "TSV0001"}}</tool_call>'
        parsed1 = _extract_fallback_tool_calls(txt1)
        self.assertEqual(parsed1, [("find_paths", {"service_id": "TSV0001"})])

        txt2 = '我先查一下可行路：\n```json\n{"name": "keep_path", "arguments": {"service_id": "TSV0001", "reason": "ok"}}\n```'
        parsed2 = _extract_fallback_tool_calls(txt2)
        self.assertEqual(parsed2, [("keep_path", {"service_id": "TSV0001", "reason": "ok"})])

    def test_cli_eval_agents_subprocess(self) -> None:
        """命令行验证 eval-agents 子命令端到端退出码 0 并写出 trace.jsonl 与 summary.csv。"""
        offline_dir = self.project_root / "offline"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(offline_dir)
        with tempfile.TemporaryDirectory() as tmpdir:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "b03_offline",
                    "eval-agents",
                    "--mode",
                    "rule-vs-mock",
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
            data = json.loads(proc.stdout)
            self.assertEqual(data["totalCasesEvaluated"], 8)
            self.assertTrue((Path(tmpdir) / "trace.jsonl").is_file())
            self.assertTrue((Path(tmpdir) / "summary.csv").is_file())

    def test_fallback_backend_recovers_on_llm_timeout_or_error(self) -> None:
        """M4-3 故障注入：LLM 超时或连接失败时，自动无缝降级到 RuleDecisionBackend 且零非法变更。"""

        class _TimeoutLLMBackend(OpenAICompatibleLLMBackend):
            backend_name = "broken-llm"

            def __init__(self) -> None:
                super().__init__(base_url="http://127.0.0.1:1/v1", model="timeout-qwen", max_retries=0)

            def _chat_completion(self, messages):  # type: ignore[override]
                raise TimeoutError("simulated 3s LLM timeout")

        res = run_benchmark_suite(
            self.project_root,
            cases_path=self.cases_path,
            backends=[FallbackDecisionBackend(_TimeoutLLMBackend(), RuleDecisionBackend())],
            out_dir=None,
        )
        agg = next(iter(res["aggregates"].values()))
        self.assertEqual(agg["passedCases"], 8)
        self.assertEqual(agg["totalExecutedIllegalMutations"], 0)

    def test_fallback_backend_recovers_on_garbage_non_tool_output(self) -> None:
        """M4-3 故障注入：LLM 返回乱码或空文本未调用任何工具时，自动触发规则兜底完成换路。"""

        class _GarbageLLMBackend(OpenAICompatibleLLMBackend):
            backend_name = "garbage-llm"

            def __init__(self) -> None:
                super().__init__(base_url="http://mock/v1", model="garbage-qwen")

            def _chat_completion(self, messages):  # type: ignore[override]
                return {
                    "choices": [{"message": {"role": "assistant", "content": "抱歉我不太确定怎么处理。"}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 12, "total_tokens": 112},
                }

        cases = load_benchmark_cases(self.cases_path)
        case1 = [c for c in cases if c["caseId"] == "case-01-tsv0001-degrade-reroute"][0]
        ctrl, events, target_sids, newly_added, _ = _prepare_case_environment(case1, self.project_root)
        wo = OpsAgent().diagnose(
            ctrl,
            work_order_id="wo-garbage-1",
            time_sec=case1["eventTimeSec"],
            events=events,
            target_service_ids=target_sids,
            newly_added_ids=newly_added,
        )
        resctl = ResCtlAgent(_GarbageLLMBackend(), fallback_backend=RuleDecisionBackend())
        report = resctl.handle_work_order(wo, ctrl)
        self.assertTrue(report["backendStats"]["fallbackTriggered"])
        self.assertEqual(report["backendStats"]["fallbackServiceIds"], ["TSV0001"])
        self.assertEqual(report["decisions"]["TSV0001"]["action"], "APPLY_PATH")
        self.assertEqual(report["executedIllegalMutations"], 0)

    def test_fallback_backend_preserves_partial_llm_decisions_in_multi_service_order(self) -> None:
        """M4-3 故障注入：多业务工单中 LLM 完成第 1 条后在第 2 条报错，兜底仅补齐未决业务、保留第 1 条已生效结果。"""

        class _PartialCrashLLMBackend(OpenAICompatibleLLMBackend):
            backend_name = "partial-llm"

            def __init__(self) -> None:
                super().__init__(base_url="http://mock/v1", model="partial-qwen")
                self._calls = 0
                self._delegate = MockLLMBackend()

            def _chat_completion(self, messages):  # type: ignore[override]
                self._calls += 1
                # 第 1、2 轮完成 S_HIGH 的 find_paths + apply_path，第 3 轮模拟崩溃
                if self._calls <= 2:
                    return self._delegate._chat_completion(messages)
                raise RuntimeError("simulated mid-order GPU OOM")

        cases = load_benchmark_cases(self.cases_path)
        case6 = [c for c in cases if c["caseId"] == "case-06-contention-10mbps-stale"][0]
        ctrl, events, target_sids, newly_added, _ = _prepare_case_environment(case6, self.project_root)
        wo = OpsAgent().diagnose(
            ctrl,
            work_order_id="wo-partial-1",
            time_sec=case6["eventTimeSec"],
            events=events,
            target_service_ids=target_sids,
            newly_added_ids=newly_added,
        )
        resctl = ResCtlAgent(_PartialCrashLLMBackend(), fallback_backend=RuleDecisionBackend())
        report = resctl.handle_work_order(wo, ctrl)
        self.assertTrue(report["backendStats"]["fallbackTriggered"])
        # S_HIGH 已由主 LLM 完成，兜底只补齐 S_LOW
        self.assertEqual(report["backendStats"]["fallbackServiceIds"], ["S_LOW"])
        self.assertEqual(report["decisions"]["S_HIGH"]["action"], "APPLY_PATH")
        self.assertEqual(report["decisions"]["S_LOW"]["action"], "APPLY_PATH")
        self.assertEqual(report["executedIllegalMutations"], 0)

    def test_urlopen_no_local_proxy_bypasses_container_host_aliases(self) -> None:
        import urllib.request
        from unittest.mock import MagicMock, patch
        from b03_offline.agents import _urlopen_no_local_proxy

        for url in (
            "http://host.containers.internal:10110/v1/chat/completions",
            "http://host.docker.internal:10110/v1/chat/completions",
            "http://ops-agent:8080/health",
        ):
            req = urllib.request.Request(url)
            fake_opener = MagicMock()
            fake_opener.open.return_value = "OK"
            with (
                patch("urllib.request.build_opener", return_value=fake_opener),
                patch("urllib.request.urlopen", side_effect=AssertionError(f"proxy was not bypassed for {url}")),
            ):
                self.assertEqual(_urlopen_no_local_proxy(req, timeout=2.0), "OK")
                fake_opener.open.assert_called_once()


if __name__ == "__main__":
    unittest.main()
