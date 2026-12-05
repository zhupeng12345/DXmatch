"""Deterministic reproductions of the Ops teammate-kit failure patterns."""

from copy import deepcopy
from dataclasses import asdict
from io import BytesIO
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from b03_offline.agents import RuleDecisionBackend
from b03_offline.capacity import CapacityController
from b03_offline.data_loader import Link, LinkParams, Node, Position, QoSRequirement, Service
from b03_offline.graph import NetworkGraph
from b03_offline.online_adapter import OfficialSimulatorClient, OnlineClosedLoopRunner, OnlineRunnerConfig
from b03_offline.remote_ops import RemoteOpsAgent
from b03_offline.teammate_ops import TeammateOpsAgent


def make_route_fixture(service_id, edges, active_path, *, required=1_000_000):
    node_ids = {nid for _, src, dst, _, _, _ in edges for nid in (src, dst)}
    nodes = {nid: Node(nid, nid, "ground", "", "", Position(0, 0)) for nid in node_ids}
    links = {
        lid: Link(lid, "uhf" if bw < 1_000_000 else "microwave", src, dst,
                  LinkParams(1, 0, bw, ber, 0), status=status)
        for lid, src, dst, bw, ber, status in edges
    }
    service = Service(service_id, "test", "video", "A", "D", QoSRequirement(100, 5, required, 1e-5, .02), 5)
    controller = CapacityController(NetworkGraph("badcase", {}, nodes, links), {service_id: service},
                                    capacity_mode="directional", exclude_current_path=True)
    if active_path:
        controller.active_paths[service_id] = tuple(active_path)
        current_nodes = ["A"]
        for lid in active_path:
            current_nodes.append(links[lid].dst_node_id)
        controller.active_nodes[service_id] = tuple(current_nodes)
        controller.ledger.reserve_observed_path(service, active_path, current_nodes)
    return controller


def diagnose(controller, sid):
    return TeammateOpsAgent().diagnose(
        controller, work_order_id="badcase", time_sec=1, events=[], target_service_ids=[sid],
    ).affected_services[0]


def event(event_id, event_type, **payload):
    return {"tsUs": int(event_id[3:]) * 1_000_000, "eventId": event_id, "srcEventId": event_id,
            "type": event_type, "payload": payload}


def online_replay(rows, links):
    client = Mock(spec=OfficialSimulatorClient)
    nodes = {item[key] for item in links for key in ("srcNodeId", "dstNodeId")}
    client.get_topology.return_value = {"nodes": [{"nodeId": nid, "nodeType": "ground"} for nid in sorted(nodes)]}
    client.get_links.return_value = links
    client.get_services.side_effect = lambda **_: list(rows.values())
    client.get_service_detail.side_effect = lambda sid, **_: deepcopy(rows[sid])
    client.get_service_path.side_effect = lambda sid, **_: rows[sid]["path"]
    client.next_request_id.return_value = "replay-request"
    client.poll_events.return_value = {"events": []}
    client.base_url = "http://example.test"
    client.api_call_count = client.retry_count = client.rate_limit_hits = 0

    def submit(*, service_id, link_ids, **_):
        rows[service_id]["path"] = {"segments": [{"type": "link", "id": lid} for lid in link_ids]}
        return {"result": "accepted"}

    client.set_service_path.side_effect = submit
    return client


def route_readback(sid, src, dst, path, *, bandwidth=1_000_000, actual=None):
    return {"serviceId": sid, "status": "running", "srcNodeId": src, "dstNodeId": dst,
            "requirement": {"bandwidthBps": bandwidth, "packetLossRate": .05}, "priority": 7,
            "path": {"segments": [{"type": "link", "id": lid} for lid in path]}, "actual": actual or {}}


def online_link(lid, src, dst, bandwidth=100_000_000):
    return {"linkId": lid, "srcNodeId": src, "dstNodeId": dst, "params": {"bandwidthBps": bandwidth}}


