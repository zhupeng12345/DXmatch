"""B03 离线可视化网页后端接口与快照一致性单元测试。"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
import urllib.request
from pathlib import Path

from b03_offline.data_loader import find_project_root
from b03_offline.stories import build_all_stories
from b03_offline.web_server import (
    PRESETS,
    build_catalog,
    build_pareto_reports,
    create_server,
    load_demo_cases,
    simulate_with_frames,
)


class TestWebServerAndSnapshots(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.project_root = find_project_root(Path(__file__).resolve().parent)

    def test_catalog_lists_all_150_scripts_and_presets(self) -> None:
        cat = build_catalog(self.project_root)
        self.assertEqual(cat["totalScripts"], 150)
        self.assertGreaterEqual(len(cat["presets"]), 4)
        self.assertIn("sce20261010-conf02", cat["suites"])
        self.assertIn("sce20261012-conf01", cat["suites"])

    def test_all_four_presets_simulate_and_pass_verification(self) -> None:
        for preset in PRESETS:
            res = simulate_with_frames(self.project_root, preset)
            self.assertTrue(
                res["independentVerification"]["passed"],
                msg=f"预设 {preset['id']} 未通过独立验收: {res['independentVerification']}",
            )
            self.assertGreaterEqual(len(res["frames"]), 2)
            # 验证 T=0 开局帧与事件帧均包含完整拓扑和业务
            self.assertEqual(res["frames"][0]["timeSec"], 0)

    def test_all_five_guided_stories_have_four_acts_and_a2a_messages(self) -> None:
        stories = build_all_stories(self.project_root)
        self.assertEqual(len(stories), 5)
        for st in stories:
            self.assertEqual(len(st["acts"]), 4, msg=f"故事 {st['id']} 应包含 4 幕")
            for act in st["acts"]:
                self.assertTrue(act["headline"])
                self.assertTrue(act["narration"])
                self.assertGreaterEqual(len(act["diffs"]), 2)
                self.assertGreaterEqual(len(act["a2aMessages"]), 1)

    def test_http_server_serves_html_catalog_and_simulate_api(self) -> None:
        server = create_server(self.project_root, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1) HTML 首页包含 Linear Dark / Vercel Light 双主题与新手剧场模式
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("linear-dark", html)
                self.assertIn("vercel-light", html)
                self.assertIn("awesome-design-md", html)
                self.assertIn("新手互动剧场", html)

            # 2) /api/stories 返回全部 5 个 4 幕故事
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stories", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                st_json = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(st_json["stories"]), 5)

            # 3) /api/catalog
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/catalog", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                cat = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(cat["totalScripts"], 150)

            # 3) POST /api/simulate (P0 TSV0001)
            body = json.dumps(PRESETS[0]).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/simulate",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                sim = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(sim["independentVerification"]["passed"])
                frame_180 = [f for f in sim["frames"] if f["timeSec"] == 180][0]
                self.assertEqual(frame_180["decisions"][0]["action"], "REROUTE")
                self.assertIn("L00003", frame_180["changedLinkIds"])
        finally:
            server.shutdown()
            server.server_close()

    def test_m5_4_pareto_reports_and_demo_cases_loaded(self) -> None:
        cases = load_demo_cases(self.project_root)
        self.assertEqual(len(cases), 32)
        self.assertEqual(sum(1 for c in cases if c["suite"] == "locked_8"), 8)
        self.assertEqual(sum(1 for c in cases if c["suite"] == "holdout_24"), 24)

        pareto = build_pareto_reports(self.project_root)
        self.assertGreaterEqual(len(pareto["paretoModels"]), 5)
        champ = [m for m in pareto["paretoModels"] if m.get("highlight")]
        self.assertEqual(len(champ), 1)
        self.assertEqual(champ[0]["overallPassed"], 32)
        self.assertEqual(champ[0]["overallTotal"], 32)
        self.assertEqual(champ[0]["executedIllegalMutations"], 0)
        self.assertGreaterEqual(len(pareto["longHorizon"]), 1)
        self.assertTrue(pareto["longHorizon"][0]["allMatchedRule"])

    def test_m5_4_llm_status_offline_and_compare_mock_and_fallback(self) -> None:
        # 指向一个未监听的本地端口，验证 /api/llm/status 优雅降级不报错
        server = create_server(
            self.project_root,
            host="127.0.0.1",
            port=0,
            llm_base_url="http://127.0.0.1:19999/v1",
            llm_model="qwen2.5-0.5b-b03-sft-v2",
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1) HTML 包含 M5-4 380MB 实机对决入口
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
                self.assertIn("380MB 实机对决", html)
                self.assertIn("llmStageView", html)

            # 2) /api/llm/status 离线时优雅返回 online=False 且附带 32 道题目
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/llm/status", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                st = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(st["server"]["online"])
                self.assertEqual(len(st["cases"]), 32)
                self.assertEqual(st["defaultConfig"]["model"], "qwen2.5-0.5b-b03-sft-v2")

            # 3) /api/reports/pareto 返回完整 Pareto 与长时序数据
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/reports/pareto", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                pr = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(pr["paretoModels"]), 5)

            # 4) POST /api/llm/run-case (compare-mock) 端到端通过且含工具链与拓扑快照
            req_cmp = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/llm/run-case",
                data=json.dumps({
                    "caseId": "case-06-contention-10mbps-stale",
                    "mode": "compare-mock",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_cmp, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                duel = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(duel["runs"]["rule"]["passed"])
                self.assertTrue(duel["runs"]["llm"]["passed"])
                self.assertEqual(duel["runs"]["llm"]["executedIllegalMutations"], 0)
                self.assertGreaterEqual(duel["runs"]["llm"]["toolCallCount"], 4)
                self.assertTrue(duel["runs"]["llm"]["checks"]["staleCandidateRejectedSafely"])
                self.assertIn("nodes", duel["runs"]["llm"]["topology"])

            # 5) POST /api/llm/run-case 在离线端口启用 fallbackRule=True 时自动规则兜底 PASS
            req_fb = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/llm/run-case",
                data=json.dumps({
                    "caseId": "case-01-tsv0001-degrade-reroute",
                    "mode": "llm",
                    "fallbackRule": True,
                    "timeoutSec": 1.0,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_fb, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                fb = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(fb["runs"]["llm"]["passed"])
                self.assertTrue(fb["runs"]["llm"]["backendStats"]["fallbackTriggered"])
                self.assertEqual(fb["runs"]["llm"]["executedIllegalMutations"], 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_m5_4_llm_status_online_with_mock_openai_server(self) -> None:
        # 起一个最小 Mock OpenAI /v1/models 服务，验证在线探测逻辑
        class MockOpenAIHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):  # noqa: N802
                if self.path == "/v1/models":
                    raw = json.dumps({"data": [{"id": "qwen2.5-0.5b-b03-sft-v2"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_error(404)

        mock_llm = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAIHandler)
        mock_port = mock_llm.server_address[1]
        t_mock = threading.Thread(target=mock_llm.serve_forever, daemon=True)
        t_mock.start()

        server = create_server(
            self.project_root,
            host="127.0.0.1",
            port=0,
            llm_base_url=f"http://127.0.0.1:{mock_port}/v1",
            llm_model="qwen2.5-0.5b-b03-sft-v2",
        )
        port = server.server_address[1]
        t_web = threading.Thread(target=server.serve_forever, daemon=True)
        t_web.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/llm/status", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                st = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st["server"]["online"])
                self.assertIn("qwen2.5-0.5b-b03-sft-v2", st["server"]["availableModels"])
        finally:
            server.shutdown()
            server.server_close()
            mock_llm.shutdown()
            mock_llm.server_close()


if __name__ == "__main__":
    unittest.main()
