import json
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from server import app, mix_intake, mix_polish, remix_requests, unified_mix
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin
from test_mix_intake_api import plan


class RemixRequestTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = StudioDB(root / "db", root / "assets")
        self.ctx = app.StudioContext(self.db, root)
        self.handler = app.make_handler(self.ctx)
        self.group = str(uuid.uuid4())
        self.body = {"requestId": str(uuid.uuid4()), "batch": True,
                     "options": {"mixGroupId": self.group, "count": 8}}
        self.route = "/api/portrait-remix/requests"
        self.path = self.route + "/" + self.body["requestId"]
        self.enterContext(patch.object(mix_intake, "polish_mix_plans", side_effect=lambda rows, _: (rows, [])))

    def request(self, method, path, data=None):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, method, path, data)
        return status, json.loads(raw)

    def wait(self, service):
        for _ in range(300):
            receipt = service.status(self.body["requestId"])
            if receipt["status"] in ("failed", "completed") and service.worker is None:
                return receipt
            time.sleep(.01)
        self.fail("worker never returned a final receipt")

    def test_post_disconnect_parallel_resubmissions_and_fresh_get_reuse_all_eight(self):
        started, release = threading.Event(), threading.Event()

        def slow_model(*_):
            started.set()
            assert release.wait(5)
            return {"items": [plan("窗口 " + str(i)) for i in range(8)]}

        self.assertEqual(self.request("GET", self.path)[0], 404)
        with patch.object(mix_intake, "create_portrait_batch", side_effect=slow_model) as calls:
            status, first = self.request("POST", self.route, self.body)
            self.assertEqual((status, first["status"]), (202, "queued"))
            self.assertTrue(started.wait(2))
            try:
                with ThreadPoolExecutor(max_workers=3) as pool:
                    results = list(pool.map(lambda _: self.request("POST", self.route, self.body), range(5)))
                self.assertTrue(all(item[0] == 202 for item in results))
                self.assertEqual(self.request("GET", self.path)[1]["status"], "running")
                self.assertEqual(self.request("GET", "/api/health")[1]["jobsActive"], 1)
                self.assertEqual(self.request("POST", self.route, {**self.body, "batch": False})[0], 409)
            finally:
                release.set()
            done = self.wait(self.ctx.remix_requests)
            self.assertEqual((done["status"], done["result"]["intake"]["added"]), ("completed", 8))
            self.assertEqual(self.request("GET", self.path)[1], done)
            self.assertEqual(self.request("POST", self.route, self.body)[1], done)
            self.assertEqual(calls.call_count, 1)
        with self.db._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM mix_prompt_versions").fetchone()[0], 8)

    def refinement_body(self):
        records = [{"mode": "text2img", "id": "local:" + name, "title": name,
                    "parts": {k: label + name for k, label in unified_mix.DIMENSIONS.items()}}
                   for name in ("温室", "花园")]
        preview = unified_mix.preview(self.db, {"profile": "portrait", "axes": list(unified_mix.DIMENSIONS),
                                                "records": {}, "local": records, "count": 1})
        return {"requestId": self.body["requestId"], "groupId": preview["groupId"], "plan": preview["plans"][0]}

    def test_retired_refine_routes_cannot_enqueue_or_call_a_model(self):
        body = self.refinement_body()
        self.assertNotIn("creativeAxes", body["plan"])
        self.assertNotIn("corpus", body["plan"])
        old = {**body, "plan": {**body["plan"], "creativeAxes": ["outfit", "scene", "pose"]}}
        with patch.object(self.ctx.remix_requests, "submit_refinement") as submit, \
             patch.object(unified_mix, "refine") as refine, patch("server.generator.call_local_chatgpt") as model:
            for draft in (body, old):
                for route in ("/api/mix/refine", "/api/mix/refine/requests"):
                    with self.subTest(route=route, old=draft is old):
                        self.assertEqual(self.request("POST", route, draft)[0], 410)
            submit.assert_not_called()
            refine.assert_not_called()
            model.assert_not_called()
        self.assertEqual(self.request("GET", self.path)[0], 404)
        self.assertEqual(self.db.list_jobs(), [])
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_legacy_refinement_receipt_is_readable_and_idempotent(self):
        body = self.refinement_body()
        service = self.ctx.remix_requests
        started, release = threading.Event(), threading.Event()

        def slow_model(payload, **kwargs):
            started.set()
            assert release.wait(5)
            data = json.loads(payload["prompt"])
            self.assertEqual(payload["instructions"], mix_polish.MIX_CREATION_INSTRUCTIONS)
            self.assertEqual(payload["references"], [])
            self.assertEqual(data["creativeAxes"], ["outfit", "pose", "expression", "scene", "composition"])
            self.assertEqual(set(data["keep"]), {"person", "body", "light", "camera", "texture"})
            self.assertEqual(data["rows"], [{"index": 0, "prompt": body["plan"]["prompt"]}])
            reply = {"items": [{"index": 0, "summary": "温室里弯腰看花",
                                "changes": {"scene": "温室里的花圃。", "pose": "俯身拨开叶片。"}}]}
            return {"text": json.dumps(reply), "model": "test-text"}

        with patch("server.generator.call_local_chatgpt", side_effect=slow_model) as model:
            # Exercise the existing worker without using the retired HTTP submission endpoint.
            self.assertEqual(service.submit_refinement(body)["status"], "queued")
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(self.request("GET", "/api/health")[1]["jobsActive"], 1)
                self.assertEqual(self.request("GET", self.path)[1]["status"], "running")
                self.assertEqual(self.db.get_job(body["requestId"])["status"], "running")
                self.assertEqual(self.db.list_prompts()["total"], 0)
            finally:
                release.set()
            done = self.wait(self.ctx.remix_requests)
            self.assertEqual(done["status"], "completed", done.get("error"))
            self.assertEqual(self.request("GET", self.path)[1], done)
            self.assertEqual(self.request("POST", "/api/mix/refine/requests", body)[0], 410)
            self.assertEqual(service.submit_refinement(body), done)
            model.assert_called_once()
        result = done["result"]
        self.assertNotEqual(result["prompt"], body["plan"]["prompt"])
        self.assertIn("## 姿态：俯身拨开叶片。", result["prompt"])
        self.assertIn("## 场景：温室里的花圃。", result["prompt"])
        for before, after in zip(body["plan"]["dimensions"], result["dimensions"], strict=True):
            self.assertEqual({**after, "text": before["text"]}, before)
            if before["key"] not in ("scene", "pose"):
                self.assertEqual(before["text"], after["text"])
        queue = self.db.list_prompts()
        self.assertEqual(queue["total"], 1)
        self.assertEqual(queue["items"][0]["id"], result["promptId"])
        self.assertEqual(queue["items"][0]["prompt"], result["prompt"])
        job = self.db.get_job(body["requestId"])
        self.assertTrue(job["title"].startswith("混搭创作 · "))
        self.assertEqual((job["status"], job["params"]["textModel"]), ("completed", "test-text"))
        tasks = self.request("GET", "/api/tasks?kind=text")[1]["items"]
        self.assertEqual([(t["id"], t["mode"]) for t in tasks], [(body["requestId"], "mix_refine")])

    def test_legacy_refinement_checks_first_locally_and_retries_a_copy(self):
        first, second = self.refinement_body(), self.refinement_body()
        second["requestId"] = str(uuid.uuid4())
        first_garment, second_garment = "灰紫不对称风衣", "黑丝绒短斗篷"
        def reply(value):
            return {"items": [{"index": 0, "summary": value, "changes": {"outfit": value}}]}, {}
        with patch.object(mix_polish, "_model_response", side_effect=[
                reply(first_garment), reply(first_garment), reply(second_garment)]) as model:
            for body in (first, second):
                self.assertEqual(self.ctx.remix_requests.submit_refinement(body)["status"], "queued")
            self.assertEqual(self.wait(self.ctx.remix_requests)["status"], "completed")
            done = self.ctx.remix_requests.status(second["requestId"])
            self.assertEqual(done["status"], "completed", done)
            self.assertEqual(model.call_count, 3)
            for call in model.call_args_list:
                self.assertNotIn("recent", call.args[0])
                self.assertNotIn(first_garment, str(call.args[0]))
            self.assertIn("retry", model.call_args_list[2].args[0])
            self.assertIn(second_garment, done["result"]["prompt"])
            self.assertEqual(self.db.list_prompts()["total"], 2)

    def test_legacy_refinement_does_not_add_unchanged_preview(self):
        body = self.refinement_body()
        old = next(d["text"] for d in body["plan"]["dimensions"] if d["key"] == "pose")
        def response(changes):
            return {"items": [{"index": 0, "summary": "原文", "changes": changes}]}, {"textModel": "test-text"}
        with patch.object(mix_polish, "_model_response", side_effect=[
            response({}), response({"pose": "  " + old + "。\u200b"})
        ]) as model:
            self.assertEqual(self.ctx.remix_requests.submit_refinement(body)["status"], "queued")
            done = self.wait(self.ctx.remix_requests)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(done["status"], "failed")
        self.assertIn("原词相同", done["error"])
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_failed_legacy_refinement_appears_in_tasks_without_pending_prompt(self):
        body = self.refinement_body()
        with patch.object(unified_mix, "refine", side_effect=mix_intake.GenerationError("模型暂不可用", status=502)):
            self.assertEqual(self.ctx.remix_requests.submit_refinement(body)["status"], "queued")
            done = self.wait(self.ctx.remix_requests)
        self.assertEqual(done["status"], "failed")
        job = self.db.get_job(body["requestId"])
        self.assertEqual((job["status"], job["error"]), ("failed", "模型暂不可用"))
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_resume_committed_intake_uses_same_versions_without_model_or_duplicates(self):
        plans = [plan("窗边"), plan("门口")]
        for item in plans:
            item.update(versionId=str(uuid.uuid4()), title=item["summary"])
        prepared = {"items": plans, "mixGroupId": self.group}
        payload = {"options": self.body["options"], "batch": True}
        with self.db._connect() as conn:
            conn.execute("""INSERT INTO remix_requests(id,status,fingerprint,payload,result,updated_at)
                            VALUES(?,'saving','fingerprint',?,?,unixepoch())""",
                         (self.body["requestId"], json.dumps(payload), json.dumps(prepared)))
        mix_intake.finish_mix_intake(self.db, prepared, "assets", True)
        recovered = remix_requests.RemixRequests(self.db)
        with patch.object(remix_requests, "generate_and_store_mix") as model:
            recovered.resume()
            done = self.wait(recovered)
            model.assert_not_called()
        self.assertEqual(done["status"], "completed")
        self.assertEqual(len(done["result"]["intake"]["items"]), 2)
        with self.db._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM prompts").fetchone()[0], 2)

    def test_invalid_request_and_provider_failure_stay_visible_on_replay(self):
        self.assertEqual(self.request("POST", self.route, {"batch": True})[0], 400)
        exc = mix_intake.GenerationError("所选来源不足", status=409)
        with patch.object(mix_intake, "create_portrait_batch", side_effect=exc) as calls:
            self.request("POST", self.route, self.body)
            final = self.wait(self.ctx.remix_requests)
            self.assertEqual((final["status"], final["errorStatus"]), ("failed", 409))
            self.assertEqual(self.request("POST", self.route, self.body)[1], final)
            self.assertEqual(calls.call_count, 1)
