"""P3+ LoRA 微调专家轨迹合成器（严格按场景划分防泄露）与 24 题未见留出盲测集生成器。

数据划分严格对齐 B03离线执行方案.md：
- dev（仅用于训练）：sce20261010-conf02/sce01..03 + sce20261012-conf01/sce01..04 + 独立合成多业务冲突
- val（仅用于验证）：sce20261010-conf02/sce04..05 + sce20261012-conf01/sce05..06
- holdout（严格留出盲测，训练零接触）：sce20261012-conf01/sce07..10 + 独立留出冲突用例
"""

from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path
from typing import Any

from .agents import (
    SYSTEM_PROMPT,
    AgentToolRuntime,
    OpsAgent,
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
    find_project_root,
    load_scenario,
    parse_added_service_from_event,
)
from .graph import NetworkGraph
from .path_search import SEARCH_STATUS_FOUND, search_feasible_paths
from .qos import evaluate_path
from .replay import _group_events_by_time

DEV_SCENARIOS = [
    ("sce20261010-conf02", "sce01"),
    ("sce20261010-conf02", "sce02"),
    ("sce20261010-conf02", "sce03"),
    ("sce20261012-conf01", "sce01"),
    ("sce20261012-conf01", "sce02"),
    ("sce20261012-conf01", "sce03"),
    ("sce20261012-conf01", "sce04"),
]

VAL_SCENARIOS = [
    ("sce20261010-conf02", "sce04"),
    ("sce20261010-conf02", "sce05"),
    ("sce20261012-conf01", "sce05"),
    ("sce20261012-conf01", "sce06"),
]

HOLDOUT_SCENARIOS = [
    ("sce20261012-conf01", "sce07"),
    ("sce20261012-conf01", "sce08"),
    ("sce20261012-conf01", "sce09"),
    ("sce20261012-conf01", "sce10"),
]


