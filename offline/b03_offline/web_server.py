"""B03 离线可视化沙盘轻量 Web 服务（纯 Python 标准库 http.server）。

直接复用 b03_offline 的 data_loader / graph / qos / path_search / capacity / replay 引擎，
提供逐时刻快照 API，供前端 Linear/Vercel（awesome-design-md 风格）网页交互式回放与查看。
"""

from __future__ import annotations

import json
import mimetypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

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


def create_server(
    project_root: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    web_dir = (project_root / "offline" / "web").resolve()
    if not web_dir.is_dir():
        raise DataValidationError(f"前端目录不存在: {web_dir}")

    catalog_cache = build_catalog(project_root)
    stories_cache = build_all_stories(project_root)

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
            if parsed.path == "/api/health":
                self._send_json({"ok": True, "service": "b03-offline-workbench"})
                return
            if parsed.path in ("/", "/index.html"):
                self._serve_file("index.html")
                return
            self._serve_file(parsed.path)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/api/simulate":
                self.send_error(HTTPStatus.NOT_FOUND, "Unknown API endpoint")
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                req_json = json.loads(body.decode("utf-8"))
                result = simulate_with_frames(project_root, req_json)
                self._send_json(result)
            except (DataValidationError, ValueError, KeyError, json.JSONDecodeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    return ThreadingHTTPServer((host, port), B03Handler)


def run_web_server(project_root: Path | None = None, *, host: str = "127.0.0.1", port: int = 8765) -> None:
    root = project_root or find_project_root()
    server = create_server(root, host=host, port=port)
    print(f"B03 离线可视化沙盘已启动: http://{host}:{port}  (Ctrl+C 停止)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
