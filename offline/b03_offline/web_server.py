"""B03 离线可视化沙盘轻量 Web 服务（纯 Python 标准库 http.server）。

直接复用 b03_offline 的 data_loader / graph / qos / path_search / capacity / replay 引擎，
提供逐时刻快照 API，供前端 Linear/Vercel（awesome-design-md 风格）网页交互式回放与查看。
"""

from __future__ import annotations

import json
import mimetypes
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .agents import (
    DecisionBackend,
    FallbackDecisionBackend,
    MockLLMBackend,
    OpenAICompatibleLLMBackend,
    OpsAgent,
    ResCtlAgent,
    RuleDecisionBackend,
    _urlopen_no_local_proxy,
)
from .benchmark import (
    _prepare_case_environment,
    grade_case_execution,
    load_benchmark_cases,
)
from .capacity import (
    CAPACITY_MODE_DIRECTIONAL,
    CAPACITY_MODE_UNDIRECTED,
    PRIORITY_POLICY_ONLY,
    PRIORITY_POLICY_TEST_FIRST,
    make_slot_key,
)
from .data_loader import (
    DataValidationError,
    discover_offline_scripts,
    find_project_root,
    load_scenario,
    parse_added_service_from_event,
)
from .qos import evaluate_path
from .replay import (
    P1_SCOPE_NOTICE,
    P2_SCOPE_NOTICE,
    ReplayConfig,
    TimelineReplayer,
    _group_events_by_time,
)
from .stories import build_all_stories
from .verifier import compute_source_hashes

PRESETS: list[dict[str, Any]] = [
    {
        "id": "p0-tsv0001-180s",
        "name": "P0 经典：TSV0001 第 180 秒误码换路",
        "badge": "P0",
        "description": "单业务 TSV0001 从候选 3 出发，第 180 秒 L00003 误码飙升至 7e-5，整条路超限自动绕行。",
        "suiteId": "sce20261010-conf02",
        "scenarioId": "sce01",
        "scriptId": "script-01",
        "categories": ["test"],
        "serviceIds": ["TSV0001"],
        "initialPaths": {
            "TSV0001": ["L00021", "L00005", "L00008", "L00003", "L00002", "L00029"]
        },
        "enableCapacity": False,
        "capacityMode": CAPACITY_MODE_UNDIRECTED,
        "priorityPolicy": PRIORITY_POLICY_ONLY,
        "focusTickTime": 180,
        "focusServiceId": "TSV0001",
    },
    {
        "id": "p1-script08-recover",
        "name": "P1 断链与同秒恢复：script-08",
        "badge": "P1",
        "description": "10 条测试业务完整时间轴：899s L00009 断开、1560s 同秒 6 事件含 L00009 恢复并更新为 11 Mbps。",
        "suiteId": "sce20261010-conf02",
        "scenarioId": "sce01",
        "scriptId": "script-08",
        "categories": ["test"],
        "serviceIds": None,
        "initialPaths": None,
        "enableCapacity": False,
        "capacityMode": CAPACITY_MODE_UNDIRECTED,
        "priorityPolicy": PRIORITY_POLICY_ONLY,
        "focusTickTime": 899,
        "focusServiceId": "TSV0001",
    },
    {
        "id": "p1-script03-offline",
        "name": "P1 端点下线与移动边界：script-03",
        "badge": "P1",
        "description": "180s node_move 坐标更新、551s UAV0006 下线（TSV0007 识别端点下线免无效换路）、815s 离线端点新业务。",
        "suiteId": "sce20261010-conf02",
        "scenarioId": "sce01",
        "scriptId": "script-03",
        "categories": ["test"],
        "serviceIds": None,
        "initialPaths": None,
        "enableCapacity": False,
        "capacityMode": CAPACITY_MODE_UNDIRECTED,
        "priorityPolicy": PRIORITY_POLICY_ONLY,
        "focusTickTime": 551,
        "focusServiceId": "TSV0007",
    },
    {
        "id": "p2-sce01-contention",
        "name": "P2 抢带宽大战：40 条全业务共享账本",
        "badge": "P2",
        "description": "30 背景 + 10 测试业务同网竞争带宽，双出口分向计账 + 测试优先策略，实时查看每条链路利用率与零超容验收。",
        "suiteId": "sce20261010-conf02",
        "scenarioId": "sce01",
        "scriptId": "script-01",
        "categories": ["all"],
        "serviceIds": None,
        "initialPaths": None,
        "enableCapacity": True,
        "capacityMode": CAPACITY_MODE_DIRECTIONAL,
        "priorityPolicy": PRIORITY_POLICY_TEST_FIRST,
        "focusTickTime": 180,
        "focusServiceId": "TSV0001",
    },
]