def _make_expert_conversation(
    wo_dict: dict[str, Any],
    controller: CapacityController,
    *,
    inject_stale_for_second: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """用确定性专家策略执行工具，生成严格符合 OpenAI/Qwen2.5 格式的多轮训练对话。"""
    runtime = AgentToolRuntime(controller)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                "请处理以下来自运维智能体的 A2A 工单，按优先级逐条调用工具完成处置：\n"
                + json.dumps(wo_dict, ensure_ascii=False, indent=2)
            ),
        },
    ]

    def _call_and_record(fn_name: str, args: dict[str, Any], call_idx: int) -> dict[str, Any]:
        tc_id = f"call_{call_idx}_{fn_name}"
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": tc_id,
                        "type": "function",
                        "function": {"name": fn_name, "arguments": args},
                    }
                ],
            }
        )
        res = runtime.execute_tool(fn_name, args)
        messages.append(
            {
                "role": "tool",
                "tool_call_id": tc_id,
                "name": fn_name,
                "content": json.dumps(res, ensure_ascii=False),
            }
        )
        return res

    call_seq = 0
    req_seq = 0
    actions_taken: list[str] = []
    affected = wo_dict["affectedServices"]

    # 可选：为多业务工单注入真实 stale_candidate -> 重查 find_paths -> apply_path 的自愈示范
    stale_prefetched: dict[str, str] = {}
    if inject_stale_for_second and len(affected) >= 2:
        first_sid = affected[0]["serviceId"]
        second_sid = affected[1]["serviceId"]
        call_seq += 1
        fp1 = _call_and_record("find_paths", {"service_id": first_sid}, call_seq)
        call_seq += 1
        fp2 = _call_and_record("find_paths", {"service_id": second_sid}, call_seq)
        if fp1.get("searchStatus") == "FOUND" and fp1.get("candidates"):
            req_seq += 1
            call_seq += 1
            _call_and_record(
                "apply_path",
                {
                    "service_id": first_sid,
                    "candidate_id": fp1["candidates"][0]["candidateId"],
                    "request_id": f"req-{req_seq}",
                },
                call_seq,
            )
            actions_taken.append("APPLY")
        else:
            call_seq += 1
            _call_and_record("defer_service", {"service_id": first_sid, "reason": "no_feasible_path"}, call_seq)
            actions_taken.append("DEFER")

        # 刻意示范：拿旧版本 candidate 提交触发 stale_candidate -> 立刻重新 find_paths 再提交！
        if fp2.get("searchStatus") == "FOUND" and fp2.get("candidates"):
            stale_cid = fp2["candidates"][0]["candidateId"]
            req_seq += 1
            call_seq += 1
            res_stale = _call_and_record(
                "apply_path",
                {"service_id": second_sid, "candidate_id": stale_cid, "request_id": f"req-{req_seq}"},
                call_seq,
            )
            if res_stale.get("error") == "stale_candidate":
                call_seq += 1
                fp2_new = _call_and_record("find_paths", {"service_id": second_sid}, call_seq)
                if fp2_new.get("searchStatus") == "FOUND" and fp2_new.get("candidates"):
                    req_seq += 1
                    call_seq += 1
                    _call_and_record(
                        "apply_path",
                        {
                            "service_id": second_sid,
                            "candidate_id": fp2_new["candidates"][0]["candidateId"],
                            "request_id": f"req-{req_seq}",
                        },
                        call_seq,
                    )
                    actions_taken.append("STALE_RECOVER")
                else:
                    call_seq += 1
                    _call_and_record(
                        "defer_service",
                        {"service_id": second_sid, "reason": "capacity_insufficient_after_refresh"},
                        call_seq,
                    )
                    actions_taken.append("STALE_DEFER")
        else:
            call_seq += 1
            _call_and_record("defer_service", {"service_id": second_sid, "reason": "no_feasible_path"}, call_seq)
            actions_taken.append("DEFER")
        category_tag = "stale_retry"
    else:
        for item in affected:
            sid = item["serviceId"]
            if item["endpointOffline"]:
                call_seq += 1
                _call_and_record("defer_service", {"service_id": sid, "reason": "endpoint_offline"}, call_seq)
                actions_taken.append("DEFER_OFFLINE")
            elif item["currentPathValid"]:
                call_seq += 1
                _call_and_record("keep_path", {"service_id": sid, "reason": "current_path_meets_qos"}, call_seq)
                actions_taken.append("KEEP")
            else:
                call_seq += 1
                fp = _call_and_record("find_paths", {"service_id": sid}, call_seq)
                if fp.get("searchStatus") == "FOUND" and fp.get("candidates"):
                    req_seq += 1
                    call_seq += 1
                    res = _call_and_record(
                        "apply_path",
                        {
                            "service_id": sid,
                            "candidate_id": fp["candidates"][0]["candidateId"],
                            "request_id": f"req-{req_seq}",
                        },
                        call_seq,
                    )
                    if res.get("accepted"):
                        actions_taken.append("ADMIT" if item["currentPath"] is None else "REROUTE")
                    else:
                        call_seq += 1
                        _call_and_record("defer_service", {"service_id": sid, "reason": str(res.get("error"))}, call_seq)
                        actions_taken.append("DEFER")
                else:
                    call_seq += 1
                    _call_and_record(
                        "defer_service",
                        {"service_id": sid, "reason": str(fp.get("searchStatus", "no_feasible_path")).lower()},
                        call_seq,
                    )
                    actions_taken.append("DEFER_NOPATH")

        if len(affected) > 1:
            category_tag = "multi_service_mixed"
        else:
            category_tag = actions_taken[0] if actions_taken else "other"

    messages.append(
        {
            "role": "assistant",
            "content": f"全部 {len(affected)} 条受影响业务已按约束完成处置（{', '.join(actions_taken)}）。",
        }
    )
    return messages, category_tag


