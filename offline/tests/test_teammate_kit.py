import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch


KIT_ROOT = Path(__file__).resolve().parents[1] / "teammate-kit" / "ops"
SPEC = importlib.util.spec_from_file_location("ops_offline_model_runner", KIT_ROOT / "run_model.py")
MODEL_RUNNER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODEL_RUNNER)


class TestOpsOfflineKit(unittest.TestCase):
    def test_runtime_selection_covers_supported_platforms(self):
        cases = (
            ("Linux", "x86_64", "ubuntu-x64"),
            ("Linux", "aarch64", "ubuntu-arm64"),
            ("Darwin", "arm64", "macos-arm64"),
            ("Darwin", "x86_64", "macos-x64"),
            ("Windows", "AMD64", "windows-x64"),
            ("Windows", "ARM64", "windows-arm64"),
        )
        for system, machine, expected in cases:
            with self.subTest(system=system, machine=machine):
                with patch.object(MODEL_RUNNER.platform, "system", return_value=system):
                    with patch.object(MODEL_RUNNER.platform, "machine", return_value=machine):
                        self.assertEqual(MODEL_RUNNER.runtime_key(), expected)

    def test_case_matrix_records_both_runs_and_expected_hotspots(self):
        import json

        matrix = json.loads((KIT_ROOT / "badcase-matrix.json").read_text(encoding="utf-8"))
        self.assertEqual(matrix["sourceRuns"]["official"]["objectiveScore"], "53.375113/85")
        self.assertEqual(matrix["sourceRuns"]["local"]["objectiveScore"], "76.773744/100")
        service_ids = {case.get("serviceId") for case in matrix["officialBadcases"]}
        self.assertTrue({"TSV0010", "TSV0008", "TSV0014"}.issubset(service_ids))
        local_services = {
            case["serviceId"]: case for case in matrix["localLowScoringServices"]
        }
        self.assertEqual(local_services["TSV0016"]["submissions"], 0)
        self.assertEqual(local_services["TSV0014"]["submissions"], 0)
        self.assertEqual(local_services["TSV0010"]["submissions"], 5)


if __name__ == "__main__":
    unittest.main()
