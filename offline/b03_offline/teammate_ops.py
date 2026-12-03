"""Live-snapshot adapter for the teammate's QoS route assessment engine."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from time import monotonic
from typing import Any, Sequence

from teammate.运维agent.qos_route import Network as TeammateNetwork

from .agents import A2AWorkOrder, OpsAgent
from .capacity import CapacityController
from .data_loader import ScriptEvent, Service
from .path_search import search_feasible_paths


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
        active_path = controller.active_paths.get(service.service_id)

        individual_result = route_network.route(
            service_data, [], self.route_count + 1,
            max_expansions=self.max_individual_expansions, deadline=deadline,
        )
        alternatives = []
        for route in individual_result["routes"]:
            link_ids = tuple(route["links"])
            if active_path and link_ids == tuple(active_path):
                continue
            node_ids = tuple(route["nodes"])
            transit_types = controller.transit_node_types
            transit_allowed = not transit_types or all(
                controller.graph.nodes[node_id].node_type in transit_types
                for node_id in node_ids[1:-1]
            )
            capacity_shortfalls = controller.ledger.check_path_capacity(
                controller.graph, service, link_ids, node_ids
            )
            metrics = route["metrics"]
            alternatives.append({
                "links": list(link_ids),
                "bottleneckBps": float(metrics["bottleneckBps"]),
                "delayMs": float(metrics["delayMs"]),
                "jitterMs": float(metrics["jitterMs"]),
                "packetLossRate": float(metrics["packetLossRate"]),
                "pathPolicyEligible": transit_allowed,
                "capacityFeasible": transit_allowed and not capacity_shortfalls,
                "capacityShortfalls": [
                    {key: shortfall[key] for key in ("linkId", "direction", "availableBps", "requiredBps")}
                    for shortfall in capacity_shortfalls
                ],
            })
            if len(alternatives) >= self.route_count:
                break

        available_bandwidth = controller.ledger.make_available_bw_fn(
            controller.graph,
            exclude_service_id=service.service_id,
        )
        excluded_paths = {tuple(active_path)} if controller.exclude_current_path and active_path else set()
        capacity_result = search_feasible_paths(
            controller.graph,
            service,
            max_candidates=controller.max_candidates,
            max_expansions=controller.max_expansions,
            max_hops=controller.max_hops,
            transit_node_types=controller.transit_node_types,
            available_bw_fn=available_bandwidth,
            exclude_link_sequences=excluded_paths,
            deadline=deadline,
        )
        failure_code = (
            capacity_result.failure_reason.split(":", 1)[0]
            if capacity_result.failure_reason else None
        )
        individual_search = {
            "status": "FOUND" if individual_result["routes"] else "NO_PATH",
            "routeCount": len(individual_result["routes"]),
        }
        limit_reason = individual_result["limitReason"]
        if limit_reason is not None:
            if not individual_result["routes"]:
                individual_search["status"] = "SEARCH_LIMITED"
            individual_search.update(
                budgetExhausted=True, limitReason=limit_reason,
                expansionsUsed=individual_result["expansionsUsed"],
            )
        capacity_search = {
            "status": capacity_result.status,
            "failureCode": failure_code,
            "candidateCount": len(capacity_result.candidates),
            "budgetExhausted": capacity_result.budget_exhausted,
            "expansionsUsed": capacity_result.expansions_used,
            "maxExpansions": capacity_result.max_expansions,
        }
        if capacity_result.deadline_exhausted:
            capacity_search["limitReason"] = "DEADLINE"
        return {
            "engine": "teammate.qos_route",
            "individualQosSearch": individual_search,
            "alternatives": alternatives,
            "capacitySearch": capacity_search,
        }