def _sample_real_trajectories(
    project_root: Path,
    scenario_pairs: list[tuple[str, str]],
    *,
    max_per_category: int,
    rng: random.Random,
) -> list[dict[str, Any]]:
    ops = OpsAgent()
    buckets: dict[str, list[dict[str, Any]]] = {}

    for suite_id, sce_id in scenario_pairs:
        sce_dir = project_root / "data/data/scenarios" / suite_id / sce_id
        for script_num in range(1, 11):
            script_rel = f"scripts/script-{script_num:02d}.json"
            scenario = load_scenario(sce_dir, script_rel)
            graph = NetworkGraph.from_scenario(scenario)

            # 仅跟踪该场景的测试业务（10~50条），速度快且高代表性
            test_svcs = {sid: svc for sid, svc in scenario.services.items() if svc.category == "test"}
            ctrl = CapacityController(graph, test_svcs, capacity_mode=CAPACITY_MODE_UNDIRECTED)

            # 初始为每条测试业务分配一条可行路
            for sid in sorted(test_svcs.keys()):
                sr = search_feasible_paths(ctrl.graph, test_svcs[sid], max_candidates=1, max_expansions=3000)
                if sr.status == SEARCH_STATUS_FOUND and sr.candidates:
                    best = sr.candidates[0].evaluation
                    ok, _ = ctrl.ledger.reserve_path(ctrl.graph, test_svcs[sid], best.link_ids, best.node_ids)
                    if ok:
                        ctrl.active_paths[sid] = best.link_ids
                        ctrl.active_nodes[sid] = best.node_ids

            batches = _group_events_by_time(scenario.events)
            for time_sec, batch in batches:
                newly_added: set[str] = set()
                touched_links: set[str] = set()
                touched_nodes: set[str] = set()
                for ev in batch:
                    ctrl.graph.apply_event(ev)
                    if ev.event_type in {"link_param_change", "link_state"}:
                        touched_links.add(str(ev.attrs["linkId"]))
                    elif ev.event_type in {"node_offline", "node_online"}:
                        touched_nodes.add(str(ev.attrs["nodeId"]))
                    elif ev.event_type == "service_adjust" and ev.attrs.get("op") == "add":
                        nsvc = parse_added_service_from_event(ev, set(ctrl.graph.nodes.keys()))
                        ctrl.services[nsvc.service_id] = nsvc
                        ctrl.active_paths[nsvc.service_id] = None
                        ctrl.active_nodes[nsvc.service_id] = ()
                        newly_added.add(nsvc.service_id)

                ctrl.bump_state_version()

                # 选出本秒受影响的业务（含 1 条健康对照业务用于训练 KEEP）
                impacted: list[str] = list(newly_added)
                healthy_pool: list[str] = []
                for sid, svc in ctrl.services.items():
                    if sid in newly_added:
                        continue
                    cur = ctrl.active_paths.get(sid)
                    if svc.src_node_id in touched_nodes or svc.dst_node_id in touched_nodes:
                        impacted.append(sid)
                    elif cur and (any(l in touched_links for l in cur) or any(n in touched_nodes for n in ctrl.active_nodes.get(sid, ()))):
                        impacted.append(sid)
                    elif cur is None and any(ev.event_type in {"link_state", "link_param_change"} for ev in batch):
                        impacted.append(sid)
                    elif cur and evaluate_path(ctrl.graph, svc, cur).passed:
                        healthy_pool.append(sid)

                # 单业务采样 + 少量 2~3 业务混合采样
                sample_groups: list[list[str]] = []
                for sid in impacted[:4]:
                    sample_groups.append([sid])
                if healthy_pool and rng.random() < 0.35:
                    sample_groups.append([rng.choice(healthy_pool)])
                if len(impacted) >= 2 and healthy_pool and rng.random() < 0.35:
                    sample_groups.append([impacted[0], rng.choice(healthy_pool)])

                for grp in sample_groups:
                    # 在独立副本上生成干净的专家轨迹
                    sub_svcs = {s: ctrl.services[s] for s in grp}
                    sub_ctrl = CapacityController(ctrl.graph.clone(), sub_svcs, capacity_mode=CAPACITY_MODE_UNDIRECTED)
                    for s in grp:
                        p = ctrl.active_paths.get(s)
                        if p:
                            ev_p = evaluate_path(sub_ctrl.graph, sub_svcs[s], p)
                            if ev_p.structural_valid:
                                sub_ctrl.active_paths[s] = p
                                sub_ctrl.active_nodes[s] = ev_p.node_ids
                                if ev_p.passed:
                                    sub_ctrl.ledger.reserve_path(sub_ctrl.graph, sub_svcs[s], p, ev_p.node_ids)
                            else:
                                sub_ctrl.active_paths[s] = p
                                sub_ctrl.active_nodes[s] = ctrl.active_nodes.get(s, ())
                    sub_ctrl.state_version = ctrl.state_version

                    wo = ops.diagnose(
                        sub_ctrl,
                        work_order_id=f"{sce_id}-s{script_num:02d}-t{time_sec}",
                        time_sec=time_sec,
                        events=batch,
                        target_service_ids=grp,
                        newly_added_ids=newly_added & set(grp),
                    )
                    msgs, cat_tag = _make_expert_conversation(wo.to_dict(), sub_ctrl)
                    bucket = buckets.setdefault(cat_tag, [])
                    if len(bucket) < max_per_category:
                        bucket.append(
                            {
                                "id": f"{suite_id}_{sce_id}_s{script_num:02d}_t{time_sec}_{'_'.join(grp)}",
                                "category": cat_tag,
                                "messages": msgs,
                            }
                        )

                # 同步推进主控制器状态，让后续时刻状态真实演进
                for sid in sorted(set(impacted)):
                    svc = ctrl.services[sid]
                    cur = ctrl.active_paths.get(sid)
                    if cur and evaluate_path(ctrl.graph, svc, cur).passed:
                        continue
                    ctrl.ledger.release(sid)
                    ctrl.active_paths[sid] = None
                    ctrl.active_nodes[sid] = ()
                    if ctrl.graph.nodes[svc.src_node_id].status == "online" and ctrl.graph.nodes[svc.dst_node_id].status == "online":
                        sr = search_feasible_paths(
                            ctrl.graph, svc, max_candidates=1, max_expansions=2000,
                            available_bw_fn=ctrl.ledger.make_available_bw_fn(ctrl.graph, exclude_service_id=sid),
                        )
                        if sr.status == SEARCH_STATUS_FOUND and sr.candidates:
                            best = sr.candidates[0].evaluation
                            ok, _ = ctrl.ledger.reserve_path(ctrl.graph, svc, best.link_ids, best.node_ids)
                            if ok:
                                ctrl.active_paths[sid] = best.link_ids
                                ctrl.active_nodes[sid] = best.node_ids

    all_items: list[dict[str, Any]] = []
    for items in buckets.values():
        all_items.extend(items)
    return all_items


