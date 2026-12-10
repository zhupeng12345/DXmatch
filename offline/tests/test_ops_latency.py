"""Ops latency trace keeps local durations separate from simulator timestamps."""

import unittest
from unittest.mock import patch

from b03_offline.agents import RuleDecisionBackend
from b03_offline.online_adapter import OfficialSimulatorClient, OnlineClosedLoopRunner, SimulatorAPIError
from tests.test_ops_badcases import event, online_link, online_replay, route_readback


class TestOpsLatency(unittest.TestCase):
    def test_poll_uses_server_envelope_and_measures_local_buffer_wait(self):
        client = OfficialSimulatorClient(base_url="http://example.test", open_token="test-token")
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())
        response = {
            "data": {"events": [event("EVT003", "link_state_changed", linkId="L1", event="down")]},
            "tsUs": 3_100_000,
        }
        with (
            patch.object(client, "_request", return_value=response),
            patch("b03_offline.online_adapter.time.time_ns", return_value=99_000_000_000),
            patch("b03_offline.online_adapter.time.monotonic_ns", side_effect=[
                1_000_000_000, 1_012_000_000, 1_025_000_000,
            ]),
        ):
            runner._collect_event_pages(runner._event_queue.put)
            runner._drain_event_queue()

        received = runner._buffered_events[0]
        self.assertEqual(received["tsUs"], 3_000_000)
        self.assertEqual(received["pollServerTsUs"], 3_100_000)
        self.assertEqual(received["sensedTsUs"], 99_000_000)
        self.assertEqual(received["receivedMonotonicNs"], 1_012_000_000)
        self.assertEqual(received["pollRoundTripMs"], 12)
        self.assertEqual(received["pollBufferWaitMs"], 13)

    def test_delayed_confirmation_distinguishes_local_and_server_timing(self):
        sid = "TSV0001"
        rows = {sid: route_readback(sid, "A", "D", ("OLD",))}
        client = online_replay(rows, [
            {**online_link("OLD", "A", "D"), "status": "down"},
            online_link("AB", "A", "B"),
            online_link("BD", "B", "D"),
        ])
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())
        clock_ns = 1_000_000_000

        def advance(milliseconds, operation):
            def measured(*args, **kwargs):
                nonlocal clock_ns
                clock_ns += milliseconds * 1_000_000
                return operation(*args, **kwargs)

            return measured

        polls = iter([
            {"events": [event("EVT003", "link_state_changed", linkId="OLD", event="down")],
             "pollServerTsUs": 3_100_000},
            {"events": []},
            {"events": []},
        ])
        readbacks = iter([
            SimulatorAPIError("adjusting", code=2003),
            {"segments": [{"type": "link", "id": lid} for lid in ("AB", "BD")], "effectiveTsUs": 3_345_000},
        ])

        def readback(*_args, **_kwargs):
            result = next(readbacks)
            if isinstance(result, SimulatorAPIError):
                raise result
            return result

        client.poll_events.side_effect = advance(11, lambda **_: next(polls))
        client.set_service_path.side_effect = advance(41, client.set_service_path.side_effect)
        client.get_service_path.side_effect = advance(7, readback)
        with (
            patch("b03_offline.online_adapter.time.time_ns", return_value=99_000_000_000),
            patch("b03_offline.online_adapter.time.monotonic_ns", side_effect=lambda: clock_ns),
            patch.object(runner.ops_agent, "diagnose", side_effect=advance(17, runner.ops_agent.diagnose)),
            patch.object(
                runner.resctl_agent, "handle_work_order", side_effect=advance(23, runner.resctl_agent.handle_work_order),
            ),
        ):
            first = runner.run_once(tick_idx=1)
            submission = first["submissions"][0]
            timings = submission["latency"]
            self.assertEqual(first["eventTimings"][0]["eventToPollResponseServerMs"], 100)
            self.assertEqual(first["workOrders"][0]["latency"], {
                "queueWaitMsByService": {sid: 0.0}, "diagnoseMs": 17.0, "decisionMs": 23.0,
            })
            self.assertEqual(timings["submitRoundTripMs"], 41)
            self.assertEqual(timings["decisionToObservedAcceptanceMs"], 41)
            self.assertEqual(submission["confirmation"], {"status": "pending", "code": 2003})
            self.assertEqual(timings["lastReadback"], {"attempt": 1, "roundTripMs": 7})
            self.assertNotIn("effectiveServerTsUs", timings)

            clock_ns += 100_000_000
            second = runner.run_once(tick_idx=2)

        self.assertEqual(client.set_service_path.call_count, 1)
        self.assertEqual(second["pathConfirmation"]["readbackTiming"], {"attempt": 2, "roundTripMs": 7})
        self.assertGreater(timings["submitToConfirmedReadbackMs"], timings["submitRoundTripMs"])
        self.assertEqual(timings["effectiveServerTsUs"], 3_345_000)
        linked, = timings["linkedEvents"]
        self.assertEqual(linked["eventId"], "EVT003")
        self.assertEqual(linked["pollReceiptToObservedAcceptanceMs"], 81)
        self.assertEqual(linked["eventToEffectiveServerMs"], 345)

    def test_rejected_submit_preserves_duration_without_acceptance(self):
        sid = "TSV0001"
        rows = {sid: route_readback(sid, "A", "D", ("OLD",))}
        client = online_replay(rows, [
            {**online_link("OLD", "A", "D"), "status": "down"},
            online_link("AB", "A", "B"),
            online_link("BD", "B", "D"),
        ])
        client.poll_events.return_value = {
            "events": [event("EVT003", "link_state_changed", linkId="OLD", event="down")],
        }
        client.set_service_path.side_effect = SimulatorAPIError(
            "path rejected", code=1007, data={"result": "rejected"},
        )
        runner = OnlineClosedLoopRunner(client, RuleDecisionBackend())
        record = runner.run_once(tick_idx=1)

        self.assertIsNone(record["eventTimings"][0]["eventToPollResponseServerMs"])
        submission, = record["submissions"]
        self.assertEqual(submission["result"], "rejected")
        self.assertGreaterEqual(submission["latency"]["submitRoundTripMs"], 0)
        self.assertNotIn("decisionToObservedAcceptanceMs", submission["latency"])
        self.assertNotIn("effectiveServerTsUs", submission["latency"])
        client.get_service_path.assert_not_called()
