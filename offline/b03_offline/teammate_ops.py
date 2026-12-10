"""Live-snapshot adapter for the teammate's QoS route assessment engine."""

from __future__ import annotations

from collections import deque
from dataclasses import replace
from decimal import Decimal
from time import monotonic
from typing import Any, Sequence

from teammate.运维agent.qos_route import Network as TeammateNetwork

from .agents import A2AWorkOrder, OpsAgent
from .capacity import CAPACITY_MODE_DIRECTIONAL, CapacityController, make_slot_key, path_directed_hops
from .data_loader import ScriptEvent, Service
from .qos import evaluate_path


def _decimal(value: int | float) -> Decimal:
    return Decimal(str(value))


class TeammateOpsAgent(OpsAgent):
    """Build the existing A2A work order and attach live QoS route evidence."""

    def __init__(
        self, *, route_count: int = 2, max_individual_expansions: int = 5000, search_timeout_sec: float = 2.0,
    ) -> None:
        if route_count < 1:
            raise ValueError("route_count must be positive")
        if max_individual_expansions < 1 or not 0 < search_timeout_sec < float("inf"):
            raise ValueError("route search budgets must be positive and finite")
        self.route_count = route_count
        self.max_individual_expansions = max_individual_expansions
        self.search_timeout_sec = search_timeout_sec

    def diagnose(
        self,
        controller: CapacityController,
        *,
        work_order_id: str,
        time_sec: int,
        events: Sequence[ScriptEvent],
        target_service_ids: Sequence[str],
        newly_added_ids: set[str] | None = None,
    ) -> A2AWorkOrder:
        deadline = monotonic() + self.search_timeout_sec
        work_order = super().diagnose(
            controller,
            work_order_id=work_order_id,
            time_sec=time_sec,
            events=events,
            target_service_ids=target_service_ids,
            newly_added_ids=newly_added_ids,
        )
        route_network = self._build_route_network(controller)
        enriched_services = []
        for affected in work_order.affected_services:
            service_id = affected["serviceId"]
            affected_with_route = dict(affected)
            affected_with_route["teammateRouteAssessment"] = self._assess_routes(
                controller,
                route_network,
                controller.services[service_id],
                deadline=deadline,
            )
            enriched_services.append(affected_with_route)
        return replace(work_order, affected_services=enriched_services)

    @staticmethod
    def _build_route_network(controller: CapacityController) -> TeammateNetwork:
        nodes = [
            {"nodeId": node.node_id}
            for node in controller.graph.nodes.values()
        ]
        links = []
        unavailable_nodes = {
            node.node_id
            for node in controller.graph.nodes.values()
            if node.status != "online"
        }
        down_link_ids = set()
        for link in controller.graph.links.values():
            params = link.params.to_dict()
            links.append(
                {
                    "linkId": link.link_id,
                    "srcNodeId": link.src_node_id,
                    "dstNodeId": link.dst_node_id,
                    "params": {
                        key: _decimal(value) if isinstance(value, (int, float)) else value
                        for key, value in params.items()
                    },
                }
            )
            if (
                link.status != "up"
                or link.src_node_id in unavailable_nodes
                or link.dst_node_id in unavailable_nodes
            ):
                down_link_ids.add(link.link_id)

        network = TeammateNetwork({"nodes": nodes, "links": links})
        network.down = down_link_ids
        return network

    def _assess_routes(
        self,
        controller: CapacityController,
        route_network: TeammateNetwork,
        service: Service,
        *,
        deadline: float,
    ) -> dict[str, Any]:
        service_data = {
            "serviceId": service.service_id,
            "srcNodeId": service.src_node_id,
            "dstNodeId": service.dst_node_id,
            "requirement": {
                key: _decimal(value)
                for key, value in service.requirement.to_dict().items()
            },
        }
        sid = service.service_id
        active_path = controller.active_paths.get(sid)
        current = evaluate_path(controller.graph, service, active_path, require_simple=True) if active_path else None
        current_nodes = current.node_ids if current and len(current.node_ids) == len(active_path) + 1 else ()
        current_slots = self._route_slots(controller, service, active_path, current_nodes) if current_nodes else {}
        current_bottleneck = min((row["availableBps"] for row in current_slots.values()), default=None)
        failed_paths = controller.failed_paths.get(sid, set())
        failed_nodes = controller.failed_node_sequences.get(sid, set())
        avoid_current_nodes = bool(controller.rx_degraded_paths.get(sid) or controller.needs_uhf_bypass(sid))
        capacity_result = controller.find_paths(sid, register_candidates=False, deadline=deadline)
        verified = [
            {
                **candidate,
                "rxEvidence": controller.candidate_rx_evidence(sid, candidate["linkIds"], candidate["nodeIds"]),
            }
            for candidate in capacity_result["candidates"]
        ]
        verified_links = {tuple(candidate["linkIds"]) for candidate in verified}

        individual_result = route_network.route(
            service_data, [], self.route_count + 1,
            max_expansions=min(controller.max_expansions, self.max_individual_expansions), deadline=deadline,
        )
        individual_routes = [route for route in individual_result["routes"] if route["links"]]
        alternatives = []
        for route in individual_routes:
            link_ids = tuple(route["links"])
            if link_ids == active_path:
                continue
            node_ids = tuple(route["nodes"])
            transit_types = controller.transit_node_types
            same_nodes = bool(current_nodes and current_nodes == node_ids)
            tried = link_ids in failed_paths or node_ids in failed_nodes
            policy_eligible = (
                len(link_ids) <= controller.max_hops
                and (not transit_types or all(
                    controller.graph.nodes[node_id].node_type in transit_types for node_id in node_ids[1:-1]
                ))
                and not tried
                and not (avoid_current_nodes and same_nodes)
            )
            capacity_shortfalls = controller.ledger.check_path_capacity(
                controller.graph, service, link_ids, node_ids
            )
            slots = self._route_slots(controller, service, link_ids, node_ids)
            metrics = route["metrics"]
            alternatives.append({
                "links": list(link_ids),
                "nodeIds": list(node_ids),
                "nodeSequenceChanged": not same_nodes if current_nodes else None,
                "sharedLinks": [slots[key]["linkId"] for key in current_slots if key in slots],
                "matchesFailedPath": tried,
                "resctlCandidate": link_ids in verified_links,
                "sharedCurrentBottlenecks": [
                    slots[key] for key in current_slots if key in slots and slots[key]["availableBps"] == current_bottleneck
                ][:self.route_count],
                "bottleneckBps": float(metrics["bottleneckBps"]),
                "delayMs": round(float(metrics["delayMs"]), 4),
                "jitterMs": round(float(metrics["jitterMs"]), 4),
                "packetLossRate": float(f"{metrics['packetLossRate']:.4g}"),
                "ber": float(metrics["ber"]),
                "pathPolicyEligible": policy_eligible,
                "capacityFeasible": policy_eligible and not capacity_shortfalls,
                "capacityShortfalls": [
                    {key: shortfall[key] for key in ("linkId", "direction", "availableBps", "requiredBps")}
                    for shortfall in capacity_shortfalls
                ],
            })
            if len(alternatives) >= self.route_count:
                break

        reason = capacity_result["failureReason"]
        failure_code = reason.split(":", 1)[0] if reason else None
        current_shortfalls = [
            row for row in current_slots.values() if row["availableBps"] < row["requiredBps"]
        ]
        limit = individual_result.get("limitReason")
        individual_status = "FOUND" if individual_routes else "SEARCH_LIMITED" if limit else "NO_PATH"
        return {
            "engine": "teammate.qos_route",
            "snapshotVersion": controller.state_version,
            "currentPathNodes": list(current_nodes),
            "currentPathRx": controller.rx_path_reviews.get(sid, {}).get(active_path or ()),
            "failedPaths": [list(path) for path in sorted(failed_paths)[:self.route_count]],
            "failedNodeSequences": [list(nodes) for nodes in sorted(failed_nodes)[:self.route_count]],
            "currentPathBlockers": {
                "qos": [violation.to_dict() for violation in current.qos_violations] if current else [],
                "structure": [error.to_dict() for error in current.structural_errors] if current else [],
                "capacity": current_shortfalls,
            },
            "individualQosSearch": {
                "status": individual_status,
                "routeCount": len(individual_routes),
                **({
                    "budgetExhausted": True, "limitReason": limit,
                    "expansionsUsed": individual_result["expansionsUsed"],
                } if limit else {}),
            },
            "alternatives": alternatives,
            "capacitySearch": {
                "status": capacity_result["searchStatus"],
                "failureCode": failure_code,
                "candidateCount": capacity_result["candidateCount"],
                "candidates": verified,
                "budgetExhausted": capacity_result["budgetExhausted"],
                "hopLimitHit": capacity_result["hopLimitHit"],
                "expansionsUsed": capacity_result["expansionsUsed"],
                "maxExpansions": capacity_result["maxExpansions"],
                **({"limitReason": "DEADLINE"} if capacity_result["deadlineExhausted"] else {}),
                "bandwidthCut": self._bandwidth_cut(controller, service) if failure_code == "BANDWIDTH_UNSATISFIED" else [],
            },
        }

    @staticmethod
    def _slot_evidence(controller: CapacityController, service: Service, lid: str, src: str, dst: str) -> dict[str, Any]:
        link = controller.graph.links[lid]
        return {
            "linkId": lid,
            "direction": f"{src}->{dst}" if controller.capacity_mode == CAPACITY_MODE_DIRECTIONAL else "both",
            "linkType": link.link_type,
            "bandwidthBps": link.params.bandwidth_bps,
            "availableBps": controller.ledger.available_bandwidth(
                controller.graph, lid, src, dst, exclude_service_id=service.service_id,
            ),
            "requiredBps": service.requirement.bandwidth_bps,
        }

    def _route_slots(self, controller, service, links, nodes):
        return {
            make_slot_key(lid, src, dst, controller.capacity_mode):
                self._slot_evidence(controller, service, lid, src, dst)
            for lid, src, dst in path_directed_hops(links, nodes)
        }

    def _bandwidth_cut(self, controller: CapacityController, service: Service) -> list[dict[str, Any]]:
        """Sample the blocked directed exits from the bandwidth-reachable region."""
        graph = controller.graph
        destination = service.dst_node_id
        reachable = {service.src_node_id}
        pending = deque(reachable)
        blocked = []
        while pending:
            src = pending.popleft()
            if src == destination:
                return []
            for lid, dst in graph.neighbors(src, only_up_links=True, only_online_nodes=True):
                if dst in reachable:
                    continue
                if dst != destination and controller.transit_node_types and (
                    graph.nodes[dst].node_type not in controller.transit_node_types
                ):
                    continue
                row = self._slot_evidence(controller, service, lid, src, dst)
                if row["availableBps"] < row["requiredBps"]:
                    blocked.append((dst, row))
                    continue
                reachable.add(dst)
                pending.append(dst)
        return [row for dst, row in blocked if dst not in reachable][:self.route_count + 1]
