"""A2A transport for the separately deployed operations agent."""

from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Sequence
from urllib.error import URLError
import urllib.request

from .agents import A2AWorkOrder, OpsAgent
from .capacity import CapacityController
from .data_loader import Link, LinkParams, Node, Position, QoSRequirement, ScriptEvent, Service
from .graph import NetworkGraph
from .qos import evaluate_path
from .teammate_ops import TeammateOpsAgent


SEARCH_CONFIG_FIELDS = (
    "max_candidates",
    "max_expansions",
    "max_hops",
    "transit_node_types",
    "exclude_current_path",
)


class RemoteOpsAgent(OpsAgent):
    def __init__(self, base_url: str) -> None:
        self.url = base_url.rstrip("/") + "/diagnose"
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def diagnose(
        self, controller: CapacityController, *, work_order_id: str, time_sec: int,
        events: Sequence[ScriptEvent], target_service_ids: Sequence[str],
        newly_added_ids: set[str] | None = None,
    ) -> A2AWorkOrder:
        body = {
            "scenario": controller.graph.scenario_id,
            "nodes": [asdict(node) for node in controller.graph.nodes.values()],
            "links": [asdict(link) for link in controller.graph.links.values()],
            "services": [asdict(service) for service in controller.services.values()],
            "paths": controller.active_paths,
            "capacity_mode": controller.capacity_mode,
            "priority_policy": controller.priority_policy,
            "bandwidth_headroom": controller.ledger.bandwidth_headroom,
            "state_version": controller.state_version,
            "work_order_id": work_order_id,
            "time_sec": time_sec,
            "events": [asdict(event) for event in events],
            "targets": target_service_ids,
            "new": sorted(newly_added_ids or ()),
            **{field: getattr(controller, field) for field in SEARCH_CONFIG_FIELDS},
        }
        request = urllib.request.Request(
            self.url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"},
        )
        try:
            with self.http.open(request, timeout=5) as response:
                return A2AWorkOrder(**json.load(response))
        except URLError as error:
            if not isinstance(error.reason, TimeoutError):
                raise
        except TimeoutError:
            pass

        order = super().diagnose(
            controller, work_order_id=work_order_id, time_sec=time_sec,
            events=events, target_service_ids=target_service_ids, newly_added_ids=newly_added_ids,
        )
        for service in order.affected_services:
            service["teammateRouteAssessment"] = {
                "engine": "teammate.qos_route",
                "individualQosSearch": {
                    "status": "SEARCH_LIMITED", "limitReason": "A2A_TIMEOUT", "routeCount": 0,
                },
                "alternatives": [],
                "capacitySearch": {
                    "status": "SEARCH_LIMITED", "limitReason": "A2A_TIMEOUT", "candidateCount": 0,
                },
            }
        return order


def diagnose_snapshot(body, ops_agent=None):
    nodes = {item["node_id"]: Node(**(item | {"position": Position(**item["position"])})) for item in body["nodes"]}
    links = {item["link_id"]: Link(**(item | {"params": LinkParams(**item["params"])})) for item in body["links"]}
    services = {
        item["service_id"]: Service(**(item | {"requirement": QoSRequirement(**item["requirement"])}))
        for item in body["services"]
    }
    ctrl = CapacityController(
        NetworkGraph(body["scenario"], {}, nodes, links), services,
        capacity_mode=body["capacity_mode"], priority_policy=body["priority_policy"],
        bandwidth_headroom=body["bandwidth_headroom"],
        **{field: body[field] for field in SEARCH_CONFIG_FIELDS if field in body},
    )
    ctrl.state_version = body["state_version"]
    for sid, path in body["paths"].items():
        if path:
            service = services[sid]
            evaluation = evaluate_path(ctrl.graph, service, path, require_simple=True)
            ctrl.active_paths[sid] = tuple(path)
            ctrl.active_nodes[sid] = evaluation.node_ids
            if not evaluation.structural_errors:
                ctrl.ledger.reserve_observed_path(service, evaluation.link_ids, evaluation.node_ids)
    return (ops_agent or TeammateOpsAgent()).diagnose(
        ctrl, work_order_id=body["work_order_id"], time_sec=body["time_sec"],
        events=[ScriptEvent(**item) for item in body["events"]],
        target_service_ids=body["targets"], newly_added_ids=set(body["new"]),
    )


class OpsRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_response(204)
            self.end_headers()
        elif self.path == "/contract":
            self._send_json({
                "service": "ops-agent",
                "contractVersion": "b03.ops.v1",
                "diagnosePath": "/diagnose",
                "snapshotFields": [
                    "scenario", "nodes", "links", "services", "paths", "capacity_mode",
                    "priority_policy", "bandwidth_headroom", "state_version", "work_order_id",
                    "time_sec", "events", "targets", "new",
                ],
                "optionalSnapshotFields": list(SEARCH_CONFIG_FIELDS),
                "response": "A2AWorkOrder",
                "extensionField": "affected_services[].teammateRouteAssessment",
            })
        else:
            self.send_error(404)

    def _send_json(self, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        if self.path != "/diagnose":
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8 * 1024**2:
                self.send_error(413)
                return
            order = diagnose_snapshot(json.loads(self.rfile.read(size)))
        except (KeyError, TypeError, ValueError) as exc:
            self.send_error(400, type(exc).__name__)
            return
        self._send_json(asdict(order))


if __name__ == "__main__":
    with ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("B03_OPS_PORT", "8080"))), OpsRequestHandler) as server:
        server.serve_forever()