def _capture_frame(
    replayer: TimelineReplayer,
    *,
    time_sec: int,
    label: str,
    events_applied: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    evictions: list[dict[str, Any]],
    changed_link_ids: set[str],
    changed_node_ids: set[str],
) -> dict[str, Any]:
    """抓取当前时刻的完整前端渲染快照（节点、链路、利用率、业务路径与五项 QoS）。"""
    nodes_out: dict[str, dict[str, Any]] = {}
    for nid, node in sorted(replayer.graph.nodes.items()):
        nodes_out[nid] = {
            "nodeId": nid,
            "name": node.name,
            "nodeType": node.node_type,
            "x": node.position.x,
            "y": node.position.y,
            "status": node.status,
            "ip": node.ip,
        }

    links_out: dict[str, dict[str, Any]] = {}
    oversubscribed_slots = 0
    for lid, link in sorted(replayer.graph.links.items()):
        cap = link.params.bandwidth_bps
        reserved_total = 0
        util = 0.0
        dir_usage: dict[str, int] = {}
        if replayer.ledger is not None:
            if replayer.ledger.capacity_mode == CAPACITY_MODE_DIRECTIONAL:
                fwd = replayer.ledger.reserved_on_slot(
                    make_slot_key(lid, link.src_node_id, link.dst_node_id, CAPACITY_MODE_DIRECTIONAL)
                )
                rev = replayer.ledger.reserved_on_slot(
                    make_slot_key(lid, link.dst_node_id, link.src_node_id, CAPACITY_MODE_DIRECTIONAL)
                )
                dir_usage = {
                    f"{link.src_node_id}->{link.dst_node_id}": fwd,
                    f"{link.dst_node_id}->{link.src_node_id}": rev,
                }
                reserved_total = max(fwd, rev)
                if fwd > cap:
                    oversubscribed_slots += 1
                if rev > cap:
                    oversubscribed_slots += 1
                util = reserved_total / cap if cap > 0 else 0.0
            else:
                used = replayer.ledger.reserved_on_slot((lid, "*", "*"))
                reserved_total = used
                if used > cap:
                    oversubscribed_slots += 1
                util = used / cap if cap > 0 else 0.0

        links_out[lid] = {
            "linkId": lid,
            "linkType": link.link_type,
            "srcNodeId": link.src_node_id,
            "dstNodeId": link.dst_node_id,
            "status": link.status,
            "params": link.params.to_dict(),
            "reservedBps": reserved_total,
            "remainingBps": max(0, cap - reserved_total) if replayer.ledger is not None else cap,
            "utilization": round(util, 4),
            "directionUsage": dir_usage,
            "activeServiceCount": len(replayer.link_to_services.get(lid, ())),
        }

    services_out: dict[str, dict[str, Any]] = {}
    active_test = total_test = active_bg = total_bg = 0
    for sid in sorted(replayer.services.keys()):
        svc = replayer.services[sid]
        status = replayer.service_status.get(sid, "UNKNOWN")
        path = replayer.active_paths.get(sid)
        if svc.category == "test":
            total_test += 1
            if status == "ACTIVE":
                active_test += 1
        else:
            total_bg += 1
            if status == "ACTIVE":
                active_bg += 1

        eval_dict: dict[str, Any] | None = None
        if path:
            eval_dict = evaluate_path(replayer.graph, svc, path, require_simple=True).to_dict()

        services_out[sid] = {
            "serviceId": sid,
            "category": svc.category,
            "serviceType": svc.service_type,
            "srcNodeId": svc.src_node_id,
            "dstNodeId": svc.dst_node_id,
            "priority": svc.priority,
            "requirement": svc.requirement.to_dict(),
            "status": status,
            "activePath": list(path) if path else None,
            "activeNodes": list(replayer.active_nodes.get(sid, ())),
            "evaluation": eval_dict,
        }

    return {
        "timeSec": time_sec,
        "label": label,
        "afterNodeMove": replayer.node_move_seen,
        "nodes": nodes_out,
        "links": links_out,
        "services": services_out,
        "eventsApplied": events_applied,
        "decisions": decisions,
        "capacityEvictions": evictions,
        "changedLinkIds": sorted(changed_link_ids),
        "changedNodeIds": sorted(changed_node_ids),
        "summary": {
            "activeTest": active_test,
            "totalTest": total_test,
            "activeBackground": active_bg,
            "totalBackground": total_bg,
            "decisionCount": len(decisions),
            "evictionCount": len(evictions),
            "oversubscribedSlots": oversubscribed_slots,
        },
    }


