import json
import unittest
from dataclasses import asdict

from b03_offline.agents import OpsAgent
from b03_offline.capacity import CapacityController
from b03_offline.data_loader import (
    Link,
    LinkParams,
    Node,
    Position,
    QoSRequirement,
    Service,
)
from b03_offline.graph import NetworkGraph
from b03_offline.teammate_ops import TeammateOpsAgent


def make_controller(*, reserve_alternative: bool = False) -> CapacityController:
    nodes = {
        "UAV001": Node("UAV001", "Source", "uav", "10.0.0.1", "255.255.255.0", Position(0, 0)),
        "GND001": Node("GND001", "Ground 1", "ground", "10.0.0.2", "255.255.255.0", Position(1, 0)),
        "GND002": Node("GND002", "Ground 2", "ground", "10.0.0.3", "255.255.255.0", Position(1, 1)),
        "UAV002": Node("UAV002", "Destination", "uav", "10.0.0.4", "255.255.255.0", Position(2, 0)),
    }
    params = LinkParams(1, 1, 100_000_000, 1e-7, 1e-5)
    links = {
        "L00001": Link("L00001", "fiber", "UAV001", "GND001", params.clone()),
        "L00002": Link("L00002", "fiber", "GND001", "UAV002", params.clone()),
        "L00003": Link("L00003", "fiber", "UAV001", "GND002", params.clone()),
        "L00004": Link("L00004", "fiber", "GND002", "UAV002", params.clone()),
    }
    requirement = QoSRequirement(100, 20, 10_000_000, 1e-5, 0.01)
    service = Service("TSV0001", "test", "video", "UAV001", "UAV002", requirement, 8)
    services = {service.service_id: service}
    controller = CapacityController(
        NetworkGraph("test", {}, nodes, links),
        services,
        capacity_mode="directional",
        priority_policy="test_first",
        max_candidates=3,
        max_expansions=1000,
        max_hops=8,
        exclude_current_path=True,
    )
    controller.active_paths[service.service_id] = ("L00001", "L00002")
    controller.active_nodes[service.service_id] = ("UAV001", "GND001", "UAV002")
    controller.ledger.reserve_observed_path(
        service,
        controller.active_paths[service.service_id],
        controller.active_nodes[service.service_id],
    )
    if reserve_alternative:
        background = Service(
            "BGV0001", "background", "data", "UAV001", "UAV002",
            QoSRequirement(100, 20, 95_000_000, 1e-5, 0.01), 1,
        )
        controller.services[background.service_id] = background
        controller.active_paths[background.service_id] = ("L00003", "L00004")
        controller.active_nodes[background.service_id] = ("UAV001", "GND002", "UAV002")
        controller.ledger.reserve_observed_path(
            background,
            controller.active_paths[background.service_id],
            controller.active_nodes[background.service_id],
        )
    return controller


class TestTeammateOpsAgent(unittest.TestCase):
    def test_a2a_shape_is_preserved_and_live_alternatives_are_reported(self):
        controller = make_controller()
        args = dict(
            work_order_id="integration-1",
            time_sec=180,
            events=[],
            target_service_ids=["TSV0001"],
        )

        original = asdict(OpsAgent().diagnose(controller, **args))
        teammate = asdict(TeammateOpsAgent().diagnose(controller, **args))
        assessment = teammate["affected_services"][0]["teammateRouteAssessment"]

        for field in ("work_order_id", "from_agent", "to_agent", "time_sec", "state_version", "events_summary"):
            self.assertEqual(teammate[field], original[field])
        base_service = dict(teammate["affected_services"][0])
        del base_service["teammateRouteAssessment"]
        self.assertEqual(base_service, original["affected_services"][0])
        self.assertEqual(assessment["engine"], "teammate.qos_route")
        self.assertEqual(assessment["capacitySearch"]["status"], "FOUND")
        self.assertEqual(len(assessment["alternatives"]), 1)
        self.assertTrue(assessment["alternatives"][0]["capacityFeasible"])
        self.assertEqual(assessment["alternatives"][0]["links"], ["L00003", "L00004"])
        self.assertNotIn("nodes", assessment["alternatives"][0])
        json.dumps(teammate, ensure_ascii=False, allow_nan=False)

    def test_capacity_search_separates_qos_route_from_usable_route(self):
        controller = make_controller(reserve_alternative=True)
        order = TeammateOpsAgent().diagnose(
            controller,
            work_order_id="integration-2",
            time_sec=181,
            events=[],
            target_service_ids=["TSV0001"],
        )
        assessment = order.affected_services[0]["teammateRouteAssessment"]

        self.assertEqual(assessment["individualQosSearch"]["status"], "FOUND")
        self.assertEqual(assessment["capacitySearch"]["status"], "NO_PATH")
        self.assertEqual(len(assessment["alternatives"]), 1)
        self.assertFalse(assessment["alternatives"][0]["capacityFeasible"])
        self.assertTrue(assessment["alternatives"][0]["capacityShortfalls"])


if __name__ == "__main__":
    unittest.main()
