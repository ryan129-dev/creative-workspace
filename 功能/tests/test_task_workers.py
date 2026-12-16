"""Exercise bounded concurrency and server shutdown without sending any model requests."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from server import app, generator
from server.db import StudioDB
from test_api_and_jobs import TINY_PNG, TINY_DATA_URL, UPLOADED_DATA_URL


class TaskWorkers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = StudioDB(self.root / "studio.db", self.root / "assets")
        self.ctx = app.StudioContext(self.db, self.root)
        self.release = threading.Event()
        self.calls = {"generate": [], "text": []}

        def hold(payload, **kwargs):
            self.calls[payload["action"]].append(threading.get_ident())
            if not self.release.wait(10):
                raise AssertionError("worker never released")
            if payload["action"] == "text" and not payload.get("references"):
                return {"model": "mock", "text": '{"items":[{"title":"草稿","prompt":"窗前"}]}'}
            return {"image": TINY_DATA_URL, "model": "mock", "text": "## 构图：居中"}

        self.bridge = self.enterContext(patch.object(generator, "call_local_chatgpt", side_effect=hold))
        self.addCleanup(generator.shutdown_workers, self.db)
        self.addCleanup(self.release.set)

    def describe(self, index):
        asset = self.db.save_bundle_asset(title=str(index), image_bytes=TINY_PNG, prompt="", mode="imported")
        return self.ctx.prompt_jobs.submit(asset["id"])

    def generate(self, index):
        return generator.submit_generation_job(self.db, {"prompt": f"图片{index}"})

    def wait_for(self, check):
        deadline = time.monotonic() + 5
        while not check():
            if time.monotonic() >= deadline:
                self.fail(f"timed out: {self.calls}")
            time.sleep(.01)

    def status(self, job):
        return self.db.get_job(job["id"])["status"]

    def test_fixed_worker_counts_reuse_and_cancel_before_claim(self):
        images = [self.generate(i) for i in range(15)]
        descriptions = [self.describe(i) for i in range(8)]
        self.wait_for(lambda: len(self.calls["generate"]) == 4 and len(self.calls["text"]) == 3)
        for jobs, limit in [(images, 4), (descriptions, 3)]:
            self.assertEqual([self.status(j) for j in jobs], ["running"] * limit + ["queued"] * (len(jobs) - limit))
            self.ctx.cancel_job(jobs[-1]["id"])
        self.release.set()
        self.wait_for(lambda: all(self.status(j) == "completed" for j in images[:-1] + descriptions[:-1]))
        self.assertEqual((self.status(images[-1]), self.status(descriptions[-1])), ("cancelled", "cancelled"))
        for kind, count, limit in [("generate", 14, 4), ("text", 7, 3)]:
            self.assertEqual(len(self.calls[kind]), count)
            self.assertEqual(len(set(self.calls[kind])), limit)

    def test_shutdown_cancels_all_waiting_jobs_before_joining(self):
        images = [self.generate(i) for i in range(8)]
        descriptions = [self.describe(i) for i in range(5)]
        drafts = [generator.submit_draft_job(self.db, "窗前", 1, None) for _ in range(5)]
        self.wait_for(lambda: self.bridge.call_count == 10)
        pending = images[4:] + descriptions[3:] + drafts[3:]
        with ThreadPoolExecutor(1) as closer:
            closing = closer.submit(generator.shutdown_workers, self.db)
            try:
                self.wait_for(lambda: all(self.status(j) == "cancelled" for j in pending))
                self.assertFalse(closing.done())
            finally:
                self.release.set()
            closing.result(timeout=5)
        self.assertEqual(self.bridge.call_count, 10)
        self.assertEqual(self.ctx.prompt_jobs.get_job(descriptions[-1]["id"])["status"], "cancelled")
        for job in images[:4] + descriptions[:3] + drafts[:3]:
            self.assertEqual(self.status(job), "completed")
        generator.shutdown_workers(self.db)
        self.assertEqual(self.generate(100)["status"], "failed")
        self.assertEqual(self.bridge.call_count, 10)

    def test_uncaught_worker_crash_updates_persisted_status_and_description_cache(self):
        with self.assertLogs("server.task_workers", "ERROR"):
            with patch.object(generator, "_execute_job", side_effect=RuntimeError("crash before claim")):
                job = self.generate(0)
                self.wait_for(lambda: self.db.get_job(job["id"])["error"])
                self.assertEqual(self.status(job), "failed")
            with patch.object(generator, "_describe_asset", side_effect=SystemExit):
                job = self.describe(1)
                self.wait_for(lambda: self.ctx.prompt_jobs.get_job(job["id"])["status"] == "unknown")
                self.assertEqual(self.status(job), "unknown")
        self.bridge.assert_not_called()

    def test_submit_failure_is_visible_and_retryable(self):
        with patch("server.task_workers.ThreadPoolExecutor.submit", side_effect=RuntimeError("no worker")):
            self.assertEqual(self.generate(0)["status"], "failed")
            with self.assertRaises(generator.GenerationError):
                self.describe(1)
            self.assertEqual(self.ctx.prompt_jobs.list_jobs()[0]["status"], "failed")
        self.bridge.assert_not_called()

    def test_queued_upload_is_loaded_only_after_claim(self):
        self.release.set()
        payload = {"prompt": "蓝衣", "references": [{"kind": "upload", "dataUrl": UPLOADED_DATA_URL}]}
        with patch.object(generator.IMAGE_WORKERS, "submit") as start:
            job = generator.submit_generation_job(self.db, payload)
        self.assertNotIn(UPLOADED_DATA_URL, str(start.call_args))
        execute, *args = start.call_args.args
        execute(*args)
        self.assertEqual(self.status(job), "completed")
        self.assertEqual(self.bridge.call_args.args[0]["references"], [UPLOADED_DATA_URL])