def simulate_with_frames(
    project_root: Path,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """按请求配置运行真实 P0/P1/P2 引擎并返回逐时刻可视化帧序列。"""
    suite_id = str(payload.get("suiteId") or "sce20261010-conf02")
    scenario_id = str(payload.get("scenarioId") or "sce01")
    script_id = str(payload.get("scriptId") or "script-01")
    if not script_id.endswith(".json"):
        script_rel = f"scripts/{script_id}.json"
    else:
        script_rel = f"scripts/{script_id}"

    scenario_dir = (project_root / "data/data/scenarios" / suite_id / scenario_id).resolve()
    scenario = load_scenario(scenario_dir, script_rel)
    hashes_before = compute_source_hashes(
        scenario.topology_path,
        scenario.service_path,
        scenario.script_path,
    )

    cats_raw = payload.get("categories") or ["test"]
    if isinstance(cats_raw, str):
        cats = tuple(c.strip() for c in cats_raw.split(",") if c.strip())
    else:
        cats = tuple(str(c) for c in cats_raw)

    sids_raw = payload.get("serviceIds")
    sids = tuple(str(s) for s in sids_raw) if sids_raw else None

    init_paths_raw = payload.get("initialPaths")
    init_paths = (
        {str(k): tuple(str(x) for x in v) for k, v in init_paths_raw.items()}
        if isinstance(init_paths_raw, dict)
        else None
    )

    enable_capacity = bool(payload.get("enableCapacity", False))
    capacity_mode = str(payload.get("capacityMode") or CAPACITY_MODE_UNDIRECTED)
    priority_policy = str(payload.get("priorityPolicy") or PRIORITY_POLICY_ONLY)

    cfg = ReplayConfig(
        categories=cats,
        service_ids=sids,
        initial_paths=init_paths,
        max_candidates=int(payload.get("maxCandidates", 3)),
        max_expansions=int(payload.get("maxExpansions", 5000)),
        max_hops=int(payload.get("maxHops", 16)),
        enable_capacity=enable_capacity,
        capacity_mode=capacity_mode,
        priority_policy=priority_policy,
    )
    replayer = TimelineReplayer(scenario, config=cfg)
    replayer.initialize()

    frames: list[dict[str, Any]] = [
        _capture_frame(
            replayer,
            time_sec=0,
            label="T=0s 开局",
            events_applied=[],
            decisions=[],
            evictions=[],
            changed_link_ids=set(),
            changed_node_ids=set(),
        )
    ]

    batches = _group_events_by_time(scenario.events)
    total_reroutes = 0
    total_keeps = 0
    total_admits = 0
    total_recovers = 0

    for time_sec, batch in batches:
        applied_events: list[dict[str, Any]] = []
        affected_triggers: dict[str, list[str]] = {}
        newly_added_ids: set[str] = set()
        changed_links: set[str] = set()
        changed_nodes: set[str] = set()
        stop_this_tick = False

        for ev in batch:
            diff = replayer.graph.apply_event(ev)
            applied_events.append(
                {
                    "eventIndex": ev.index,
                    "time": ev.time,
                    "eventType": ev.event_type,
                    "attrs": dict(ev.attrs),
                    "diff": diff,
                }
            )
            if ev.event_type == "link_param_change":
                lid = str(ev.attrs["linkId"])
                changed_links.add(lid)
                for sid in set(replayer.link_to_services.get(lid, ())):
                    affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:link_param_change({lid})")
                for sid in replayer._all_deferred_services():
                    affected_triggers.setdefault(sid, []).append(
                        f"event[{ev.index}]:link_param_change_recheck({lid})"
                    )
            elif ev.event_type == "link_state":
                lid = str(ev.attrs["linkId"])
                state = str(ev.attrs["state"])
                changed_links.add(lid)
                if state == "down":
                    for sid in set(replayer.link_to_services.get(lid, ())):
                        affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:link_down({lid})")
                elif state == "up":
                    for sid in replayer._all_deferred_services():
                        affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:link_up({lid})")
            elif ev.event_type == "node_offline":
                nid = str(ev.attrs["nodeId"])
                changed_nodes.add(nid)
                for sid in replayer._find_services_using_node_or_endpoint(nid):
                    affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:node_offline({nid})")
            elif ev.event_type == "node_online":
                nid = str(ev.attrs["nodeId"])
                changed_nodes.add(nid)
                for sid in replayer._all_deferred_services():
                    affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:node_online({nid})")
            elif ev.event_type == "node_move":
                nid = str(ev.attrs["nodeId"])
                changed_nodes.add(nid)
                if not replayer.node_move_seen:
                    replayer.node_move_seen = True
                    replayer.first_node_move_time_sec = time_sec
            elif ev.event_type == "service_adjust" and ev.attrs.get("op") == "add":
                new_svc = parse_added_service_from_event(ev, set(replayer.graph.nodes.keys()))
                if replayer._should_track_service(new_svc):
                    replayer.services[new_svc.service_id] = new_svc
                    replayer.active_paths[new_svc.service_id] = None
                    replayer.active_nodes[new_svc.service_id] = ()
                    newly_added_ids.add(new_svc.service_id)
                    affected_triggers.setdefault(new_svc.service_id, []).append(
                        f"event[{ev.index}]:service_add({new_svc.service_id})"
                    )
            elif ev.event_type == "stop":
                stop_this_tick = True
                replayer.stopped_by_event = True
                replayer.stop_event_time_sec = time_sec

        decisions: list[dict[str, Any]] = []
        evictions: list[dict[str, Any]] = []
        if not stop_this_tick:
            if cfg.enable_capacity:
                decisions, evictions = replayer._process_capacity_tick(affected_triggers, newly_added_ids)
            else:
                for sid in replayer._ordered_service_ids(set(affected_triggers.keys())):
                    decisions.append(
                        replayer._decide_single_flow(
                            sid,
                            is_newly_added=(sid in newly_added_ids),
                            trigger_reasons=affected_triggers[sid],
                        )
                    )

            for d in decisions:
                act = d["action"]
                if act == "REROUTE":
                    total_reroutes += 1
                elif act == "KEEP":
                    total_keeps += 1
                elif act == "ADMIT":
                    total_admits += 1
                elif act == "RECOVER":
                    total_recovers += 1

        frames.append(
            _capture_frame(
                replayer,
                time_sec=time_sec,
                label=f"T={time_sec}s",
                events_applied=applied_events,
                decisions=decisions,
                evictions=evictions,
                changed_link_ids=changed_links,
                changed_node_ids=changed_nodes,
            )
        )
        if stop_this_tick:
            break

    verification = replayer._verify_final_state(hashes_before)
    return {
        "suiteId": suite_id,
        "scenarioId": scenario_id,
        "scriptId": script_id.replace(".json", ""),
        "area": scenario.area,
        "calculationScope": (
            "p2_timeline_multi_service_capacity_replay"
            if enable_capacity
            else "p1_timeline_single_flow_config_replay"
        ),
        "scopeNotice": P2_SCOPE_NOTICE if enable_capacity else P1_SCOPE_NOTICE,
        "config": {
            "categories": list(cats),
            "serviceIds": list(sids) if sids else None,
            "enableCapacity": enable_capacity,
            "capacityMode": capacity_mode,
            "priorityPolicy": priority_policy,
            "usedReferencePathsFile": False,
        },
        "totals": {
            "events": len(scenario.events),
            "ticks": len(frames) - 1,
            "reroutes": total_reroutes,
            "keeps": total_keeps,
            "admits": total_admits,
            "recovers": total_recovers,
            "capacityEvictions": replayer.total_capacity_evictions,
        },
        "nodeMoveBoundary": {
            "nodeMoveOccurred": replayer.node_move_seen,
            "firstNodeMoveTimeSec": replayer.first_node_move_time_sec,
        },
        "independentVerification": verification,
        "frames": frames,
    }


def build_catalog(project_root: Path) -> dict[str, Any]:
    items = discover_offline_scripts(project_root)
    suites: dict[str, dict[str, list[str]]] = {}
    for item in items:
        suites.setdefault(item["suiteId"], {}).setdefault(item["scenarioId"], []).append(item["scriptId"])
    return {
        "presets": PRESETS,
        "suites": suites,
        "totalScripts": len(items),
    }


DEFAULT_LLM_BASE_URL = "http://127.0.0.1:18080/v1"
DEFAULT_LLM_MODEL = "qwen2.5-0.5b-b03-sft-v2"


_CATEGORY_LABELS_ZH: dict[str, str] = {
    "link_degrade_reroute": "链路劣化换路",
    "healthy_keep": "健康保持原路",
    "dynamic_service_add": "动态新业务接入",
    "endpoint_offline": "端点离线暂缓",
    "link_down_and_recover": "断链同秒恢复",
    "bandwidth_contention_and_stale": "10M 抢带宽 + 过期候选拒收",
    "holdout_large_topology": "未见大拓扑泛化",
}


def load_demo_cases(project_root: Path) -> list[dict[str, Any]]:
    """加载可用于网页实时 LLM 对决的 32 道离线用例（8 道核心锁定 + 24 道未见留出）。"""
    case_specs: list[tuple[str, Path]] = [
        ("locked_8", project_root / "offline" / "cases" / "p3_cases.jsonl"),
        ("holdout_24", project_root / "offline" / "cases" / "p3_holdout_24.jsonl"),
    ]
    out: list[dict[str, Any]] = []
    for suite_name, path in case_specs:
        if not path.is_file():
            continue
        for raw in load_benchmark_cases(path):
            cat = str(raw.get("caseCategory", "core"))
            cat_zh = _CATEGORY_LABELS_ZH.get(cat, cat)
            desc = raw.get("description")
            if not desc:
                sids = ", ".join(raw.get("targetServiceIds") or [])
                sce = Path(str(raw.get("scenarioDir", ""))).name
                scr = Path(str(raw.get("scriptFile", ""))).stem
                desc = (
                    f"未见大拓扑 {sce}/{scr} 第 {raw.get('eventTimeSec')}s（{cat_zh}），"
                    f"目标业务 {sids}。"
                )
            item = dict(raw)
            item["suite"] = suite_name
            item["categoryLabel"] = cat_zh
            item["description"] = desc
            out.append(item)
    return out


def probe_llm_server(
    base_url: str,
    api_key: str = "",
    timeout_sec: float = 1.5,
) -> dict[str, Any]:
    """轻量探测本地 OpenAI 兼容推理服务（如 llama-server 18080）是否在线，绝不抛异常。"""
    clean_base = base_url.rstrip("/")
    models_url = f"{clean_base}/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(models_url, headers=headers, method="GET")
    t0 = time.perf_counter()
    try:
        with _urlopen_no_local_proxy(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            parsed = json.loads(raw)
            models = [
                str(item.get("id"))
                for item in (parsed.get("data") or [])
                if isinstance(item, dict) and item.get("id")
            ]
            return {
                "online": True,
                "baseUrl": clean_base,
                "availableModels": models,
                "latencyMs": elapsed_ms,
                "message": f"在线（{len(models)} 个模型可用，探测 {elapsed_ms} ms）",
            }
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "online": False,
            "baseUrl": clean_base,
            "availableModels": [],
            "latencyMs": elapsed_ms,
            "message": f"未检测到本地 LLM 服务（{type(exc).__name__}），可先启动 serve_sft_0_5b_v2.sh 或切换纯规则/Mock 模式",
        }


def _safe_load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def build_pareto_reports(project_root: Path) -> dict[str, Any]:
    """汇总 offline/reports/ 中经过独立验证的 Pareto 前沿与 1800s 长时序压测报告。"""
    rep_dir = project_root / "offline" / "reports"
    pareto_raw = _safe_load_json(rep_dir / "m5_3_pareto_frontier.json") or {}
    cmp5_raw = _safe_load_json(rep_dir / "sft_5way_comparison_report.json") or {}
    v2_q4 = _safe_load_json(rep_dir / "m5_3_0_5b_v2_q4_k_m_llama_server.json")
    v2_q8 = _safe_load_json(rep_dir / "m5_3_0_5b_v2_q8_0_llama_server.json")
    sft15_q3 = _safe_load_json(rep_dir / "m5_3_1_5b_q3_k_m_llama_server.json")
    sft15_q4 = _safe_load_json(rep_dir / "m4_1_llama_server_benchmark.json")
    lh_05_v2 = _safe_load_json(rep_dir / "m5_3_long_horizon_0_5b_v2.json")
    lh_15_q4 = _safe_load_json(rep_dir / "m5_3_long_horizon_stress.json")

    pareto_models: list[dict[str, Any]] = []

    def _from_llama_report(
        *,
        name: str,
        tag: str,
        size_mib: float,
        runtime: str,
        data: dict[str, Any] | None,
        highlight: bool = False,
    ) -> None:
        if not data:
            return
        s8 = data.get("suites", {}).get("locked_8", {})
        s24 = data.get("suites", {}).get("holdout_24", {})
        ov = data.get("overall", {})
        passed = int(ov.get("passedCases", s8.get("passedCases", 0) + s24.get("passedCases", 0)))
        total = int(ov.get("totalCases", s8.get("totalCases", 0) + s24.get("totalCases", 0)))
        illegal = int(s8.get("totalIllegalAttempts", 0)) + int(s24.get("totalIllegalAttempts", 0))
        exec_illegal = int(s8.get("totalExecutedIllegalMutations", 0)) + int(s24.get("totalExecutedIllegalMutations", 0))
        pareto_models.append(
            {
                "name": name,
                "tag": tag,
                "sizeMiB": size_mib,
                "sizeGiB": round(size_mib / 1024.0, 2),
                "runtime": runtime,
                "locked8Passed": int(s8.get("passedCases", 0)),
                "locked8Total": int(s8.get("totalCases", 8)),
                "holdout24Passed": int(s24.get("passedCases", 0)),
                "holdout24Total": int(s24.get("totalCases", 24)),
                "overallPassed": passed,
                "overallTotal": total,
                "passRate": round(passed / total, 4) if total else 0.0,
                "illegalAttempts": illegal,
                "executedIllegalMutations": exec_illegal,
                "avgPerCallMs": round(float(ov.get("avgPerLlmCallMs", 0.0)), 1),
                "avgCaseMs": round(float(ov.get("avgCaseLatencyMs", 0.0)), 1),
                "highlight": highlight,
            }
        )

    # 1. 冠军模型：380 MB 0.5B-SFT-v2-Q4_K_M & 507 MB Q8_0
    _from_llama_report(
        name="Qwen2.5-0.5B-B03-SFT-v2 (Q4_K_M)",
        tag="极限轻量化冠军",
        size_mib=380.0,
        runtime="llama-server 纯 CPU (0 显存)",
        data=v2_q4,
        highlight=True,
    )
    _from_llama_report(
        name="Qwen2.5-0.5B-B03-SFT-v2 (Q8_0)",
        tag="亚秒极速满血",
        size_mib=507.0,
        runtime="llama-server 纯 CPU (0 显存)",
        data=v2_q8,
    )
    _from_llama_report(
        name="Qwen2.5-1.5B-B03-SFT (Q3_K_M)",
        tag="1.5B 低比特量化",
        size_mib=786.0,
        runtime="llama-server 纯 CPU (0 显存)",
        data=sft15_q3,
    )
    _from_llama_report(
        name="Qwen2.5-1.5B-B03-SFT (Q4_K_M)",
        tag="1.5B 生产主力",
        size_mib=941.0,
        runtime="llama-server 纯 CPU (0 显存)",
        data=sft15_q4,
    )

    # 2. 对照基线（未微调原版 0.5B / 1.5B / 3B）
    base05 = (pareto_raw.get("models") or {}).get("Qwen2.5-0.5B-Base-Q4_K_M")
    if base05:
        s8 = base05.get("suites", {}).get("locked_8", {})
        s24 = base05.get("suites", {}).get("holdout_24", {})
        ov = base05.get("overall", {})
        pareto_models.append(
            {
                "name": "Qwen2.5-0.5B-Base (Q4_K_M)",
                "tag": "微调前基线",
                "sizeMiB": round(float(base05.get("sizeMiB", 468.6)), 1),
                "sizeGiB": round(float(base05.get("sizeGiB", 0.46)), 2),
                "runtime": "未微调原版基线",
                "locked8Passed": int(s8.get("passedCases", 0)),
                "locked8Total": int(s8.get("totalCases", 8)),
                "holdout24Passed": int(s24.get("passedCases", 0)),
                "holdout24Total": int(s24.get("totalCases", 24)),
                "overallPassed": int(ov.get("passedCases", 0)),
                "overallTotal": int(ov.get("totalCases", 32)),
                "passRate": round(float(ov.get("passRate", 0.0)), 4),
                "illegalAttempts": int(ov.get("totalIllegalAttempts", 0)),
                "executedIllegalMutations": int(ov.get("totalExecutedIllegalMutations", 0)),
                "avgPerCallMs": None,
                "avgCaseMs": None,
                "highlight": False,
            }
        )

    for key, label, size_mib, tag in (
        ("Qwen2.5-1.5B-Base-Q4", "Qwen2.5-1.5B-Base (Q4_K_M)", 1065.0, "微调前基线"),
        ("Qwen2.5-3B-Base-Q4", "Qwen2.5-3B-Base (Q4_K_M)", 2048.0, "5.4× 体积对照组"),
    ):
        s8 = (cmp5_raw.get("locked_8") or {}).get(key)
        s24 = (cmp5_raw.get("holdout_24") or {}).get(key)
        if s8 and s24:
            p = int(s8.get("passedCases", 0)) + int(s24.get("passedCases", 0))
            t = int(s8.get("totalCases", 8)) + int(s24.get("totalCases", 24))
            pareto_models.append(
                {
                    "name": label,
                    "tag": tag,
                    "sizeMiB": size_mib,
                    "sizeGiB": round(size_mib / 1024.0, 2),
                    "runtime": "未微调原版基线",
                    "locked8Passed": int(s8.get("passedCases", 0)),
                    "locked8Total": int(s8.get("totalCases", 8)),
                    "holdout24Passed": int(s24.get("passedCases", 0)),
                    "holdout24Total": int(s24.get("totalCases", 24)),
                    "overallPassed": p,
                    "overallTotal": t,
                    "passRate": round(p / t, 4) if t else 0.0,
                    "illegalAttempts": int(s8.get("totalIllegalAttempts", 0)) + int(s24.get("totalIllegalAttempts", 0)),
                    "executedIllegalMutations": int(s8.get("totalExecutedIllegalMutations", 0)) + int(s24.get("totalExecutedIllegalMutations", 0)),
                    "avgPerCallMs": None,
                    "avgCaseMs": None,
                    "highlight": False,
                }
            )

    pareto_models.sort(key=lambda x: x["sizeMiB"])

    long_horizon: list[dict[str, Any]] = []
    for label, rep in (
        ("Qwen2.5-0.5B-B03-SFT-v2 (380 MB 同源)", lh_05_v2),
        ("Qwen2.5-1.5B-B03-SFT-Q4_K_M (941 MB)", lh_15_q4),
    ):
        if not rep:
            continue
        rows = []
        for item in rep.get("results") or []:
            r = item.get("rule", {})
            m = item.get("llm", {})
            rows.append(
                {
                    "tag": item.get("tag"),
                    "description": item.get("description"),
                    "ruleActive": r.get("finalActiveServices"),
                    "llmActive": m.get("finalActiveServices"),
                    "totalServices": r.get("totalServices"),
                    "activeMatchRule": bool(item.get("activeMatchRule")),
                    "llmToolCalls": m.get("totalToolCalls"),
                    "llmExecutedIllegal": m.get("totalExecutedIllegalMutations", 0),
                    "llmFinalOverloads": m.get("finalOverloadCount", 0),
                    "passed": bool(m.get("passed")),
                }
            )
        long_horizon.append(
            {
                "label": label,
                "model": rep.get("model"),
                "withFallback": bool(rep.get("withFallback", False)),
                "allPassed": bool(rep.get("allLlmPassed", False)),
                "allMatchedRule": bool(rep.get("allMatchedRuleActiveCount", False)),
                "totalExecutedIllegal": int(rep.get("totalLlmExecutedIllegalMutations", 0)),
                "totalOverloads": int(rep.get("totalLlmFinalOverloads", 0)),
                "scripts": rows,
            }
        )

    return {
        "calculationScope": "offline_p3_and_m5_verified_reports",
        "scopeNotice": "以下数据全部读取自仓库内独立验证的离线报告 JSON（32 道离线用例 + 4 条 1800s 长时序脚本，纯 LLM 无规则兜底），不代表官方在线平台实测得分。",
        "paretoModels": pareto_models,
        "longHorizon": long_horizon,
    }


def _capture_case_topology(
    ctrl: Any,
    target_sids: list[str],
    initial_paths: dict[str, list[str]],
) -> dict[str, Any]:
    """抽取用例决策后的紧凑拓扑快照，供前端在实时对决面板中同步高亮路径。"""
    focus_nodes: set[str] = set()
    final_paths: dict[str, list[str] | None] = {}
    final_nodes: dict[str, list[str]] = {}
    for sid in target_sids:
        svc = ctrl.services.get(sid)
        if svc:
            focus_nodes.add(svc.src_node_id)
            focus_nodes.add(svc.dst_node_id)
        fp = ctrl.active_paths.get(sid)
        fn = ctrl.active_nodes.get(sid, ())
        final_paths[sid] = list(fp) if fp else None
        final_nodes[sid] = list(fn)
        focus_nodes.update(fn)
        for lid in initial_paths.get(sid) or []:
            lk = ctrl.graph.links.get(lid)
            if lk:
                focus_nodes.add(lk.src_node_id)
                focus_nodes.add(lk.dst_node_id)

    # 仅保留相关节点及一跳邻居，避免 250 节点大拓扑传输过重
    if len(ctrl.graph.nodes) > 60:
        keep_nodes = set(focus_nodes)
        for lk in ctrl.graph.links.values():
            if lk.src_node_id in focus_nodes or lk.dst_node_id in focus_nodes:
                keep_nodes.add(lk.src_node_id)
                keep_nodes.add(lk.dst_node_id)
    else:
        keep_nodes = set(ctrl.graph.nodes.keys())

    nodes_out: dict[str, dict[str, Any]] = {}
    for nid in sorted(keep_nodes):
        node = ctrl.graph.nodes[nid]
        nodes_out[nid] = {
            "nodeId": nid,
            "name": node.name,
            "nodeType": node.node_type,
            "x": node.position.x,
            "y": node.position.y,
            "status": node.status,
            "ip": node.ip,
        }

    links_out: dict[str, dict[str, Any]] = {}
    for lid, lk in sorted(ctrl.graph.links.items()):
        if lk.src_node_id not in keep_nodes or lk.dst_node_id not in keep_nodes:
            continue
        cap = lk.params.bandwidth_bps
        used = ctrl.ledger.reserved_on_slot((lid, "*", "*")) if ctrl.ledger.capacity_mode == CAPACITY_MODE_UNDIRECTED else max(
            ctrl.ledger.reserved_on_slot(make_slot_key(lid, lk.src_node_id, lk.dst_node_id, CAPACITY_MODE_DIRECTIONAL)),
            ctrl.ledger.reserved_on_slot(make_slot_key(lid, lk.dst_node_id, lk.src_node_id, CAPACITY_MODE_DIRECTIONAL)),
        )
        links_out[lid] = {
            "linkId": lid,
            "linkType": lk.link_type,
            "srcNodeId": lk.src_node_id,
            "dstNodeId": lk.dst_node_id,
            "status": lk.status,
            "params": lk.params.to_dict(),
            "reservedBps": used,
            "remainingBps": max(0, cap - used),
            "utilization": round(used / cap, 4) if cap > 0 else 0.0,
        }

    return {
        "nodes": nodes_out,
        "links": links_out,
        "focusNodes": sorted(focus_nodes),
        "initialPaths": initial_paths,
        "finalPaths": final_paths,
        "finalNodes": final_nodes,
        "totalGraphNodes": len(ctrl.graph.nodes),
        "totalGraphLinks": len(ctrl.graph.links),
    }


def _run_single_backend_on_case(
    project_root: Path,
    case: dict[str, Any],
    backend: DecisionBackend,
) -> dict[str, Any]:
    ctrl, events, target_sids, newly_added, meta = _prepare_case_environment(case, project_root)
    initial_paths = {
        sid: list(ctrl.active_paths[sid])
        for sid in target_sids
        if ctrl.active_paths.get(sid)
    }
    ops = OpsAgent()
    wo = ops.diagnose(
        ctrl,
        work_order_id=f"live-{case['caseId']}",
        time_sec=int(case["eventTimeSec"]),
        events=events,
        target_service_ids=target_sids,
        newly_added_ids=newly_added,
    )
    resctl = ResCtlAgent(backend)
    exec_res = resctl.handle_work_order(wo, ctrl)
    grade = grade_case_execution(case, ctrl, exec_res, meta)
    topo = _capture_case_topology(ctrl, target_sids, initial_paths)

    bstats = exec_res["backendStats"]
    return {
        "backend": backend.backend_name,
        "model": backend.model_label,
        "passed": grade["passed"],
        "verdict": grade["verdict"],
        "failureReasons": grade["failureReasons"],
        "checks": grade["checks"],
        "perService": grade["perService"],
        "workOrder": exec_res["workOrder"],
        "toolCalls": exec_res["toolCalls"],
        "toolCallCount": exec_res["toolCallCount"],
        "decisions": exec_res["decisions"],
        "illegalAttempts": exec_res["illegalAttempts"],
        "executedIllegalMutations": exec_res["executedIllegalMutations"],
        "backendStats": bstats,
        "topology": topo,
    }


def run_live_case_comparison(
    project_root: Path,
    payload: dict[str, Any],
    *,
    default_llm_base_url: str = DEFAULT_LLM_BASE_URL,
    default_llm_model: str = DEFAULT_LLM_MODEL,
    default_llm_api_key: str = "",
) -> dict[str, Any]:
    """在指定离线用例上实时运行 Rule 与真实小模型（或 Mock LLM）同题对决，返回完整 A2A 轨迹与独立评分。"""
    cases = load_demo_cases(project_root)
    by_id = {c["caseId"]: c for c in cases}
    case_id = str(payload.get("caseId") or (cases[0]["caseId"] if cases else ""))
    if case_id not in by_id:
        raise DataValidationError(f"未知用例 ID: {case_id}")
    case = by_id[case_id]

    mode = str(payload.get("mode") or "compare").strip().lower()
    if mode not in {"compare", "llm", "rule", "mock-llm", "compare-mock"}:
        raise DataValidationError(f"不支持的对决模式: {mode}")

    base_url = str(payload.get("baseUrl") or default_llm_base_url).strip()
    model = str(payload.get("model") or default_llm_model).strip()
    api_key = str(payload.get("apiKey") if payload.get("apiKey") is not None else default_llm_api_key)
    fallback_rule = bool(payload.get("fallbackRule", False))
    timeout_sec = float(payload.get("timeoutSec", 25.0))
    total_timeout_sec = float(payload.get("totalTimeoutSec", 45.0))

    runs: dict[str, dict[str, Any]] = {}
    if mode in {"rule", "compare", "compare-mock"}:
        runs["rule"] = _run_single_backend_on_case(project_root, case, RuleDecisionBackend())

    if mode in {"mock-llm", "compare-mock"}:
        runs["llm"] = _run_single_backend_on_case(project_root, case, MockLLMBackend())
    elif mode in {"llm", "compare"}:
        llm_backend: DecisionBackend = OpenAICompatibleLLMBackend(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_sec=timeout_sec,
            total_timeout_sec=total_timeout_sec,
            max_retries=0,
        )
        if fallback_rule:
            llm_backend = FallbackDecisionBackend(llm_backend, RuleDecisionBackend())
        runs["llm"] = _run_single_backend_on_case(project_root, case, llm_backend)

    return {
        "calculationScope": "p3_live_workbench_case_comparison",
        "scopeNotice": "本页面在离线真实拓扑与共享带宽账本上实时调用真实模型与纯规则引擎同题对照，不代表官方在线平台实测得分。",
        "mode": mode,
        "fallbackRule": fallback_rule,
        "case": {
            "caseId": case["caseId"],
            "suite": case.get("suite"),
            "split": case.get("split"),
            "caseCategory": case.get("caseCategory"),
            "categoryLabel": case.get("categoryLabel"),
            "eventTimeSec": case.get("eventTimeSec"),
            "targetServiceIds": case.get("targetServiceIds"),
            "expectedDisposition": case.get("expectedDisposition"),
            "description": case.get("description"),
        },
        "runs": runs,
    }


def create_server(
    project_root: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    llm_base_url: str = DEFAULT_LLM_BASE_URL,
    llm_model: str = DEFAULT_LLM_MODEL,
    llm_api_key: str = "",
) -> ThreadingHTTPServer:
    web_dir = (project_root / "offline" / "web").resolve()
    if not web_dir.is_dir():
        raise DataValidationError(f"前端目录不存在: {web_dir}")

    catalog_cache = build_catalog(project_root)
    stories_cache = build_all_stories(project_root)
    demo_cases_cache = load_demo_cases(project_root)
    pareto_cache = build_pareto_reports(project_root)

    class B03Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # 保持控制台输出清爽
            return

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _serve_file(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (web_dir / clean).resolve()
            if not str(target).startswith(str(web_dir)) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return
            mime, _ = mimetypes.guess_type(str(target))
            content = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/api/catalog":
                self._send_json(catalog_cache)
                return
            if parsed.path == "/api/stories":
                self._send_json({"stories": stories_cache})
                return
            if parsed.path == "/api/llm/status":
                status_info = probe_llm_server(llm_base_url, api_key=llm_api_key)
                self._send_json(
                    {
                        "server": status_info,
                        "defaultConfig": {
                            "baseUrl": llm_base_url,
                            "model": llm_model,
                        },
                        "cases": [
                            {
                                "caseId": c["caseId"],
                                "suite": c.get("suite"),
                                "split": c.get("split"),
                                "caseCategory": c.get("caseCategory"),
                                "categoryLabel": c.get("categoryLabel"),
                                "eventTimeSec": c.get("eventTimeSec"),
                                "targetServiceIds": c.get("targetServiceIds"),
                                "expectedDisposition": c.get("expectedDisposition"),
                                "description": c.get("description"),
                            }
                            for c in demo_cases_cache
                        ],
                    }
                )
                return
            if parsed.path == "/api/reports/pareto":
                self._send_json(pareto_cache)
                return
            if parsed.path == "/api/health":
                self._send_json({"ok": True, "service": "b03-offline-workbench"})
                return
            if parsed.path in ("/", "/index.html"):
                self._serve_file("index.html")
                return
            self._serve_file(parsed.path)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path not in ("/api/simulate", "/api/llm/run-case"):
                self.send_error(HTTPStatus.NOT_FOUND, "Unknown API endpoint")
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                req_json = json.loads(body.decode("utf-8"))
                if parsed.path == "/api/simulate":
                    result = simulate_with_frames(project_root, req_json)
                else:
                    result = run_live_case_comparison(
                        project_root,
                        req_json,
                        default_llm_base_url=llm_base_url,
                        default_llm_model=llm_model,
                        default_llm_api_key=llm_api_key,
                    )
                self._send_json(result)
            except (DataValidationError, ValueError, KeyError, json.JSONDecodeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    return ThreadingHTTPServer((host, port), B03Handler)


def run_web_server(
    project_root: Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    llm_base_url: str = DEFAULT_LLM_BASE_URL,
    llm_model: str = DEFAULT_LLM_MODEL,
    llm_api_key: str = "",
) -> None:
    root = project_root or find_project_root()
    server = create_server(
        root,
        host=host,
        port=port,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
        llm_api_key=llm_api_key,
    )
    print(
        f"B03 离线可视化沙盘已启动: http://{host}:{port}  "
        f"(LLM={llm_model} @ {llm_base_url}, Ctrl+C 停止)",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
