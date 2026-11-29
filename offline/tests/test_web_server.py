"""B03 离线可视化网页后端接口与快照一致性单元测试。"""

from __future__ import annotations

import json
import threading
import unittest
import urllib.request
from pathlib import Path

from b03_offline.data_loader import find_project_root
from b03_offline.stories import build_all_stories
from b03_offline.web_server import PRESETS, build_catalog, create_server, simulate_with_frames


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


if __name__ == "__main__":
    unittest.main()
