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
            destinations = [Path(command[command.index("--out-dir") + 1]) for command in commands]
            self.assertEqual(destinations, [
                output / "instance-a-100", output / "instance-a-100/restart-01", output / "instance-b-200",
            ])
            self.assertTrue(all(path.is_dir() for path in destinations))
            children[2].terminate.assert_called_once_with()
