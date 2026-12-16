"""Background prompt drafts stay reviewable across clients and service restarts."""

import json
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from server import generator
from server.app import StudioContext, make_handler
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin


class TestAsyncPromptJobs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = StudioDB(self.root / "studio.db", self.root / "assets")
        self.handler = make_handler(StudioContext(self.db, self.root))
        self.submit = "/api/prompts/draft-jobs"
        self.input = {"brief": " 傍晚的屋顶花园。\n三种景别。", "count": 2, "requestId": str(uuid.uuid4())}

    def request(self, method, path, body=None):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, method, path, body)
        return status, json.loads(raw)

    def test_async_completion_list_detail_and_selected_save(self):
        started, release = threading.Event(), threading.Event()
        drafts = [{"title": "远景", "prompt": "远景 屋顶花园"}, {"title": "近景", "prompt": "近景 花瓣"}]

        def response(*args, **kwargs):
            started.set()
            if not release.wait(3):
                raise RuntimeError("Test model stayed blocked until timeout")
            return {"text": json.dumps({"items": drafts}), "model": "test-text", "modelSource": "provider"}

        with mock.patch.object(generator, "call_local_chatgpt", side_effect=response) as bridge:
            try:
                status, submitted = self.request("POST", self.submit, self.input)
                self.assertEqual((status, submitted["status"], submitted["mode"]), (202, "queued", "prompt_drafts"))
                route = "/api/jobs/" + submitted["id"]
                self.assertTrue(started.wait(1))
                self.assertEqual(self.request("GET", route)[1]["status"], "running")
                self.assertEqual(self.request("POST", self.submit, self.input)[1]["id"], submitted["id"])
                self.assertEqual(self.request("POST", route + "/cancel", {})[0], 409)
                self.assertEqual(self.request("POST", route + "/save-drafts", {"items": []})[0], 409)
                self.assertEqual(self.request("GET", "/api/tasks/summary")[1]["byKind"]["text"]["running"], 1)
            finally:
                release.set()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    current = self.db.get_job(self.input["requestId"])
                    if current and current["status"] == "completed":
                        break
                    time.sleep(.01)
            bridge.assert_called_once()
        self.assertEqual(self.db.list_prompts()["total"], 0)
        self.handler = make_handler(StudioContext(StudioDB(self.db.db_path, self.db.assets_dir), self.root))
        complete = self.request("GET", route)[1]
        self.assertEqual((complete["params"]["drafts"], complete["textModel"]), (drafts, "test-text"))
        for path in ("/api/tasks?kind=text&status=completed", "/api/jobs", "/api/jobs?scope=tasks"):
            items = self.request("GET", path)[1]["items"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["params"]["count"], 2)
            self.assertNotIn("drafts", items[0]["params"])
        selected = {"items": [{"index": 1, "title": "改后", "prompt": "  改后的近景。\n"}]}
        status, saved = self.request("POST", route + "/save-drafts", selected)
        self.assertEqual((status, saved["savedIndexes"], saved["items"][0]["prompt"]), (201, [1], selected["items"][0]["prompt"]))
        self.assertEqual(self.request("POST", route + "/save-drafts", selected)[0], 200)
        self.assertEqual(self.db.list_prompts()["total"], 1)
        self.assertEqual(self.request("GET", route)[1]["params"]["savedIndexes"], [1])

    def test_partial_drafts_survive_restart_and_can_be_saved(self):
        drafts = [{"title": f"草稿{i}", "prompt": f"正文{i}"} for i in range(3)]
        with mock.patch.object(generator.DRAFT_WORKERS, "submit") as dispatch:
            _, job = self.request("POST", self.submit, {**self.input, "count": 8})
        worker, *args = dispatch.call_args.args
        # Simulate termination during the second request, after the first group reached storage.
        with mock.patch.object(generator, "call_local_chatgpt", side_effect=[
            {"text": json.dumps({"items": drafts})}, SystemExit(),
        ]), self.assertRaises(SystemExit):
            worker(*args)
        self.db.recover_interrupted_jobs()
        route = "/api/jobs/" + job["id"]
        _, job = self.request("GET", route)
        self.assertEqual((job["status"], job["params"]["completedCount"]), ("partial", 3))
        self.assertEqual(job["params"]["drafts"], drafts)
        status, result = self.request("POST", route + "/save-drafts", {"items":[dict(drafts[1], index=1)]})
        self.assertEqual((status, result["savedIndexes"]), (201, [1]))

    def test_concurrent_submit_dispatches_once_and_cancel_wins_before_claim(self):
        with mock.patch.object(generator.DRAFT_WORKERS, "submit") as dispatch:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: self.request("POST", self.submit, self.input), range(4)))
            self.assertTrue(all(code == 202 and job["id"] == self.input["requestId"] for code, job in results))
            dispatch.assert_called_once()
            self.assertEqual(self.request("POST", self.submit, {**self.input, "count": 3})[0], 409)
            route = "/api/jobs/" + self.input["requestId"]
            self.assertEqual(self.request("POST", route + "/cancel", {})[1]["status"], "cancelled")
            worker, *args = dispatch.call_args.args
            with mock.patch.object(generator, "call_local_chatgpt") as bridge:
                worker(*args)
                bridge.assert_not_called()
            self.assertEqual(self.request("GET", route)[1]["status"], "cancelled")

    def test_failed_jobs_and_invalid_submissions(self):
        with mock.patch.object(generator.DRAFT_WORKERS, "submit") as dispatch:
            for body in ({}, {**self.input, "count": True}, {**self.input, "brief": " "},
                         {**self.input, "requestId": "x"}, {**self.input, "other": 1}):
                self.assertEqual(self.request("POST", self.submit, body)[0], 400)
            with mock.patch.object(self.handler, "_check_local_origin", return_value=False):
                self.assertEqual(self.request("POST", self.submit, self.input)[0], 403)
            dispatch.assert_not_called()
            status, job = self.request("POST", self.submit, self.input)
            self.assertEqual(status, 202)
        worker, *args = dispatch.call_args.args
        with mock.patch.object(generator, "call_local_chatgpt", side_effect=generator.GenerationError("模型暂时不可用")):
            worker(*args)
        failed = self.request("GET", "/api/jobs/" + job["id"])[1]
        self.assertEqual((failed["status"], failed["error"]), ("failed", "模型暂时不可用"))
        self.assertNotIn("drafts", failed["params"])
        self.assertEqual(self.request("GET", "/api/tasks?kind=text&status=attention")[1]["total"], 1)
        self.assertEqual(self.request("POST", "/api/jobs/missing/save-drafts", {"items": []})[0], 404)
