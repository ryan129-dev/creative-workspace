"""Verify the retired creation API and compatibility with previously registered jobs."""
import json
import sqlite3
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from server import app, remix_requests
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin, TINY_PNG


class CreationRequestTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = StudioDB(root / "studio.db", root / "assets", workspace_root=root)
        self.ctx = app.StudioContext(self.db, root)
        self.handler = app.make_handler(self.ctx)
        self.service = self.ctx.remix_requests
        self.route = "/api/create/requests"
        self.rid = str(uuid.uuid4())
        self.path = f"{self.route}/{self.rid}"
        self.options = {"source": "liked", "style": "ccd", "level": "free", "count": 3, "idea": ""}
        self.body = {"requestId": self.rid, **self.options}
        self.items = [{"title": name, "prompt": f"## 场景：{name}\n## 画面质感：CCD 直闪写真"}
                      for name in ("转梯", "码头", "卡座")]
        self.result = {"items": self.items, "warnings": [], "sourceCount": 6,
                       "models": [{"textModel": "test-writer", "textProfile": "test", "textModelSource": "reported"}]}
        bridge = self.enterContext(patch("server.generator.call_local_chatgpt", side_effect=AssertionError))
        self.addCleanup(bridge.assert_not_called)

    def historical_request(self, body=None, *, status="saving", resume=True):
        # Simulate a persisted receipt from an older installation, never a new submission.
        options = dict(body or self.body)
        key = options.pop("requestId")
        self.db.create_job(job_id=key, mode="portrait_create", prompt="", title="历史创作",
                           params={**options, "savedPromptIds": []},
                           status="running" if status == "saving" else status)
        with self.db._connect() as conn:
            conn.execute("""INSERT INTO remix_requests(id,fingerprint,status,payload,result,updated_at)
                            VALUES(?,?,?,?,?,unixepoch())""",
                         (key, "historic", status, json.dumps({"operation":"create","options":options}),
                          json.dumps(self.result) if status == "saving" else None))
        if resume:
            self.service.resume()

    def request(self, method, path, body=None):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, method, path, body)
        return status, json.loads(raw)

    def wait(self, worker=None):
        service = worker or self.ctx.remix_requests
        for _ in range(300):
            status, receipt = self.request("GET", self.path)
            self.assertEqual(status, 200)
            if receipt["status"] in ("completed", "failed") and service.worker is None:
                return receipt
            time.sleep(.01)
        self.fail("request did not finish")

    def test_retired_entry_keeps_history_but_cannot_start_work(self):
        self.assertEqual(self.request("GET", "/api/create/latest"), (200, {}))
        self.assertEqual(self.request("GET", self.route), (200, {"items": []}))
        self.assertEqual(self.request("GET", self.path)[0], 404)
        for suffix in ("", "?styleOnly=1"):
            self.assertEqual(self.request("GET", "/api/create/sources" + suffix)[0], 410)
        self.assertEqual(self.request("POST", self.route, self.body)[0], 410)
        self.assertEqual(self.db.list_jobs(), [])
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_unfinished_legacy_task_does_not_restart_generation(self):
        self.historical_request(status="running")
        self.assertEqual(self.wait()["status"], "failed")
        self.assertEqual(self.db.get_job(self.rid)["status"], "failed")
        self.assertEqual(self.db.list_prompts()["total"], 0)
        self.assertEqual(self.db.active_job_count(), 0)

    def test_checkpoint_preserves_ordinary_queue_rows_and_historical_receipt(self):
        self.historical_request()
        done = self.wait()
        self.assertEqual(done["status"], "completed", done)
        self.assertEqual(self.request("GET", "/api/create/latest")[1], done)
        result = done["result"]
        self.assertEqual((result["count"], result["sourceCount"], len(result["items"])), (3, 6, 3))
        ids = [item["promptId"] for item in result["items"]]
        for expected, pid in zip(self.items, ids, strict=True):
            saved = self.db.get_prompt(pid)
            self.assertEqual(saved["source"], "CCD 直闪创作")
            self.assertEqual(saved["prompt"], expected["prompt"])
        self.assertEqual(self.request("GET", "/api/tasks?kind=image")[1]["total"], 0)
        task, = self.request("GET", "/api/tasks?kind=text&status=completed")[1]["items"]
        self.assertEqual((task["id"], task["mode"], task["textModel"]), (self.rid, "portrait_create", "test-writer"))
        self.assertEqual(task["params"]["savedPromptIds"], ids)
        self.assertEqual(self.request("GET", "/api/jobs?scope=tasks")[1]["items"][0]["id"], self.rid)
        with self.db._connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM mix_prompt_versions").fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT payload FROM remix_requests WHERE id=?", (self.rid,)).fetchone()[0])
        self.db.delete_prompt(ids[0])
        with self.db._connect() as conn:
            conn.execute("UPDATE remix_requests SET updated_at=unixepoch()-864000")
        self.service._process_ready()
        self.assertEqual(self.request("GET", self.path)[1], done)
        self.assertEqual(self.request("GET", "/api/portrait-remix/requests/" + self.rid)[0], 404)
        self.assertEqual(self.db.list_prompts()["total"], 2)

    def test_batch_list_keeps_active_and_linked_older_receipts_separate_from_mix(self):
        service = self.ctx.remix_requests
        with patch.object(service, "_wake"):
            self.historical_request(status="queued", resume=False)
            older = str(uuid.uuid4())
            self.historical_request({**self.body, "requestId": older}, status="queued", resume=False)
            for _ in range(9):
                self.historical_request({**self.body, "requestId": str(uuid.uuid4())}, status="queued", resume=False)
            service._enqueue(str(uuid.uuid4()), {"operation": "refine"}, task_title="混搭任务")
        with self.db._connect() as conn:
            conn.execute("""UPDATE remix_requests SET status='failed', error='未完成'
                WHERE id<>? AND id IN (SELECT id FROM jobs WHERE mode='portrait_create')""", (self.rid,))
        items = self.request("GET", self.route)[1]["items"]
        self.assertEqual([b["status"] for b in items], ["failed"] * 8 + ["queued"])
        self.assertEqual(items[-1]["requestId"], self.rid)
        linked = self.request("GET", self.route + "?id=" + older)[1]["items"]
        self.assertEqual(len(linked), 10)
        self.assertEqual(linked[-2]["requestId"], older)

    def test_skip_existing_prompt_and_surface_readable_failure_for_all_duplicates(self):
        prior = self.db.create_prompt("原稿", self.items[0]["prompt"])
        self.historical_request(self.body)
        receipt = self.wait()
        self.assertEqual(len(receipt["result"]["items"]), 2)
        self.assertTrue(receipt["result"]["warnings"])
        self.assertEqual(self.db.get_prompt(prior["id"]), prior)
        self.rid = str(uuid.uuid4())
        self.path = self.route + "/" + self.rid
        self.historical_request({**self.body, "requestId": self.rid})
        failed = self.wait()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("重复", failed["error"])
        self.assertEqual(self.db.get_job(self.rid)["params"]["textModel"], "test-writer")
        self.assertEqual(self.db.list_prompts()["total"], 3)

    def test_profile_only_and_zero_results_are_visible_without_inventing_a_model_id(self):
        self.result = {**self.result, "items": [], "models": [{"textProfile": "test"}]}
        self.historical_request(self.body)
        failed = self.wait()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("没有可用", failed["error"])
        task, = self.request("GET", "/api/tasks?kind=text")[1]["items"]
        self.assertNotIn("textModel", task)
        self.assertEqual(task["textProfile"], "test")
        self.assertEqual(task["params"]["models"], [{"textProfile": "test"}])
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_resume_after_atomic_save_interruption_uses_checkpoint_only(self):
        # Simulate a restart after the writing request, with an interrupted second INSERT.
        service = self.ctx.remix_requests
        self.historical_request(resume=False)
        added = self.db._add_library_prompt
        def interrupt(conn, title, prompt, source):
            if title == "码头":
                raise sqlite3.OperationalError("interrupted")
            return added(conn, title, prompt, source)
        with patch.object(self.db, "_add_library_prompt", side_effect=interrupt):
            with self.assertRaises(sqlite3.OperationalError):
                service._process_ready()
        self.assertEqual(self.db.list_prompts()["total"], 0)
        self.assertEqual(self.request("GET", self.path)[1]["status"], "running")
        self.db.recover_interrupted_jobs()
        recovered = remix_requests.RemixRequests(self.db)
        recovered.resume()
        self.assertEqual(self.wait(recovered)["status"], "completed")
        self.assertEqual(self.db.list_prompts()["total"], 3)

    def test_creative_notes_stay_in_receipt_only(self):
        self.items[0].update(concept="侧拍勾出衣摆的折线。", castKey="C")
        self.historical_request({**self.body, "castKey":"C"})
        item = self.wait()["result"]["items"][0]
        self.assertEqual((item["concept"], item["castKey"]), ("侧拍勾出衣摆的折线。","C"))
        self.assertEqual(item["title"], "自由 01 · 转梯")
        self.assertEqual(self.db.get_prompt(item["promptId"])["prompt"], self.items[0]["prompt"])

    def test_look_numbers_follow_saved_prompts_after_deduplication(self):
        self.db.create_prompt("原稿", self.items[0]["prompt"])
        for item in self.items:
            item["concept"] = "构想" + item["title"]
        self.historical_request({**self.body, "level": "bold"})
        items = self.wait()["result"]["items"]
        self.assertEqual([item["title"] for item in items], ["大胆 01 · 码头", "大胆 02 · 卡座"])
        for item, original in zip(items, self.items[1:], strict=True):
            saved = self.db.get_prompt(item["promptId"])
            self.assertEqual(saved["title"], item["title"])
            self.assertEqual(saved["prompt"], original["prompt"])

    def test_saved_model_identity_is_a_receipt_label_only(self):
        model = "text-v2-" + "a" * 64
        self.items[0].update(modelId=model, modelTitle="银发模特", concept="街上转身")
        self.historical_request({**self.body, "modelIds": [model]})
        item = self.wait()["result"]["items"][0]
        self.assertEqual(item["modelId"], model)
        self.assertEqual(item["modelTitle"], "银发模特")
        self.assertEqual(self.db.get_prompt(item["promptId"])["prompt"], self.items[0]["prompt"])
        self.assertNotIn("modelId", self.request("GET", self.route)[1]["items"][0])

    def test_selected_batch_tracks_queue_and_surviving_outputs_by_exact_prompt_id(self):
        self.historical_request(self.body)
        receipt = self.wait()
        first, second, third = [item["promptId"] for item in receipt["result"]["items"]]
        selected = self.route + "?id=" + self.rid
        self.assertNotIn("outputs", self.request("GET", self.route)[1])
        self.assertNotIn("outputs", self.request("GET", self.route + "?id=" + str(uuid.uuid4()))[1])
        self.assertEqual(self.request("GET", selected)[1]["outputs"], {
            key: {"queueState": "pending", "assetId": None} for key in (first, second, third)})

        def save_image(pid, status="completed", mode="text2img"):
            prompt = self.items[2]["prompt"]  # The same text on another job is not an identity.
            asset = self.db.save_bundle_asset(title="样片", prompt=prompt, image_bytes=TINY_PNG)
            self.db.create_job(mode=mode, title="样片", prompt=prompt, asset_id=asset["id"],
                               params={"libraryPromptId": pid}, status=status)
            return asset["id"]

        self.db.delete_prompt(second)
        self.db.delete_prompt(third)
        old = save_image(second)
        new = save_image(second, mode="img2img")
        save_image(third, status="failed")
        save_image(third, mode="ai_describe")
        save_image(str(uuid.uuid4()))
        state = self.request("GET", selected)[1]
        self.assertEqual(state["outputs"], {
            first: {"queueState": "pending", "assetId": None},
            second: {"queueState": "generated", "assetId": new},
            third: {"queueState": "removed", "assetId": None},
        })
        self.assertNotIn("## 场景", str(state))
        self.db.delete_asset(new)
        self.assertEqual(self.request("GET", selected)[1]["outputs"][second]["assetId"], old)
        self.db.delete_asset(old)
        self.assertEqual(self.request("GET", selected)[1]["outputs"][second],
                         {"queueState": "removed", "assetId": None})
        self.assertEqual(self.request("GET", self.path)[1], receipt)
        self.assertEqual(self.request("POST", self.route, self.body)[0], 410)
        self.assertEqual(self.request("GET", self.path)[1], receipt)
