"""P1 动态时间轴回放测试：覆盖换路/保持、新增业务、节点下线、断链恢复、node_move 与 150 条脚本全量回放。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from b03_offline.data_loader import (
    Link,
    LinkParams,
    Node,
    Position,
    QoSRequirement,
    ScenarioData,
    ScriptEvent,
    Service,
    find_project_root,
    load_scenario,
)
from b03_offline.qos import evaluate_path
from b03_offline.replay import (
    ReplayConfig,
    TimelineReplayer,
    replay_all_offline_scripts,
    replay_script,
)


class TestP1TimelineReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.project_root = find_project_root(Path(__file__).resolve().parent)
        cls.sce01_dir = cls.project_root / "data/data/scenarios/sce20261010-conf02/sce01"
        scene = "simulator/data/scenarios/sce20261031-conf02/sce01"
        pack_names = ("仿真环境-参赛包-新版", "仿真环境-参赛包", "仿真环境-参赛包-旧")
        scene_dirs = [cls.project_root / "data" / pack / scene for pack in pack_names]
        cls.sim_sce01_dir = next((path for path in scene_dirs if path.is_dir()), scene_dirs[0])

    def test_script01_candidate3_reroutes_and_candidate2_stays_untouched(self) -> None:
        """对照实验：script-01 第 180 秒候选 3 触发换路，候选 2 保持原路不变。"""
        c3 = ("L00021", "L00005", "L00008", "L00003", "L00002", "L00029")
        c2 = ("L00021", "L00007", "L00002", "L00029")

        res_c3 = replay_script(
            self.sce01_dir,
            "scripts/script-01.json",
            ReplayConfig(
                service_ids=("TSV0001",),
                initial_paths={"TSV0001": c3},
                stop_at_time_sec=180,
            ),
        )
        self.assertTrue(res_c3["independentVerification"]["passed"])
        tick_180 = res_c3["ticks"][0]
        self.assertEqual(tick_180["timeSec"], 180)
        self.assertEqual(len(tick_180["decisions"]), 1)
        dec = tick_180["decisions"][0]
        self.assertEqual(dec["action"], "REROUTE")
        self.assertNotIn("L00003", dec["newPath"])
        self.assertTrue(any("BER_EXCEEDED" in r for r in dec["oldPathFailureReasons"]))

        # 对照：初始走候选 2，整条 script-01 期间均不受 L00003/L00005 劣化影响，保持原路
        res_c2 = replay_script(
            self.sce01_dir,
            "scripts/script-01.json",
            ReplayConfig(
                service_ids=("TSV0001",),
                initial_paths={"TSV0001": c2},
            ),
        )
        self.assertTrue(res_c2["independentVerification"]["passed"])
        self.assertEqual(res_c2["finalState"]["services"]["TSV0001"]["activePath"], list(c2))
        self.assertEqual(res_c2["decisionStats"].get("REROUTE", 0), 0)

    def test_script02_dynamic_service_add_tsv0011(self) -> None:
        """script-02 第 1560 秒新增视频业务 TSV0011（6.2 Mbps，优先级 7），应成功接入并通过独立复核。"""
        res = replay_script(
            self.sce01_dir,
            "scripts/script-02.json",
            ReplayConfig(categories=("test",)),
        )
        self.assertTrue(res["independentVerification"]["passed"])
        self.assertIn("TSV0011", res["finalState"]["services"])
        tsv11_final = res["finalState"]["services"]["TSV0011"]
        self.assertEqual(tsv11_final["status"], "ACTIVE")
        self.assertIsNotNone(tsv11_final["activePath"])

        tick_1560 = [t for t in res["ticks"] if t["timeSec"] == 1560][0]
        admit_decs = [d for d in tick_1560["decisions"] if d["serviceId"] == "TSV0011"]
        self.assertEqual(len(admit_decs), 1)
        self.assertEqual(admit_decs[0]["action"], "ADMIT")
        self.assertGreaterEqual(admit_decs[0]["newMetrics"]["bandwidthBps"], 6_200_000)

    def test_script03_endpoint_offline_and_node_move_boundary(self) -> None:
        """script-03 覆盖 node_move 边界标注、551s UAV0006 下线（TSV0007 不无效换路）及 815s 离线端点新业务。"""
        res = replay_script(
            self.sce01_dir,
            "scripts/script-03.json",
            ReplayConfig(categories=("test",)),
        )
        self.assertTrue(res["independentVerification"]["passed"])

        # 180s node_move 边界标记
        nm = res["nodeMoveBoundary"]
        self.assertTrue(nm["nodeMoveOccurred"])
        self.assertEqual(nm["firstNodeMoveTimeSec"], 180)

        # 551s UAV0006 下线 -> TSV0007（UAV0001->UAV0006）标记为 DEFER_ENDPOINT_OFFLINE
        tick_551 = [t for t in res["ticks"] if t["timeSec"] == 551][0]
        tsv07_decs = [d for d in tick_551["decisions"] if d["serviceId"] == "TSV0007"]
        self.assertEqual(len(tsv07_decs), 1)
        self.assertEqual(tsv07_decs[0]["action"], "DEFER_ENDPOINT_OFFLINE")
        self.assertIsNone(tsv07_decs[0]["newPath"])

        # 815s 新增 TSV0011（src=UAV0006 已离线）-> ADMIT_DEFER_ENDPOINT_OFFLINE
        tick_815 = [t for t in res["ticks"] if t["timeSec"] == 815][0]
        tsv11_decs = [d for d in tick_815["decisions"] if d["serviceId"] == "TSV0011"]
        self.assertEqual(len(tsv11_decs), 1)
        self.assertEqual(tsv11_decs[0]["action"], "ADMIT_DEFER_ENDPOINT_OFFLINE")

    def test_script08_same_second_link_recovery_reads_updated_params(self) -> None:
        """script-08：L00009 在 899s 断开，1560s 同秒恢复 up 并更新为 11 Mbps；先全量应用再决策。"""
        scenario = load_scenario(self.sce01_dir, "scripts/script-08.json")
        replayer = TimelineReplayer(scenario, ReplayConfig(categories=("test",), stop_at_time_sec=899))
        res_899 = replayer.run()
        self.assertTrue(res_899["independentVerification"]["passed"])
        self.assertEqual(replayer.graph.links["L00009"].status, "down")
        for sid, path in replayer.active_paths.items():
            if path is not None:
                self.assertNotIn("L00009", path, msg=f"899s 断链后业务 {sid} 仍使用 L00009")

        # 完整回放到 1560s 结束
        replayer_full = TimelineReplayer(scenario, ReplayConfig(categories=("test",)))
        res_full = replayer_full.run()
        self.assertTrue(res_full["independentVerification"]["passed"])
        l9 = replayer_full.graph.links["L00009"]
        self.assertEqual(l9.status, "up")
        self.assertEqual(l9.params.bandwidth_bps, 11_000_000)
        self.assertAlmostEqual(l9.params.delay_ms, 6.5, places=6)
        self.assertAlmostEqual(l9.params.ber, 2e-5, places=10)

        # 核对 1560s 批次确实合并了 6 条同秒事件
        tick_1560 = [t for t in res_full["ticks"] if t["timeSec"] == 1560][0]
        self.assertEqual(len(tick_1560["eventsApplied"]), 6)

    def test_deferred_service_recovers_after_link_up(self) -> None:
        """合成最小拓扑：唯一通道断开后业务暂缓，链路恢复 up 后自动 RECOVER 恢复通路。"""
        nodes = {
            "U1": Node("U1", "源", "uav", "10.0.0.1", "255.255.0.0", Position(0.0, 0.0)),
            "G1": Node("G1", "中继", "ground", "10.0.0.2", "255.255.0.0", Position(1000.0, 0.0)),
            "U2": Node("U2", "宿", "uav", "10.0.0.3", "255.255.0.0", Position(2000.0, 0.0)),
        }
        links = {
            "L1": Link("L1", "5g", "U1", "G1", LinkParams(5.0, 2.0, 20_000_000, 1e-6, 0.001)),
            "L2": Link("L2", "5g", "G1", "U2", LinkParams(5.0, 2.0, 20_000_000, 1e-6, 0.001)),
        }
        svc = Service(
            service_id="S1",
            category="test",
            service_type="data",
            src_node_id="U1",
            dst_node_id="U2",
            requirement=QoSRequirement(100.0, 20.0, 1_000_000, 1e-4, 0.02),
            priority=5,
        )
        events = [
            ScriptEvent(0, 100, "link_state", {"linkId": "L2", "state": "down"}),
            ScriptEvent(1, 200, "link_state", {"linkId": "L2", "state": "up"}),
        ]
        # 借用真实文件作为占位路径供 SHA-256 校验
        scenario = ScenarioData(
            scenario_id="mini_recover",
            area={"w": 3000.0, "h": 3000.0},
            nodes=nodes,
            links=links,
            services={"S1": svc},
            events=events,
            topology_path=self.sce01_dir / "net-topo.json",
            service_path=self.sce01_dir / "bg-service.json",
            script_path=self.sce01_dir / "scripts/script-01.json",
        )
        replayer = TimelineReplayer(scenario, ReplayConfig(categories=("test",)))
        res = replayer.run()
        self.assertTrue(res["independentVerification"]["passed"])
        self.assertEqual(res["ticks"][0]["decisions"][0]["action"], "DEFER_NO_PATH")
        self.assertEqual(res["ticks"][1]["decisions"][0]["action"], "RECOVER")
        self.assertEqual(res["finalState"]["services"]["S1"]["status"], "ACTIVE")
        self.assertEqual(res["finalState"]["services"]["S1"]["activePath"], ["L1", "L2"])

    def test_simulator_pack_stop_event_supported(self) -> None:
        """参赛包脚本含第 1800 秒 stop 事件，应正常回放并标记 stoppedByEvent。"""
        res = replay_script(
            self.sim_sce01_dir,
            "scripts/script-01.json",
            ReplayConfig(categories=("test",), include_tick_traces=False),
        )
        self.assertTrue(res["independentVerification"]["passed"])
        self.assertTrue(res["eventStats"]["stoppedByEvent"])
        self.assertEqual(res["eventStats"]["stopEventTimeSec"], 1800)

    def test_batch_replay_all_150_offline_scripts(self) -> None:
        """全量烟雾测试：独立数据集 15 场景 × 10 脚本 = 150 条脚本全部回放并通过独立复核。"""
        summary = replay_all_offline_scripts(self.project_root, categories=("test",))
        self.assertEqual(summary["totalScripts"], 150)
        self.assertEqual(summary["scriptsPassedVerification"], 150)
        self.assertTrue(summary["allPassed"], msg=f"存在失败脚本: {summary['failedScripts']}")
        self.assertEqual(summary["totalEventsApplied"], 2316)
        self.assertEqual(summary["failedScripts"], [])

    def test_cli_replay_script_subprocess(self) -> None:
        """命令行验证 replay-script 子命令正常退出并输出合法 JSON。"""
        offline_dir = self.project_root / "offline"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(offline_dir)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "b03_offline",
                "replay-script",
                "--scenario",
                "data/data/scenarios/sce20261010-conf02/sce01",
                "--script",
                "scripts/script-08.json",
                "--categories",
                "test",
                "--summary-only",
            ],
            cwd=str(offline_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"CLI 失败: {proc.stderr}")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["independentVerification"]["verdict"], "PASS")
        self.assertEqual(payload["eventStats"]["totalEventsApplied"], 15)


if __name__ == "__main__":
    unittest.main()
