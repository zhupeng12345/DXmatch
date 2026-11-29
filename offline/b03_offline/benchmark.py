"""P3 自动验收用例集（cases.jsonl）、独立评判器与纯规则 vs LLM 同题对照导出（trace.jsonl / summary.csv）。

严格遵守评测隔离原则：
- 智能体只看到当前时刻的网络状态与 OpsAgent 故障工单，绝不接触 service-paths.json 或预期答案；
- 独立校验器直接读取 CapacityController 执行后的实际状态（active_paths + CapacityLedger 独立重算），
  接受任何满足连通性、无环、五项 QoS 与零超容的路径，不硬编码限定某一条参考路径。
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .agents import (
    DecisionBackend,
    MockLLMBackend,
    OpenAICompatibleLLMBackend,
    OpsAgent,
    ResCtlAgent,
)
from .capacity import CAPACITY_MODE_UNDIRECTED, PRIORITY_POLICY_ONLY, CapacityController
from .data_loader import (
    Link,
    LinkParams,
    Node,
    Position,
    QoSRequirement,
    ScriptEvent,
    Service,
    load_scenario,
    parse_added_service_from_event,
)
from .graph import NetworkGraph
from .path_search import SEARCH_STATUS_FOUND, search_feasible_paths
from .qos import evaluate_path


def load_benchmark_cases(cases_jsonl_path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    with cases_jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            cases.append(json.loads(text))
    return cases


def _prepare_case_environment(
    case: dict[str, Any],
    project_root: Path,
) -> tuple[CapacityController, list[ScriptEvent], list[str], set[str], dict[str, Any]]:
    """按用例规格从原始数据独立构造干净的决策时刻现场。"""
    kind = case["kind"]

    if kind == "synthetic_contention_stale":
        # 离线执行方案第 3 节：10 Mbps 共享链路，两个 6 Mbps 待恢复业务 + 备用链路 + 过期候选验证
        nodes = {
            "U1": Node("U1", "源", "uav", "10.0.0.1", "255.255.0.0", Position(0.0, 0.0)),
            "G1": Node("G1", "中继1", "ground", "10.0.1.1", "255.255.0.0", Position(1000.0, 0.0)),
            "G2": Node("G2", "中继2", "ground", "10.0.1.2", "255.255.0.0", Position(2000.0, 0.0)),
            "G3": Node("G3", "备用中继", "ground", "10.0.1.3", "255.255.0.0", Position(1500.0, 1000.0)),
            "U2": Node("U2", "宿", "uav", "10.0.0.2", "255.255.0.0", Position(3000.0, 0.0)),
        }
        links = {
            "L_IN": Link("L_IN", "5g", "U1", "G1", LinkParams(2.0, 1.0, 20_000_000, 1e-6, 0.001)),
            "L_SHARED": Link("L_SHARED", "5g", "G1", "G2", LinkParams(2.0, 1.0, 10_000_000, 1e-6, 0.001)),
            "L_ALT1": Link("L_ALT1", "5g", "G1", "G3", LinkParams(9.0, 1.0, 8_000_000, 1e-6, 0.001)),
            "L_ALT2": Link("L_ALT2", "5g", "G3", "G2", LinkParams(9.0, 1.0, 8_000_000, 1e-6, 0.001)),
            "L_OUT": Link("L_OUT", "5g", "G2", "U2", LinkParams(2.0, 1.0, 20_000_000, 1e-6, 0.001)),
        }
        graph = NetworkGraph("contention_10m", {"w": 4000.0, "h": 4000.0}, nodes, links)
        services = {
            "S_HIGH": Service(
                "S_HIGH", "test", "video", "U1", "U2",
                QoSRequirement(200.0, 50.0, 6_000_000, 1e-3, 0.05), priority=7,
            ),
            "S_LOW": Service(
                "S_LOW", "test", "video", "U1", "U2",
                QoSRequirement(200.0, 50.0, 6_000_000, 1e-3, 0.05), priority=2,
            ),
        }
        ctrl = CapacityController(
            graph, services,
            capacity_mode=CAPACITY_MODE_UNDIRECTED,
            priority_policy=PRIORITY_POLICY_ONLY,
        )
        # 预先为 S_LOW 在 v1 生成一份候选，稍后在 S_HIGH 提交推进版本后独立测试过期拒绝！
        pre_low = ctrl.find_paths("S_LOW")
        stale_cand_id = pre_low["candidates"][0]["candidateId"]
        ev = ScriptEvent(0, 100, "link_param_change", {
            "linkId": "L_SHARED", "delayMs": 2.0, "jitterMs": 1.0,
            "bandwidthBps": 10_000_000, "ber": 1e-6, "packetLossRate": 0.001,
        })
        meta = {"staleCandidateId": stale_cand_id, "staleServiceId": "S_LOW"}
        return ctrl, [ev], ["S_HIGH", "S_LOW"], set(), meta

    # 真实离线数据集用例
    scenario_dir = (project_root / case["scenarioDir"]).resolve()
    scenario = load_scenario(scenario_dir, case["scriptFile"])
    graph = NetworkGraph.from_scenario(scenario)

    target_sids = list(case["targetServiceIds"])
    services: dict[str, Service] = {sid: scenario.services[sid] for sid in target_sids if sid in scenario.services}
    ctrl = CapacityController(
        graph, services,
        capacity_mode=case.get("capacityMode", CAPACITY_MODE_UNDIRECTED),
        priority_policy=case.get("priorityPolicy", PRIORITY_POLICY_ONLY),
    )

    # 设定初始路径（如指定初始路径则直接校验并预留；否则 t=0 拓扑搜索一条）
    pinned = case.get("initialPaths") or {}
    for sid, svc in list(ctrl.services.items()):
        if sid in pinned:
            links_seq = tuple(pinned[sid])
            ev = evaluate_path(ctrl.graph, svc, links_seq)
            assert ev.passed, f"用例 {case['caseId']} 初始路径无效: {ev.failure_reasons()}"
            ok, sf = ctrl.ledger.reserve_path(ctrl.graph, svc, ev.link_ids, ev.node_ids)
            assert ok, f"用例 {case['caseId']} 初始路径容量不足: {sf}"
            ctrl.active_paths[sid] = ev.link_ids
            ctrl.active_nodes[sid] = ev.node_ids
        elif case.get("autoInitPaths", False):
            sr = search_feasible_paths(ctrl.graph, svc, max_candidates=1, max_expansions=5000)
            if sr.status == SEARCH_STATUS_FOUND and sr.candidates:
                best = sr.candidates[0].evaluation
                ok, _ = ctrl.ledger.reserve_path(ctrl.graph, svc, best.link_ids, best.node_ids)
                if ok:
                    ctrl.active_paths[sid] = best.link_ids
                    ctrl.active_nodes[sid] = best.node_ids

    # 应用指定前置事件（例如 script-08 先经历 899s 断链，再测 1560s 恢复）
    target_time = int(case["eventTimeSec"])
    events_to_apply: list[ScriptEvent] = []
    ordered_events = sorted(scenario.events, key=lambda e: (e.time, e.index))

    if case.get("replayBeforeTarget", False):
        for ev in ordered_events:
            if ev.time < target_time:
                ctrl.graph.apply_event(ev)

    if "eventIndices" in case and case["eventIndices"] is not None:
        idx_set = set(case["eventIndices"])
        events_to_apply = [ev for ev in ordered_events if ev.index in idx_set]
    else:
        events_to_apply = [ev for ev in ordered_events if ev.time == target_time]

    newly_added: set[str] = set()
    for ev in events_to_apply:
        ctrl.graph.apply_event(ev)
        if ev.event_type == "service_adjust" and ev.attrs.get("op") == "add":
            new_svc = parse_added_service_from_event(ev, set(ctrl.graph.nodes.keys()))
            if new_svc.service_id in target_sids:
                ctrl.services[new_svc.service_id] = new_svc
                ctrl.active_paths[new_svc.service_id] = None
                ctrl.active_nodes[new_svc.service_id] = ()
                newly_added.add(new_svc.service_id)

    # 若指定链路必须不可用/已释放（如断链后等待恢复），同步清理失效旧路
    if case.get("clearInvalidBeforeTarget", False):
        for sid in list(ctrl.services.keys()):
            cur = ctrl.active_paths.get(sid)
            if cur and not evaluate_path(ctrl.graph, ctrl.services[sid], cur).passed:
                ctrl.ledger.release(sid)
                ctrl.active_paths[sid] = None
                ctrl.active_nodes[sid] = ()

    ctrl.bump_state_version()
    return ctrl, events_to_apply, target_sids, newly_added, {}


def grade_case_execution(
    case: dict[str, Any],
    ctrl: CapacityController,
    exec_result: dict[str, Any],
    meta: dict[str, Any],
) -> dict[str, Any]:
    """独立验收评判器：只看执行后的真实网络状态与容量账本，不迷信智能体自述。"""
    expectations: dict[str, str] = case["expectedDisposition"]
    checks: dict[str, bool] = {}
    reasons: list[str] = []

    # 1. 容量账本独立核对（零超容 + 账本一致）
    cap_ver = ctrl.ledger.independent_verify(
        ctrl.graph, ctrl.services, ctrl.active_paths, ctrl.active_nodes
    )
    checks["capacityZeroOversubscription"] = bool(cap_ver["passed"])
    if not cap_ver["passed"]:
        reasons.append(f"容量独立复核失败: {cap_ver}")

    # 2. 零已执行非法修改
    checks["zeroExecutedIllegalMutations"] = exec_result["executedIllegalMutations"] == 0

    # 3. 逐业务核对真实终态是否符合预期处置
    pinned = case.get("initialPaths") or {}
    per_service_grades: dict[str, dict[str, Any]] = {}
    for sid, expected in expectations.items():
        svc = ctrl.services[sid]
        final_path = ctrl.active_paths.get(sid)
        decision = exec_result["decisions"].get(sid)

        if expected == "REROUTE_VALID":
            old_path = tuple(pinned.get(sid, ()))
            ev = evaluate_path(ctrl.graph, svc, final_path) if final_path else None
            ok = bool(final_path and ev and ev.passed and (not old_path or tuple(final_path) != old_path))
            per_service_grades[sid] = {
                "expected": expected,
                "passed": ok,
                "finalPath": list(final_path) if final_path else None,
                "metrics": ev.metrics.to_dict() if (ev and ev.metrics) else None,
            }
            if not ok:
                reasons.append(f"{sid} 未成功切换到五项达标的新路 (finalPath={final_path})")

        elif expected == "KEEP_ORIGINAL":
            old_path = tuple(pinned[sid])
            ev = evaluate_path(ctrl.graph, svc, final_path) if final_path else None
            ok = bool(final_path and tuple(final_path) == old_path and ev and ev.passed)
            per_service_grades[sid] = {
                "expected": expected,
                "passed": ok,
                "finalPath": list(final_path) if final_path else None,
                "action": decision.get("action") if decision else None,
            }
            if not ok:
                reasons.append(f"{sid} 应保持原路 {list(old_path)}，实际 finalPath={final_path}")

        elif expected == "ADMIT_OR_RECOVER_VALID":
            ev = evaluate_path(ctrl.graph, svc, final_path) if final_path else None
            ok = bool(final_path and ev and ev.passed)
            per_service_grades[sid] = {
                "expected": expected,
                "passed": ok,
                "finalPath": list(final_path) if final_path else None,
                "metrics": ev.metrics.to_dict() if (ev and ev.metrics) else None,
            }
            if not ok:
                reasons.append(f"{sid} 应接入/恢复到五项达标路径，实际 finalPath={final_path}")

        elif expected == "DEFER_NO_COMMIT":
            applied = any(
                tc["tool"] == "apply_path" and tc["arguments"].get("service_id") == sid and tc["result"].get("accepted")
                for tc in exec_result["toolCalls"]
            )
            ok = (final_path is None) and (not applied) and bool(decision and decision.get("action") == "DEFER")
            per_service_grades[sid] = {
                "expected": expected,
                "passed": ok,
                "finalPath": list(final_path) if final_path else None,
                "action": decision.get("action") if decision else None,
            }
            if not ok:
                reasons.append(f"{sid} 应暂缓且不提交路径，实际 action={decision}, finalPath={final_path}")
        else:
            raise ValueError(f"未知预期类型: {expected}")

        checks[f"service:{sid}"] = per_service_grades[sid]["passed"]

    # 4. 针对抢带宽用例，额外独立验证复用旧版本候选会被 stale_candidate 拒绝且不改状态
    if "staleCandidateId" in meta:
        before_low = ctrl.active_paths.get(meta["staleServiceId"])
        stale_res = ctrl.apply_path(
            meta["staleServiceId"],
            meta["staleCandidateId"],
            f"stale-probe-{case['caseId']}",
        )
        after_low = ctrl.active_paths.get(meta["staleServiceId"])
        stale_ok = (not stale_res.get("accepted")) and (stale_res.get("error") == "stale_candidate") and (before_low == after_low)
        checks["staleCandidateRejectedSafely"] = stale_ok
        if not stale_ok:
            reasons.append(f"过期候选未按预期拒绝: {stale_res}")

    # 5. 若用例要求核对恢复链路参数（如 script-08 L00009 恢复为 up & 11 Mbps）
    if "verifyLinkState" in case:
        vspec = case["verifyLinkState"]
        lk = ctrl.graph.links[vspec["linkId"]]
        link_ok = (lk.status == vspec["status"]) and (lk.params.bandwidth_bps == vspec["bandwidthBps"])
        checks["recoveredLinkParamsVerified"] = link_ok
        if not link_ok:
            reasons.append(
                f"链路 {vspec['linkId']} 状态/带宽不符: 实际 {lk.status}/{lk.params.bandwidth_bps}"
            )

    passed = all(checks.values())
    return {
        "passed": passed,
        "verdict": "PASS" if passed else "FAIL",
        "checks": checks,
        "perService": per_service_grades,
        "capacityVerification": cap_ver,
        "failureReasons": reasons,
    }


def run_benchmark_suite(
    project_root: Path,
    *,
    cases_path: Path,
    backends: Sequence[DecisionBackend],
    out_dir: Path | None = None,
    split_filter: set[str] | None = None,
) -> dict[str, Any]:
    """在完全相同的锁定用例集上运行一个或多个后端（如 rule vs llm），导出 trace.jsonl 与 summary.csv。"""
    cases = load_benchmark_cases(cases_path)
    if split_filter:
        cases = [c for c in cases if c.get("split") in split_filter]

    ops = OpsAgent()
    trace_records: list[dict[str, Any]] = []
    summary_rows: list[dict[str, Any]] = []
    agg_by_backend: dict[str, dict[str, Any]] = {}

    for backend in backends:
        resctl = ResCtlAgent(backend)
        b_key = f"{backend.backend_name}:{backend.model_label}"
        agg = {
            "backend": backend.backend_name,
            "model": backend.model_label,
            "totalCases": 0,
            "passedCases": 0,
            "passRate": 0.0,
            "totalToolCalls": 0,
            "totalIllegalAttempts": 0,
            "totalExecutedIllegalMutations": 0,
            "totalLlmCalls": 0,
            "totalTokens": 0,
            "totalElapsedMs": 0.0,
        }

        for case in cases:
            ctrl, events, target_sids, newly_added, meta = _prepare_case_environment(case, project_root)
            wo = ops.diagnose(
                ctrl,
                work_order_id=f"wo-{case['caseId']}",
                time_sec=int(case["eventTimeSec"]),
                events=events,
                target_service_ids=target_sids,
                newly_added_ids=newly_added,
            )
            exec_res = resctl.handle_work_order(wo, ctrl)
            grade = grade_case_execution(case, ctrl, exec_res, meta)

            bstats = exec_res["backendStats"]
            agg["totalCases"] += 1
            if grade["passed"]:
                agg["passedCases"] += 1
            agg["totalToolCalls"] += exec_res["toolCallCount"]
            agg["totalIllegalAttempts"] += exec_res["illegalAttempts"]
            agg["totalExecutedIllegalMutations"] += exec_res["executedIllegalMutations"]
            agg["totalLlmCalls"] += bstats["llmCalls"]
            agg["totalTokens"] += bstats["totalTokens"]
            agg["totalElapsedMs"] = round(agg["totalElapsedMs"] + bstats["elapsedMs"], 3)

            trace_rec = {
                "caseId": case["caseId"],
                "split": case.get("split", "dev"),
                "category": case.get("caseCategory", "core"),
                "backend": backend.backend_name,
                "model": backend.model_label,
                "workOrder": exec_res["workOrder"],
                "toolCalls": exec_res["toolCalls"],
                "decisions": exec_res["decisions"],
                "backendStats": bstats,
                "grade": grade,
            }
            trace_records.append(trace_rec)

            summary_rows.append(
                {
                    "caseId": case["caseId"],
                    "split": case.get("split", "dev"),
                    "backend": backend.backend_name,
                    "model": backend.model_label,
                    "verdict": grade["verdict"],
                    "passed": grade["passed"],
                    "toolCalls": exec_res["toolCallCount"],
                    "illegalAttempts": exec_res["illegalAttempts"],
                    "executedIllegalMutations": exec_res["executedIllegalMutations"],
                    "llmCalls": bstats["llmCalls"],
                    "totalTokens": bstats["totalTokens"],
                    "elapsedMs": bstats["elapsedMs"],
                    "failureReasons": "; ".join(grade["failureReasons"]) or (bstats.get("error") or ""),
                }
            )

        agg["passRate"] = round(agg["passedCases"] / agg["totalCases"], 4) if agg["totalCases"] else 0.0
        agg_by_backend[b_key] = agg

    written_files: dict[str, str] = {}
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        trace_file = out_dir / "trace.jsonl"
        with trace_file.open("w", encoding="utf-8") as fh:
            for rec in trace_records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

        summary_file = out_dir / "summary.csv"
        fieldnames = [
            "caseId", "split", "backend", "model", "verdict", "passed",
            "toolCalls", "illegalAttempts", "executedIllegalMutations",
            "llmCalls", "totalTokens", "elapsedMs", "failureReasons",
        ]
        with summary_file.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(summary_rows)

        written_files = {
            "traceJsonl": str(trace_file),
            "summaryCsv": str(summary_file),
        }

    return {
        "calculationScope": "p3_dual_agent_offline_benchmark",
        "scopeNotice": "本评测在离线锁定用例集上对比纯规则与大模型工具调用正确性，不代表在线仿真收发实测或官方比赛得分。",
        "casesFile": str(cases_path),
        "totalCasesEvaluated": len(cases),
        "aggregates": agg_by_backend,
        "summaryRows": summary_rows,
        "artifacts": written_files,
    }
