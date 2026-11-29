"""P1/P2 动态事件时间轴回放引擎与独立复核。

支持按 (time, 原数组序号) 顺序回放完整脚本，同秒事件先全部应用到内存副本后再统一决策：
- link_param_change：链路五项参数更新
- link_state：链路断开 (down) / 恢复 (up)
- node_offline / node_online：节点下线 / 上线
- service_adjust (op=add)：动态新增业务并尝试接入
- node_move：更新内存节点坐标，单独标记移动后区间边界（视距派生与在线插值留待联调验证）
- stop：标记脚本结束并停止后续回放

双模式支持：
- P1 模式（enable_capacity=False）：单流名义配置复算回放（不含多业务共享链路带宽预留账本）。
- P2 模式（enable_capacity=True）：启用多业务共享链路带宽预留账本（undirected_shared 或 directional），
  支持先释放失效路径、链路降容超载按优先级驱逐重建、以及按优先级接入与恢复；终态独立核验零超容。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .capacity import (
    CAPACITY_MODE_UNDIRECTED,
    PRIORITY_POLICY_ONLY,
    CapacityLedger,
    service_priority_key,
)
from .data_loader import (
    DataValidationError,
    ScenarioData,
    ScriptEvent,
    Service,
    discover_offline_scripts,
    load_scenario,
    parse_added_service_from_event,
)
from .graph import NetworkGraph
from .path_search import (
    SEARCH_STATUS_FOUND,
    SEARCH_STATUS_LIMITED,
    search_feasible_paths,
)
from .qos import evaluate_path
from .verifier import compute_source_hashes

P1_SCOPE_NOTICE = (
    "本回放结果属于 P1 单流配置参数时序复算（不含多业务共享链路带宽预留账本），"
    "不代表在线控制面回执、接收端实测指标或官方比赛得分；"
    "若脚本包含 node_move，仅更新节点坐标并单独标注移动后区间。"
)

P2_SCOPE_NOTICE = (
    "本回放结果属于 P2 离线多业务共享链路带宽预留模型（按业务 requirement.bandwidthBps 记账），"
    "属于离线容量近似假设，不代表在线控制面回执、接收端实测吞吐或官方比赛得分；"
    "双方向并发容量、背景流调度权限与 node_move 视距派生仍须在 P4 仿真联调中实测确认。"
)


@dataclass(frozen=True)
class ReplayConfig:
    categories: tuple[str, ...] = ("test",)
    service_ids: tuple[str, ...] | None = None
    initial_paths: dict[str, tuple[str, ...]] | None = None
    stop_at_time_sec: int | None = None
    max_candidates: int = 3
    max_expansions: int = 5000
    max_hops: int = 16
    transit_node_types: tuple[str, ...] = ("ground",)
    include_tick_traces: bool = True
    enable_capacity: bool = False
    capacity_mode: str = CAPACITY_MODE_UNDIRECTED
    priority_policy: str = PRIORITY_POLICY_ONLY


def _group_events_by_time(events: Sequence[ScriptEvent]) -> list[tuple[int, list[ScriptEvent]]]:
    """按 (time, 原数组位置 index) 稳定排序，并把同一秒事件归入同一批次。"""
    ordered = sorted(events, key=lambda ev: (ev.time, ev.index))
    batches: list[tuple[int, list[ScriptEvent]]] = []
    for ev in ordered:
        if not batches or batches[-1][0] != ev.time:
            batches.append((ev.time, [ev]))
        else:
            batches[-1][1].append(ev)
    return batches


class TimelineReplayer:
    """单场景单脚本的动态时间轴回放器（支持 P1 单流复算与 P2 多业务容量账本）。"""

    def __init__(self, scenario: ScenarioData, config: ReplayConfig | None = None) -> None:
        self.scenario = scenario
        self.config = config or ReplayConfig()
        self.graph = NetworkGraph.from_scenario(scenario)
        self.ledger: CapacityLedger | None = (
            CapacityLedger(capacity_mode=self.config.capacity_mode)
            if self.config.enable_capacity
            else None
        )

        # 确定本局跟踪的初始业务集合
        self.services: dict[str, Service] = {}
        for sid, svc in scenario.services.items():
            if self._should_track_service(svc):
                self.services[sid] = svc

        self.active_paths: dict[str, tuple[str, ...] | None] = {}
        self.active_nodes: dict[str, tuple[str, ...]] = {}
        self.service_status: dict[str, str] = {}
        self.link_to_services: dict[str, set[str]] = {}
        self.node_to_services: dict[str, set[str]] = {}

        self.node_move_seen: bool = False
        self.first_node_move_time_sec: int | None = None
        self.stopped_by_event: bool = False
        self.stop_event_time_sec: int | None = None
        self.total_capacity_evictions: int = 0

    def _should_track_service(self, service: Service) -> bool:
        if self.config.service_ids is not None:
            return service.service_id in self.config.service_ids
        if self.config.categories and "all" not in self.config.categories:
            return service.category in self.config.categories
        return True

    def _ordered_service_ids(self, service_ids: Sequence[str] | set[str]) -> list[str]:
        return sorted(
            service_ids,
            key=lambda sid: service_priority_key(self.services[sid], self.config.priority_policy),
        )

    def _clear_path_index(self, service_id: str) -> None:
        old_links = self.active_paths.get(service_id)
        if old_links:
            for lid in old_links:
                s = self.link_to_services.get(lid)
                if s is not None:
                    s.discard(service_id)
        old_nodes = self.active_nodes.get(service_id, ())
        for nid in old_nodes:
            s = self.node_to_services.get(nid)
            if s is not None:
                s.discard(service_id)
        self.active_paths[service_id] = None
        self.active_nodes[service_id] = ()
        if self.ledger is not None:
            self.ledger.release(service_id)

    def _set_active_path(
        self,
        service_id: str,
        link_ids: tuple[str, ...],
        node_ids: tuple[str, ...],
    ) -> None:
        if self.ledger is not None:
            ok, shortfalls = self.ledger.reserve_path(
                self.graph,
                self.services[service_id],
                link_ids,
                node_ids,
            )
            if not ok:
                raise DataValidationError(
                    f"业务 {service_id} 路径预留容量校验失败: {shortfalls}"
                )

        # 清理旧反向索引（不清除刚刚写入的新 ledger 预留）
        old_links = self.active_paths.get(service_id)
        if old_links:
            for lid in old_links:
                s = self.link_to_services.get(lid)
                if s is not None:
                    s.discard(service_id)
        old_nodes = self.active_nodes.get(service_id, ())
        for nid in old_nodes:
            s = self.node_to_services.get(nid)
            if s is not None:
                s.discard(service_id)

        self.active_paths[service_id] = link_ids
        self.active_nodes[service_id] = node_ids
        self.service_status[service_id] = "ACTIVE"
        for lid in link_ids:
            self.link_to_services.setdefault(lid, set()).add(service_id)
        for nid in node_ids:
            self.node_to_services.setdefault(nid, set()).add(service_id)

    def _endpoints_offline(self, service: Service) -> list[str]:
        return [
            nid
            for nid in (service.src_node_id, service.dst_node_id)
            if nid not in self.graph.nodes or self.graph.nodes[nid].status != "online"
        ]

    def _search_for_service(self, svc: Service):
        avail_fn = (
            self.ledger.make_available_bw_fn(self.graph, exclude_service_id=svc.service_id)
            if self.ledger is not None
            else None
        )
        return search_feasible_paths(
            self.graph,
            svc,
            max_candidates=self.config.max_candidates,
            max_expansions=self.config.max_expansions,
            max_hops=self.config.max_hops,
            transit_node_types=self.config.transit_node_types,
            available_bw_fn=avail_fn,
        )

    def initialize(self) -> dict[str, Any]:
        """在 t=0 初始化所有被跟踪业务的初始路径（优先使用夹具指定路径，否则独立拓扑搜索）。"""
        init_records: list[dict[str, Any]] = []
        pinned = self.config.initial_paths or {}
        assigned = 0
        deferred = 0

        for sid in self._ordered_service_ids(list(self.services.keys())):
            svc = self.services[sid]
            if sid in pinned:
                pinned_links = tuple(pinned[sid])
                ev = evaluate_path(self.graph, svc, pinned_links, require_simple=True)
                if not ev.passed:
                    raise DataValidationError(
                        f"夹具指定的初始路径对业务 {sid} 无效: {'; '.join(ev.failure_reasons())}"
                    )
                if self.ledger is not None:
                    shortfalls = self.ledger.check_path_capacity(self.graph, svc, ev.link_ids, ev.node_ids)
                    if shortfalls:
                        raise DataValidationError(
                            f"夹具指定的初始路径对业务 {sid} 剩余容量不足: {shortfalls}"
                        )
                self._set_active_path(sid, ev.link_ids, ev.node_ids)
                assigned += 1
                init_records.append(
                    {
                        "serviceId": sid,
                        "category": svc.category,
                        "priority": svc.priority,
                        "source": "fixture_pinned",
                        "status": "ACTIVE",
                        "linkIds": list(ev.link_ids),
                        "nodeIds": list(ev.node_ids),
                        "metrics": ev.metrics.to_dict() if ev.metrics else None,
                    }
                )
                continue

            search_res = self._search_for_service(svc)
            if search_res.status == SEARCH_STATUS_FOUND and search_res.candidates:
                best = search_res.candidates[0].evaluation
                self._set_active_path(sid, best.link_ids, best.node_ids)
                assigned += 1
                init_records.append(
                    {
                        "serviceId": sid,
                        "category": svc.category,
                        "priority": svc.priority,
                        "source": "topology_search",
                        "status": "ACTIVE",
                        "linkIds": list(best.link_ids),
                        "nodeIds": list(best.node_ids),
                        "metrics": best.metrics.to_dict() if best.metrics else None,
                    }
                )
            else:
                self._clear_path_index(sid)
                status = (
                    "DEFERRED_SEARCH_LIMITED"
                    if search_res.status == SEARCH_STATUS_LIMITED
                    else "DEFERRED_NO_PATH"
                )
                self.service_status[sid] = status
                deferred += 1
                init_records.append(
                    {
                        "serviceId": sid,
                        "category": svc.category,
                        "priority": svc.priority,
                        "source": "topology_search",
                        "status": status,
                        "searchStatus": search_res.status,
                        "reason": search_res.failure_reason,
                    }
                )

        return {
            "trackedServiceCount": len(self.services),
            "assignedCount": assigned,
            "deferredCount": deferred,
            "services": init_records,
        }

    def _find_services_using_node_or_endpoint(self, node_id: str) -> set[str]:
        impacted = set(self.node_to_services.get(node_id, ()))
        for sid, svc in self.services.items():
            if svc.src_node_id == node_id or svc.dst_node_id == node_id:
                impacted.add(sid)
        return impacted

    def _all_deferred_services(self) -> set[str]:
        return {sid for sid, path in self.active_paths.items() if path is None}

    def _decide_single_flow(
        self,
        sid: str,
        *,
        is_newly_added: bool,
        trigger_reasons: list[str],
    ) -> dict[str, Any]:
        """P1 单流模式下的单业务决策逻辑。"""
        svc = self.services[sid]
        old_path = self.active_paths.get(sid)

        if is_newly_added:
            return self._admit_or_recover_service(
                sid,
                mode="ADMIT",
                trigger_reasons=trigger_reasons,
            )

        if old_path is None:
            return self._admit_or_recover_service(
                sid,
                mode="RECOVER",
                trigger_reasons=trigger_reasons,
            )

        old_eval = evaluate_path(self.graph, svc, old_path, require_simple=True)
        if old_eval.passed:
            return {
                "serviceId": sid,
                "category": svc.category,
                "priority": svc.priority,
                "action": "KEEP",
                "triggers": trigger_reasons,
                "oldPath": list(old_path),
                "newPath": list(old_path),
                "metrics": old_eval.metrics.to_dict() if old_eval.metrics else None,
            }

        offline_eps = self._endpoints_offline(svc)
        if offline_eps:
            self._clear_path_index(sid)
            self.service_status[sid] = "DEFERRED_ENDPOINT_OFFLINE"
            return {
                "serviceId": sid,
                "category": svc.category,
                "priority": svc.priority,
                "action": "DEFER_ENDPOINT_OFFLINE",
                "triggers": trigger_reasons,
                "oldPath": list(old_path),
                "oldPathFailureReasons": old_eval.failure_reasons(),
                "reason": f"ENDPOINT_OFFLINE: 业务端点离线 ({', '.join(offline_eps)})，不执行无效换路",
                "newPath": None,
            }

        search_res = self._search_for_service(svc)
        if search_res.status == SEARCH_STATUS_FOUND and search_res.candidates:
            best = search_res.candidates[0].evaluation
            self._set_active_path(sid, best.link_ids, best.node_ids)
            return {
                "serviceId": sid,
                "category": svc.category,
                "priority": svc.priority,
                "action": "REROUTE",
                "triggers": trigger_reasons,
                "searchStatus": search_res.status,
                "oldPath": list(old_path),
                "oldPathFailureReasons": old_eval.failure_reasons(),
                "newPath": list(best.link_ids),
                "newNodes": list(best.node_ids),
                "newMetrics": best.metrics.to_dict() if best.metrics else None,
                "candidateCount": len(search_res.candidates),
            }

        self._clear_path_index(sid)
        if search_res.status == SEARCH_STATUS_LIMITED:
            self.service_status[sid] = "DEFERRED_SEARCH_LIMITED"
            action = "DEFER_SEARCH_LIMITED"
        else:
            self.service_status[sid] = "DEFERRED_NO_PATH"
            action = "DEFER_NO_PATH"
        return {
            "serviceId": sid,
            "category": svc.category,
            "priority": svc.priority,
            "action": action,
            "triggers": trigger_reasons,
            "searchStatus": search_res.status,
            "oldPath": list(old_path),
            "oldPathFailureReasons": old_eval.failure_reasons(),
            "reason": search_res.failure_reason,
            "newPath": None,
        }

    def _admit_or_recover_service(
        self,
        sid: str,
        *,
        mode: str,
        trigger_reasons: list[str],
        old_path: tuple[str, ...] | None = None,
        old_failure_reasons: list[str] | None = None,
    ) -> dict[str, Any]:
        """对新业务 (ADMIT)、待恢复业务 (RECOVER) 或已释放的故障/超容驱逐业务 (REROUTE) 尝试寻路并预留。"""
        svc = self.services[sid]
        offline_eps = self._endpoints_offline(svc)
        if offline_eps:
            self._clear_path_index(sid)
            self.service_status[sid] = "DEFERRED_ENDPOINT_OFFLINE"
            if mode == "ADMIT":
                action = "ADMIT_DEFER_ENDPOINT_OFFLINE"
            elif mode == "RECOVER":
                action = "STAY_DEFERRED_ENDPOINT_OFFLINE"
            else:
                action = "DEFER_ENDPOINT_OFFLINE"
            payload: dict[str, Any] = {
                "serviceId": sid,
                "category": svc.category,
                "priority": svc.priority,
                "action": action,
                "triggers": trigger_reasons,
                "reason": f"ENDPOINT_OFFLINE: 业务端点离线 ({', '.join(offline_eps)})",
                "newPath": None,
            }
            if old_path is not None:
                payload["oldPath"] = list(old_path)
            if old_failure_reasons is not None:
                payload["oldPathFailureReasons"] = old_failure_reasons
            return payload

        search_res = self._search_for_service(svc)
        if search_res.status == SEARCH_STATUS_FOUND and search_res.candidates:
            best = search_res.candidates[0].evaluation
            self._set_active_path(sid, best.link_ids, best.node_ids)
            payload = {
                "serviceId": sid,
                "category": svc.category,
                "priority": svc.priority,
                "action": mode,
                "triggers": trigger_reasons,
                "searchStatus": search_res.status,
                "newPath": list(best.link_ids),
                "newNodes": list(best.node_ids),
                "newMetrics": best.metrics.to_dict() if best.metrics else None,
                "candidateCount": len(search_res.candidates),
            }
            if old_path is not None:
                payload["oldPath"] = list(old_path)
            if old_failure_reasons is not None:
                payload["oldPathFailureReasons"] = old_failure_reasons
            return payload

        self._clear_path_index(sid)
        is_limited = search_res.status == SEARCH_STATUS_LIMITED
        self.service_status[sid] = "DEFERRED_SEARCH_LIMITED" if is_limited else "DEFERRED_NO_PATH"
        if mode == "ADMIT":
            action = "ADMIT_DEFER_SEARCH_LIMITED" if is_limited else "ADMIT_DEFER_NO_PATH"
        elif mode == "RECOVER":
            action = "STAY_DEFERRED"
        else:
            action = "DEFER_SEARCH_LIMITED" if is_limited else "DEFER_NO_PATH"
        payload = {
            "serviceId": sid,
            "category": svc.category,
            "priority": svc.priority,
            "action": action,
            "triggers": trigger_reasons,
            "searchStatus": search_res.status,
            "reason": search_res.failure_reason,
            "newPath": None,
        }
        if old_path is not None:
            payload["oldPath"] = list(old_path)
        if old_failure_reasons is not None:
            payload["oldPathFailureReasons"] = old_failure_reasons
        return payload

    def _process_capacity_tick(
        self,
        affected_triggers: dict[str, list[str]],
        newly_added_ids: set[str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """P2 容量模式的三阶段决策：
        1. 先释放已断开或 QoS 超限的旧路径预留；
        2. 对降容后仍超载的链路，按优先级保留高优业务、驱逐装不下的低优业务；
        3. 保留仍健康且未超载的业务，其余（新增 / 失效 / 被驱逐 / 待恢复）按优先级统一寻路预留。
        """
        assert self.ledger is not None
        decisions: list[dict[str, Any]] = []
        displaced_info: dict[str, tuple[tuple[str, ...], list[str]]] = {}
        survived_active: set[str] = set()
        bandwidth_freed = False

        # 阶段 1：检查受影响活跃业务，先释放所有断链/离线/QoS 超限路径
        for sid in self._ordered_service_ids(set(affected_triggers.keys())):
            if sid in newly_added_ids:
                continue
            old_path = self.active_paths.get(sid)
            if old_path is None:
                continue
            svc = self.services[sid]
            old_eval = evaluate_path(self.graph, svc, old_path, require_simple=True)
            if old_eval.passed:
                survived_active.add(sid)
                continue

            # 旧路失效：立即释放其预留，腾出共享链路带宽
            self._clear_path_index(sid)
            bandwidth_freed = True
            offline_eps = self._endpoints_offline(svc)
            if offline_eps:
                self.service_status[sid] = "DEFERRED_ENDPOINT_OFFLINE"
                decisions.append(
                    {
                        "serviceId": sid,
                        "category": svc.category,
                        "priority": svc.priority,
                        "action": "DEFER_ENDPOINT_OFFLINE",
                        "triggers": affected_triggers[sid],
                        "oldPath": list(old_path),
                        "oldPathFailureReasons": old_eval.failure_reasons(),
                        "reason": f"ENDPOINT_OFFLINE: 业务端点离线 ({', '.join(offline_eps)})，不执行无效换路",
                        "newPath": None,
                    }
                )
            else:
                displaced_info[sid] = (old_path, old_eval.failure_reasons())

        # 阶段 2：检查降容后是否仍有超载链路，按优先级重建预留并驱逐装不下的低优业务
        evictions = self.ledger.evict_overloaded_services(
            self.graph,
            self.services,
            priority_policy=self.config.priority_policy,
        )
        self.total_capacity_evictions += len(evictions)
        for ev_rec in evictions:
            sid = ev_rec["serviceId"]
            old_path = self.active_paths.get(sid) or ()
            # ledger 已释放其预留，同步清除反向索引
            self._clear_path_index(sid)
            survived_active.discard(sid)
            bandwidth_freed = True
            affected_triggers.setdefault(sid, []).append(
                f"capacity_overload({ev_rec['overloadedLinkId']})"
            )
            displaced_info[sid] = (old_path, [ev_rec["reason"]])

        # 阶段 3a：仍健康且未超载的受影响业务保持原路
        for sid in self._ordered_service_ids(survived_active):
            svc = self.services[sid]
            cur_path = self.active_paths[sid]
            assert cur_path is not None
            cur_eval = evaluate_path(self.graph, svc, cur_path, require_simple=True)
            decisions.append(
                {
                    "serviceId": sid,
                    "category": svc.category,
                    "priority": svc.priority,
                    "action": "KEEP",
                    "triggers": affected_triggers[sid],
                    "oldPath": list(cur_path),
                    "newPath": list(cur_path),
                    "metrics": cur_eval.metrics.to_dict() if cur_eval.metrics else None,
                }
            )

        # 阶段 3b：若释放了带宽，此前暂缓的业务也纳入按优先级复查队列
        pending_sids: set[str] = set(newly_added_ids) | set(displaced_info.keys())
        for sid in affected_triggers:
            if sid not in survived_active and self.active_paths.get(sid) is None:
                if self.service_status.get(sid) != "DEFERRED_ENDPOINT_OFFLINE" or not self._endpoints_offline(
                    self.services[sid]
                ):
                    pending_sids.add(sid)
                elif sid not in newly_added_ids and sid not in displaced_info:
                    pending_sids.add(sid)
        if bandwidth_freed:
            for sid in self._all_deferred_services():
                if sid not in pending_sids and not self._endpoints_offline(self.services[sid]):
                    pending_sids.add(sid)
                    affected_triggers.setdefault(sid, []).append("bandwidth_freed_recheck")

        # 剔除在阶段 1 已判定为 DEFER_ENDPOINT_OFFLINE 的业务，避免重复输出
        already_emitted_offline = {
            d["serviceId"] for d in decisions if d["action"] == "DEFER_ENDPOINT_OFFLINE"
        }
        pending_sids -= already_emitted_offline

        for sid in self._ordered_service_ids(pending_sids):
            if sid in newly_added_ids:
                dec = self._admit_or_recover_service(
                    sid,
                    mode="ADMIT",
                    trigger_reasons=affected_triggers.get(sid, []),
                )
            elif sid in displaced_info:
                old_p, reasons = displaced_info[sid]
                dec = self._admit_or_recover_service(
                    sid,
                    mode="REROUTE",
                    trigger_reasons=affected_triggers.get(sid, []),
                    old_path=old_p,
                    old_failure_reasons=reasons,
                )
            else:
                dec = self._admit_or_recover_service(
                    sid,
                    mode="RECOVER",
                    trigger_reasons=affected_triggers.get(sid, []),
                )
            decisions.append(dec)

        return decisions, evictions

    def run(self) -> dict[str, Any]:
        """执行完整时间轴回放，并进行独立终态复核与源文件完整性校验。"""
        hashes_before = compute_source_hashes(
            self.scenario.topology_path,
            self.scenario.service_path,
            self.scenario.script_path,
        )

        init_summary = self.initialize()
        batches = _group_events_by_time(self.scenario.events)

        event_type_counts: Counter[str] = Counter()
        action_counts: Counter[str] = Counter()
        action_counts_before_move: Counter[str] = Counter()
        action_counts_after_move: Counter[str] = Counter()
        ticks: list[dict[str, Any]] = []
        total_events_applied = 0

        for time_sec, batch in batches:
            if self.config.stop_at_time_sec is not None and time_sec > self.config.stop_at_time_sec:
                break

            applied_events: list[dict[str, Any]] = []
            affected_triggers: dict[str, list[str]] = {}
            newly_added_ids: set[str] = set()
            stop_this_tick = False

            # 第一步：按原数组序号应用同一秒内的全部事件
            for ev in batch:
                total_events_applied += 1
                event_type_counts[ev.event_type] += 1
                diff = self.graph.apply_event(ev)
                applied_events.append(
                    {
                        "eventIndex": ev.index,
                        "time": ev.time,
                        "eventType": ev.event_type,
                        "diff": diff,
                    }
                )

                if ev.event_type == "link_param_change":
                    lid = str(ev.attrs["linkId"])
                    for sid in set(self.link_to_services.get(lid, ())):
                        affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:link_param_change({lid})")
                    for sid in self._all_deferred_services():
                        affected_triggers.setdefault(sid, []).append(
                            f"event[{ev.index}]:link_param_change_recheck({lid})"
                        )
                elif ev.event_type == "link_state":
                    lid = str(ev.attrs["linkId"])
                    state = str(ev.attrs["state"])
                    if state == "down":
                        for sid in set(self.link_to_services.get(lid, ())):
                            affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:link_down({lid})")
                    elif state == "up":
                        for sid in self._all_deferred_services():
                            affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:link_up({lid})")
                elif ev.event_type == "node_offline":
                    nid = str(ev.attrs["nodeId"])
                    for sid in self._find_services_using_node_or_endpoint(nid):
                        affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:node_offline({nid})")
                elif ev.event_type == "node_online":
                    nid = str(ev.attrs["nodeId"])
                    for sid in self._all_deferred_services():
                        affected_triggers.setdefault(sid, []).append(f"event[{ev.index}]:node_online({nid})")
                elif ev.event_type == "node_move":
                    if not self.node_move_seen:
                        self.node_move_seen = True
                        self.first_node_move_time_sec = time_sec
                elif ev.event_type == "service_adjust" and ev.attrs.get("op") == "add":
                    new_svc = parse_added_service_from_event(ev, set(self.graph.nodes.keys()))
                    if self._should_track_service(new_svc):
                        self.services[new_svc.service_id] = new_svc
                        self.active_paths[new_svc.service_id] = None
                        self.active_nodes[new_svc.service_id] = ()
                        newly_added_ids.add(new_svc.service_id)
                        affected_triggers.setdefault(new_svc.service_id, []).append(
                            f"event[{ev.index}]:service_add({new_svc.service_id})"
                        )
                elif ev.event_type == "stop":
                    stop_this_tick = True
                    self.stopped_by_event = True
                    self.stop_event_time_sec = time_sec

            # 第二步：统一触发本秒决策
            decisions: list[dict[str, Any]] = []
            evictions: list[dict[str, Any]] = []
            if not stop_this_tick:
                if self.config.enable_capacity:
                    decisions, evictions = self._process_capacity_tick(affected_triggers, newly_added_ids)
                else:
                    for sid in self._ordered_service_ids(set(affected_triggers.keys())):
                        decision = self._decide_single_flow(
                            sid,
                            is_newly_added=(sid in newly_added_ids),
                            trigger_reasons=affected_triggers[sid],
                        )
                        decisions.append(decision)

                for decision in decisions:
                    act = decision["action"]
                    action_counts[act] += 1
                    if self.node_move_seen:
                        action_counts_after_move[act] += 1
                    else:
                        action_counts_before_move[act] += 1

            if self.config.include_tick_traces:
                tick_payload: dict[str, Any] = {
                    "timeSec": time_sec,
                    "afterNodeMove": self.node_move_seen,
                    "eventsApplied": applied_events,
                    "decisionCount": len(decisions),
                    "decisions": decisions,
                }
                if self.config.enable_capacity:
                    tick_payload["capacityEvictions"] = evictions
                ticks.append(tick_payload)

            if stop_this_tick:
                break

        # 第三步：独立复核终态所有活跃路径、容量零超载与源文件 SHA-256
        verification = self._verify_final_state(hashes_before)

        final_status_counts = Counter(self.service_status.values())
        by_category: dict[str, dict[str, int]] = {}
        for sid, st in self.service_status.items():
            cat = self.services[sid].category
            cat_bucket = by_category.setdefault(cat, {})
            cat_bucket[st] = cat_bucket.get(st, 0) + 1

        final_services_summary = {
            sid: {
                "status": self.service_status.get(sid, "UNKNOWN"),
                "category": self.services[sid].category,
                "serviceType": self.services[sid].service_type,
                "priority": self.services[sid].priority,
                "srcNodeId": self.services[sid].src_node_id,
                "dstNodeId": self.services[sid].dst_node_id,
                "bandwidthBps": self.services[sid].requirement.bandwidth_bps,
                "activePath": list(self.active_paths[sid]) if self.active_paths.get(sid) else None,
            }
            for sid in sorted(self.services.keys())
        }

        calc_scope = (
            "p2_timeline_multi_service_capacity_replay"
            if self.config.enable_capacity
            else "p1_timeline_single_flow_config_replay"
        )
        scope_notice = P2_SCOPE_NOTICE if self.config.enable_capacity else P1_SCOPE_NOTICE

        result: dict[str, Any] = {
            "calculationScope": calc_scope,
            "scopeNotice": scope_notice,
            "scenarioId": self.scenario.scenario_id,
            "topologyFile": str(self.scenario.topology_path),
            "serviceFile": str(self.scenario.service_path),
            "scriptFile": str(self.scenario.script_path),
            "replayConfig": {
                "categories": list(self.config.categories),
                "serviceIds": list(self.config.service_ids) if self.config.service_ids is not None else None,
                "stopAtTimeSec": self.config.stop_at_time_sec,
                "maxCandidates": self.config.max_candidates,
                "maxExpansions": self.config.max_expansions,
                "maxHops": self.config.max_hops,
                "transitNodeTypes": list(self.config.transit_node_types),
                "enableCapacity": self.config.enable_capacity,
                "capacityMode": self.config.capacity_mode if self.config.enable_capacity else None,
                "priorityPolicy": self.config.priority_policy,
                "usedReferencePathsFile": False,
            },
            "initialization": init_summary,
            "eventStats": {
                "totalEventsInScript": len(self.scenario.events),
                "totalEventsApplied": total_events_applied,
                "tickCount": len(ticks) if self.config.include_tick_traces else len(
                    [t for t, _ in batches if self.config.stop_at_time_sec is None or t <= self.config.stop_at_time_sec]
                ),
                "byEventType": dict(sorted(event_type_counts.items())),
                "stoppedByEvent": self.stopped_by_event,
                "stopEventTimeSec": self.stop_event_time_sec,
            },
            "nodeMoveBoundary": {
                "nodeMoveOccurred": self.node_move_seen,
                "firstNodeMoveTimeSec": self.first_node_move_time_sec,
                "actionsBeforeNodeMove": dict(sorted(action_counts_before_move.items())),
                "actionsAfterNodeMove": dict(sorted(action_counts_after_move.items())),
                "note": (
                    "本脚本包含 node_move 事件：移动后区间仅更新了内存坐标，未模拟视距派生断链，统计已单独分区。"
                    if self.node_move_seen
                    else "本脚本未出现 node_move 事件。"
                ),
            },
            "decisionStats": dict(sorted(action_counts.items())),
            "finalState": {
                "totalTrackedServices": len(self.services),
                "statusCounts": dict(sorted(final_status_counts.items())),
                "byCategory": {k: dict(sorted(v.items())) for k, v in sorted(by_category.items())},
                "services": final_services_summary,
            },
            "independentVerification": verification,
        }
        if self.ledger is not None:
            result["capacityAccounting"] = {
                "capacityMode": self.config.capacity_mode,
                "priorityPolicy": self.config.priority_policy,
                "totalCapacityEvictions": self.total_capacity_evictions,
                "utilization": self.ledger.utilization_summary(self.graph),
            }
        if self.config.include_tick_traces:
            result["ticks"] = ticks
        return result

    def _verify_final_state(self, hashes_before: dict[str, str]) -> dict[str, Any]:
        """在终态内存图上独立逐一复核每条活跃业务路径、容量零超载与源文件 SHA-256。"""
        hashes_after = compute_source_hashes(
            self.scenario.topology_path,
            self.scenario.service_path,
            self.scenario.script_path,
        )
        source_unchanged = hashes_before == hashes_after
        failures: list[str] = []
        if not source_unchanged:
            failures.append("原始场景文件 SHA-256 在回放前后发生变化")

        active_checked = 0
        active_passed = 0
        for sid, path in sorted(self.active_paths.items()):
            if path is None:
                continue
            active_checked += 1
            ev = evaluate_path(self.graph, self.services[sid], path, require_simple=True)
            if ev.passed:
                active_passed += 1
            else:
                failures.append(f"终态活跃业务 {sid} 路径未通过独立复核: {'; '.join(ev.failure_reasons())}")

        offline_defer_consistent = True
        for sid, st in sorted(self.service_status.items()):
            if st == "DEFERRED_ENDPOINT_OFFLINE":
                if not self._endpoints_offline(self.services[sid]):
                    offline_defer_consistent = False
                    failures.append(f"业务 {sid} 标记为 DEFERRED_ENDPOINT_OFFLINE 但双端均在线")

        capacity_check: dict[str, Any] | None = None
        capacity_passed = True
        if self.ledger is not None:
            capacity_check = self.ledger.independent_verify(
                self.graph,
                self.services,
                self.active_paths,
                self.active_nodes,
            )
            capacity_passed = bool(capacity_check["passed"])
            if not capacity_passed:
                failures.append(
                    f"独立容量复核失败: oversubscribed={capacity_check['oversubscribedSlots']}, "
                    f"ledgerConsistent={capacity_check['ledgerMatchesActivePaths']}"
                )

        passed = (
            source_unchanged
            and (active_checked == active_passed)
            and offline_defer_consistent
            and capacity_passed
        )
        payload: dict[str, Any] = {
            "passed": passed,
            "verdict": "PASS" if passed else "FAIL",
            "sourceFilesUnchanged": source_unchanged,
            "activePathsChecked": active_checked,
            "activePathsPassed": active_passed,
            "offlineDeferConsistent": offline_defer_consistent,
            "failureReasons": failures,
        }
        if capacity_check is not None:
            payload["capacityVerification"] = capacity_check
        return payload


def replay_script(
    scenario_dir: Path,
    script_rel_path: str,
    config: ReplayConfig | None = None,
) -> dict[str, Any]:
    scenario = load_scenario(scenario_dir, script_rel_path)
    replayer = TimelineReplayer(scenario, config=config)
    return replayer.run()


def replay_all_offline_scripts(
    project_root: Path,
    *,
    scenarios_root_rel: str = "data/data/scenarios",
    suite_filter: set[str] | None = None,
    categories: tuple[str, ...] = ("test",),
    max_candidates: int = 1,
    max_expansions: int = 5000,
    max_hops: int = 16,
    enable_capacity: bool = False,
    capacity_mode: str = CAPACITY_MODE_UNDIRECTED,
    priority_policy: str = PRIORITY_POLICY_ONLY,
) -> dict[str, Any]:
    """批量回放离线数据集全部脚本（默认覆盖 15 场景 × 10 脚本 = 150 条脚本）。"""
    items = discover_offline_scripts(
        project_root,
        scenarios_root_rel=scenarios_root_rel,
        suite_filter=suite_filter,
    )
    cfg = ReplayConfig(
        categories=categories,
        max_candidates=max_candidates,
        max_expansions=max_expansions,
        max_hops=max_hops,
        include_tick_traces=False,
        enable_capacity=enable_capacity,
        capacity_mode=capacity_mode,
        priority_policy=priority_policy,
    )

    total_events = 0
    total_evictions = 0
    event_types: Counter[str] = Counter()
    decisions: Counter[str] = Counter()
    final_statuses: Counter[str] = Counter()
    final_by_category: dict[str, Counter[str]] = {}
    scripts_passed = 0
    scripts_with_node_move = 0
    scripts_with_search_limited = 0
    failed_scripts: list[dict[str, Any]] = []
    per_suite: dict[str, dict[str, int]] = {}

    for item in items:
        res = replay_script(item["scenarioDir"], item["scriptRelPath"], config=cfg)
        suite_id = item["suiteId"]
        suite_bucket = per_suite.setdefault(
            suite_id,
            {"scripts": 0, "passed": 0, "events": 0, "scriptsWithNodeMove": 0, "capacityEvictions": 0},
        )
        suite_bucket["scripts"] += 1
        suite_bucket["events"] += res["eventStats"]["totalEventsApplied"]

        total_events += res["eventStats"]["totalEventsApplied"]
        event_types.update(res["eventStats"]["byEventType"])
        decisions.update(res["decisionStats"])
        final_statuses.update(res["finalState"]["statusCounts"])
        for cat, counts in res["finalState"]["byCategory"].items():
            final_by_category.setdefault(cat, Counter()).update(counts)

        if enable_capacity:
            ev_cnt = res["capacityAccounting"]["totalCapacityEvictions"]
            total_evictions += ev_cnt
            suite_bucket["capacityEvictions"] += ev_cnt

        if res["nodeMoveBoundary"]["nodeMoveOccurred"]:
            scripts_with_node_move += 1
            suite_bucket["scriptsWithNodeMove"] += 1

        if (
            res["decisionStats"].get("DEFER_SEARCH_LIMITED", 0) > 0
            or res["decisionStats"].get("ADMIT_DEFER_SEARCH_LIMITED", 0) > 0
            or res["finalState"]["statusCounts"].get("DEFERRED_SEARCH_LIMITED", 0) > 0
        ):
            scripts_with_search_limited += 1

        if res["independentVerification"]["passed"]:
            scripts_passed += 1
            suite_bucket["passed"] += 1
        else:
            failed_scripts.append(
                {
                    "suiteId": suite_id,
                    "scenarioId": item["scenarioId"],
                    "scriptId": item["scriptId"],
                    "failureReasons": res["independentVerification"]["failureReasons"],
                }
            )

    payload: dict[str, Any] = {
        "calculationScope": (
            "p2_batch_timeline_multi_service_capacity_replay"
            if enable_capacity
            else "p1_batch_timeline_single_flow_config_replay"
        ),
        "scopeNotice": P2_SCOPE_NOTICE if enable_capacity else P1_SCOPE_NOTICE,
        "scenariosRoot": scenarios_root_rel,
        "categories": list(categories),
        "enableCapacity": enable_capacity,
        "capacityMode": capacity_mode if enable_capacity else None,
        "priorityPolicy": priority_policy,
        "totalScripts": len(items),
        "scriptsPassedVerification": scripts_passed,
        "allPassed": scripts_passed == len(items),
        "totalEventsApplied": total_events,
        "eventCountsByType": dict(sorted(event_types.items())),
        "decisionCounts": dict(sorted(decisions.items())),
        "finalServiceStatusCounts": dict(sorted(final_statuses.items())),
        "finalStatusByCategory": {
            cat: dict(sorted(cnt.items())) for cat, cnt in sorted(final_by_category.items())
        },
        "scriptsWithNodeMove": scripts_with_node_move,
        "scriptsWithSearchLimited": scripts_with_search_limited,
        "perSuite": per_suite,
        "failedScripts": failed_scripts,
    }
    if enable_capacity:
        payload["totalCapacityEvictions"] = total_evictions
    return payload
