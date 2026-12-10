"""A2A transport for the separately deployed operations agent."""

from dataclasses import asdict
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import time
from typing import Sequence
import urllib.error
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
SEARCH_OPTION_FIELDS = SEARCH_CONFIG_FIELDS + (
    "allow_shared_bottleneck_relief", "load_aware_ranking", "preserve_endpoint_attachments",
)
OPS_REQUEST_TIMEOUT_SEC = 5
RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}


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
            "search_options": {field: getattr(controller, field) for field in SEARCH_OPTION_FIELDS},
            "failed_paths": {sid: sorted(controller.failed_paths.get(sid, ())) for sid in target_service_ids},
            "failed_node_sequences": {
                sid: sorted(controller.failed_node_sequences.get(sid, ())) for sid in target_service_ids
            },
            "rx_degraded_paths": {
                sid: controller.rx_degraded_paths[sid] for sid in target_service_ids
                if sid in controller.rx_degraded_paths
            },
            "state_version": controller.state_version,
            "work_order_id": work_order_id,
            "time_sec": time_sec,
            "events": [asdict(event) for event in events],
            "targets": target_service_ids,
            "new": sorted(newly_added_ids or ()),
            **{field: getattr(controller, field) for field in SEARCH_CONFIG_FIELDS},
        }
        path_reviews = {
            sid: [
                {"linkIds": path, "evidence": evidence}
                for path, evidence in controller.rx_path_reviews[sid].items()
            ]
            for sid in target_service_ids if controller.rx_path_reviews.get(sid)
        }
        if path_reviews:
            body["rx_path_reviews"] = path_reviews
        request = urllib.request.Request(
            self.url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"},
        )
        deadline = time.monotonic() + OPS_REQUEST_TIMEOUT_SEC
        for attempt in range(2):
            try:
                with self.http.open(request, timeout=max(0.001, deadline - time.monotonic())) as response:
                    order = A2AWorkOrder(**json.load(response))
                if order.state_version != controller.state_version:
                    reason = "A2A_STALE_SNAPSHOT"
                    break
                if (
                    order.work_order_id != work_order_id
                    or order.time_sec != time_sec
                    or sorted(row["serviceId"] for row in order.affected_services) != sorted(set(target_service_ids))
                    or any(
                        not isinstance(row["currentPathValid"], bool)
                        or not isinstance(row["endpointOffline"], bool)
                        or not isinstance(row["failureReasons"], list)
                        or not all(isinstance(reason, str) for reason in row["failureReasons"])
                        for row in order.affected_services
                    )
                    or order.events_summary != [
                        {"eventIndex": event.index, "time": event.time, "eventType": event.event_type,
                         "attrs": dict(event.attrs)}
                        for event in events
                    ]
                ):
                    raise ValueError("Unexpected A2A work order")
                if time.monotonic() >= deadline:
                    raise TimeoutError("A2A request budget exhausted")
                return order
            except urllib.error.HTTPError as error:
                reason = f"A2A_HTTP_{error.code}"
                transient = error.code in RETRYABLE_HTTP_STATUS
                error.close()
            except (OSError, http.client.HTTPException) as error:
                timed_out = isinstance(error, TimeoutError) or (
                    isinstance(error, urllib.error.URLError) and isinstance(error.reason, TimeoutError)
                )
                reason = "A2A_TIMEOUT" if timed_out else "A2A_UNAVAILABLE"
                transient = not timed_out
            except (ValueError, KeyError, TypeError, RecursionError):
                reason = "A2A_INVALID_RESPONSE"
                transient = False
            if attempt or not transient or deadline - time.monotonic() < 0.25:
                break
        order = super().diagnose(
            controller, work_order_id=work_order_id, time_sec=time_sec,
            events=events, target_service_ids=target_service_ids, newly_added_ids=newly_added_ids,
        )
        for row in order.affected_services:
            row["opsFallbackReason"] = reason
            if reason == "A2A_TIMEOUT":
                row["teammateRouteAssessment"] = {
                    "engine": "teammate.qos_route",
                    "individualQosSearch": {
                        "status": "SEARCH_LIMITED", "limitReason": reason, "routeCount": 0,
                    },
                    "alternatives": [],
                    "capacitySearch": {
                        "status": "SEARCH_LIMITED", "limitReason": reason, "candidateCount": 0,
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
    search_options = {field: body[field] for field in SEARCH_CONFIG_FIELDS if field in body}
    search_options |= body.get("search_options", {})
    ctrl = CapacityController(
        NetworkGraph(body["scenario"], {}, nodes, links), services,
        capacity_mode=body["capacity_mode"], priority_policy=body["priority_policy"],
        bandwidth_headroom=body["bandwidth_headroom"],
        **search_options,
    )
    ctrl.failed_paths = {
        sid: {tuple(path) for path in paths} for sid, paths in body.get("failed_paths", {}).items()
    }
    ctrl.failed_node_sequences = {
        sid: {tuple(path) for path in paths} for sid, paths in body.get("failed_node_sequences", {}).items()
    }
    ctrl.rx_degraded_paths = {
        sid: tuple(path) for sid, path in body.get("rx_degraded_paths", {}).items()
    }
    path_reviews = body.get("rx_path_reviews", {})
    if not isinstance(path_reviews, dict):
        raise ValueError("Invalid RX path reviews")
    ctrl.rx_path_reviews = {
        sid: {tuple(row["linkIds"]): row["evidence"] for row in path_reviews[sid]}
        for sid in body["targets"] if sid in path_reviews
    }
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
                "optionalSnapshotFields": [
                    *SEARCH_CONFIG_FIELDS, "search_options", "failed_paths", "failed_node_sequences", "rx_degraded_paths",
                    "rx_path_reviews",
                ],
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