def replay_unchanged_service_failures():
    client = Mock(spec=OfficialSimulatorClient)
    client.get_topology.return_value = {"nodes": [{"nodeId": nid, "nodeType": "ground"} for nid in "ABCDE"]}
    links = [
        {"linkId": "L00241", "srcNodeId": "A", "dstNodeId": "D", "params": {"bandwidthBps": 220_000}},
        {"linkId": "L00240", "srcNodeId": "A", "dstNodeId": "B", "status": "down",
         "params": {"bandwidthBps": 29_000_000}},
        {"linkId": "L_OUT", "srcNodeId": "B", "dstNodeId": "D", "params": {"bandwidthBps": 29_000_000}},
        {"linkId": "L_HEALTHY", "srcNodeId": "C", "dstNodeId": "E", "params": {"bandwidthBps": 1_000_000_000}},
    ]
    client.get_links.return_value = links
    bad = {"TSV0014", "TSV0016", "TSV0019"}
    rows = {
        sid: {"serviceId": sid, "category": "test", "status": "running",
              "srcNodeId": "A" if sid in bad else "C", "dstNodeId": "D" if sid in bad else "E",
              "requirement": {"bandwidthBps": 1_000_000}, "priority": 5}
        for sid in (f"TSV{n:04d}" for n in range(1, 26))
    }
    paths = {sid: ["L00241"] if sid in bad else ["L_HEALTHY"] for sid in rows}
    client.get_services.side_effect = lambda **_: list(rows.values())
    client.get_service_path.side_effect = lambda sid, **_: {
        "segments": [{"type": "link", "id": lid} for lid in paths[sid]],
    }
    client.get_service_detail.side_effect = lambda sid, **_: {
        **rows[sid], "path": client.get_service_path(sid),
    }
    client.next_request_id.side_effect = iter(f"req-{n}" for n in range(10))

    def submit(*, service_id, link_ids, **_):
        paths[service_id] = list(link_ids)
        return {"result": "accepted"}

    client.set_service_path.side_effect = submit
    runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), ops_agent=TeammateOpsAgent(),
                                   config=OnlineRunnerConfig(capacity_mode="directional"))
    first = None
    for replay in range(9):
        base = replay * 3
        batch = [event(f"EVT{base + i + 1:03d}", "service_state_changed", serviceId=sid)
                 for i, sid in enumerate(sorted(bad))]
        client.poll_events.return_value = {"events": batch, "nextSinceTsUs": batch[-1]["tsUs"]}
        row = runner.run_once(tick_idx=replay + 1)
        if first is None:
            first = row
    return runner, client, rows, links, bad, first


