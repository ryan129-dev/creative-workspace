"""Cross-route checks for startup, queue revisions, counters and retired features."""

import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from server import app, generator
from server.db import StudioDB
from server.workspace_lock import WorkspaceBusyError
from test_api_and_jobs import FakeHandlerMixin, TINY_PNG, TINY_DATA_URL


class WorkspaceConsistency(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "data"
        self.db = StudioDB(self.data / "studio.db", self.root / "资产/工作台生成", workspace_root=self.root)
        self.ctx = app.StudioContext(self.db, self.root)
        self.handler = app.make_handler(self.ctx)

    def request(self, method, path, payload=None):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, method, path, payload)
        return status, json.loads(raw)

    @patch.object(generator, "_start_generation_job")
    def test_single_actions_require_current_revision_and_respect_active_job(self, start):
        item = self.db.create_prompt("测试", "红花")
        url = "/api/prompts/" + item["id"]
        old = {"updatedAt": item["updatedAt"]}
        status, changed = self.request("PATCH", url, {**old, "prompt": "蓝天"})
        self.assertEqual(status, 200)
        for method, path, args in [
            ("PATCH", url, {"prompt": "白云"}),
            ("POST", url + "/generate", {"requestId": str(uuid.uuid4())}),
            ("DELETE", url, {}),
        ]:
            with self.subTest(method=method):
                self.assertEqual(self.request(method, path, args)[0], 400)
                self.assertEqual(self.request(method, path, {**old, **args})[0], 409)
        start.assert_not_called()
        self.assertEqual(self.db.get_prompt(item["id"])["prompt"], "蓝天")
        revision = {"updatedAt": changed["updatedAt"]}
        status, task = self.request("POST", url + "/generate", revision)
        self.assertEqual(status, 202)
        self.assertEqual(self.request("DELETE", url, revision)[0], 409)
        self.ctx.cancel_job(task["id"])
        self.assertEqual(self.request("DELETE", url, revision)[0], 200)
        self.assertEqual(self.request("DELETE", url, revision)[0], 404)

    def test_changed_retry_target_invalidates_open_page_even_if_text_matches(self):
        item = self.db.create_prompt("待拍", "夜晚")
        job = self.db.create_job(mode="text2img", title="同词", prompt="夜晚")
        self.db.update_job(job["id"], status="failed", error="模拟中断")
        current = self.db.get_prompt(item["id"])
        self.assertEqual(current["sourceJobId"], job["id"])
        self.assertNotEqual(current["updatedAt"], item["updatedAt"])
        url = "/api/prompts/" + item["id"]
        self.assertEqual(self.request("DELETE", url, {"updatedAt": item["updatedAt"]})[0], 409)

    def test_upload_failure_returns_a_retryable_error_and_no_ghost_record(self):
        with patch("server.db.atomic_write_bytes", side_effect=PermissionError()), self.assertLogs(app.LOGGER):
            status, error = self.request("POST", "/api/assets/upload", {"dataUrl": TINY_DATA_URL})
        self.assertEqual(status, 503)
        self.assertIn("上传未完成", error["error"])
        with self.db._connect() as conn:
            for table in ("assets", "asset_writes"):
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)

    @patch.object(app.StudioContext, "probe_models")
    def test_second_port_cannot_recover_live_jobs_or_remix(self, probe):
        def start():
            return app.create_server(port=0, data_root=self.data, workspace_root=self.root)
        server, first = start()
        with server:
            jobs = [first.db.create_job(mode="text2img", title="A", prompt="B", status=s)
                    for s in ("queued", "running")]
            with first.db._connect() as conn:
                conn.execute("INSERT INTO remix_requests(id,fingerprint,status,updated_at) VALUES('mix','fp','running',1)")
            with self.assertRaises(WorkspaceBusyError):
                start()
            for job in jobs:
                self.assertEqual(first.db.get_job(job["id"])["status"], job["status"])
            with first.db._connect() as conn:
                self.assertEqual(conn.execute("SELECT status FROM remix_requests").fetchone()[0], "running")
                conn.execute("DELETE FROM remix_requests")
        reopened, second = start()
        with reopened:
            self.assertEqual([second.db.get_job(j["id"])["status"] for j in jobs], ["cancelled", "unknown"])

    @patch.object(app.StudioContext, "probe_models")
    def test_failed_initialization_releases_ownership(self, probe):
        settings = dict(port=0, data_root=self.data, workspace_root=self.root)
        with patch.object(app, "StudioDB", side_effect=RuntimeError("initialization failed")):
            with self.assertRaises(RuntimeError):
                app.create_server(**settings)
        server, _ = app.create_server(**settings)
        server.server_close()

    def test_health_counts_all_jobs_and_unregistered_remix_only_once(self):
        jobs = [self.db.create_job(mode="text2img", title="排队", prompt=str(i)) for i in range(35)]
        self.assertEqual(self.request("GET", "/api/health")[1]["jobsActive"], 35)
        with self.db._connect() as conn:
            conn.executemany("INSERT INTO remix_requests(id,fingerprint,status,updated_at) VALUES(?,?,?,1)",
                             [(jobs[0]["id"], "fp", "running"), ("mix", "fp2", "saving")])
        self.assertEqual(self.request("GET", "/api/health")[1]["jobsActive"], 36)

    def test_description_also_present_in_memory_counts_once(self):
        asset = self.db.save_bundle_asset(title="A", image_bytes=TINY_PNG, prompt="", mode="imported")
        with patch.object(generator.DESCRIPTION_WORKERS, "submit"):
            self.ctx.prompt_jobs.submit(asset["id"])
        self.assertEqual(self.request("GET", "/api/health")[1]["jobsActive"], 1)
        self.assertEqual(self.request("GET", "/api/tasks/summary")[1]["counts"]["queued"], 1)

    @patch.object(generator, "_start_generation_job")
    def test_missing_style_library_leaves_base_recipes_usable(self, start):
        payload = {"inputMode": "text-to-image", "recipe": "basic-image", "prompt": "花", "references": []}
        with patch.object(app, "STYLE_ARCHIVES_DIR", self.root / "missing"), self.assertLogs(app.LOGGER, level="ERROR"):
            self.assertEqual(self.request("GET", "/api/builtin-prompts")[0], 200)
            self.assertEqual(self.request("POST", "/api/jobs", payload)[0], 202)
        start.assert_called_once()

    def test_removed_publish_and_panel_are_unreachable(self):
        for method, path, payload in [("GET", "/portrait-batch.js", None),
                                      ("GET", "/api/social-publish", None),
                                      ("POST", "/api/social-publish", {})]:
            with self.subTest(method=method, path=path):
                self.assertEqual(FakeHandlerMixin.invoke(self.handler, method, path, payload)[0], 404)
        self.assertFalse((self.data / "social-publish.sqlite3").exists())