def _generate_synthetic_contention_trajectories(count: int, rng: random.Random) -> list[dict[str, Any]]:
    """合成多业务抢带宽 + stale_candidate 刷新重试的专项专家轨迹（根治 1.5B case-06 痛点）。"""
    ops = OpsAgent()
    results: list[dict[str, Any]] = []
    for i in range(count):
        has_backup = (i % 3 != 0)
        cap_shared = rng.choice([8_000_000, 10_000_000, 12_000_000])
        bw_req = int(cap_shared * 0.6)
        prio_hi = rng.randint(6, 8)
        prio_lo = rng.randint(1, 4)

        nodes = {
            "U1": Node("U1", "源", "uav", "10.0.0.1", "255.255.0.0", Position(0.0, 0.0)),
            "G1": Node("G1", "中继1", "ground", "10.0.1.1", "255.255.0.0", Position(1000.0, 0.0)),
            "G2": Node("G2", "中继2", "ground", "10.0.1.2", "255.255.0.0", Position(2000.0, 0.0)),
            "G3": Node("G3", "备用", "ground", "10.0.1.3", "255.255.0.0", Position(1500.0, 1000.0)),
            "U2": Node("U2", "宿", "uav", "10.0.0.2", "255.255.0.0", Position(3000.0, 0.0)),
        }
        links = {
            "L_IN": Link("L_IN", "5g", "U1", "G1", LinkParams(2.0, 1.0, 30_000_000, 1e-6, 0.001)),
            "L_SHARED": Link("L_SHARED", "5g", "G1", "G2", LinkParams(2.0, 1.0, cap_shared, 1e-6, 0.001)),
            "L_OUT": Link("L_OUT", "5g", "G2", "U2", LinkParams(2.0, 1.0, 30_000_000, 1e-6, 0.001)),
        }
        if has_backup:
            links["L_ALT1"] = Link("L_ALT1", "microwave", "G1", "G3", LinkParams(8.0, 1.5, cap_shared, 2e-6, 0.002))
            links["L_ALT2"] = Link("L_ALT2", "microwave", "G3", "G2", LinkParams(8.0, 1.5, cap_shared, 2e-6, 0.002))

        sid_hi = f"TSV_H{i:02d}"
        sid_lo = f"TSV_L{i:02d}"
        services = {
            sid_hi: Service(sid_hi, "test", "video", "U1", "U2", QoSRequirement(200.0, 50.0, bw_req, 1e-3, 0.05), priority=prio_hi),
            sid_lo: Service(sid_lo, "test", "video", "U1", "U2", QoSRequirement(200.0, 50.0, bw_req, 1e-3, 0.05), priority=prio_lo),
        }
        graph = NetworkGraph(f"syn_{i}", {"w": 4000.0, "h": 4000.0}, nodes, links)
        ctrl = CapacityController(graph, services, capacity_mode=CAPACITY_MODE_UNDIRECTED)
        ev = ScriptEvent(0, 100 + i * 5, "link_param_change", {
            "linkId": "L_SHARED", "delayMs": 2.0, "jitterMs": 1.0,
            "bandwidthBps": cap_shared, "ber": 1e-6, "packetLossRate": 0.001,
        })
        wo = ops.diagnose(
            ctrl,
            work_order_id=f"syn-stale-{i:03d}",
            time_sec=ev.time,
            events=[ev],
            target_service_ids=[sid_hi, sid_lo],
        )
        # 一半示范顺序查一个交一个，一半示范触发 stale_candidate 后刷新重试！
        msgs, cat_tag = _make_expert_conversation(wo.to_dict(), ctrl, inject_stale_for_second=(i % 2 == 0))
        results.append({"id": f"syn_contention_{i:03d}", "category": cat_tag, "messages": msgs})
    return results


