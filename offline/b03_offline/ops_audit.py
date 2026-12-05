"""Track service dispositions, event lineage and stable no-path outcomes."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Sequence

from .capacity import CapacityController
from .data_loader import ScriptEvent
from .qos import evaluate_path


@dataclass(frozen=True)
class BlockedDiagnosis:
    key: tuple
    reason: str
    work_order_id: str
    links: frozenset[str] = frozenset()


def snapshot_key(controller: CapacityController) -> str:
    """Compare routing inputs independently of the snapshot sequence number."""
    graph = controller.graph
    state = (
        controller.capacity_mode, controller.priority_policy, controller.ledger.bandwidth_headroom,
        controller.transit_node_types, controller.max_hops, controller.max_expansions,
        controller.max_candidates, controller.exclude_current_path, controller.allow_shared_bottleneck_relief,
        controller.load_aware_ranking, controller.preserve_endpoint_attachments,
        sorted((nid, node.status, node.node_type) for nid, node in graph.nodes.items()),
        sorted((lid, link.src_node_id, link.dst_node_id, link.status, link.params)
               for lid, link in graph.links.items()),
        sorted((sid, svc.src_node_id, svc.dst_node_id, svc.requirement, controller.active_paths[sid])
               for sid, svc in controller.services.items()),
        controller.ledger.reservation_signature(),
    )
    return sha256(repr(state).encode()).hexdigest()


def diagnosis_key(controller: CapacityController, sid: str, snapshot: str, rx_path=()) -> tuple:
    return (
        snapshot, tuple(rx_path), tuple(sorted(controller.failed_paths.get(sid, ()))),
        tuple(sorted(controller.failed_node_sequences.get(sid, ()))),
    )


class OpsAudit:
    def __init__(self) -> None:
        self.services: dict[str, dict[str, Any]] = {}
        self.initial_services: set[str] = set()
        self.events: dict[int, dict[str, Any]] = {}
        self.pending_events: dict[str, set[int]] = {}
        self.candidate_events: dict[str, set[int]] = {}
        self.blocked: dict[str, BlockedDiagnosis] = {}
        self.first_queued: dict[str, int] = {}
        self.suppressed = 0

    def snapshot(self, controller, statuses, *, initial: bool, rx: set[str]) -> None:
        managed = {sid for sid, service in controller.services.items() if service.category == "test"}
        managed.update(sid for sid in statuses if sid.startswith("TSV"))
        if initial:
            self.initial_services.update(managed)
        overloaded = {sid for slot in controller.ledger.find_overloaded_slots(controller.graph)
                      for sid in slot["serviceIds"]}
        for sid in sorted(managed | self.services.keys()):
            if sid not in controller.services:
                if statuses.get(sid) == "pending":
                    self.disposition(sid, "RECHECK", "SERVICE_PENDING", controller.state_version)
                else:
                    self.expire(sid, controller.state_version)
                continue
            links = controller.active_paths.get(sid)
            checked = evaluate_path(controller.graph, controller.services[sid], links, require_simple=True) if links else None
            if sid in rx:
                state, reason = "RECHECK", "RX_DEGRADED"
            elif sid in overloaded:
                state, reason = "RECHECK", "CAPACITY_OVERLOAD"
            elif checked and checked.passed:
                state, reason = "KEEP", "PATH_QOS_AND_CAPACITY_VALID"
            else:
                state, reason = "RECHECK", "PATH_INVALID" if checked else "NO_ACTIVE_PATH"
            self.disposition(sid, state, reason, controller.state_version)
            self.services[sid]["observedPath"] = list(links) if links else None

    def disposition(self, sid: str, state: str, reason: str, version: int) -> None:
        self.services.setdefault(sid, {}).update(state=state, reason=reason, snapshotVersion=version)

    def expire(self, sid: str, version: int) -> None:
        self.disposition(sid, "EXPIRED", "SERVICE_NO_LONGER_ACTIVE", version)
        self.blocked.pop(sid, None)
        self.first_queued.pop(sid, None)
        self.candidate_events.pop(sid, None)
        for index in self.pending_events.pop(sid, ()):
            self.events[index]["services"][sid].update(
                state="EXPIRED", reason="SERVICE_NO_LONGER_ACTIVE", dispositionSnapshotVersion=version,
            )

    def capture_events(
        self, events: Sequence[ScriptEvent], controller: CapacityController,
        previous: CapacityController | None, targets: set[str],
    ) -> None:
        if not events:
            return
        links: dict[str, set[str]] = {}
        nodes: dict[str, set[str]] = {}
        for snapshot in (previous, controller):
            if snapshot is None:
                continue
            for sid, service in snapshot.services.items():
                if service.category == "test":
                    links.setdefault(sid, set()).update(snapshot.active_paths.get(sid) or ())
                    nodes.setdefault(sid, set()).update(snapshot.active_nodes.get(sid) or ())
                    nodes[sid].update((service.src_node_id, service.dst_node_id))
        for sid, blocked in self.blocked.items():
            links.setdefault(sid, set()).update(blocked.links)

        for ev in events:
            attrs = ev.attrs
            impacts = {
                sid: {"state": "QUEUED" if sid in targets else record["state"],
                      "reason": "AWAITING_WORK_ORDER" if sid in targets else record["reason"],
                      "dispositionSnapshotVersion": controller.state_version, "workOrders": []}
                for sid, record in self.services.items()
                if attrs.get("serviceId") == sid or attrs.get("linkId") in links.get(sid, ())
                or attrs.get("nodeId") in nodes.get(sid, ())
            }
            self.events[ev.index] = {
                "eventId": attrs.get("eventId"), "srcEventId": attrs.get("srcEventId"),
                "tsUs": attrs.get("tsUs"), "type": ev.event_type,
                "linkId": attrs.get("linkId"), "nodeId": attrs.get("nodeId"),
                "serviceId": attrs.get("serviceId"),
                "status": attrs.get("status"), "pathChanged": attrs.get("pathChanged"),
                "sensedTsUs": attrs.get("sensedTsUs"),
                "snapshotVersion": controller.state_version, "services": impacts,
                **({} if impacts else {"reason": "NO_MANAGED_SERVICE_DIRECTLY_AFFECTED"}),
            }
            for sid, impact in impacts.items():
                if impact["state"] not in {"KEEP", "EXPIRED"}:
                    self.pending_events.setdefault(sid, set()).add(ev.index)
            if attrs.get("linkId") or attrs.get("nodeId"):
                for sid in targets:
                    self.candidate_events.setdefault(sid, set()).add(ev.index)

    def reconcile_events(self, targets: set[str], waiting_reasons: dict[str, str]) -> None:
        """Resolve notifications that require observation before an order is warranted."""
        for sid, indexes in list(self.pending_events.items()):
            record = self.services[sid]
            state, reason = record["state"], record["reason"]
            if sid in targets:
                state, reason = "QUEUED", "AWAITING_WORK_ORDER"
            elif state == "RECHECK":
                reason = waiting_reasons.get(sid, reason)
            else:
                self.pending_events.pop(sid)
                self.first_queued.pop(sid, None)
            for index in indexes:
                impact = self.events[index]["services"][sid]
                impact.update(state=state, reason=reason, dispositionSnapshotVersion=record["snapshotVersion"])
                if state == "DEFER" and sid in self.blocked:
                    impact["reusedWorkOrderId"] = self.blocked[sid].work_order_id

    def link_candidate(self, sid: str, links: Sequence[str], nodes: Sequence[str]) -> None:
        """Include a recovered link or node used only by the replacement path."""
        for index in self.candidate_events.get(sid, ()):
            row = self.events[index]
            if row["linkId"] in links or row["nodeId"] in nodes:
                row["services"].setdefault(sid, {"state": "QUEUED", "workOrders": []})
                row.pop("reason", None)
                self.pending_events.setdefault(sid, set()).add(index)

    def events_without_snapshot(self, events: Sequence[ScriptEvent]) -> None:
        for event in events:
            self.events[event.index] = {
                "eventId": event.attrs.get("eventId"), "srcEventId": event.attrs.get("srcEventId"),
                "tsUs": event.attrs.get("tsUs"), "sensedTsUs": event.attrs.get("sensedTsUs"),
                "type": event.event_type, "snapshotVersion": None, "services": {},
                "reason": "RUN_ENDED_BEFORE_SNAPSHOT",
            }

    def record_work(
        self, sid: str, work_order_id: str, version: int, action: str, tick: int, *, reason: str,
    ) -> list[int]:
        record = self.services[sid]
        record.update(
            lastWorkOrderId=work_order_id, workOrderCount=record.get("workOrderCount", 0) + 1,
            lastQueueWaitTicks=tick - self.first_queued.pop(sid, tick),
        )
        self.candidate_events.pop(sid, None)
        events = sorted(self.pending_events.pop(sid, ()))
        for index in events:
            impact = self.events[index]["services"][sid]
            impact.update(state=action, reason=reason, dispositionSnapshotVersion=version)
            impact["workOrders"].append({"workOrderId": work_order_id, "snapshotVersion": version})
        return events

    def cached_block(self, sid: str, key: tuple, version: int) -> bool:
        entry = self.blocked.get(sid)
        if entry is None or key != entry.key:
            return False
        self.suppressed += 1
        self.first_queued.pop(sid, None)
        self.candidate_events.pop(sid, None)
        self.disposition(sid, "DEFER", entry.reason, version)
        for index in self.pending_events.pop(sid, ()):
            impact = self.events[index]["services"][sid]
            impact.update(state="DEFER", reusedWorkOrderId=entry.work_order_id, reason=entry.reason,
                          dispositionSnapshotVersion=version)
        return True

    def record_submission(self, submission: dict[str, Any], version: int) -> None:
        sid = submission["serviceId"]
        confirmation = submission.get("confirmation", {}).get("status")
        result = submission["result"]
        if submission.get("errorCode") == 1003 or confirmation == "unavailable":
            state, reason = "EXPIRED", "SERVICE_NO_LONGER_ACTIVE"
            self.expire(sid, version)
        elif confirmation == "confirmed":
            state, reason = "PATH_CONFIRMED", "RX_REVIEW_PENDING"
        elif confirmation == "pending":
            state, reason = "CONFIRM_PENDING", "AWAITING_PATH_READBACK"
        else:
            state, reason = "RECHECK", str(confirmation or result).upper()
        self.disposition(sid, state, reason, version)
        for index in submission.get("opsEventIndexes", ()):
            impact = self.events[index]["services"][sid]
            impact.update(state=state, reason=reason, dispositionSnapshotVersion=version,
                          requestId=submission["requestId"], submissionResult=result)

    def finish_pending_events(self) -> None:
        reasons = {
            "QUEUED": "RUN_ENDED_BEFORE_WORK_ORDER",
            "APPLY_PATH": "RUN_ENDED_BEFORE_PATH_SUBMISSION",
        }
        for sid, indexes in self.pending_events.items():
            for index in indexes:
                impact = self.events[index]["services"][sid]
                waiting = impact["state"]
                impact.update(
                    state="DEFER", pendingState=waiting, waitingReason=impact.get("reason"),
                    reason=reasons.get(waiting, "RUN_ENDED_BEFORE_RECHECK"),
                )
        self.pending_events.clear()

    def report(self) -> dict[str, Any]:
        return {
            "initialServiceIds": sorted(self.initial_services),
            "services": dict(sorted(self.services.items())),
            "events": list(self.events.values()),
            "suppressedNoPath": self.suppressed,
        }
