"""基于当前拓扑的独立无环 QoS 约束路径搜索。

本模块仅读取内存中的 NetworkGraph 与 Service，绝不读取 service-paths.json。
采用按（端到端时延、跳数、链路 ID 序列）排序的确定性优先队列搜索，
利用单调约束剪枝，并在搜索预算耗尽时明确返回 SEARCH_LIMITED，不误判为无解。
"""

from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Callable, Sequence

from .data_loader import Service
from .graph import NetworkGraph
from .qos import QOS_EPS, PathEvaluation, evaluate_path

AvailableBwFn = Callable[[str, str, str], int]

SEARCH_STATUS_FOUND = "FOUND"
SEARCH_STATUS_NO_PATH = "NO_PATH"
SEARCH_STATUS_LIMITED = "SEARCH_LIMITED"
SEARCH_STATUS_NO_IMPROVEMENT = "NO_IMPROVEMENT"
NARROW_LINK_BPS = 1_000_000


@dataclass(frozen=True)
class CandidatePath:
    rank: int
    evaluation: PathEvaluation

    def to_dict(self) -> dict[str, Any]:
        payload = self.evaluation.to_dict()
        payload["rank"] = self.rank
        return payload


@dataclass(frozen=True)
class SearchResult:
    status: str
    candidates: tuple[CandidatePath, ...]
    expansions_used: int
    max_expansions: int
    max_candidates: int
    max_hops: int
    budget_exhausted: bool
    hop_limit_hit: bool
    transit_node_types: tuple[str, ...]
    failure_reason: str | None = None
    used_reference_paths_file: bool = False
    deadline_exhausted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "searchStatus": self.status,
            "failureReason": self.failure_reason,
            "searchBudget": {
                "maxCandidates": self.max_candidates,
                "maxExpansions": self.max_expansions,
                "expansionsUsed": self.expansions_used,
                "maxHops": self.max_hops,
                "budgetExhausted": self.budget_exhausted,
                "hopLimitHit": self.hop_limit_hit,
                "transitNodeTypes": list(self.transit_node_types),
                "usedReferencePathsFile": self.used_reference_paths_file,
            },
            "candidateCount": len(self.candidates),
            "candidates": [c.to_dict() for c in self.candidates],
        }


def _is_reachable(
    graph: NetworkGraph,
    src: str,
    dst: str,
    *,
    min_bandwidth_bps: int | None,
    transit_node_types: tuple[str, ...],
    available_bw_fn: AvailableBwFn | None = None,
    deadline: float | None = None,
) -> bool | None:
    visited = {src}
    queue: deque[str] = deque([src])
    while queue:
        if deadline is not None and monotonic() >= deadline:
            return None
        cur = queue.popleft()
        if cur == dst:
            return True
        for link_id, nxt in graph.neighbors(cur, only_up_links=True, only_online_nodes=True):
            if nxt in visited:
                continue
            if min_bandwidth_bps is not None:
                avail = (
                    available_bw_fn(link_id, cur, nxt)
                    if available_bw_fn is not None
                    else graph.links[link_id].params.bandwidth_bps
                )
                if avail < min_bandwidth_bps:
                    continue
            if nxt != dst and transit_node_types and graph.nodes[nxt].node_type not in transit_node_types:
                continue
            visited.add(nxt)
            queue.append(nxt)
    return False