def build_unseen_holdout_24_cases(project_root: Path, out_path: Path) -> list[dict[str, Any]]:
    """从严格未见过的 conf01/sce07..10 场景构造 24 道全题型留出盲测题。"""
    cases: list[dict[str, Any]] = []
    cid_num = 1

    for suite_id, sce_id in HOLDOUT_SCENARIOS:
        sce_dir = project_root / "data/data/scenarios" / suite_id / sce_id
        for script_num in range(1, 11):
            if len(cases) >= 24:
                break
            script_rel = f"scripts/script-{script_num:02d}.json"
            scenario = load_scenario(sce_dir, script_rel)
            graph = NetworkGraph.from_scenario(scenario)
            ordered = sorted(scenario.events, key=lambda e: (e.time, e.index))

            # 1) 寻找新业务接入题
            for ev in ordered:
                if ev.event_type == "service_adjust" and ev.attrs.get("op") == "add":
                    nsvc = parse_added_service_from_event(ev, set(graph.nodes.keys()))
                    # 确认该时刻该业务确实有可行路
                    g_tmp = graph.clone()
                    for prev in ordered:
                        if prev.time <= ev.time:
                            g_tmp.apply_event(prev)
                    sr = search_feasible_paths(g_tmp, nsvc, max_candidates=1, max_expansions=3000)
                    if sr.status == SEARCH_STATUS_FOUND:
                        cases.append({
                            "caseId": f"holdout-{cid_num:02d}-{sce_id}-s{script_num:02d}-admit",
                            "split": "holdout",
                            "caseCategory": "dynamic_service_add",
                            "kind": "real_scenario",
                            "scenarioDir": f"data/data/scenarios/{suite_id}/{sce_id}",
                            "scriptFile": script_rel,
                            "eventTimeSec": ev.time,
                            "replayBeforeTarget": True,
                            "targetServiceIds": [nsvc.service_id],
                            "expectedDisposition": {nsvc.service_id: "ADMIT_OR_RECOVER_VALID"},
                        })
                        cid_num += 1
                        break

            # 2) 寻找节点下线端点题
            if len(cases) < 24:
                for ev in ordered:
                    if ev.event_type == "node_offline":
                        off_nid = str(ev.attrs["nodeId"])
                        matching = [
                            s for s in scenario.services.values()
                            if s.category == "test" and (s.src_node_id == off_nid or s.dst_node_id == off_nid)
                        ]
                        if matching:
                            target_svc = matching[0]
                            cases.append({
                                "caseId": f"holdout-{cid_num:02d}-{sce_id}-s{script_num:02d}-offline",
                                "split": "holdout",
                                "caseCategory": "endpoint_offline",
                                "kind": "real_scenario",
                                "scenarioDir": f"data/data/scenarios/{suite_id}/{sce_id}",
                                "scriptFile": script_rel,
                                "eventTimeSec": ev.time,
                                "eventIndices": [ev.index],
                                "targetServiceIds": [target_svc.service_id],
                                "autoInitPaths": True,
                                "expectedDisposition": {target_svc.service_id: "DEFER_NO_COMMIT"},
                            })
                            cid_num += 1
                            break

            # 3) 寻找健康保持题（挑一条路径不经过首条事件链路的测试业务）
            if len(cases) < 24 and ordered and ordered[0].event_type == "link_param_change":
                ev0 = ordered[0]
                mod_lid = str(ev0.attrs["linkId"])
                for svc in sorted(scenario.services.values(), key=lambda x: x.service_id):
                    if svc.category != "test":
                        continue
                    sr = search_feasible_paths(graph, svc, max_candidates=1, max_expansions=3000)
                    if sr.status == SEARCH_STATUS_FOUND and mod_lid not in sr.candidates[0].evaluation.link_ids:
                        pinned_links = list(sr.candidates[0].evaluation.link_ids)
                        cases.append({
                            "caseId": f"holdout-{cid_num:02d}-{sce_id}-s{script_num:02d}-keep",
                            "split": "holdout",
                            "caseCategory": "healthy_keep",
                            "kind": "real_scenario",
                            "scenarioDir": f"data/data/scenarios/{suite_id}/{sce_id}",
                            "scriptFile": script_rel,
                            "eventTimeSec": ev0.time,
                            "eventIndices": [ev0.index],
                            "targetServiceIds": [svc.service_id],
                            "initialPaths": {svc.service_id: pinned_links},
                            "expectedDisposition": {svc.service_id: "KEEP_ORIGINAL"},
                        })
                        cid_num += 1
                        break

    cases = cases[:24]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for c in cases:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
    return cases


