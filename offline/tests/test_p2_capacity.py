"""P2 多业务共享链路带宽预留账本、优先级争抢、版本过期拒绝与真实全业务场景测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from unittest.mock import patch
from pathlib import Path

from b03_offline.capacity import (
    CAPACITY_MODE_DIRECTIONAL,
    CAPACITY_MODE_UNDIRECTED,
    PRIORITY_POLICY_ONLY,
    PRIORITY_POLICY_TEST_FIRST,
    CapacityController,
    CapacityLedger,
)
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
)
from b03_offline.graph import NetworkGraph
from b03_offline.path_search import search_feasible_paths
from b03_offline.replay import (
    ReplayConfig,
    TimelineReplayer,
    replay_all_offline_scripts,
    replay_script,
)


def _mini_nodes() -> dict[str, Node]:
    return {
        "U1": Node("U1", "源", "uav", "10.0.0.1", "255.255.0.0", Position(0.0, 0.0)),
        "G1": Node("G1", "中继1", "ground", "10.0.1.1", "255.255.0.0", Position(1000.0, 0.0)),
        "G2": Node("G2", "中继2", "ground", "10.0.1.2", "255.255.0.0", Position(2000.0, 0.0)),
        "G3": Node("G3", "备用中继", "ground", "10.0.1.3", "255.255.0.0", Position(1500.0, 1000.0)),
        "U2": Node("U2", "宿", "uav", "10.0.0.2", "255.255.0.0", Position(3000.0, 0.0)),
    }


def _make_service(
    sid: str,
    src: str,
    dst: str,
    bw_bps: int,
    priority: int,
    *,
    category: str = "test",
) -> Service:
    return Service(
        service_id=sid,
        category=category,
        service_type="data",
        src_node_id=src,
        dst_node_id=dst,
        requirement=QoSRequirement(
            delay_ms=200.0,
            jitter_ms=50.0,
            bandwidth_bps=bw_bps,
            ber=1e-3,
            packet_loss_rate=0.05,
        ),
        priority=priority,
    )


class TestP2CapacityLedgerAndContention(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.project_root = find_project_root(Path(__file__).resolve().parent)
        cls.sce01_dir = cls.project_root / "data/data/scenarios/sce20261010-conf02/sce01"

    def test_contention_10mbps_and_stale_candidate_rejection(self) -> None:
        """离线执行方案核心用例：10 Mbps 共享链路，两业务各需 6 Mbps，高优先行、过期候选拒绝、低优分流或暂缓。"""
        nodes = _mini_nodes()
        links = {
            "L_IN": Link("L_IN", "5g", "U1", "G1", LinkParams(2.0, 1.0, 20_000_000, 1e-6, 0.001)),
            "L_SHARED": Link("L_SHARED", "5g", "G1", "G2", LinkParams(2.0, 1.0, 10_000_000, 1e-6, 0.001)),
            "L_ALT1": Link("L_ALT1", "5g", "G1", "G3", LinkParams(10.0, 1.0, 8_000_000, 1e-6, 0.001)),
            "L_ALT2": Link("L_ALT2", "5g", "G3", "G2", LinkParams(10.0, 1.0, 8_000_000, 1e-6, 0.001)),
            "L_OUT": Link("L_OUT", "5g", "G2", "U2", LinkParams(2.0, 1.0, 20_000_000, 1e-6, 0.001)),
        }
        graph = NetworkGraph("contention", {"w": 4000.0, "h": 4000.0}, nodes, links)
        services = {
            "S_HIGH": _make_service("S_HIGH", "U1", "U2", 6_000_000, priority=7),
            "S_LOW": _make_service("S_LOW", "U1", "U2", 6_000_000, priority=2),
        }
        ctrl = CapacityController(graph, services, capacity_mode=CAPACITY_MODE_UNDIRECTED)

        # 1) 版本 1 时两条业务分别查路，第一候选均走更快的 L_SHARED
        fp_high = ctrl.find_paths("S_HIGH")
        fp_low_v1 = ctrl.find_paths("S_LOW")
        self.assertEqual(fp_high["stateVersion"], 1)
        self.assertIn("L_SHARED", fp_high["candidates"][0]["linkIds"])
        self.assertIn("L_SHARED", fp_low_v1["candidates"][0]["linkIds"])

        # 2) 高优先级业务先提交 -> 成功并推进 stateVersion=2
        rec_high = ctrl.apply_path("S_HIGH", fp_high["candidates"][0]["candidateId"], "req-high-001")
        self.assertTrue(rec_high["accepted"])
        self.assertEqual(rec_high["newStateVersion"], 2)

        # 同 requestId 幂等重放不重复扣减带宽
        rec_high_dup = ctrl.apply_path("S_HIGH", fp_high["candidates"][0]["candidateId"], "req-high-001")
        self.assertTrue(rec_high_dup["accepted"])
        self.assertTrue(rec_high_dup.get("idempotentReplay"))
        self.assertEqual(ctrl.ledger.available_bandwidth(graph, "L_SHARED", "G1", "G2"), 4_000_000)

        # 3) 低优业务复用旧版本候选 -> 返回 stale_candidate，状态无误改
        rec_stale = ctrl.apply_path("S_LOW", fp_low_v1["candidates"][0]["candidateId"], "req-low-stale")
        self.assertFalse(rec_stale["accepted"])
        self.assertEqual(rec_stale["error"], "stale_candidate")
        self.assertIsNone(ctrl.active_paths["S_LOW"])

        # 4) 低优业务在版本 2 重新查路 -> 自动分流绕开仅剩 4 Mbps 的 L_SHARED，走备用路 L_ALT1/L_ALT2
        fp_low_v2 = ctrl.find_paths("S_LOW")
        self.assertEqual(fp_low_v2["searchStatus"], "FOUND")
        self.assertNotIn("L_SHARED", fp_low_v2["candidates"][0]["linkIds"])
        self.assertIn("L_ALT1", fp_low_v2["candidates"][0]["linkIds"])

        rec_low = ctrl.apply_path("S_LOW", fp_low_v2["candidates"][0]["candidateId"], "req-low-002")
        self.assertTrue(rec_low["accepted"])
        cap_check = ctrl.ledger.independent_verify(graph, services, ctrl.active_paths, ctrl.active_nodes)
        self.assertTrue(cap_check["passed"])

    def test_atomic_switch_shared_link_counted_once_and_rollback_on_failure(self) -> None:
        """换路时新旧路径共用接入链路只记一次；若新路剩余容量不足则原子回滚保留旧预留。"""
        nodes = _mini_nodes()
        links = {
            "L_ACCESS": Link("L_ACCESS", "5g", "U1", "G1", LinkParams(2.0, 1.0, 8_000_000, 1e-6, 0.001)),
            "L_MID_A": Link("L_MID_A", "5g", "G1", "G2", LinkParams(2.0, 1.0, 10_000_000, 1e-6, 0.001)),
            "L_MID_B": Link("L_MID_B", "5g", "G1", "G2", LinkParams(3.0, 1.0, 10_000_000, 1e-6, 0.001)),
            "L_OUT": Link("L_OUT", "5g", "G2", "U2", LinkParams(2.0, 1.0, 8_000_000, 1e-6, 0.001)),
        }
        graph = NetworkGraph("shared_switch", {"w": 4000.0, "h": 4000.0}, nodes, links)
        s1 = _make_service("S1", "U1", "U2", 6_000_000, priority=5)
        s_blocker = _make_service("S_BLK", "G1", "G2", 6_000_000, priority=6)
        ledger = CapacityLedger(CAPACITY_MODE_UNDIRECTED)

        ok1, _ = ledger.reserve_path(graph, s1, ("L_ACCESS", "L_MID_A", "L_OUT"), ("U1", "G1", "G2", "U2"))
        self.assertTrue(ok1)

        # 切到共用 L_ACCESS 和 L_OUT 的 L_MID_B：如果不排除自身预留会误判 8-6=2<6
        ok_switch, shortfalls = ledger.reserve_path(
            graph, s1, ("L_ACCESS", "L_MID_B", "L_OUT"), ("U1", "G1", "G2", "U2")
        )
        self.assertTrue(ok_switch, msg=f"共用链路不应重复计费: {shortfalls}")
        self.assertEqual(ledger.available_bandwidth(graph, "L_ACCESS", "U1", "G1"), 2_000_000)
        self.assertEqual(ledger.available_bandwidth(graph, "L_MID_A", "G1", "G2"), 10_000_000)

        # 用 S_BLK 占掉 L_MID_A 6 Mbps 后，再尝试切回 L_MID_A 应失败且保持 S1 原先在 L_MID_B 的预留不变
        ok_blk, _ = ledger.reserve_path(graph, s_blocker, ("L_MID_A",), ("G1", "G2"))
        self.assertTrue(ok_blk)
        ok_fail, sf = ledger.reserve_path(
            graph, s1, ("L_ACCESS", "L_MID_A", "L_OUT"), ("U1", "G1", "G2", "U2")
        )
        self.assertFalse(ok_fail)
        self.assertEqual(sf[0]["linkId"], "L_MID_A")
        # 原子性检查：S1 仍保留在 L_MID_B
        self.assertEqual(ledger.available_bandwidth(graph, "L_MID_B", "G1", "G2"), 4_000_000)

    def test_capacity_drop_evicts_low_priority_and_offloads_to_backup(self) -> None:
        """链路降容超载时保留高优先级业务，驱逐低优业务并分流到备用路径，终态零超容。"""
        nodes = _mini_nodes()
        links = {
            "L_IN": Link("L_IN", "5g", "U1", "G1", LinkParams(2.0, 1.0, 20_000_000, 1e-6, 0.001)),
            "L_MAIN": Link("L_MAIN", "5g", "G1", "G2", LinkParams(2.0, 1.0, 15_000_000, 1e-6, 0.001)),
            "L_ALT1": Link("L_ALT1", "5g", "G1", "G3", LinkParams(10.0, 1.0, 10_000_000, 1e-6, 0.001)),
            "L_ALT2": Link("L_ALT2", "5g", "G3", "G2", LinkParams(10.0, 1.0, 10_000_000, 1e-6, 0.001)),
            "L_OUT": Link("L_OUT", "5g", "G2", "U2", LinkParams(2.0, 1.0, 20_000_000, 1e-6, 0.001)),
        }
        services = {
            "S_HIGH": _make_service("S_HIGH", "U1", "U2", 6_000_000, priority=8),
            "S_LOW": _make_service("S_LOW", "U1", "U2", 6_000_000, priority=2),
        }
        events = [
            ScriptEvent(
                0,
                100,
                "link_param_change",
                {
                    "linkId": "L_MAIN",
                    "delayMs": 2.0,
                    "jitterMs": 1.0,
                    "bandwidthBps": 8_000_000,
                    "ber": 1e-6,
                    "packetLossRate": 0.001,
                },
            )
        ]
        scenario = ScenarioData(
            scenario_id="mini_evict",
            area={"w": 4000.0, "h": 4000.0},
            nodes=nodes,
            links=links,
            services=services,
            events=events,
            topology_path=self.sce01_dir / "net-topo.json",
            service_path=self.sce01_dir / "bg-service.json",
            script_path=self.sce01_dir / "scripts/script-01.json",
        )
        replayer = TimelineReplayer(
            scenario,
            ReplayConfig(categories=("all",), enable_capacity=True, capacity_mode=CAPACITY_MODE_UNDIRECTED),
        )
        res = replayer.run()
        self.assertTrue(res["independentVerification"]["passed"])
        self.assertEqual(res["capacityAccounting"]["totalCapacityEvictions"], 1)
        self.assertEqual(res["finalState"]["services"]["S_HIGH"]["activePath"], ["L_IN", "L_MAIN", "L_OUT"])
        self.assertEqual(
            res["finalState"]["services"]["S_LOW"]["activePath"],
            ["L_IN", "L_ALT1", "L_ALT2", "L_OUT"],
        )

    def test_directional_vs_undirected_capacity_accounting(self) -> None:
        """反向并发流：undirected_shared 只能装 1 条（7+7>10），directional 两向各 7/10 可同时装下。"""
        nodes = {
            "U1": Node("U1", "A", "uav", "10.0.0.1", "255.255.0.0", Position(0.0, 0.0)),
            "U2": Node("U2", "B", "uav", "10.0.0.2", "255.255.0.0", Position(1000.0, 0.0)),
        }
        links = {
            "L1": Link("L1", "5g", "U1", "U2", LinkParams(2.0, 1.0, 10_000_000, 1e-6, 0.001)),
        }
        services = {
            "FWD": _make_service("FWD", "U1", "U2", 7_000_000, priority=6),
            "REV": _make_service("REV", "U2", "U1", 7_000_000, priority=4),
        }
        scenario = ScenarioData(
            scenario_id="mini_dir",
            area={"w": 2000.0, "h": 2000.0},
            nodes=nodes,
            links=links,
            services=services,
            events=[],
            topology_path=self.sce01_dir / "net-topo.json",
            service_path=self.sce01_dir / "bg-service.json",
            script_path=self.sce01_dir / "scripts/script-01.json",
        )

        res_undir = TimelineReplayer(
            scenario,
            ReplayConfig(categories=("all",), enable_capacity=True, capacity_mode=CAPACITY_MODE_UNDIRECTED),
        ).run()
        self.assertTrue(res_undir["independentVerification"]["passed"])
        self.assertEqual(res_undir["finalState"]["statusCounts"].get("ACTIVE", 0), 1)
        self.assertEqual(res_undir["finalState"]["services"]["FWD"]["status"], "ACTIVE")
        self.assertEqual(res_undir["finalState"]["services"]["REV"]["status"], "DEFERRED_NO_PATH")

        res_dir = TimelineReplayer(
            scenario,
            ReplayConfig(categories=("all",), enable_capacity=True, capacity_mode=CAPACITY_MODE_DIRECTIONAL),
        ).run()
        self.assertTrue(res_dir["independentVerification"]["passed"])
        self.assertEqual(res_dir["finalState"]["statusCounts"].get("ACTIVE", 0), 2)

    def test_real_sce01_all_services_capacity_modes_and_policies(self) -> None:
        """真实最小场景 sce01 全部 40 条业务（30 背景 + 10 测试），核验双容量口径与双优先级策略均零超容通过。"""
        for cap_mode in (CAPACITY_MODE_UNDIRECTED, CAPACITY_MODE_DIRECTIONAL):
            for prio_policy in (PRIORITY_POLICY_ONLY, PRIORITY_POLICY_TEST_FIRST):
                res = replay_script(
                    self.sce01_dir,
                    "scripts/script-01.json",
                    ReplayConfig(
                        categories=("all",),
                        enable_capacity=True,
                        capacity_mode=cap_mode,
                        priority_policy=prio_policy,
                        include_tick_traces=False,
                    ),
                )
                self.assertTrue(
                    res["independentVerification"]["passed"],
                    msg=f"失败 ({cap_mode}, {prio_policy}): {res['independentVerification']}",
                )
                self.assertEqual(res["finalState"]["totalTrackedServices"], 40)
                cap_ver = res["independentVerification"]["capacityVerification"]
                self.assertTrue(cap_ver["passed"])
                self.assertEqual(cap_ver["oversubscribedSlots"], [])
                self.assertTrue(cap_ver["ledgerMatchesActivePaths"])

    def test_conf02_suite_50_scripts_full_services_capacity_replay(self) -> None:
        """真实套件 sce20261010-conf02 全部 50 条脚本（含全部背景与测试业务）启用容量账本零超容通过。"""
        summary = replay_all_offline_scripts(
            self.project_root,
            suite_filter={"sce20261010-conf02"},
            categories=("all",),
            enable_capacity=True,
            capacity_mode=CAPACITY_MODE_DIRECTIONAL,
            priority_policy=PRIORITY_POLICY_TEST_FIRST,
        )
        self.assertEqual(summary["totalScripts"], 50)
        self.assertEqual(summary["scriptsPassedVerification"], 50)
        self.assertTrue(summary["allPassed"], msg=f"失败脚本: {summary['failedScripts']}")

    def test_cli_p2_capacity_replay_subprocess(self) -> None:
        """命令行验证 P2 容量模式参数正常执行并返回独立容量校验 PASS。"""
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
                "scripts/script-01.json",
                "--categories",
                "all",
                "--enable-capacity",
                "--capacity-mode",
                "directional",
                "--priority-policy",
                "test_first",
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
        self.assertEqual(payload["calculationScope"], "p2_timeline_multi_service_capacity_replay")
        self.assertEqual(payload["independentVerification"]["verdict"], "PASS")
        self.assertTrue(payload["independentVerification"]["capacityVerification"]["passed"])

    def test_idempotency_key_scoped_by_service_and_candidate(self) -> None:
        """同参数 (service_id, candidate_id, request_id) 返回幂等缓存；不同业务复用 req-1 不得互相误命中。"""
        nodes = _mini_nodes()
        links = {
            "L_IN": Link("L_IN", "5g", "U1", "G1", LinkParams(2.0, 1.0, 30_000_000, 1e-6, 0.001)),
            "L_MAIN": Link("L_MAIN", "5g", "G1", "G2", LinkParams(2.0, 1.0, 20_000_000, 1e-6, 0.001)),
            "L_OUT": Link("L_OUT", "5g", "G2", "U2", LinkParams(2.0, 1.0, 30_000_000, 1e-6, 0.001)),
        }
        services = {
            "S1": _make_service("S1", "U1", "U2", 6_000_000, priority=7),
            "S2": _make_service("S2", "U1", "U2", 6_000_000, priority=3),
        }
        ctrl = CapacityController(
            NetworkGraph("idemp_scope", {"w": 4000.0, "h": 4000.0}, nodes, links),
            services,
            capacity_mode=CAPACITY_MODE_UNDIRECTED,
        )
        fp1 = ctrl.find_paths("S1")
        r1 = ctrl.apply_path("S1", fp1["candidates"][0]["candidateId"], "req-1")
        self.assertTrue(r1["accepted"])
        # 同业务同候选同 req-1 -> 触发幂等重放
        r1_dup = ctrl.apply_path("S1", fp1["candidates"][0]["candidateId"], "req-1")
        self.assertTrue(r1_dup.get("idempotentReplay"))

        # 不同业务 S2 也传 req-1 -> 必须真实生效，不得误命中 S1 的缓存！
        fp2 = ctrl.find_paths("S2")
        r2 = ctrl.apply_path("S2", fp2["candidates"][0]["candidateId"], "req-1")
        self.assertTrue(r2["accepted"])
        self.assertFalse(r2.get("idempotentReplay", False))
        self.assertIsNotNone(ctrl.active_paths["S2"])

    def test_delta_capacity_relief_escapes_second_bottleneck_without_new_overload(self) -> None:
        """Δ=0 增量减压：共享接入链路必经且已超载时，可逃离第二处核心超载链路且不引入新超载，逃离后不再震荡。"""
        nodes = _mini_nodes()
        links = {
            "L_ACC": Link("L_ACC", "5g", "U1", "G1", LinkParams(2.0, 1.0, 10_000_000, 1e-6, 0.001)),
            "L_CORE_HOT": Link("L_CORE_HOT", "5g", "G1", "G2", LinkParams(2.0, 1.0, 10_000_000, 1e-6, 0.001)),
            "L_ALT1": Link("L_ALT1", "5g", "G1", "G3", LinkParams(2.0, 1.0, 30_000_000, 1e-6, 0.001)),
            "L_ALT2": Link("L_ALT2", "5g", "G3", "G2", LinkParams(2.0, 1.0, 30_000_000, 1e-6, 0.001)),
            "L_OUT": Link("L_OUT", "5g", "G2", "U2", LinkParams(2.0, 1.0, 30_000_000, 1e-6, 0.001)),
        }
        services = {
            "BG1": _make_service("BG1", "U1", "U2", 8_000_000, priority=1, category="background"),
            "TSV1": _make_service("TSV1", "U1", "U2", 6_000_000, priority=8, category="test"),
        }

        def build_ctrl(*, relief: bool) -> CapacityController:
            ctrl = CapacityController(
                NetworkGraph("delta_relief", {"w": 4000.0, "h": 4000.0}, nodes, links),
                services,
                capacity_mode=CAPACITY_MODE_DIRECTIONAL,
                allow_shared_bottleneck_relief=relief,
                load_aware_ranking=relief,
            )
            for sid in ("BG1", "TSV1"):
                path = ("L_ACC", "L_CORE_HOT", "L_OUT")
                nids = ("U1", "G1", "G2", "U2")
                ctrl.ledger.reserve_observed_path(services[sid], path, nids)
                ctrl.active_paths[sid] = path
                ctrl.active_nodes[sid] = nids
            return ctrl

        strict_ctrl = build_ctrl(relief=False)
        strict_fp = strict_ctrl.find_paths("TSV1")
        self.assertEqual(strict_fp["candidates"], [])

        relief_ctrl = build_ctrl(relief=True)
        relief_fp = relief_ctrl.find_paths("TSV1")
        self.assertEqual(len(relief_fp["candidates"]), 1)
        cand = relief_fp["candidates"][0]
        self.assertEqual(cand["linkIds"], ["L_ACC", "L_ALT1", "L_ALT2", "L_OUT"])
        self.assertTrue(cand.get("deltaRelief"))

        limited = build_ctrl(relief=True)
        with patch("b03_offline.capacity.search_feasible_paths") as search:
            def exhaust_strict_phase(*args, **kwargs):
                result = search_feasible_paths(*args, **kwargs)
                if search.call_count == 1:
                    return replace(result, status="SEARCH_LIMITED", budget_exhausted=True)
                return result

            search.side_effect = exhaust_strict_phase
            candidates = limited.find_paths("TSV1")["candidates"]
            self.assertTrue(candidates[0]["deltaRelief"])
            self.assertEqual(search.call_count, 2)

        applied = relief_ctrl.apply_path("TSV1", cand["candidateId"], "req-relief-1")
        self.assertTrue(applied["accepted"])
        self.assertTrue(applied["deltaRelief"])
        self.assertEqual(relief_ctrl.active_paths["TSV1"], ("L_ACC", "L_ALT1", "L_ALT2", "L_OUT"))
        # L_CORE_HOT 应已脱离超载，仅剩必经接入链路 L_ACC 超载
        overloaded = {s["linkId"] for s in relief_ctrl.ledger.find_overloaded_slots(relief_ctrl.graph)}
        self.assertEqual(overloaded, {"L_ACC"})

        # 再次寻路：已只剩 1 条无法逃离的必经接入超载，必须返回空候选（零无意义震荡）
        second_fp = relief_ctrl.find_paths("TSV1")
        self.assertEqual(second_fp["candidates"], [])

    def test_rx_blacklist_excludes_parallel_and_history_before_ranking_for_wide_paths(self) -> None:
        svc = _make_service("TSV1", "U1", "U2", 50_000, priority=8, category="test")
        links = {}
        for lid, src, dst, bw, delay in (
            ("OLD", "U1", "U2", 200_000, 1),
            ("PARALLEL", "U1", "U2", 10_000_000, 1),
            ("FAILED1", "U1", "G1", 10_000_000, 1),
            ("FAILED2", "G1", "U2", 10_000_000, 1),
            ("NARROW1", "U1", "G2", 200_000, 1),
            ("NARROW2", "G2", "U2", 10_000_000, 1),
            ("WIDE1", "U1", "G3", 10_000_000, 6),
            ("WIDE2", "G3", "U2", 10_000_000, 6),
        ):
            links[lid] = Link(lid, "uhf" if bw < 1_000_000 else "fiber", src, dst, LinkParams(delay, 1, bw, 0, 0))
        nodes = _mini_nodes()
        nodes["G3"] = replace(nodes["G2"], node_id="G3")
        ctrl = CapacityController(NetworkGraph("rx", {}, nodes, links), {"TSV1": svc}, load_aware_ranking=True)
        ctrl.active_paths["TSV1"] = ("OLD",)
        ctrl.active_nodes["TSV1"] = ("U1", "U2")
        ctrl.rx_degraded_paths["TSV1"] = ("OLD",)
        ctrl.failed_paths["TSV1"] = {("FAILED1", "FAILED2")}
        ctrl.failed_node_sequences["TSV1"] = {("U1", "G1", "U2")}
        paths = ctrl.find_paths("TSV1")["candidates"]
        self.assertEqual([p["linkIds"] for p in paths], [["WIDE1", "WIDE2"], ["NARROW1", "NARROW2"]])

    def test_healthy_online_access_switches_are_retained_during_congestion_relief(self) -> None:
        service = _make_service("TSV1", "U1", "U2", 50_000, priority=8, category="test")
        nodes = _mini_nodes()
        links = {
            lid: Link(lid, "fiber", src, dst, LinkParams(1, 1, 10_000_000, 0, 0))
            for lid, src, dst in (
                ("IN", "U1", "G1"), ("OUT", "G1", "U2"),
                ("OTHER_IN", "U1", "G2"), ("OTHER_OUT", "G2", "U2"),
            )
        }
        ctrl = CapacityController(
            NetworkGraph("endpoint-switches", {}, nodes, links), {"TSV1": service},
            exclude_current_path=True, preserve_endpoint_attachments=True,
        )
        ctrl.active_paths["TSV1"] = ("IN", "OUT")
        ctrl.active_nodes["TSV1"] = ("U1", "G1", "U2")
        self.assertEqual(ctrl.find_paths("TSV1")["candidates"], [])
        ctrl.graph.links["IN"].params.bandwidth_bps = 220_000
        result = ctrl.find_paths("TSV1")
        self.assertEqual(result["candidates"][0]["linkIds"], ["OTHER_IN", "OTHER_OUT"])

    def test_air_relay_node_allowed_in_default_transit_types(self) -> None:
        """默认中转节点类型必须包含 air（空中通信中继），防止地面断链或拥塞时漏掉空基逃生通道。"""
        nodes = {
            "U1": Node("U1", "源", "uav", "10.0.0.1", "255.255.0.0", Position(0.0, 0.0)),
            "AIR1": Node("AIR1", "空中中继", "air", "10.0.2.1", "255.255.0.0", Position(1500.0, 500.0)),
            "U2": Node("U2", "宿", "uav", "10.0.0.2", "255.255.0.0", Position(3000.0, 0.0)),
        }
        links = {
            "L_A1": Link("L_A1", "microwave", "U1", "AIR1", LinkParams(2.0, 1.0, 30_000_000, 1e-6, 0.001)),
            "L_A2": Link("L_A2", "microwave", "AIR1", "U2", LinkParams(2.0, 1.0, 30_000_000, 1e-6, 0.001)),
        }
        services = {"TSV1": _make_service("TSV1", "U1", "U2", 5_000_000, priority=6)}
        ctrl = CapacityController(
            NetworkGraph("air_relay", {"w": 4000.0, "h": 4000.0}, nodes, links),
            services,
            capacity_mode=CAPACITY_MODE_DIRECTIONAL,
        )
        self.assertIn("air", ctrl.transit_node_types)
        fp = ctrl.find_paths("TSV1")
        self.assertEqual(len(fp["candidates"]), 1)
        self.assertEqual(fp["candidates"][0]["linkIds"], ["L_A1", "L_A2"])
        res = ctrl.apply_path("TSV1", fp["candidates"][0]["candidateId"], "req-air-1")
        self.assertTrue(res["accepted"])


if __name__ == "__main__":
    unittest.main()