def search_feasible_paths(
    graph: NetworkGraph,
    service: Service,
    *,
    max_candidates: int = 3,
    max_expansions: int = 5000,
    max_hops: int = 12,
    transit_node_types: Sequence[str] | None = ("ground",),
    exclude_link_sequences: set[tuple[str, ...]] | None = None,
    exclude_node_sequences: set[tuple[str, ...]] | None = None,
    available_bw_fn: AvailableBwFn | None = None,
    prefer_wide_links: bool = False,
    unique_node_sequences: bool = False,
    deadline: float | None = None,
    candidate_filter: Callable[[PathEvaluation], bool] | None = None,
) -> SearchResult:
    """搜索无环 QoS 候选，只有通过附加筛选的路径才计入候选上限。"""
    if max_candidates <= 0:
        raise ValueError(f"max_candidates 必须大于 0: {max_candidates}")
    if max_expansions <= 0:
        raise ValueError(f"max_expansions 必须大于 0: {max_expansions}")
    if max_hops <= 0:
        raise ValueError(f"max_hops 必须大于 0: {max_hops}")

    transit_tuple = tuple(transit_node_types) if transit_node_types else ()
    excluded = exclude_link_sequences or set()
    seen_nodes = set(exclude_node_sequences or ())
    src = service.src_node_id
    dst = service.dst_node_id
    req = service.requirement

    # 1. 端点检查
    if src not in graph.nodes or dst not in graph.nodes:
        return SearchResult(
            status=SEARCH_STATUS_NO_PATH,
            candidates=(),
            expansions_used=0,
            max_expansions=max_expansions,
            max_candidates=max_candidates,
            max_hops=max_hops,
            budget_exhausted=False,
            hop_limit_hit=False,
            transit_node_types=transit_tuple,
            failure_reason=f"NODE_NOT_FOUND: 业务端点不在拓扑中 ({src} -> {dst})",
        )
    if graph.nodes[src].status != "online" or graph.nodes[dst].status != "online":
        offline = [nid for nid in (src, dst) if graph.nodes[nid].status != "online"]
        return SearchResult(
            status=SEARCH_STATUS_NO_PATH,
            candidates=(),
            expansions_used=0,
            max_expansions=max_expansions,
            max_candidates=max_candidates,
            max_hops=max_hops,
            budget_exhausted=False,
            hop_limit_hit=False,
            transit_node_types=transit_tuple,
            failure_reason=f"ENDPOINT_OFFLINE: 业务端点离线 ({', '.join(offline)})",
        )

    def timed_out(
        expansions: int = 0, candidates: tuple[CandidatePath, ...] = (), hop_limit_hit: bool = False,
    ) -> SearchResult:
        return SearchResult(
            status=SEARCH_STATUS_FOUND if candidates else SEARCH_STATUS_LIMITED,
            candidates=candidates,
            expansions_used=expansions,
            max_expansions=max_expansions,
            max_candidates=max_candidates,
            max_hops=max_hops,
            budget_exhausted=True,
            hop_limit_hit=hop_limit_hit,
            transit_node_types=transit_tuple,
            failure_reason=None if candidates else "SEARCH_LIMITED: 已达到算路时限",
            deadline_exhausted=True,
        )

    # 2. 连通性与单跳带宽预检
    reachable = _is_reachable(
        graph, src, dst, min_bandwidth_bps=None,
        transit_node_types=transit_tuple, deadline=deadline,
    )
    if reachable is None:
        return timed_out()
    if not reachable:
        return SearchResult(
            status=SEARCH_STATUS_NO_PATH,
            candidates=(),
            expansions_used=0,
            max_expansions=max_expansions,
            max_candidates=max_candidates,
            max_hops=max_hops,
            budget_exhausted=False,
            hop_limit_hit=False,
            transit_node_types=transit_tuple,
            failure_reason=f"TOPOLOGY_DISCONNECTED: {src} 与 {dst} 在当前可用拓扑上不连通",
        )

    reachable_with_bandwidth = _is_reachable(
        graph,
        src,
        dst,
        min_bandwidth_bps=req.bandwidth_bps,
        transit_node_types=transit_tuple,
        available_bw_fn=available_bw_fn,
        deadline=deadline,
    )
    if reachable_with_bandwidth is None:
        return timed_out()
    if not reachable_with_bandwidth:
        bw_label = "剩余可用带宽" if available_bw_fn is not None else "标称带宽"
        return SearchResult(
            status=SEARCH_STATUS_NO_PATH,
            candidates=(),
            expansions_used=0,
            max_expansions=max_expansions,
            max_candidates=max_candidates,
            max_hops=max_hops,
            budget_exhausted=False,
            hop_limit_hit=False,
            transit_node_types=transit_tuple,
            failure_reason=(
                f"BANDWIDTH_UNSATISFIED: 过滤{bw_label}小于 {req.bandwidth_bps} bps 的链路后，"
                f"{src} 与 {dst} 不连通"
            ),
        )

    # Narrow-link count precedes delay when load-aware routing is enabled.
    jitter_sq_limit = req.jitter_ms ** 2 + QOS_EPS
    heap: list[tuple[int, float, int, tuple[str, ...], str, frozenset[str], float, float, float]] = [
        (0, 0.0, 0, (), src, frozenset({src}), 0.0, 1.0, 0.0)
    ]

    candidates: list[CandidatePath] = []
    rejected_by_filter = False
    expansions = 0
    budget_exhausted = False
    hop_limit_hit = False

    while heap and len(candidates) < max_candidates:
        if deadline is not None and monotonic() >= deadline:
            return timed_out(expansions, tuple(candidates), hop_limit_hit)
        if expansions >= max_expansions:
            budget_exhausted = True
            break

        narrow_count, delay_ms, hop_count, link_ids, cur_node, visited, jitter_sq, survival, ber_sum = heapq.heappop(heap)
        expansions += 1

        if cur_node == dst:
            if link_ids and link_ids not in excluded:
                evaluation = evaluate_path(graph, service, link_ids, require_simple=True)
                if evaluation.passed and evaluation.node_ids not in seen_nodes:
                    if candidate_filter is not None and not candidate_filter(evaluation):
                        rejected_by_filter = True
                        continue
                    candidates.append(CandidatePath(rank=len(candidates) + 1, evaluation=evaluation))
                    if unique_node_sequences:
                        seen_nodes.add(evaluation.node_ids)
            continue

        if hop_count >= max_hops:
            hop_limit_hit = True
            continue

        for link_id, next_node in graph.neighbors(cur_node, only_up_links=True, only_online_nodes=True):
            if next_node in visited:
                continue
            if next_node != dst and transit_tuple and graph.nodes[next_node].node_type not in transit_tuple:
                continue

            params = graph.links[link_id].params
            avail_bw = (
                available_bw_fn(link_id, cur_node, next_node)
                if available_bw_fn is not None
                else params.bandwidth_bps
            )
            if avail_bw < req.bandwidth_bps:
                continue

            new_delay = delay_ms + params.delay_ms
            if new_delay > req.delay_ms + QOS_EPS:
                continue

            new_jitter_sq = jitter_sq + params.jitter_ms ** 2
            if new_jitter_sq > jitter_sq_limit:
                continue

            new_survival = survival * (1.0 - params.packet_loss_rate)
            if (1.0 - new_survival) > req.packet_loss_rate + QOS_EPS:
                continue

            new_ber = ber_sum + params.ber
            if new_ber > req.ber + QOS_EPS:
                continue

            heapq.heappush(
                heap,
                (
                    narrow_count + (prefer_wide_links and params.bandwidth_bps < NARROW_LINK_BPS),
                    new_delay,
                    hop_count + 1,
                    link_ids + (link_id,),
                    next_node,
                    visited | {next_node},
                    new_jitter_sq,
                    new_survival,
                    new_ber,
                ),
            )

    if candidates:
        return SearchResult(
            status=SEARCH_STATUS_FOUND,
            candidates=tuple(candidates),
            expansions_used=expansions,
            max_expansions=max_expansions,
            max_candidates=max_candidates,
            max_hops=max_hops,
            budget_exhausted=budget_exhausted,
            hop_limit_hit=hop_limit_hit,
            transit_node_types=transit_tuple,
            failure_reason=None,
        )

    if budget_exhausted or hop_limit_hit:
        reason = (
            f"SEARCH_LIMITED: 达到搜索预算上限（已扩展 {expansions}/{max_expansions} 状态，"
            f"最大跳数 {max_hops}），未穷尽所有路径，不能判定无解"
        )
        return SearchResult(
            status=SEARCH_STATUS_LIMITED,
            candidates=(),
            expansions_used=expansions,
            max_expansions=max_expansions,
            max_candidates=max_candidates,
            max_hops=max_hops,
            budget_exhausted=budget_exhausted,
            hop_limit_hit=hop_limit_hit,
            transit_node_types=transit_tuple,
            failure_reason=reason,
        )

    return SearchResult(
        status=SEARCH_STATUS_NO_IMPROVEMENT if rejected_by_filter else SEARCH_STATUS_NO_PATH,
        candidates=(),
        expansions_used=expansions,
        max_expansions=max_expansions,
        max_candidates=max_candidates,
        max_hops=max_hops,
        budget_exhausted=False,
        hop_limit_hit=False,
        transit_node_types=transit_tuple,
        failure_reason=(
            "NO_IMPROVEMENT: 满足 QoS 的候选均未通过额外筛选"
            if rejected_by_filter else
            "NO_QOS_FEASIBLE_PATH: 在全部可达无环路径中不存在同时满足五项 QoS 的路线"
        ),
    )