def build_sft_datasets(project_root: Path, out_dir: Path, seed: int = 42) -> dict[str, Any]:
    rng = random.Random(seed)
    out_dir.mkdir(parents=True, exist_ok=True)

    dev_real = _sample_real_trajectories(project_root, DEV_SCENARIOS, max_per_category=85, rng=rng)
    dev_syn = _generate_synthetic_contention_trajectories(90, rng=rng)
    train_data = dev_real + dev_syn
    rng.shuffle(train_data)

    val_real = _sample_real_trajectories(project_root, VAL_SCENARIOS, max_per_category=14, rng=rng)
    val_syn = _generate_synthetic_contention_trajectories(12, rng=rng)
    val_data = val_real + val_syn
    rng.shuffle(val_data)

    train_path = out_dir / "train.jsonl"
    val_path = out_dir / "val.jsonl"
    with train_path.open("w", encoding="utf-8") as fh:
        for item in train_data:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    with val_path.open("w", encoding="utf-8") as fh:
        for item in val_data:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")

    holdout_path = project_root / "offline/cases/p3_holdout_24.jsonl"
    holdout_cases = build_unseen_holdout_24_cases(project_root, holdout_path)

    return {
        "trainFile": str(train_path),
        "valFile": str(val_path),
        "holdoutCasesFile": str(holdout_path),
        "trainCount": len(train_data),
        "valCount": len(val_data),
        "holdoutCaseCount": len(holdout_cases),
        "trainCategories": dict(Counter(x["category"] for x in train_data)),
        "valCategories": dict(Counter(x["category"] for x in val_data)),
        "holdoutCategories": dict(Counter(x["caseCategory"] for x in holdout_cases)),
    }


if __name__ == "__main__":
    root = find_project_root()
    summary = build_sft_datasets(root, root / "offline/runs/sft_1_5b")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
