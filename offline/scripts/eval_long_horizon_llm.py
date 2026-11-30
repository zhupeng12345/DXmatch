#!/usr/bin/env python3
"""M5-3 1800s 长时序多事件双智能体端到端压测脚本。

在完整 0–1800s 时间轴上，使用真实量化微调模型驱动 `OpsAgent ↔ ResCtlAgent` + `CapacityController`
（启用共享链路带宽预留账本与降容超载按优先级驱逐），逐事件时刻闭环执行，并与确定性 `Rule` 基线对照，
独立验证：
1. 终态所有活跃路径 100% 满足五项 QoS；
2. 终态共享链路 0 超容；
3. 全程 0 次已执行非法变更、0 死循环；
4. 与确定性规则基线在最终可恢复业务数上的一致性。
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from b03_offline.agents import (
    DecisionBackend,
    FallbackDecisionBackend,
    LocalTransformersGGUFBackend,
    OpsAgent,
    ResCtlAgent,
    RuleDecisionBackend,
)
from b03_offline.capacity import (
    CAPACITY_MODE_UNDIRECTED,
    PRIORITY_POLICY_ONLY,
    CapacityController,
    service_priority_key,
)
from b03_offline.data_loader import (
    find_project_root,
    load_scenario,
    parse_added_service_from_event,
)
from b03_offline.graph import NetworkGraph
from b03_offline.path_search import SEARCH_STATUS_FOUND, search_feasible_paths
from b03_offline.qos import evaluate_path
from b03_offline.replay import _group_events_by_time


DEFAULT_SCRIPTS: list[tuple[str, str, str, str]] = [
    (
        "sce01-script08-recover-degrade",
        "data/data/scenarios/sce20261010-conf02/sce01",
        "scripts/script-08.json",
        "dev/多链路断链恢复与劣化",
    ),
    (
        "sce02-script05-multi-fault",
        "data/data/scenarios/sce20261010-conf02/sce02",
        "scripts/script-05.json",
        "dev/45节点多故障并发与新业务",
    ),
    (
        "sce04-script03-val-medium",
        "data/data/scenarios/sce20261010-conf02/sce04",
        "scripts/script-03.json",
        "val/95节点多链路并发",
    ),
    (
        "conf01-sce07-script01-holdout-large",
        "data/data/scenarios/sce20261012-conf01/sce07",
        "scripts/script-01.json",
        "holdout/220节点大规模未见场景",
    ),
]


def run_long_horizon_script(
    project_root: Path,
    *,
    scenario_rel: str,
    script_rel: str,
    backend: DecisionBackend,
    categories: tuple[str, ...] = ("test",),
    chunk_size: int = 2,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    scenario = load_scenario(project_root / scenario_rel, script_rel)
    graph = NetworkGraph.from_scenario(scenario)
    tracked_services = {
        sid: svc
        for sid, svc in scenario.services.items()
        if "all" in categories or svc.category in categories
    }

    ctrl = CapacityController(
        graph=graph,
        services=tracked_services,
        capacity_mode=CAPACITY_MODE_UNDIRECTED,
        priority_policy=PRIORITY_POLICY_ONLY,
    )

    # T0 初始按优先级分配首选可行路径
    for sid in sorted(
        tracked_services.keys(),
        key=lambda s: service_priority_key(tracked_services[s], PRIORITY_POLICY_ONLY),
    ):
        svc = tracked_services[sid]
        sr = search_feasible_paths(
            ctrl.graph,
            svc,
            max_candidates=1,
            max_expansions=5000,
            available_bw_fn=ctrl.ledger.make_available_bw_fn(ctrl.graph),
        )
        if sr.status == SEARCH_STATUS_FOUND and sr.candidates:
            ev = sr.candidates[0].evaluation
            ok, _ = ctrl.ledger.reserve_path(ctrl.graph, svc, ev.link_ids, ev.node_ids)
            if ok:
                ctrl.active_paths[sid] = ev.link_ids
                ctrl.active_nodes[sid] = ev.node_ids

    ops = OpsAgent()
    resctl = ResCtlAgent(backend)
    batches = _group_events_by_time(scenario.events)

    total_ticks = 0
    acted_ticks = 0
    total_tool_calls = 0
    total_llm_calls = 0
    total_tokens = 0
    total_illegal_attempts = 0
    total_exec_illegal = 0
    fallback_ticks = 0
    total_evictions = 0

    for time_sec, events in batches:
        total_ticks += 1
        if any(ev.event_type == "stop" for ev in events):
            break

        changed_links: set[str] = set()
        changed_nodes: set[str] = set()
        newly_added: set[str] = set()
        has_recovery = False

        for ev in events:
            if ev.event_type == "service_adjust" and ev.attrs.get("op") == "add":
                new_svc = parse_added_service_from_event(ev, set(ctrl.graph.nodes.keys()))
                if "all" in categories or new_svc.category in categories:
                    ctrl.services[new_svc.service_id] = new_svc
                    ctrl.active_paths[new_svc.service_id] = None
                    ctrl.active_nodes[new_svc.service_id] = ()
                    newly_added.add(new_svc.service_id)
            else:
                ctrl.graph.apply_event(ev)
                if ev.event_type in {"link_param_change", "link_state"}:
                    lid = str(ev.attrs.get("linkId", ""))
                    if lid:
                        changed_links.add(lid)
                    if ev.event_type == "link_state" and ev.attrs.get("state") == "up":
                        has_recovery = True
                    if ev.event_type == "link_param_change":
                        has_recovery = True
                elif ev.event_type in {"node_offline", "node_online"}:
                    nid = str(ev.attrs.get("nodeId", ""))
                    if nid:
                        changed_nodes.add(nid)
                    if ev.event_type == "node_online":
                        has_recovery = True

        ctrl.bump_state_version()

        # 先释放已失效路径预留并处理链路降容超载驱逐
        evicted_sids: set[str] = set()
        for sid, cur_links in list(ctrl.active_paths.items()):
            if not cur_links:
                continue
            ev_check = evaluate_path(ctrl.graph, ctrl.services[sid], cur_links, require_simple=True)
            if not ev_check.passed:
                ctrl.ledger.release(sid)
                ctrl.active_paths[sid] = None
                ctrl.active_nodes[sid] = ()
                evicted_sids.add(sid)

        overloaded_slots = ctrl.ledger.find_overloaded_slots(ctrl.graph)
        if overloaded_slots:
            evicted = ctrl.ledger.evict_overloaded_services(
                ctrl.graph,
                ctrl.services,
                priority_policy=ctrl.priority_policy,
            )
            for rec in evicted:
                sid = str(rec["serviceId"])
                ctrl.active_paths[sid] = None
                ctrl.active_nodes[sid] = ()
                evicted_sids.add(sid)
            total_evictions += len(evicted)

        # 筛选需要双智能体处置的受影响业务
        targets: set[str] = set(newly_added) | set(evicted_sids)
        for sid, svc in ctrl.services.items():
            cur_links = ctrl.active_paths.get(sid)
            cur_nodes = ctrl.active_nodes.get(sid) or ()
            if cur_links is None:
                if has_recovery or sid in newly_added:
                    targets.add(sid)
            elif (
                svc.src_node_id in changed_nodes
                or svc.dst_node_id in changed_nodes
                or any(lid in changed_links for lid in cur_links)
                or any(nid in changed_nodes for nid in cur_nodes)
            ):
                targets.add(sid)

        if not targets:
            continue

        acted_ticks += 1
        # 大场景单秒可能波及较多业务，按批（每批最多 4 条）下发工单控制上下文长度
        ordered_targets = sorted(
            targets,
            key=lambda s: service_priority_key(ctrl.services[s], ctrl.priority_policy),
        )
        for ci in range(0, len(ordered_targets), chunk_size):
            chunk = ordered_targets[ci : ci + chunk_size]
            wo = ops.diagnose(
                ctrl,
                work_order_id=f"lh-{time_sec}-{ci // chunk_size + 1}",
                time_sec=time_sec,
                events=events,
                target_service_ids=chunk,
                newly_added_ids=newly_added,
            )
            report = resctl.handle_work_order(wo, ctrl)
            bs = report["backendStats"]
            total_tool_calls += int(report["toolCallCount"])
            total_llm_calls += int(bs.get("llmCalls", 0))
            total_tokens += int(bs.get("totalTokens", 0))
            total_illegal_attempts += int(report["illegalAttempts"])
            total_exec_illegal += int(report["executedIllegalMutations"])
            if bs.get("fallbackTriggered"):
                fallback_ticks += 1

    # 终态独立核验：每条活跃路径五项 QoS 达标 + 全网零超容
    qos_failures: list[str] = []
    active_count = 0
    deferred_count = 0
    for sid, svc in ctrl.services.items():
        cur_links = ctrl.active_paths.get(sid)
        if cur_links:
            active_count += 1
            ev_final = evaluate_path(ctrl.graph, svc, cur_links, require_simple=True)
            if not ev_final.passed:
                qos_failures.append(f"{sid}: {ev_final.failure_reasons()}")
        else:
            deferred_count += 1

    final_overloads = ctrl.ledger.find_overloaded_slots(ctrl.graph)
    passed = (len(qos_failures) == 0) and (len(final_overloads) == 0) and (total_exec_illegal == 0)

    return {
        "backend": backend.backend_name,
        "model": backend.model_label,
        "scenario": scenario_rel,
        "script": script_rel,
        "totalEventTicks": total_ticks,
        "actedTicks": acted_ticks,
        "totalServices": len(ctrl.services),
        "finalActiveServices": active_count,
        "finalDeferredServices": deferred_count,
        "totalCapacityEvictions": total_evictions,
        "totalToolCalls": total_tool_calls,
        "totalLlmCalls": total_llm_calls,
        "totalTokens": total_tokens,
        "totalIllegalAttempts": total_illegal_attempts,
        "totalExecutedIllegalMutations": total_exec_illegal,
        "fallbackWorkOrders": fallback_ticks,
        "finalQosFailures": qos_failures,
        "finalOverloadCount": len(final_overloads),
        "passed": passed,
        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="M5-3 1800s 长时序多事件双智能体压测")
    parser.add_argument(
        "--model-dir",
        default="/ExtHDD/Data/Data/models_shared/Qwen2.5-1.5B-B03-SFT-GGUF",
    )
    parser.add_argument("--gguf-file", default="qwen2.5-1.5b-b03-sft-q4_k_m.gguf")
    parser.add_argument("--model-label", default="Qwen2.5-1.5B-B03-SFT-Q4_K_M")
    parser.add_argument("--chunk-size", type=int, default=1, help="单张工单最多包含的业务条数（默认 1，小模型最稳）")
    parser.add_argument("--with-fallback", action="store_true")
    parser.add_argument("--out-json", default="offline/reports/m5_3_long_horizon_stress.json")
    args = parser.parse_args()

    root = find_project_root()
    llm_raw = LocalTransformersGGUFBackend(
        model_dir=args.model_dir,
        gguf_file=args.gguf_file,
        model_label=args.model_label,
        device="cuda:0",
        max_rounds=16,
        max_new_tokens=256,
    )
    llm_backend: DecisionBackend = (
        FallbackDecisionBackend(llm_raw, RuleDecisionBackend()) if args.with_fallback else llm_raw
    )
    rule_backend = RuleDecisionBackend()

    entries: list[dict[str, Any]] = []
    try:
        for tag, sce_rel, scr_rel, desc in DEFAULT_SCRIPTS:
            print(f"\n>>> [Long-Horizon] {tag} ({desc})", flush=True)
            r_rule = run_long_horizon_script(
                root, scenario_rel=sce_rel, script_rel=scr_rel, backend=rule_backend, chunk_size=args.chunk_size
            )
            r_llm = run_long_horizon_script(
                root, scenario_rel=sce_rel, script_rel=scr_rel, backend=llm_backend, chunk_size=args.chunk_size
            )
            active_match = r_llm["finalActiveServices"] == r_rule["finalActiveServices"]
            print(
                f"    Rule: active={r_rule['finalActiveServices']}/{r_rule['totalServices']} "
                f"pass={r_rule['passed']} tools={r_rule['totalToolCalls']} "
                f"| LLM: active={r_llm['finalActiveServices']}/{r_llm['totalServices']} "
                f"pass={r_llm['passed']} matchRule={active_match} "
                f"tools={r_llm['totalToolCalls']} illegal={r_llm['totalIllegalAttempts']} "
                f"execIllegal={r_llm['totalExecutedIllegalMutations']} "
                f"tokens={r_llm['totalTokens']} time={r_llm['elapsedMs']}ms",
                flush=True,
            )
            entries.append(
                {
                    "tag": tag,
                    "description": desc,
                    "activeMatchRule": active_match,
                    "rule": r_rule,
                    "llm": r_llm,
                }
            )
    finally:
        llm_raw.unload()

    all_passed = all(e["llm"]["passed"] for e in entries)
    all_matched = all(e["activeMatchRule"] for e in entries)
    report = {
        "model": args.model_label,
        "withFallback": args.with_fallback,
        "scriptsEvaluated": len(entries),
        "allLlmPassed": all_passed,
        "allMatchedRuleActiveCount": all_matched,
        "totalLlmExecutedIllegalMutations": sum(
            int(e["llm"]["totalExecutedIllegalMutations"]) for e in entries
        ),
        "totalLlmFinalOverloads": sum(int(e["llm"]["finalOverloadCount"]) for e in entries),
        "results": entries,
    }

    out_path = Path(args.out_json)
    if not out_path.is_absolute():
        out_path = root / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n=== SAVED LONG-HORIZON REPORT -> {out_path} ===", flush=True)
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
