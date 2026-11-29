"""QoS 合成复算、多重图并行链路、双向遍历与可读失败原因单元测试。"""

from __future__ import annotations

import math
import unittest
from pathlib import Path

from b03_offline.data_loader import (
    Link,
    LinkParams,
    Node,
    Position,
    QoSRequirement,
    Service,
    find_project_root,
    load_scenario,
)
from b03_offline.graph import NetworkGraph
from b03_offline.qos import evaluate_path


class TestQoSAndGraph(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.project_root = find_project_root(Path(__file__).resolve().parent)
        cls.scenario_dir = cls.project_root / "data/data/scenarios/sce20261010-conf02/sce01"
        cls.scenario = load_scenario(cls.scenario_dir, "scripts/script-01.json")
        cls.base_graph = NetworkGraph.from_scenario(cls.scenario)
        cls.tsv0001 = cls.scenario.services["TSV0001"]

    def test_parallel_links_preserved_as_distinct_edges(self) -> None:
        """GND001 与 GND007 之间存在 L00015(fiber) 与 L00016(satcom) 两条并行链路。"""
        parallels = self.base_graph.parallel_links("GND001", "GND007")
        link_ids = [link.link_id for link in parallels]
        self.assertEqual(link_ids, ["L00015", "L00016"])
        self.assertEqual([link.link_type for link in parallels], ["fiber", "satcom"])

        # 验证双向查询一致
        reverse_ids = [link.link_id for link in self.base_graph.parallel_links("GND007", "GND001")]
        self.assertEqual(reverse_ids, ["L00015", "L00016"])

    def test_bidirectional_traversal_and_candidate_benchmarks(self) -> None:
        """核对 TSV0001 候选 1/2/3 事件前复算基准（含反向遍历 L00029）。"""
        # 确认 L00029 在文件中为 UAV0007 -> GND002，候选路径需从 GND002 反向走到 UAV0007
        l29 = self.base_graph.links["L00029"]
        self.assertEqual((l29.src_node_id, l29.dst_node_id), ("UAV0007", "GND002"))

        # 候选 3 事件前
        c3_links = ["L00021", "L00005", "L00008", "L00003", "L00002", "L00029"]
        eval_c3 = evaluate_path(self.base_graph, self.tsv0001, c3_links)
        self.assertTrue(eval_c3.passed)
        assert eval_c3.metrics is not None
        self.assertEqual(
            eval_c3.node_ids,
            ("UAV0003", "GND005", "GND006", "GND004", "GND003", "GND002", "UAV0007"),
        )
        self.assertEqual(eval_c3.metrics.bandwidth_bps, 23_000_000)
        self.assertAlmostEqual(eval_c3.metrics.delay_ms, 29.7, places=6)
        self.assertAlmostEqual(eval_c3.metrics.jitter_ms, math.sqrt(275.64), places=6)
        self.assertAlmostEqual(eval_c3.metrics.packet_loss_rate, 0.007776, places=6)
        self.assertAlmostEqual(eval_c3.metrics.ber, 3.3e-5, places=10)

        # 候选 2（已知可行见证）
        c2_links = ["L00021", "L00007", "L00002", "L00029"]
        eval_c2 = evaluate_path(self.base_graph, self.tsv0001, c2_links)
        self.assertTrue(eval_c2.passed)
        assert eval_c2.metrics is not None
        self.assertEqual(eval_c2.metrics.bandwidth_bps, 23_000_000)
        self.assertAlmostEqual(eval_c2.metrics.delay_ms, 22.6, places=6)
        self.assertAlmostEqual(eval_c2.metrics.jitter_ms, 13.2178, places=4)
        self.assertAlmostEqual(eval_c2.metrics.packet_loss_rate, 0.003197, places=6)
        self.assertAlmostEqual(eval_c2.metrics.ber, 2.4e-5, places=10)

        # 候选 1
        c1_links = ["L00021", "L00005", "L00006", "L00001", "L00029"]
        eval_c1 = evaluate_path(self.base_graph, self.tsv0001, c1_links)
        self.assertTrue(eval_c1.passed)
        assert eval_c1.metrics is not None
        self.assertEqual(eval_c1.metrics.bandwidth_bps, 23_000_000)
        self.assertAlmostEqual(eval_c1.metrics.delay_ms, 17.0, places=6)
        self.assertAlmostEqual(eval_c1.metrics.jitter_ms, 10.6141, places=4)
        self.assertAlmostEqual(eval_c1.metrics.packet_loss_rate, 0.007181, places=6)
        self.assertAlmostEqual(eval_c1.metrics.ber, 3.7e-5, places=10)

    def test_structural_failure_reasons_are_readable(self) -> None:
        """缺链、断续、端点不符、环路、链路断开和节点离线均应给出清晰失败码。"""
        # 空路径
        res_empty = evaluate_path(self.base_graph, self.tsv0001, [])
        self.assertFalse(res_empty.passed)
        self.assertEqual([e.code for e in res_empty.structural_errors], ["EMPTY_PATH"])

        # 缺链
        res_missing = evaluate_path(self.base_graph, self.tsv0001, ["L00021", "L99999", "L00029"])
        self.assertFalse(res_missing.passed)
        self.assertEqual([e.code for e in res_missing.structural_errors], ["LINK_NOT_FOUND"])

        # 路径断续（L00021 到达 GND005，L00002 连接 GND002-GND003，不接 GND005）
        res_broken = evaluate_path(self.base_graph, self.tsv0001, ["L00021", "L00002", "L00029"])
        self.assertFalse(res_broken.passed)
        self.assertEqual([e.code for e in res_broken.structural_errors], ["PATH_DISCONTINUOUS"])

        # 端点不符（停在 GND002 而非 UAV0007）
        res_mismatch = evaluate_path(self.base_graph, self.tsv0001, ["L00021", "L00007", "L00002"])
        self.assertFalse(res_mismatch.passed)
        self.assertEqual([e.code for e in res_mismatch.structural_errors], ["ENDPOINT_MISMATCH"])

        # 环路（UAV0003 -> GND005 -> GND003 -> GND005 -> GND003 -> GND002 -> UAV0007）
        res_cycle = evaluate_path(
            self.base_graph,
            self.tsv0001,
            ["L00021", "L00007", "L00007", "L00007", "L00002", "L00029"],
        )
        self.assertFalse(res_cycle.passed)
        self.assertIn("PATH_CYCLE", [e.code for e in res_cycle.structural_errors])

        # 链路断开
        down_graph = self.base_graph.clone()
        down_graph.links["L00007"].status = "down"
        res_down = evaluate_path(down_graph, self.tsv0001, ["L00021", "L00007", "L00002", "L00029"])
        self.assertFalse(res_down.passed)
        self.assertIn("LINK_DOWN", [e.code for e in res_down.structural_errors])

        # 中间节点离线
        off_graph = self.base_graph.clone()
        off_graph.nodes["GND003"].status = "offline"
        res_off = evaluate_path(off_graph, self.tsv0001, ["L00021", "L00007", "L00002", "L00029"])
        self.assertFalse(res_off.passed)
        self.assertIn("NODE_OFFLINE", [e.code for e in res_off.structural_errors])

    def test_all_five_qos_violation_codes(self) -> None:
        """构造迷你拓扑验证五项 QoS 各自超限时都能产生对应错误码与可读原因。"""
        nodes = {
            "N1": Node("N1", "源", "uav", "10.0.0.1", "255.255.0.0", Position(0.0, 0.0)),
            "N2": Node("N2", "宿", "uav", "10.0.0.2", "255.255.0.0", Position(1000.0, 0.0)),
        }
        links = {
            "L1": Link(
                "L1",
                "microwave",
                "N1",
                "N2",
                LinkParams(
                    delay_ms=100.0,
                    jitter_ms=50.0,
                    bandwidth_bps=500_000,
                    ber=2e-4,
                    packet_loss_rate=0.05,
                ),
            )
        }
        mini_graph = NetworkGraph("mini", {"w": 1000.0, "h": 1000.0}, nodes, links)
        strict_service = Service(
            service_id="S1",
            category="test",
            service_type="data",
            src_node_id="N1",
            dst_node_id="N2",
            requirement=QoSRequirement(
                delay_ms=50.0,
                jitter_ms=10.0,
                bandwidth_bps=1_000_000,
                ber=1e-5,
                packet_loss_rate=0.01,
            ),
            priority=5,
        )
        res = evaluate_path(mini_graph, strict_service, ["L1"])
        self.assertTrue(res.structural_valid)
        self.assertFalse(res.qos_passed)
        self.assertFalse(res.passed)
        codes = {v.code for v in res.qos_violations}
        self.assertEqual(
            codes,
            {
                "BANDWIDTH_INSUFFICIENT",
                "DELAY_EXCEEDED",
                "JITTER_EXCEEDED",
                "PACKET_LOSS_EXCEEDED",
                "BER_EXCEEDED",
            },
        )
        self.assertEqual(len(res.failure_reasons()), 5)


if __name__ == "__main__":
    unittest.main()
