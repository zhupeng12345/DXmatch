"""P0 真实 TSV0001 单业务闭环与独立验收测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from b03_offline.cli import execute_case
from b03_offline.data_loader import (
    find_project_root,
    load_case_spec,
    load_scenario,
    resolve_case_path,
)
from b03_offline.graph import NetworkGraph
from b03_offline.path_search import (
    SEARCH_STATUS_FOUND,
    SEARCH_STATUS_LIMITED,
    SEARCH_STATUS_NO_PATH,
    search_feasible_paths,
)
from b03_offline.qos import evaluate_path
from b03_offline.verifier import compute_source_hashes


class TestTSV0001ClosedLoop(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.project_root = find_project_root(Path(__file__).resolve().parent)
        cls.case_path = resolve_case_path("tsv0001-link-degrade", cls.project_root)
        cls.case_spec = load_case_spec(cls.case_path)
        cls.scenario_dir = (cls.project_root / cls.case_spec.scenario_dir).resolve()
        cls.scenario = load_scenario(cls.scenario_dir, cls.case_spec.script_file)

    def test_event_updates_only_in_memory_and_causes_ber_violation(self) -> None:
        """第 180 秒事件只更新内存副本 L00003，原图与原始 JSON 不变，候选 3 误码升至约 1.01e-4。"""
        hashes_before = compute_source_hashes(
            self.scenario.topology_path,
            self.scenario.service_path,
            self.scenario.script_path,
        )
        base_graph = NetworkGraph.from_scenario(self.scenario)
        post_graph = base_graph.clone()
        event = self.scenario.events[0]
        self.assertEqual(event.time, 180)
        self.assertEqual(event.event_type, "link_param_change")
        self.assertEqual(event.attrs["linkId"], "L00003")

        post_graph.apply_link_param_change(event)

        # 确认原始图内存副本未被污染
        self.assertEqual(base_graph.links["L00003"].params.ber, 2e-6)
        self.assertEqual(base_graph.links["L00003"].params.bandwidth_bps, 30_000_000)
        # 确认新图副本已更新
        self.assertEqual(post_graph.links["L00003"].params.ber, 7e-5)
        self.assertEqual(post_graph.links["L00003"].params.bandwidth_bps, 19_000_000)

        service = self.scenario.services["TSV0001"]
        pre_eval = evaluate_path(base_graph, service, self.case_spec.initial_path_link_ids)
        post_eval = evaluate_path(post_graph, service, self.case_spec.initial_path_link_ids)

        self.assertTrue(pre_eval.passed)
        self.assertFalse(post_eval.passed)
        self.assertTrue(post_eval.structural_valid)
        assert post_eval.metrics is not None
        self.assertEqual(post_eval.metrics.bandwidth_bps, 19_000_000)
        self.assertAlmostEqual(post_eval.metrics.delay_ms, 34.6, places=6)
        self.assertAlmostEqual(post_eval.metrics.jitter_ms, 26.3513, places=4)
        self.assertAlmostEqual(post_eval.metrics.packet_loss_rate, 0.010060, places=6)
        self.assertAlmostEqual(post_eval.metrics.ber, 1.01e-4, places=10)
        self.assertEqual([v.code for v in post_eval.qos_violations], ["BER_EXCEEDED"])

        # 若初始路径为候选 2，同一事件下无需换路
        c2_post = evaluate_path(post_graph, service, ["L00021", "L00007", "L00002", "L00029"])
        self.assertTrue(c2_post.passed)

        # 确认原始 JSON 文件未被改动
        hashes_after = compute_source_hashes(
            self.scenario.topology_path,
            self.scenario.service_path,
            self.scenario.script_path,
        )
        self.assertEqual(hashes_before, hashes_after)

    def test_search_never_reads_service_paths_json(self) -> None:
        """独立拓扑搜索严禁读取 service-paths.json，且能找到可行替代路径。"""
        post_graph = NetworkGraph.from_scenario(self.scenario)
        post_graph.apply_link_param_change(self.scenario.events[0])
        service = self.scenario.services["TSV0001"]

        real_open = Path.open

        def guarded_open(path_self: Path, *args, **kwargs):
            if path_self.name == "service-paths.json":
                raise AssertionError("禁止在路径搜索中读取 service-paths.json")
            return real_open(path_self, *args, **kwargs)

        with mock.patch.object(Path, "open", guarded_open):
            search_res = search_feasible_paths(post_graph, service, max_candidates=3, max_expansions=5000)

        self.assertEqual(search_res.status, SEARCH_STATUS_FOUND)
        self.assertFalse(search_res.used_reference_paths_file)
        self.assertGreaterEqual(len(search_res.candidates), 1)
        # 独立复核每条搜索结果（不强制指定候选 2）
        for cand in search_res.candidates:
            recheck = evaluate_path(post_graph, service, cand.evaluation.link_ids)
            self.assertTrue(recheck.passed, msg=f"候选路径未通过独立复核: {recheck.failure_reasons()}")
            self.assertNotIn("L00003", cand.evaluation.link_ids)

    def test_search_limited_not_misreported_as_no_path(self) -> None:
        """搜索预算耗尽时必须输出 SEARCH_LIMITED，不得误判为无解。"""
        post_graph = NetworkGraph.from_scenario(self.scenario)
        post_graph.apply_link_param_change(self.scenario.events[0])
        service = self.scenario.services["TSV0001"]

        limited_res = search_feasible_paths(post_graph, service, max_candidates=3, max_expansions=2)
        self.assertEqual(limited_res.status, SEARCH_STATUS_LIMITED)
        self.assertTrue(limited_res.budget_exhausted)
        self.assertEqual(len(limited_res.candidates), 0)
        self.assertIsNotNone(limited_res.failure_reason)
        assert limited_res.failure_reason is not None
        self.assertIn("SEARCH_LIMITED", limited_res.failure_reason)

    def test_genuine_no_path_when_access_link_down(self) -> None:
        """当 UAV0003 唯一接入链路 L00021 断开时，应明确返回 NO_PATH 与断开原因。"""
        broken_graph = NetworkGraph.from_scenario(self.scenario)
        broken_graph.links["L00021"].status = "down"
        service = self.scenario.services["TSV0001"]

        res = search_feasible_paths(broken_graph, service, max_candidates=3, max_expansions=5000)
        self.assertEqual(res.status, SEARCH_STATUS_NO_PATH)
        self.assertFalse(res.budget_exhausted)
        assert res.failure_reason is not None
        self.assertIn("TOPOLOGY_DISCONNECTED", res.failure_reason)

    def test_execute_case_and_cli_end_to_end(self) -> None:
        """端到端运行 CLI 命令，校验退出码、必需输出字段与独立验收结论。"""
        result = execute_case(self.case_spec, self.project_root)
        self.assertEqual(result["caseId"], "tsv0001-link-degrade")
        self.assertEqual(result["eventTimeSec"], 180)
        self.assertEqual(result["modifiedLinkId"], "L00003")
        self.assertEqual(result["affectedService"]["serviceId"], "TSV0001")
        self.assertTrue(result["oldPathPreEvent"]["passed"])
        self.assertFalse(result["oldPathPostEvent"]["passed"])
        self.assertEqual(result["searchStatus"], SEARCH_STATUS_FOUND)
        self.assertTrue(result["independentVerification"]["passed"])
        self.assertTrue(result["independentVerification"]["sourceFilesUnchanged"])
        self.assertIn("单业务配置参数复算", result["scopeNotice"])

        # 通过命令行子进程复现交接文档指定命令
        offline_dir = self.project_root / "offline"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(offline_dir)
        proc = subprocess.run(
            [sys.executable, "-m", "b03_offline", "run-case", "--case", "tsv0001-link-degrade"],
            cwd=str(offline_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"CLI 失败: stderr={proc.stderr}")
        cli_json = json.loads(proc.stdout)
        required_keys = {
            "caseId",
            "scenario",
            "script",
            "eventTimeSec",
            "modifiedLinkId",
            "affectedService",
            "initialPath",
            "oldPathPreEvent",
            "oldPathPostEvent",
            "violatedMetrics",
            "alternativeCandidatePaths",
            "independentVerification",
            "searchStatus",
            "scopeNotice",
        }
        self.assertTrue(required_keys.issubset(cli_json.keys()))
        self.assertEqual(cli_json["independentVerification"]["verdict"], "PASS")
        self.assertGreaterEqual(len(cli_json["alternativeCandidatePaths"]), 1)


if __name__ == "__main__":
    unittest.main()
