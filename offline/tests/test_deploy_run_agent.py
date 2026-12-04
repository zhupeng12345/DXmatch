import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import run_agent


class TestDeploymentSupervisor(unittest.TestCase):
    def test_restarts_failed_controller_in_active_session_and_preserves_output(self):
        running = {"status": "running", "instanceId": "instance-a", "t0TsUs": 100}
        stopped = {**running, "status": "stopped"}
        next_run = {**running, "instanceId": "instance-b", "t0TsUs": 200}
        metadata = [running] * 5 + [stopped, next_run]
        http = Mock()
        http.open.side_effect = [io.StringIO(json.dumps({"run": run})) for run in metadata] + [KeyboardInterrupt]
        children = [Mock(), Mock(), Mock()]
        for child, code in zip(children, (1, 0, None)):
            child.poll.return_value = code
        environment = dict.fromkeys((
            "B03_UI_URL", "B03_SIM_URL", "B03_OPEN_TOKEN", "B03_LLM_URL", "B03_LLM_KEY", "B03_LLM_MODEL",
            "B03_CAPACITY_MODE", "B03_PRIORITY_POLICY", "B03_HEADROOM",
        ), "test")
        environment.update(B03_RX_TRIGGER="1", B03_RX_REROUTE_COOLDOWN="90", B03_PARALLEL_SERVICE_DETAILS="1")
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            with (
                patch.dict(run_agent.os.environ, environment, clear=True),
                patch.object(run_agent.urllib.request, "build_opener", return_value=http),
                patch.object(run_agent.signal, "signal"),
                patch.object(run_agent, "Path", return_value=output),
                patch.object(run_agent.time, "monotonic", side_effect=(0, 0, 2, 2, 4, 12, 12)),
                patch.object(run_agent.time, "sleep"),
                patch.object(run_agent.subprocess, "Popen", side_effect=children) as launch,
            ):
                with self.assertRaises(KeyboardInterrupt):
                    run_agent.main()

            commands = [invocation.args[0] for invocation in launch.call_args_list]
            for command in commands:
                self.assertIn("--enable-rx-trigger", command)
                self.assertEqual(command[command.index("--rx-reroute-cooldown") + 1], "90")
                self.assertEqual(command[command.index("--detail-workers") + 1], "12")
            destinations = [Path(command[command.index("--out-dir") + 1]) for command in commands]
            self.assertEqual(destinations, [
                output / "instance-a-100", output / "instance-a-100/restart-01", output / "instance-b-200",
            ])
            self.assertTrue(all(path.is_dir() for path in destinations))
            children[2].terminate.assert_called_once_with()

    def test_wait_for_ops_agent_retries_until_204(self):
        ok_resp = Mock()
        ok_resp.__enter__ = Mock(return_value=ok_resp)
        ok_resp.__exit__ = Mock(return_value=False)
        ok_resp.status = 204
        http = Mock()
        http.open.side_effect = [OSError("starting"), ok_resp]
        with (
            patch.object(run_agent.time, "monotonic", side_effect=(0, 1, 2)),
            patch.object(run_agent.time, "sleep"),
        ):
            self.assertTrue(run_agent.wait_for_ops_agent(http, "http://ops-agent:8080", 10))
        self.assertEqual(http.open.call_count, 2)

    def test_open_api_fallback_discovers_running_session_when_ui_meta_fails(self):
        svc_resp = io.StringIO(json.dumps({
            "code": 0, "tsUs": 1796200000000000,
            "data": {"services": [{"serviceId": "TSV0001", "status": "running"}]},
        }))
        ev_resp = io.StringIO(json.dumps({
            "code": 0,
            "data": {"events": [{"tsUs": 1796200000123456, "payload": {"instanceId": "20261204-080100"}}]},
        }))
        http = Mock()
        http.open.side_effect = [OSError("ui down"), svc_resp, ev_resp, KeyboardInterrupt]
        child = Mock()
        child.poll.return_value = None
        environment = dict.fromkeys((
            "B03_UI_URL", "B03_SIM_URL", "B03_OPEN_TOKEN", "B03_LLM_URL", "B03_LLM_KEY", "B03_LLM_MODEL",
            "B03_CAPACITY_MODE", "B03_PRIORITY_POLICY", "B03_HEADROOM",
        ), "test")
        environment["B03_UI_URL"] = "http://host.containers.internal:10000"
        environment["B03_SIM_URL"] = "http://host.containers.internal:10100"
        environment["B03_ENABLE_OPEN_API_FALLBACK"] = "1"
        environment["B03_PARALLEL_SERVICE_DETAILS"] = "1"
        environment["B03_CONGESTION_RELIEF"] = "1"
        environment["B03_DETAIL_WORKERS"] = "6"
        environment["B03_DEFER_COOLDOWN"] = "90"
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            with (
                patch.dict(run_agent.os.environ, environment, clear=True),
                patch.object(run_agent.urllib.request, "build_opener", return_value=http),
                patch.object(run_agent.signal, "signal"),
                patch.object(run_agent, "Path", return_value=output),
                patch.object(run_agent.time, "monotonic", side_effect=(0, 0)),
                patch.object(run_agent.time, "sleep"),
                patch.object(run_agent.subprocess, "Popen", return_value=child) as launch,
            ):
                with self.assertRaises(KeyboardInterrupt):
                    run_agent.main()
            self.assertEqual(launch.call_count, 1)
            cmd = launch.call_args[0][0]
            self.assertEqual(cmd[cmd.index("--instance-id") + 1], "20261204-080100")
            self.assertEqual(cmd[cmd.index("--t0-ts-us") + 1], "1796200000123456")
            self.assertIn("--congestion-relief", cmd)
            self.assertEqual(cmd[cmd.index("--detail-workers") + 1], "6")
            self.assertEqual(cmd[cmd.index("--defer-cooldown") + 1], "90")
