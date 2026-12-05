import unittest
from http.server import ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch
from urllib.error import URLError

from b03_offline.agents import OpsAgent
from b03_offline.remote_ops import OpsRequestHandler, RemoteOpsAgent
from b03_offline.teammate_ops import TeammateOpsAgent
from teammate.运维agent import qos_route
from tests.test_teammate_ops import make_controller


class TestOpsSearchBudget(unittest.TestCase):
    def setUp(self) -> None:
        self.controller = make_controller()
        self.order = dict(work_order_id="search-budget", time_sec=180, events=[], target_service_ids=["TSV0001"])

    def test_individual_budget_is_distinct_from_no_path(self) -> None:
        order = TeammateOpsAgent(max_individual_expansions=1).diagnose(self.controller, **self.order)
        assessment = order.affected_services[0]["teammateRouteAssessment"]
        self.assertEqual(assessment["individualQosSearch"], {
            "status": "SEARCH_LIMITED", "routeCount": 0, "budgetExhausted": True,
            "limitReason": "MAX_EXPANSIONS", "expansionsUsed": 1,
        })
        self.assertEqual(assessment["capacitySearch"]["status"], "FOUND")

        self.controller.graph.links["L00002"].status = "down"
        self.controller.graph.links["L00004"].status = "down"
        order = TeammateOpsAgent().diagnose(self.controller, **self.order)
        assessment = order.affected_services[0]["teammateRouteAssessment"]
        self.assertEqual(assessment["individualQosSearch"], {"status": "NO_PATH", "routeCount": 0})

    def test_verified_route_survives_incomplete_individual_search(self) -> None:
        self.controller.active_paths["TSV0001"] = None
        order = TeammateOpsAgent(max_individual_expansions=4).diagnose(self.controller, **self.order)
        assessment = order.affected_services[0]["teammateRouteAssessment"]
        self.assertEqual(assessment["individualQosSearch"]["limitReason"], "MAX_EXPANSIONS")
        self.assertEqual(assessment["individualQosSearch"]["status"], "FOUND")
        self.assertEqual(assessment["individualQosSearch"]["routeCount"], 1)
        self.assertEqual(assessment["alternatives"][0]["links"], ["L00001", "L00002"])

    def test_expired_work_order_deadline_is_reported_over_a2a(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), OpsRequestHandler)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        remote = RemoteOpsAgent(f"http://127.0.0.1:{server.server_port}")

        with (
            patch("b03_offline.teammate_ops.monotonic", return_value=10.0),
            patch.object(qos_route, "monotonic", return_value=12.0),
            patch("b03_offline.path_search.monotonic", return_value=12.0),
        ):
            order = remote.diagnose(self.controller, **self.order)
        assessment = order.affected_services[0]["teammateRouteAssessment"]
        for search in (assessment["individualQosSearch"], assessment["capacitySearch"]):
            self.assertEqual(search["status"], "SEARCH_LIMITED")
            self.assertEqual(search["limitReason"], "DEADLINE")
            self.assertEqual(search["expansionsUsed"], 0)

    def test_a2a_timeout_returns_local_diagnosis(self) -> None:
        remote = RemoteOpsAgent("http://127.0.0.1")
        expected = OpsAgent().diagnose(self.controller, **self.order).to_dict()
        for error in (TimeoutError(), URLError(TimeoutError())):
            with self.subTest(error=type(error).__name__), patch.object(remote.http, "open", side_effect=error):
                result = remote.diagnose(self.controller, **self.order).to_dict()
                self.assertEqual(result["affectedServices"][0].pop("opsFallbackReason"), "A2A_TIMEOUT")
                assessment = result["affectedServices"][0].pop("teammateRouteAssessment")
                self.assertEqual(result, expected)
                self.assertEqual(assessment["alternatives"], [])
                for search in (assessment["individualQosSearch"], assessment["capacitySearch"]):
                    self.assertEqual(search["status"], "SEARCH_LIMITED")
                    self.assertEqual(search["limitReason"], "A2A_TIMEOUT")
