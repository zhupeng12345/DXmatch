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
    MockLLMBackend,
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


if __name__ == "__main__":
    unittest.main()