class TestOpsBadcases(unittest.TestCase):
    def test_parallel_edges_and_ring_bypass_are_distinct(self):
        edges = [
            ("L_IN", "A", "B", 5_000_000, 0, "up"),
            ("L00020", "B", "C", 10_000_000, 0, "up"),
            ("L00022", "B", "C", 10_000_000, 0, "up"),
            ("L_RING1", "B", "E", 10_000_000, 0, "up"),
            ("L_RING2", "E", "C", 10_000_000, 0, "up"),
            ("L_OUT", "C", "D", 10_000_000, 0, "up"),
        ]
        for sid in ("TSV0008", "TSV0010"):
            with self.subTest(service=sid):
                ctrl = make_route_fixture(sid, edges, ("L_IN", "L00020", "L_OUT"))
                ctrl.rx_degraded_paths[sid] = ctrl.active_paths[sid]
                ctrl.failed_paths[sid] = {ctrl.active_paths[sid]}
                ctrl.failed_node_sequences[sid] = {ctrl.active_nodes[sid]}
                report = diagnose(ctrl, sid)["teammateRouteAssessment"]
                alternatives = {tuple(route["links"]): route for route in report["alternatives"]}
                parallel = alternatives["L_IN", "L00022", "L_OUT"]
                self.assertFalse(parallel["nodeSequenceChanged"])
                self.assertFalse(parallel["resctlCandidate"])
                self.assertEqual(parallel["sharedCurrentBottlenecks"][0]["linkId"], "L_IN")
                bypass = alternatives["L_IN", "L_RING1", "L_RING2", "L_OUT"]
                self.assertTrue(bypass["nodeSequenceChanged"])
                self.assertTrue(bypass["resctlCandidate"])
                self.assertEqual(
                    [c["linkIds"] for c in report["capacitySearch"]["candidates"]],
                    [c["linkIds"] for c in ctrl.find_paths(sid)["candidates"]],
                )

    def test_narrow_uhf_capacity_and_endpoint_blockers_have_separate_evidence(self):
        sid = "TSV0014"
        ctrl = make_route_fixture(sid, [
            ("L00241", "A", "D", 220_000, 0, "up"),
            ("L00240", "A", "B", 29_000_000, 0, "down"),
            ("L_OUT", "B", "D", 20_000_000, 0, "up"),
        ], ("L00241",))
        assessment = diagnose(ctrl, sid)["teammateRouteAssessment"]
        self.assertEqual(assessment["capacitySearch"]["failureCode"], "BANDWIDTH_UNSATISFIED")
        self.assertEqual(assessment["currentPathBlockers"]["qos"][0]["actual"], 220_000)
        self.assertEqual(assessment["capacitySearch"]["bandwidthCut"][0]["direction"], "A->D")
        ctrl.graph.links["L00240"].status = "up"
        ctrl.bump_state_version()
        assessment = diagnose(ctrl, sid)["teammateRouteAssessment"]
        self.assertEqual(assessment["capacitySearch"]["candidates"][0]["linkIds"], ["L00240", "L_OUT"])
        self.assertTrue(assessment["alternatives"][0]["nodeSequenceChanged"])
        ctrl.graph.nodes["A"].status = "offline"
        self.assertEqual(diagnose(ctrl, sid)["teammateRouteAssessment"]["capacitySearch"]["failureCode"],
                         "ENDPOINT_OFFLINE")

    def test_reports_ber_and_directional_capacity_at_the_same_time(self):
        sid = "TSV0019"
        ctrl = make_route_fixture(sid, [("L_BER", "A", "D", 10_000_000, .001, "up")],
                                  ("L_BER",), required=3_000_000)
        background = Service("BGV0001", "background", "video", "A", "D",
                             QoSRequirement(100, 5, 9_000_000, .01, .02), 1)
        ctrl.services[background.service_id] = background
        ctrl.ledger.reserve_observed_path(background, ("L_BER",), ("A", "D"))
        blockers = diagnose(ctrl, sid)["teammateRouteAssessment"]["currentPathBlockers"]
        self.assertEqual([row["metric"] for row in blockers["qos"]], ["ber"])
        self.assertEqual([(row["direction"], row["availableBps"], row["requiredBps"])
                          for row in blockers["capacity"]], [("A->D", 1_000_000, 3_000_000)])

    def test_no_path_reused_nine_times_and_health_coverage_is_explicit(self):
        runner, client, rows, links, bad, first = replay_unchanged_service_failures()
        self.assertEqual(len(first["workOrders"]), 3)
        self.assertEqual(len(runner.tick_logs), 1)
        audit = runner._ops_audit.report()
        self.assertEqual(audit["suppressedNoPath"], 24)
        self.assertEqual(set(audit["initialServiceIds"]), set(rows))
        self.assertEqual({sid for sid, entry in audit["services"].items() if entry["state"] == "KEEP"},
                         rows.keys() - bad)
        links[1]["status"] = "up"
        recovery = event("EVT090", "link_state_changed", linkId="L00240", event="up")
        unaffected = event("EVT091", "link_state_changed", linkId="L_UNUSED", event="down")
        del rows["TSV0012"]
        client.poll_events.return_value = {
            "events": [recovery, unaffected, event("EVT092", "service_state_changed", serviceId="TSV0012")],
            "nextSinceTsUs": 92_000_000,
        }
        with patch("b03_offline.online_adapter.time.sleep"):
            recovered = runner.run_once(tick_idx=10)
        self.assertEqual(len(recovered["submissions"]), 3)
        audit = runner._ops_audit.report()
        self.assertEqual(audit["services"]["TSV0012"]["state"], "EXPIRED")
        events = {row["eventId"]: row for row in audit["events"]}
        self.assertEqual(events["EVT091"]["reason"], "NO_MANAGED_SERVICE_DIRECTLY_AFFECTED")
        self.assertEqual(events["EVT092"]["services"]["TSV0012"]["state"], "EXPIRED")
        self.assertTrue(events["EVT090"]["services"]["TSV0016"]["requestId"])

    def test_remote_failures_yield_base_diagnosis(self):
        ctrl = make_route_fixture("TSV0014", [("L_UHF", "A", "D", 220_000, 0, "up")], ("L_UHF",))
        remote = RemoteOpsAgent("http://127.0.0.1:18081")
        args = dict(work_order_id="badcase", time_sec=1, events=[], target_service_ids=["TSV0014"])
        expected = asdict(TeammateOpsAgent().diagnose(ctrl, **args))
        stale = json.dumps({**expected, "state_version": -1}).encode()
        with patch.object(remote.http, "open", return_value=BytesIO(stale)):
            self.assertEqual(remote.diagnose(ctrl, **args).affected_services[0]["opsFallbackReason"],
                             "A2A_STALE_SNAPSHOT")
        with patch.object(remote.http, "open", side_effect=URLError(ConnectionRefusedError())):
            self.assertEqual(remote.diagnose(ctrl, **args).affected_services[0]["opsFallbackReason"],
                             "A2A_UNAVAILABLE")

    def test_search_budget_remains_distinct_from_no_path(self):
        sid = "TSV0016"
        ctrl = make_route_fixture(sid, [
            ("L1", "A", "B", 10_000_000, 0, "up"),
            ("L2", "B", "D", 10_000_000, 0, "up"),
        ], ())
        ctrl.max_expansions = 1
        assessment = diagnose(ctrl, sid)["teammateRouteAssessment"]
        self.assertEqual(assessment["individualQosSearch"]["status"], "SEARCH_LIMITED")
        self.assertEqual(assessment["capacitySearch"]["status"], "SEARCH_LIMITED")
        self.assertEqual(assessment["capacitySearch"]["candidateCount"], 0)

    def test_confirmation_does_not_imply_rx_recovery(self):
        sid = "TSV0020"
        ctrl = make_route_fixture(sid, [("L1", "A", "D", 10_000_000, 0, "up")], ("L1",))
        client = Mock(spec=OfficialSimulatorClient)
        client.get_service_path.return_value = {"segments": [{"type": "link", "id": "L1"}]}
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())
        before = {"avgDelayMs": 20, "jitterMs": 2, "packetLossRate": 0.3, "effBwBps": 200_000}
        submission = {"serviceId": sid, "linkIds": ["L1"], "rxBefore": before}
        with patch("b03_offline.online_adapter.time.monotonic", return_value=10) as clock:
            self.assertEqual(runner._confirm_path(submission)["status"], "confirmed")
            runner._review_confirmed_rx(ctrl)
            self.assertEqual(submission["rxReview"]["status"], "AWAITING_FRESH_RX")
            clock.return_value = 12
            runner.service_actuals[sid] = {**before, "packetLossRate": 0.1, "effBwBps": 500_000}
            runner._review_confirmed_rx(ctrl)
        self.assertEqual(submission["rxReview"]["status"], "RX_STILL_DEGRADED")
        self.assertEqual(submission["rxReview"]["improvedMetrics"], ["packetLossRate", "effBwBps"])

    def test_unqueued_notifications_follow_recheck_until_keep_or_work_order(self):
        notifications = {
            "EVT2564": "TSV0008", "EVT2613": "TSV0003", "EVT2616": "TSV0010",
            "EVT2633": "TSV0008", "EVT2634": "TSV0004", "EVT2636": "TSV0003",
            "EVT2637": "TSV0008", "EVT2645": "TSV0015", "EVT2646": "TSV0008",
            "EVT2647": "TSV0003", "EVT2648": "TSV0010",
        }
        rows = {sid: route_readback(sid, "A", "D", ("L1",), actual={"effBwBps": 1})
                for sid in sorted(set(notifications.values()))}
        client = online_replay(rows, [online_link("L1", "A", "D")])
        client.poll_events.side_effect = [
            {"events": [event(eid, "service_state_changed", serviceId=sid, status="running",
                              pathChanged=eid != "EVT2613") for eid, sid in notifications.items()]},
            {"events": []},
        ]
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(enable_rx_trigger=True))
        with patch("b03_offline.online_adapter.time.monotonic", return_value=10) as clock:
            first = runner.run_once(tick_idx=1)
            self.assertFalse(first["acted"])
            self.assertEqual(len(runner._ops_audit.pending_events), 5)
            self.assertTrue(all(impact["reason"] == "AWAITING_RX_CONFIRMATION"
                                for row in runner._ops_audit.events.values() for impact in row["services"].values()))
            for sid in rows.keys() - {"TSV0010"}:
                rows[sid]["actual"] = {"effBwBps": 1_000_000}
            clock.return_value = 20
            second = runner.run_once(tick_idx=2)

        orders = second["workOrders"]
        self.assertEqual([order["serviceIds"] for order in orders], [["TSV0010"]])
        self.assertEqual(orders[0]["eventIds"], ["EVT2616", "EVT2648"])
        self.assertEqual(len(orders[0]["eventIndexes"]["TSV0010"]), 2)
        for row in runner._ops_audit.events.values():
            sid = notifications[row["eventId"]]
            impact = row["services"][sid]
            if sid == "TSV0010":
                self.assertEqual(impact["workOrders"][0]["workOrderId"], orders[0]["workOrderId"])
            else:
                self.assertEqual((impact["state"], impact["reason"], impact["workOrders"]),
                                 ("KEEP", "PATH_QOS_AND_CAPACITY_VALID", []))
                self.assertGreater(impact["dispositionSnapshotVersion"], row["snapshotVersion"])
        self.assertEqual(runner._ops_audit.pending_events, {})

    def test_event_waiting_for_rx_records_run_cutoff(self):
        rows = {"TSV0008": route_readback("TSV0008", "A", "D", ("L1",), actual={"effBwBps": 1})}
        client = online_replay(rows, [online_link("L1", "A", "D")])
        client.poll_events.return_value = {"events": [event("EVT2564", "service_state_changed", serviceId="TSV0008")]}
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend(), config=OnlineRunnerConfig(
            enable_rx_trigger=True, max_ticks=1, poll_interval_sec=0,
        ))
        result = runner.run()["opsAudit"]["events"][0]["services"]["TSV0008"]
        self.assertEqual((result["state"], result["reason"], result["waitingReason"], result["workOrders"]),
                         ("DEFER", "RUN_ENDED_BEFORE_RECHECK", "AWAITING_RX_CONFIRMATION", []))

    def test_cooling_event_rechecks_without_another_event_or_rx_poll(self):
        rows = {"TSV0010": route_readback("TSV0010", "A", "D", ("L1",))}
        client = online_replay(rows, [online_link("L1", "A", "D", 10)])
        client.poll_events.side_effect = [
            {"events": [event("EVT2616", "service_state_changed", serviceId="TSV0010", pathChanged=True)]},
            {"events": []},
        ]
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())
        runner._last_rejection_at["TSV0010"] = 0
        with patch("b03_offline.online_adapter.time.monotonic", return_value=89) as clock:
            first = runner.run_once(tick_idx=1)
            self.assertFalse(first["acted"])
            impact = runner._ops_audit.report()["events"][0]["services"]["TSV0010"]
            self.assertEqual(impact["reason"], "PATH_REJECTION_COOLDOWN")
            clock.return_value = 91
            second = runner.run_once(tick_idx=2)
        self.assertEqual(second["workOrders"][0]["eventIds"], ["EVT2616"])
        self.assertEqual(impact["workOrders"][0]["workOrderId"], second["workOrders"][0]["workOrderId"])

    def test_evt010_work_order_does_not_wait_for_unchanged_background_reads(self):
        # Preserve the observed 26.719 s pre-detail delay and budget the measured
        # detail batch, 8.261 s model response and 7.080 s path submission.
        class TimedBackend(RuleDecisionBackend):
            def run(self, work_order, runtime):
                nonlocal now
                now += 8.261
                return super().run(work_order, runtime)

        for full_refresh in (True, False):
            with self.subTest(full_refresh=full_refresh):
                links = [online_link("L00015", "A", "D", 25_000_000), online_link("L2", "A", "B"),
                         online_link("L3", "B", "D"), online_link("L4", "X", "A"), online_link("L5", "C", "E"),
                         online_link("L6", "G", "H")]
                rows = {f"BGV{n:04d}": route_readback(f"BGV{n:04d}", "G", "H", ("L6",), bandwidth=10_000)
                        for n in range(1, 251)}
                rows["BGV0149"] = route_readback("BGV0149", "X", "D", ("L4", "L00015"))
                for n in range(1, 27):
                    sid = f"TSV{n:04d}"
                    rows[sid] = route_readback(sid, "C", "E", ("L5",))
                rows["TSV0015"] = route_readback("TSV0015", "A", "D", ("L00015",), bandwidth=300_000)
                client = online_replay(rows, links)
                runner = OnlineClosedLoopRunner(client, TimedBackend(), config=OnlineRunnerConfig(
                    capacity_mode="directional", max_work_orders_per_tick=1, prioritize_topology_events=True,
                ))
                runner.sync_snapshot()
                ongoing = client.set_service_path.side_effect
                now = 26.719

                def read(sid, **_):
                    nonlocal now
                    now += (56.715 - 26.719) / len(rows)
                    return deepcopy(rows[sid])

                def submit(**kwargs):
                    nonlocal now
                    now += 7.080
                    return ongoing(**kwargs)

                client.get_service_detail.side_effect = read
                client.set_service_path.side_effect = submit
                links[0]["params"] = {"delayMs": 5.6, "jitterMs": 5.2, "bandwidthBps": 10_000_000,
                                      "ber": 8e-5, "packetLossRate": .06}
                notified = (29, 52, 90, 106, 134, 219, 241)
                client.poll_events.return_value = {"events": [
                    {**event(f"EVT{2638 + i}", "service_state_changed", serviceId=f"BGV{sid:04d}",
                             status="running", pathChanged=False), "tsUs": 9_000_000 + i}
                    for i, sid in enumerate(notified)
                ] + [event("EVT010", "link_state_changed", linkId="L00015")]}
                scoped_refresh = runner._background_paths_to_refresh
                with (patch.object(runner, "_background_paths_to_refresh", side_effect=
                                   (lambda *_: None) if full_refresh else scoped_refresh),
                      patch("b03_offline.online_adapter.time.time_ns", side_effect=lambda: int((10 + now) * 1e9))):
                    result = runner.run_once(tick_idx=2)

                self.assertEqual(result["workOrders"][0]["eventIds"], ["EVT010"])
                self.assertEqual(result["submissions"][0]["serviceId"], "TSV0015")
                self.assertEqual(result["submissions"][0]["confirmation"]["status"], "confirmed")
                self.assertEqual(runner.controller.active_paths["BGV0250"], ("L6",))
                self.assertEqual(result["snapshotStats"]["backgroundDetailReads"], 250 if full_refresh else 8)
                self.assertEqual(result["submissions"][0]["responseReceivedTsUs"] <= 70_000_000, not full_refresh)

    def test_snapshot_reuses_only_unchanged_background_reservations(self):
        links = [online_link("L1", "A", "D"), online_link("L2", "A", "D"),
                 online_link("L3", "G", "H"), online_link("L4", "G", "H"), online_link("L5", "Q", "R")]
        rows = {
            "TSV0015": route_readback("TSV0015", "A", "D", ("L1",)),
            "BGV0001": route_readback("BGV0001", "D", "A", ("L1",)),
            "BGV0002": route_readback("BGV0002", "G", "H", ("L3",)),
            "BGV0003": route_readback("BGV0003", "G", "H", ("L3",)),
            "BGV0004": route_readback("BGV0004", "Q", "R", ("L5",)),
        }
        client = online_replay(rows, links)
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())
        runner.sync_snapshot()
        for sid in ("TSV0015", "BGV0001", "BGV0002", "BGV0003"):
            rows[sid]["path"]["segments"][0]["id"] = "L2" if sid in {"TSV0015", "BGV0001"} else "L4"
        client.get_service_detail.reset_mock()
        ctrl = runner.sync_snapshot(refresh_background=False, changed_background_ids={"BGV0002"})
        self.assertEqual([item.args[0] for item in client.get_service_detail.call_args_list],
                         ["TSV0015", "BGV0002", "BGV0001", "BGV0003"])
        self.assertEqual(ctrl.active_paths["BGV0001"], ("L2",))
        self.assertEqual(ctrl.active_paths["BGV0003"], ("L4",))
        self.assertEqual(ctrl.active_paths["BGV0004"], ("L5",))

        links[0]["params"]["bandwidthBps"] *= 2
        client.get_service_detail.reset_mock()
        runner.sync_snapshot(refresh_background=False)
        self.assertEqual(client.get_service_detail.call_count, len(rows))
        self.assertTrue(runner._snapshot_stats["fullBackgroundRefresh"])

    def test_event_during_snapshot_is_rechecked_before_any_path_submission(self):
        links = [online_link("L00015", "A", "D"), online_link("L2", "A", "D")]
        rows = {"TSV0015": route_readback("TSV0015", "A", "D", ("L00015",))}
        client = online_replay(rows, links)
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())
        previous = runner.sync_snapshot()
        runner._event_thread = Mock()
        runner._initial_events_ready.set()
        runner._event_queue.put(event("EVT2644", "service_state_changed", serviceId="TSV0015"))
        read = client.get_service_detail.side_effect

        def degrade_during_read(sid, **kwargs):
            links[0]["params"]["packetLossRate"] = .06
            runner._event_queue.put(event("EVT010", "link_state_changed", linkId="L00015"))
            client.get_service_detail.side_effect = read
            return read(sid, **kwargs)

        client.get_service_detail.side_effect = degrade_during_read
        stale = runner.run_once(tick_idx=2)
        self.assertEqual(stale["snapshotSupersededBy"], ["EVT010"])
        self.assertIs(runner.controller, previous)
        self.assertFalse(stale["acted"])
        client.set_service_path.assert_not_called()
        fresh = runner.run_once(tick_idx=3)
        self.assertEqual(fresh["eventIds"], ["EVT2644", "EVT010"])
        self.assertEqual(fresh["submissions"][0]["linkIds"], ["L2"])
        self.assertEqual(fresh["submissions"][0]["confirmation"]["status"], "confirmed")
