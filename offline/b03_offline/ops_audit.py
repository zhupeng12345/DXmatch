"""Track service dispositions, event lineage and stable no-path outcomes."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Sequence

from .capacity import CapacityController
from .data_loader import ScriptEvent
from .qos import evaluate_path

EVENT_WINDOW_US = 60_000_000


@dataclass(frozen=True)
class BlockedDiagnosis:
    key: tuple
    reason: str
    work_order_id: str
    links: frozenset[str] = frozenset()


def snapshot_key(controller: CapacityController, *, exclude_route_of: str | None = None) -> str:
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
        sorted((sid, svc.src_node_id, svc.dst_node_id, svc.requirement,
                None if sid == exclude_route_of else controller.active_paths[sid])
               for sid, svc in controller.services.items()),
        controller.ledger.reservation_signature(exclude_service_id=exclude_route_of),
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
        self.first_queued_ns: dict[str, int] = {}
        self._event_clock: tuple[int, int] | None = None
        self.suppressed = 0

    def enqueue(self, service_ids: set[str], tick: int, now_ns: int) -> None:
        for sid in service_ids:
            self.first_queued.setdefault(sid, tick)
            self.first_queued_ns.setdefault(sid, now_ns)
        for sid in self.first_queued.keys() - service_ids - self.pending_events.keys():
            self._clear_queue(sid)

    def _clear_queue(self, sid: str) -> None:
        self.first_queued.pop(sid, None)
        self.first_queued_ns.pop(sid, None)

    def queue_window(self, sid: str, now_ns: int) -> dict[str, Any]:
        candidates = [
            self.events[index] for index in sorted(self.pending_events.get(sid, ()))
            if self.events[index].get("queueWindowEligible")
        ]
        if not candidates:
            return {"status": "UNRELATED"}
        if not self._event_clock:
            return {"status": "UNMEASURED", "eventId": candidates[0]["eventId"]}

        server_us, received_ns = self._event_clock
        now_us = server_us + max(0, now_ns - received_ns) // 1_000
        windows = []
        for event in candidates:
            start_us = event["queueWindowStartTsUs"]
            if start_us is None:
                windows.append((3, 0, {"status": "UNMEASURED", "eventId": event["eventId"]}))
                continue
            remaining_us = start_us + EVENT_WINDOW_US - now_us
            if start_us > now_us:
                rank, order, status = 1, start_us, "STAGED"
            elif remaining_us > 0:
                rank, order, status = 0, remaining_us, "OPEN"
            else:
                rank, order, status = 2, -remaining_us, "MISSED"
            windows.append((rank, order, {
                "status": status, "eventId": event["eventId"], "remainingUs": remaining_us,
            }))
        return min(windows, key=lambda window: window[:2])[2]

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
        self._clear_queue(sid)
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
            server_us, received_ns = attrs.get("pollServerTsUs"), attrs.get("receivedMonotonicNs")
            if isinstance(server_us, int) and server_us > 0 and isinstance(received_ns, int) and (
                self._event_clock is None or received_ns > self._event_clock[1]
            ):
                self._event_clock = server_us, received_ns
            service_id = attrs.get("serviceId")
            queue_window_eligible = ev.event_type in {
                "link_state_changed", "link_state", "link_param_change", "link_param_changed",
                "node_state_changed", "node_offline", "node_online", "service_add",
            } or (
                ev.event_type == "service_state_changed" and not attrs.get("pathChanged")
                and (bool(attrs.get("srcEventId")) or (
                    previous is not None and service_id in controller.services and service_id not in previous.services
                ))
            )
            start_us = attrs.get("effectiveTsUs") or attrs.get("tsUs")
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
                "receivedMonotonicNs": received_ns,
                "queueWindowEligible": queue_window_eligible,
                "queueWindowStartTsUs": start_us if isinstance(start_us, int) and start_us > 0 else None,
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
                self._clear_queue(sid)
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
                "receivedMonotonicNs": event.attrs.get("receivedMonotonicNs"),
                "type": event.event_type, "snapshotVersion": None, "services": {},
                "reason": "RUN_ENDED_BEFORE_SNAPSHOT",
            }

    def record_work(
        self, sid: str, work_order_id: str, version: int, action: str, tick: int, *, reason: str,
    ) -> list[int]:
        record = self.services[sid]
        queued_tick = self.first_queued.get(sid, tick)
        self._clear_queue(sid)
        record.update(
            lastWorkOrderId=work_order_id, workOrderCount=record.get("workOrderCount", 0) + 1,
            lastQueueWaitTicks=tick - queued_tick,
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
        self._clear_queue(sid)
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
        request_id = submission["requestId"]
        delivery = {"requestId": request_id, "state": state, "reason": reason}
        service = self.services[sid]
        if service.get("pathDelivery", {}).get("requestId") != request_id:
            service.pop("rxReview", None)
        service["pathDelivery"] = delivery
        for index in submission.get("opsEventIndexes", ()):
            impact = self.events[index]["services"][sid]
            if impact.get("requestId") != request_id:
                impact.pop("rxReview", None)
            impact.update(state=state, reason=reason, dispositionSnapshotVersion=version,
                          requestId=request_id, submissionResult=result)

    def record_rx_review(self, submission: dict[str, Any]) -> None:
        sid = submission["serviceId"]
        request_id = submission.get("requestId")
        if not request_id:
            return
        review = {**submission["rxReview"], "requestId": request_id}
        finished = review.get("followupStatus") not in {None, "AWAITING_DISTINCT_RX", "AWAITING_RX_RECHECK_COOLDOWN"}
        service = self.services.get(sid, {})
        delivery = service.get("pathDelivery", {})
        if delivery.get("requestId") == request_id:
            service["rxReview"] = review
            if finished and delivery.get("state") == "PATH_CONFIRMED":
                delivery["reason"] = "PATH_CONFIRMED"
                if service.get("reason") == "RX_REVIEW_PENDING":
                    service["reason"] = "PATH_CONFIRMED"
        for index in submission.get("opsEventIndexes", ()):
            impact = self.events[index]["services"][sid]
            if impact.get("requestId") == request_id:
                impact["rxReview"] = review
                if finished and impact.get("state") == "PATH_CONFIRMED":
                    impact["reason"] = "PATH_CONFIRMED"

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
