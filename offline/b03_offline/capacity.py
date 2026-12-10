"""P2 多业务共享链路带宽预留账本、超容按优先级重建与版本化路径提交控制。

明确的离线容量记账假设（均在输出中显式声明，便于 P4 与在线 rx 实测对照）：
1. 每条活跃业务按 `requirement.bandwidthBps` 在其路径的每条链路上记账预留带宽；
2. 支持两种容量共享口径：
   - `undirected_shared`（默认保守口径）：同一 `linkId` 两个方向的业务共同扣除该链路的 `bandwidthBps`；
   - `directional`（对齐随包 netsim 双出口分别整形实查）：同一 `linkId` 的正反向出口 `(u->v)` 与 `(v->u)` 各自拥有 `bandwidthBps` 容量，同向业务共用该方向出口容量；
3. 换路时执行原子校验与预留切换：对同一业务新旧路径共用的链路只记一次，校验失败时旧状态与旧预留保持不变；
4. 候选与状态版本 `stateVersion` 绑定，`apply_path` 携带 `requestId` 幂等，过期候选返回 `stale_candidate` 拒绝修改。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any, Callable, Sequence

from .data_loader import Service
from .graph import NetworkGraph
from .path_search import (
    NARROW_LINK_BPS,
    CandidatePath,
    SEARCH_STATUS_FOUND,
    SEARCH_STATUS_LIMITED,
    SEARCH_STATUS_NO_IMPROVEMENT,
    SEARCH_STATUS_NO_PATH,
    search_feasible_paths,
)
from .qos import PathEvaluation, evaluate_path

CAPACITY_MODE_UNDIRECTED = "undirected_shared"
CAPACITY_MODE_DIRECTIONAL = "directional"
VALID_CAPACITY_MODES = {CAPACITY_MODE_UNDIRECTED, CAPACITY_MODE_DIRECTIONAL}

PRIORITY_POLICY_ONLY = "priority_only"
PRIORITY_POLICY_TEST_FIRST = "test_first"
VALID_PRIORITY_POLICIES = {PRIORITY_POLICY_ONLY, PRIORITY_POLICY_TEST_FIRST}

_RX_REVIEW_RANK = {"RX_SAMPLE_MEETS_THRESHOLDS": 0, "RX_STILL_DEGRADED": 2}

SlotKey = tuple[str, str, str]  # (linkId, fromNode, toNode) 或 undirected 时 (linkId, "*", "*")


def make_slot_key(link_id: str, from_node: str, to_node: str, capacity_mode: str) -> SlotKey:
    if capacity_mode == CAPACITY_MODE_DIRECTIONAL:
        return (link_id, from_node, to_node)
    return (link_id, "*", "*")


def service_priority_key(service: Service, priority_policy: str) -> tuple[int, int, str]:
    """返回可排序的优先级元组（值越小越优先）。"""
    if priority_policy == PRIORITY_POLICY_TEST_FIRST:
        cat_rank = 0 if service.category == "test" else 1
        return (cat_rank, -service.priority, service.service_id)
    return (0, -service.priority, service.service_id)


def path_directed_hops(
    link_ids: Sequence[str],
    node_ids: Sequence[str],
) -> list[tuple[str, str, str]]:
    if len(node_ids) != len(link_ids) + 1:
        raise ValueError(f"节点序列长度 ({len(node_ids)}) 与链路序列长度 ({len(link_ids)}) 不匹配")
    return [(link_ids[i], node_ids[i], node_ids[i + 1]) for i in range(len(link_ids))]


class CapacityLedger:
    """多业务共享链路带宽预留账本。"""

    def __init__(self, capacity_mode: str = CAPACITY_MODE_UNDIRECTED, *, bandwidth_headroom: float = 0) -> None:
        if capacity_mode not in VALID_CAPACITY_MODES:
            raise ValueError(f"不支持的容量口径: {capacity_mode!r}，可选 {sorted(VALID_CAPACITY_MODES)}")
        if not 0 <= bandwidth_headroom <= 1:
            raise ValueError("带宽余量必须在 [0, 1] 内")
        self.capacity_mode = capacity_mode
        self.bandwidth_headroom = bandwidth_headroom
        multiplier = 1 + Fraction(str(bandwidth_headroom))
        self._capacity_numerator = multiplier.denominator
        self._capacity_denominator = multiplier.numerator
        # slot_key -> {service_id: reserved_bps}
        self._slot_reservations: dict[SlotKey, dict[str, int]] = {}
        # service_id -> (slot_keys, reserved_bps)
        self._service_slots: dict[str, tuple[tuple[SlotKey, ...], int]] = {}

    def _capacity_budget(self, raw_capacity_bps: int) -> int:
        return raw_capacity_bps * self._capacity_numerator // self._capacity_denominator

    def reserved_on_slot(self, slot: SlotKey, *, exclude_service_id: str | None = None) -> int:
        bucket = self._slot_reservations.get(slot)
        if not bucket:
            return 0
        if exclude_service_id is None:
            return sum(bucket.values())
        return sum(bw for sid, bw in bucket.items() if sid != exclude_service_id)

    def reserved_for_services(self, slot: SlotKey, service_ids: set[str]) -> int:
        return sum(bps for sid, bps in self._slot_reservations.get(slot, {}).items() if sid in service_ids)

    def reservation_signature(self, *, exclude_service_id: str | None = None) -> tuple:
        """Stable capacity input for comparing observed snapshots."""
        if exclude_service_id is None:
            return tuple(sorted((slot, tuple(sorted(used.items()))) for slot, used in self._slot_reservations.items()))
        reservations = []
        for slot, used in self._slot_reservations.items():
            remaining = tuple(sorted((sid, bw) for sid, bw in used.items() if sid != exclude_service_id))
            if remaining:
                reservations.append((slot, remaining))
        return tuple(sorted(reservations))

    def available_bandwidth(
        self,
        graph: NetworkGraph,
        link_id: str,
        from_node: str,
        to_node: str,
        *,
        exclude_service_id: str | None = None,
    ) -> int:
        link = graph.links[link_id]
        slot = make_slot_key(link_id, from_node, to_node, self.capacity_mode)
        used = self.reserved_on_slot(slot, exclude_service_id=exclude_service_id)
        return self._capacity_budget(link.params.bandwidth_bps) - used

    def make_available_bw_fn(
        self,
        graph: NetworkGraph,
        *,
        exclude_service_id: str | None = None,
    ) -> Callable[[str, str, str], int]:
        def _fn(link_id: str, from_node: str, to_node: str) -> int:
            return self.available_bandwidth(
                graph,
                link_id,
                from_node,
                to_node,
                exclude_service_id=exclude_service_id,
            )

        return _fn

    def check_path_capacity(
        self,
        graph: NetworkGraph,
        service: Service,
        link_ids: Sequence[str],
        node_ids: Sequence[str],
    ) -> list[dict[str, Any]]:
        """检查新路径每一跳剩余带宽（排除自身旧预留，共用链路只记一次）。"""
        needed = service.requirement.bandwidth_bps
        shortfalls: list[dict[str, Any]] = []
        seen_slots: set[SlotKey] = set()
        for lid, u, v in path_directed_hops(link_ids, node_ids):
            slot = make_slot_key(lid, u, v, self.capacity_mode)
            if slot in seen_slots:
                continue
            seen_slots.add(slot)
            avail = self.available_bandwidth(
                graph,
                lid,
                u,
                v,
                exclude_service_id=service.service_id,
            )
            if avail < needed:
                shortfalls.append(
                    {
                        "linkId": lid,
                        "direction": f"{u}->{v}" if self.capacity_mode == CAPACITY_MODE_DIRECTIONAL else "both",
                        "linkCapacityBps": self._capacity_budget(graph.links[lid].params.bandwidth_bps),
                        "availableBps": avail,
                        "requiredBps": needed,
                    }
                )
        return shortfalls

    def reserve_path(
        self,
        graph: NetworkGraph,
        service: Service,
        link_ids: Sequence[str],
        node_ids: Sequence[str],
    ) -> tuple[bool, list[dict[str, Any]]]:
        """原子校验并更新业务预留：失败时不改动旧预留，成功时共用链路只记一次。"""
        shortfalls = self.check_path_capacity(graph, service, link_ids, node_ids)
        if shortfalls:
            return False, shortfalls

        self.reserve_observed_path(service, link_ids, node_ids)
        return True, []

    def reserve_observed_path(
        self, service: Service, link_ids: Sequence[str], node_ids: Sequence[str]
    ) -> None:
        """登记仿真器已生效的路径，包括超出容量预算的预留。"""
        self.release(service.service_id)
        hops = path_directed_hops(link_ids, node_ids)
        slots: list[SlotKey] = []
        bw = service.requirement.bandwidth_bps
        for lid, u, v in hops:
            slot = make_slot_key(lid, u, v, self.capacity_mode)
            if slot not in slots:
                slots.append(slot)
                self._slot_reservations.setdefault(slot, {})[service.service_id] = bw
        self._service_slots[service.service_id] = (tuple(slots), bw)

    def release(self, service_id: str) -> None:
        entry = self._service_slots.pop(service_id, None)
        if entry is None:
            return
        slots, _ = entry
        for slot in slots:
            bucket = self._slot_reservations.get(slot)
            if bucket is not None:
                bucket.pop(service_id, None)
                if not bucket:
                    self._slot_reservations.pop(slot, None)

    def find_overloaded_slots(self, graph: NetworkGraph) -> list[dict[str, Any]]:
        """查找所有已预留带宽超过当前链路容量的链路槽位。"""
        overloaded: list[dict[str, Any]] = []
        for slot in sorted(self._slot_reservations.keys()):
            lid, u, v = slot
            link = graph.links.get(lid)
            if link is None or link.status != "up":
                continue
            bucket = self._slot_reservations[slot]
            used = sum(bucket.values())
            cap = self._capacity_budget(link.params.bandwidth_bps)
            if used > cap:
                overloaded.append(
                    {
                        "slot": slot,
                        "linkId": lid,
                        "direction": f"{u}->{v}" if self.capacity_mode == CAPACITY_MODE_DIRECTIONAL else "both",
                        "capacityBps": cap,
                        "usedBps": used,
                        "excessBps": used - cap,
                        "serviceIds": sorted(bucket.keys()),
                    }
                )
        return overloaded

    def evict_overloaded_services(
        self,
        graph: NetworkGraph,
        services: dict[str, Service],
        *,
        priority_policy: str = PRIORITY_POLICY_ONLY,
    ) -> list[dict[str, Any]]:
        """链路降容超载时，按优先级保留高优业务，逐出装不下的低优业务并返回驱逐记录。"""
        evictions: list[dict[str, Any]] = []
        while True:
            overloaded = self.find_overloaded_slots(graph)
            if not overloaded:
                break
            # 每次处理字典序第一个超载槽位，按优先级从高到低保留，放不下的逐出
            slot_info = overloaded[0]
            slot: SlotKey = slot_info["slot"]
            cap = slot_info["capacityBps"]
            lid = slot_info["linkId"]
            direction = slot_info["direction"]
            bucket = dict(self._slot_reservations.get(slot, {}))

            ordered_sids = sorted(
                bucket.keys(),
                key=lambda sid: service_priority_key(services[sid], priority_policy),
            )
            running_used = 0
            for sid in ordered_sids:
                bw = bucket[sid]
                if running_used + bw <= cap:
                    running_used += bw
                else:
                    self.release(sid)
                    evictions.append(
                        {
                            "serviceId": sid,
                            "priority": services[sid].priority,
                            "category": services[sid].category,
                            "overloadedLinkId": lid,
                            "direction": direction,
                            "linkCapacityBps": cap,
                            "serviceBandwidthBps": bw,
                            "reason": (
                                f"CAPACITY_OVERLOAD: 链路 {lid} ({direction}) 容量降至 {cap} bps，"
                                f"按优先级重建预留时需释放 {sid} ({bw} bps)"
                            ),
                        }
                    )
        return evictions

    def utilization_summary(self, graph: NetworkGraph) -> dict[str, Any]:
        """汇总当前各链路预留带宽利用率与峰值，供诊断与对比。"""
        slot_usages: list[dict[str, Any]] = []
        max_util = 0.0
        oversubscribed_count = 0
        for slot in sorted(self._slot_reservations.keys()):
            lid, u, v = slot
            cap = self._capacity_budget(graph.links[lid].params.bandwidth_bps)
            used = sum(self._slot_reservations[slot].values())
            util = used / cap if cap > 0 else 0.0
            if util > max_util:
                max_util = util
            if used > cap:
                oversubscribed_count += 1
            slot_usages.append(
                {
                    "linkId": lid,
                    "direction": f"{u}->{v}" if self.capacity_mode == CAPACITY_MODE_DIRECTIONAL else "both",
                    "capacityBps": cap,
                    "reservedBps": used,
                    "remainingBps": cap - used,
                    "utilization": round(util, 6),
                    "serviceCount": len(self._slot_reservations[slot]),
                }
            )
        slot_usages.sort(key=lambda x: (-x["utilization"], x["linkId"], x["direction"]))
        return {
            "capacityMode": self.capacity_mode,
            "activeReservedSlots": len(slot_usages),
            "oversubscribedSlots": oversubscribed_count,
            "maxUtilization": round(max_util, 6),
            "topUtilizedSlots": slot_usages[:10],
        }

    def independent_verify(
        self,
        graph: NetworkGraph,
        services: dict[str, Service],
        active_paths: dict[str, tuple[str, ...] | None],
        active_nodes: dict[str, tuple[str, ...]],
    ) -> dict[str, Any]:
        """不信任账本内部缓存，从 active_paths 独立重算全网预留并核对零超容与账本一致。"""
        recomputed: dict[SlotKey, dict[str, int]] = {}
        for sid, link_ids in sorted(active_paths.items()):
            if not link_ids:
                continue
            node_ids = active_nodes.get(sid, ())
            bw = services[sid].requirement.bandwidth_bps
            seen: set[SlotKey] = set()
            for lid, u, v in path_directed_hops(link_ids, node_ids):
                slot = make_slot_key(lid, u, v, self.capacity_mode)
                if slot in seen:
                    continue
                seen.add(slot)
                recomputed.setdefault(slot, {})[sid] = bw

        oversubscribed: list[dict[str, Any]] = []
        for slot, bucket in sorted(recomputed.items()):
            lid, u, v = slot
            cap = self._capacity_budget(graph.links[lid].params.bandwidth_bps)
            used = sum(bucket.values())
            if used > cap:
                oversubscribed.append(
                    {
                        "linkId": lid,
                        "direction": f"{u}->{v}" if self.capacity_mode == CAPACITY_MODE_DIRECTIONAL else "both",
                        "capacityBps": cap,
                        "usedBps": used,
                    }
                )

        ledger_consistent = recomputed == self._slot_reservations
        passed = (len(oversubscribed) == 0) and ledger_consistent
        return {
            "passed": passed,
            "capacityMode": self.capacity_mode,
            "oversubscribedSlots": oversubscribed,
            "ledgerMatchesActivePaths": ledger_consistent,
        }


@dataclass(frozen=True)
class StoredCandidate:
    candidate_id: str
    service_id: str
    state_version: int
    link_ids: tuple[str, ...]
    node_ids: tuple[str, ...]
    metrics: dict[str, Any]
    delta_relief: bool = False


class CapacityController:
    """带 stateVersion 与 requestId 幂等保护的最小工具控制器（衔接 P2 争抢测试与 P3 LLM 工具）。"""

    def __init__(
        self,
        graph: NetworkGraph,
        services: dict[str, Service],
        *,
        capacity_mode: str = CAPACITY_MODE_UNDIRECTED,
        priority_policy: str = PRIORITY_POLICY_ONLY,
        transit_node_types: Sequence[str] | None = ("ground", "air"),
        max_candidates: int = 3,
        max_expansions: int = 5000,
        max_hops: int = 16,
        bandwidth_headroom: float = 0,
        exclude_current_path: bool = False,
        allow_shared_bottleneck_relief: bool = False,
        load_aware_ranking: bool = False,
        preserve_endpoint_attachments: bool = False,
    ) -> None:
        self.graph = graph
        self.services = dict(services)
        self.capacity_mode = capacity_mode
        self.priority_policy = priority_policy
        self.transit_node_types = tuple(transit_node_types) if transit_node_types else ()
        self.max_candidates = max_candidates
        self.max_expansions = max_expansions
        self.max_hops = max_hops
        self.exclude_current_path = exclude_current_path
        self.allow_shared_bottleneck_relief = allow_shared_bottleneck_relief
        self.load_aware_ranking = load_aware_ranking
        self.preserve_endpoint_attachments = preserve_endpoint_attachments

        self.ledger = CapacityLedger(capacity_mode=capacity_mode, bandwidth_headroom=bandwidth_headroom)
        self.active_paths: dict[str, tuple[str, ...] | None] = {sid: None for sid in self.services}
        self.active_nodes: dict[str, tuple[str, ...]] = {sid: () for sid in self.services}
        self.rx_degraded_paths: dict[str, tuple[str, ...]] = {}
        self.rx_path_reviews: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {}
        self.failed_paths: dict[str, set[tuple[str, ...]]] = {}
        self.failed_node_sequences: dict[str, set[tuple[str, ...]]] = {}
        self.state_version: int = 1
        self._candidate_seq: int = 0
        self._candidates: dict[str, StoredCandidate] = {}
        self._receipts: dict[tuple[str, str, str], dict[str, Any]] = {}

    def bump_state_version(self) -> int:
        self.state_version += 1
        return self.state_version

    def _path_slots(self, link_ids: Sequence[str], node_ids: Sequence[str]) -> list[SlotKey]:
        seen: list[SlotKey] = []
        for lid, u, v in path_directed_hops(link_ids, node_ids):
            slot = make_slot_key(lid, u, v, self.capacity_mode)
            if slot not in seen:
                seen.append(slot)
        return seen

    def _narrow_link_count(self, link_ids: Sequence[str]) -> int:
        return sum(self.graph.links[lid].params.bandwidth_bps < NARROW_LINK_BPS for lid in link_ids)

    def _path_load_stats(
        self,
        service_id: str,
        link_ids: Sequence[str],
        node_ids: Sequence[str],
        *,
        shared_slots: set[SlotKey] | None = None,
    ) -> tuple[int, float, float, float, float]:
        """计算某路径切换后的 (超载槽位数, 峰值利用率, 非共用槽位峰值利用率, 双工峰值利用率, 累计利用率)。"""
        bw = self.services[service_id].requirement.bandwidth_bps
        overloaded = 0
        max_util = 0.0
        non_shared_max_util = 0.0
        max_duplex_util = 0.0
        sum_util = 0.0
        for slot in self._path_slots(link_ids, node_ids):
            lid = slot[0]
            link = self.graph.links.get(lid)
            if link is None:
                continue
            cap = self.ledger._capacity_budget(link.params.bandwidth_bps)
            used = self.ledger.reserved_on_slot(slot, exclude_service_id=service_id) + bw
            util = (used / cap) if cap > 0 else float("inf")
            if self.capacity_mode == CAPACITY_MODE_DIRECTIONAL:
                rev_slot: SlotKey = (lid, slot[2], slot[1])
                rev_used = self.ledger.reserved_on_slot(rev_slot, exclude_service_id=service_id)
                duplex_util = ((used + rev_used) / cap) if cap > 0 else float("inf")
            else:
                duplex_util = util
            if used > cap:
                overloaded += 1
            if util > max_util:
                max_util = util
            if duplex_util > max_duplex_util:
                max_duplex_util = duplex_util
            if shared_slots is None or slot not in shared_slots:
                if util > non_shared_max_util:
                    non_shared_max_util = util
            sum_util += util
        return overloaded, max_util, non_shared_max_util, max_duplex_util, sum_util

    def needs_uhf_bypass(self, service_id: str) -> bool:
        """A parallel link with the same nodes can retain the narrow forwarding hop."""
        required_bps = self.services[service_id].requirement.bandwidth_bps
        return self.exclude_current_path and any(
            link is not None and link.link_type.lower() == "uhf" and link.params.bandwidth_bps < required_bps
            for link in (self.graph.links.get(lid) for lid in self.active_paths.get(service_id) or ())
        )

    def _path_remaining_margins(
        self, service_id: str, link_ids: Sequence[str], node_ids: Sequence[str],
    ) -> dict[SlotKey, int]:
        demand = self.services[service_id].requirement.bandwidth_bps
        return {
            make_slot_key(lid, source, dest, self.capacity_mode):
                self.ledger.available_bandwidth(
                    self.graph, lid, source, dest, exclude_service_id=service_id,
                ) - demand
            for lid, source, dest in path_directed_hops(link_ids, node_ids)
        }

    def candidate_rx_evidence(
        self, service_id: str, link_ids: Sequence[str], node_ids: Sequence[str],
    ) -> dict[str, Any]:
        """Describe congestion and recent RX outcomes for a verified candidate."""
        margins = self._path_remaining_margins(service_id, link_ids, node_ids)
        current_links = self.active_paths.get(service_id) or ()
        current_nodes = self.active_nodes.get(service_id, ())
        current_margins = (
            self._path_remaining_margins(service_id, current_links, current_nodes)
            if current_links and len(current_nodes) == len(current_links) + 1
            and all(lid in self.graph.links for lid in current_links)
            else {}
        )
        tightest = min(current_margins.values(), default=None)
        margin_rows = {
            slot: {
                "linkId": slot[0],
                "direction": f"{slot[1]}->{slot[2]}" if self.capacity_mode == CAPACITY_MODE_DIRECTIONAL else "both",
                "remainingMarginBps": margin,
            }
            for slot, margin in margins.items()
        }
        priority = service_priority_key(self.services[service_id], self.priority_policy)[:2]
        higher_priority_ids = {
            sid for sid, service in self.services.items()
            if service_priority_key(service, self.priority_policy)[:2] < priority
        }
        review = self.rx_path_reviews.get(service_id, {}).get(tuple(link_ids))
        return {
            "remainingMarginBps": min(margins.values(), default=None),
            "remainingMargins": list(margin_rows.values()),
            "sharedCurrentBottlenecks": [
                margin_rows[slot] for slot, margin in current_margins.items()
                if margin == tightest and slot in margin_rows
            ],
            "samePathRx": review,
            "peakHigherPriorityReservedBps": max(
                (self.ledger.reserved_for_services(slot, higher_priority_ids) for slot in margins),
                default=0,
            ),
        }

    def find_paths(
        self, service_id: str, *, register_candidates: bool = True, deadline: float | None = None,
    ) -> dict[str, Any]:
        """查询业务当前状态、超限项与当前剩余容量下的可行候选（绑定 stateVersion）。"""
        if service_id not in self.services:
            return {"ok": False, "error": "SERVICE_NOT_FOUND", "message": f"未知业务: {service_id}"}
        svc = self.services[service_id]
        cur_links = self.active_paths.get(service_id)
        cur_nodes = self.active_nodes.get(service_id, ())
        current_eval_obj = (
            evaluate_path(self.graph, svc, cur_links, require_simple=True)
            if cur_links
            else None
        )
        current_eval = current_eval_obj.to_dict() if current_eval_obj else None

        ledger_available = self.ledger.make_available_bw_fn(self.graph, exclude_service_id=service_id)
        attachments: dict[str, str] = {}
        if self.preserve_endpoint_attachments and cur_links and len(cur_nodes) == len(cur_links) + 1:
            access = (self.graph.links.get(cur_links[0]), self.graph.links.get(cur_links[-1]))
            if all(edge is not None and edge.params.bandwidth_bps >= NARROW_LINK_BPS for edge in access):
                for endpoint, neighbor, link in zip(
                    (svc.src_node_id, svc.dst_node_id), (cur_nodes[1], cur_nodes[-2]), access, strict=True,
                ):
                    node = self.graph.nodes.get(neighbor)
                    if link.status == "up" and node is not None and node.status == "online":
                        attachments[endpoint] = neighbor

        def avail_fn(lid: str, u: str, v: str) -> int:
            # Keep healthy wide access switches while seeking relief. Narrow
            # access links can still be replaced by a wider alternative.
            if (u in attachments and attachments[u] != v) or (v in attachments and attachments[v] != u):
                return -1
            return ledger_available(lid, u, v)
        degraded_path = self.rx_degraded_paths.get(service_id)
        excluded_paths = set(self.failed_paths.get(service_id, ()))
        excluded_nodes = set(self.failed_node_sequences.get(service_id, ()))
        if degraded_path:
            excluded_paths.add(degraded_path)
            if cur_nodes:
                excluded_nodes.add(cur_nodes)
        if self.exclude_current_path and cur_links:
            excluded_paths.add(cur_links)
            if cur_nodes and self.needs_uhf_bypass(service_id):
                excluded_nodes.add(cur_nodes)

        use_rx_evidence = bool(degraded_path) and any(
            review.get("status") in _RX_REVIEW_RANK
            for review in self.rx_path_reviews.get(service_id, {}).values()
        )
        search_k = self.max_candidates
        if self.load_aware_ranking or self.allow_shared_bottleneck_relief or use_rx_evidence:
            search_k = max(self.max_candidates * 4, 12)
        search_options = dict(
            max_candidates=search_k,
            max_expansions=self.max_expansions,
            max_hops=self.max_hops,
            transit_node_types=self.transit_node_types,
            exclude_link_sequences=excluded_paths,
            exclude_node_sequences=excluded_nodes,
            prefer_wide_links=self.load_aware_ranking,
            unique_node_sequences=bool(degraded_path),
            deadline=deadline,
        )
        cur_slots = set(self._path_slots(cur_links, cur_nodes)) if (cur_links and cur_nodes) else set()
        current_overloads, current_peak, *_ = (
            self._path_load_stats(service_id, cur_links, cur_nodes)
            if (cur_links and cur_nodes)
            else (0, 0.0, 0.0, 0.0, 0.0)
        )
        filter_rx_congestion = (
            self.load_aware_ranking and self.allow_shared_bottleneck_relief and degraded_path
            and current_eval_obj is not None and current_eval_obj.passed
            and current_overloads == 0 and current_peak >= 0.90
        )

        def reduces_peak(evaluation: PathEvaluation) -> bool:
            _, peak, *_ = self._path_load_stats(service_id, evaluation.link_ids, evaluation.node_ids)
            return peak < current_peak - 0.02

        search_res = search_feasible_paths(
            self.graph, svc, available_bw_fn=avail_fn,
            candidate_filter=reduces_peak if filter_rx_congestion else None, **search_options,
        )
        used_delta_relief = False

        # 若严格零超载无解，且启用了“必经接入瓶颈增量减压”，允许复用当前已占必经槽位（增量 Δ=0），
        # 仅返回能严格减少超载槽位数且不制造任何新超载槽位的核心绕行候选。
        if (
            self.allow_shared_bottleneck_relief
            and search_res.status in {SEARCH_STATUS_NO_PATH, SEARCH_STATUS_LIMITED}
            and not search_res.deadline_exhausted
            and cur_slots
            and current_overloads >= 1
        ):
            needed_bw = svc.requirement.bandwidth_bps

            def _delta_avail_fn(link_id: str, u: str, v: str) -> int:
                strict_avail = avail_fn(link_id, u, v)
                slot = make_slot_key(link_id, u, v, self.capacity_mode)
                if slot in cur_slots:
                    return max(strict_avail, needed_bw)
                return strict_avail

            def reduces_overload(evaluation: PathEvaluation) -> bool:
                overloads, _, new_peak, *_ = self._path_load_stats(
                    service_id, evaluation.link_ids, evaluation.node_ids, shared_slots=cur_slots,
                )
                return overloads < current_overloads and new_peak <= 1.0 + 1e-9

            relief_res = search_feasible_paths(
                self.graph, svc, available_bw_fn=_delta_avail_fn,
                candidate_filter=reduces_overload, **search_options,
            )
            used_delta_relief = relief_res.status == SEARCH_STATUS_FOUND
            if (
                used_delta_relief or relief_res.status == SEARCH_STATUS_LIMITED
                or (relief_res.status == SEARCH_STATUS_NO_IMPROVEMENT and search_res.status == SEARCH_STATUS_NO_PATH)
            ):
                search_res = relief_res

        if search_res.status == SEARCH_STATUS_NO_IMPROVEMENT:
            search_res = replace(
                search_res, failure_reason="NO_CONGESTION_IMPROVEMENT: 可行候选均无法缓解当前拥塞",
            )

        def rank_by_load(candidate: CandidatePath) -> tuple:
            evaluation = candidate.evaluation
            overloads, peak, new_peak, duplex_peak, total = self._path_load_stats(
                service_id, evaluation.link_ids, evaluation.node_ids, shared_slots=cur_slots or None,
            )
            narrow = self._narrow_link_count(evaluation.link_ids) if self.load_aware_ranking else 0
            if use_rx_evidence:
                evidence = self.candidate_rx_evidence(service_id, evaluation.link_ids, evaluation.node_ids)
                review = evidence["samePathRx"] or {}
                load_rank = (
                    overloads,
                    _RX_REVIEW_RANK.get(review.get("status"), 1),
                    len(evidence["sharedCurrentBottlenecks"]),
                    evidence["peakHigherPriorityReservedBps"],
                    -(evidence["remainingMarginBps"] or 0),
                    narrow,
                    round(new_peak if used_delta_relief else peak, 4),
                )
            else:
                load_rank = (narrow, overloads, round(new_peak, 4)) if used_delta_relief else (overloads, narrow, round(peak, 4))
            return (*load_rank, round(duplex_peak, 4), round(total, 4),
                    evaluation.metrics.delay_ms if evaluation.metrics else float("inf"),
                    len(evaluation.link_ids), evaluation.link_ids)

        selected_candidates = (
            sorted(search_res.candidates, key=rank_by_load)
            if self.load_aware_ranking or used_delta_relief or use_rx_evidence else search_res.candidates
        )[:self.max_candidates]

        if not register_candidates:
            return {
                "searchStatus": search_res.status,
                "failureReason": search_res.failure_reason,
                "candidateCount": len(selected_candidates),
                "candidates": [
                    {
                        "linkIds": list(candidate.evaluation.link_ids),
                        "nodeIds": list(candidate.evaluation.node_ids),
                        "deltaRelief": used_delta_relief,
                    }
                    for candidate in selected_candidates
                ],
                "budgetExhausted": search_res.budget_exhausted,
                "hopLimitHit": search_res.hop_limit_hit,
                "deadlineExhausted": search_res.deadline_exhausted,
                "expansionsUsed": search_res.expansions_used,
                "maxExpansions": search_res.max_expansions,
            }

        issued: list[dict[str, Any]] = []
        if search_res.status == SEARCH_STATUS_FOUND and selected_candidates:
            for rank_idx, cand in enumerate(selected_candidates, start=1):
                self._candidate_seq += 1
                cid = f"cand-{self.state_version}-{self._candidate_seq:04d}"
                metrics_dict = cand.evaluation.metrics.to_dict() if cand.evaluation.metrics else {}
                stored = StoredCandidate(
                    candidate_id=cid,
                    service_id=service_id,
                    state_version=self.state_version,
                    link_ids=cand.evaluation.link_ids,
                    node_ids=cand.evaluation.node_ids,
                    metrics=metrics_dict,
                    delta_relief=used_delta_relief,
                )
                self._candidates[cid] = stored
                cand_entry = {
                    "candidateId": cid,
                    "rank": rank_idx,
                    "stateVersion": self.state_version,
                    "linkIds": list(stored.link_ids),
                    "nodeIds": list(stored.node_ids),
                    "metrics": metrics_dict,
                }
                if stored.delta_relief:
                    cand_entry["deltaRelief"] = True
                issued.append(cand_entry)

        return {
            "ok": True,
            "serviceId": service_id,
            "stateVersion": self.state_version,
            "currentPathEvaluation": current_eval,
            "searchStatus": search_res.status,
            "failureReason": search_res.failure_reason,
            "candidates": issued,
        }

    def apply_path(self, service_id: str, candidate_id: str, request_id: str) -> dict[str, Any]:
        """按候选 ID 提交路径：支持同参数 requestId 幂等、stateVersion 过期拒绝与原子容量校验。"""
        receipt_key = (service_id, candidate_id, request_id)
        if receipt_key in self._receipts:
            cached = dict(self._receipts[receipt_key])
            cached["idempotentReplay"] = True
            return cached

        def _record(payload: dict[str, Any]) -> dict[str, Any]:
            self._receipts[receipt_key] = dict(payload)
            return payload

        if service_id not in self.services:
            return _record(
                {
                    "accepted": False,
                    "requestId": request_id,
                    "serviceId": service_id,
                    "error": "SERVICE_NOT_FOUND",
                    "message": f"未知业务: {service_id}",
                }
            )

        cand = self._candidates.get(candidate_id)
        if cand is None:
            return _record(
                {
                    "accepted": False,
                    "requestId": request_id,
                    "serviceId": service_id,
                    "error": "CANDIDATE_NOT_FOUND",
                    "message": f"未知候选 ID: {candidate_id}",
                }
            )

        if cand.service_id != service_id:
            return _record(
                {
                    "accepted": False,
                    "requestId": request_id,
                    "serviceId": service_id,
                    "error": "CANDIDATE_SERVICE_MISMATCH",
                    "message": f"候选 {candidate_id} 属于 {cand.service_id}，不能提交给 {service_id}",
                }
            )

        if cand.state_version != self.state_version:
            return _record(
                {
                    "accepted": False,
                    "requestId": request_id,
                    "serviceId": service_id,
                    "candidateId": candidate_id,
                    "error": "stale_candidate",
                    "candidateStateVersion": cand.state_version,
                    "currentStateVersion": self.state_version,
                    "message": (
                        f"候选 {candidate_id} 绑定状态版本 {cand.state_version} 已过期"
                        f"（当前版本 {self.state_version}），请重新调用 find_paths"
                    ),
                }
            )

        svc = self.services[service_id]
        ev = evaluate_path(self.graph, svc, cand.link_ids, require_simple=True)
        if not ev.passed:
            return _record(
                {
                    "accepted": False,
                    "requestId": request_id,
                    "serviceId": service_id,
                    "candidateId": candidate_id,
                    "error": "QOS_OR_STRUCTURE_FAILED",
                    "failureReasons": ev.failure_reasons(),
                }
            )

        if cand.delta_relief and self.allow_shared_bottleneck_relief:
            cur_links = self.active_paths.get(service_id)
            cur_nodes = self.active_nodes.get(service_id, ())
            cur_slots = set(self._path_slots(cur_links, cur_nodes)) if (cur_links and cur_nodes) else set()
            cur_over = self._path_load_stats(service_id, cur_links, cur_nodes)[0] if (cur_links and cur_nodes) else 0
            new_over, _, new_ns_max, _, _ = self._path_load_stats(
                service_id, ev.link_ids, ev.node_ids, shared_slots=cur_slots
            )
            if not cur_slots or new_over >= cur_over or new_ns_max > 1.0 + 1e-9:
                return _record(
                    {
                        "accepted": False,
                        "requestId": request_id,
                        "serviceId": service_id,
                        "candidateId": candidate_id,
                        "error": "CAPACITY_INSUFFICIENT",
                        "shortfalls": [],
                    }
                )
            self.ledger.reserve_observed_path(svc, ev.link_ids, ev.node_ids)
        else:
            ok, shortfalls = self.ledger.reserve_path(self.graph, svc, ev.link_ids, ev.node_ids)
            if not ok:
                return _record(
                    {
                        "accepted": False,
                        "requestId": request_id,
                        "serviceId": service_id,
                        "candidateId": candidate_id,
                        "error": "CAPACITY_INSUFFICIENT",
                        "shortfalls": shortfalls,
                    }
                )

        self.active_paths[service_id] = ev.link_ids
        self.active_nodes[service_id] = ev.node_ids
        new_version = self.bump_state_version()
        receipt = {
            "accepted": True,
            "requestId": request_id,
            "serviceId": service_id,
            "candidateId": candidate_id,
            "newStateVersion": new_version,
            "linkIds": list(ev.link_ids),
            "nodeIds": list(ev.node_ids),
            "metrics": ev.metrics.to_dict() if ev.metrics else None,
        }
        if cand.delta_relief:
            receipt["deltaRelief"] = True
        return _record(receipt)
