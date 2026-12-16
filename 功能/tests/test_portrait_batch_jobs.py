import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from server import generator
from server.image_prompt_cleanup import clean_image_prompt
from server.db import StudioDB
from server.portrait_batch_jobs import portrait_batch_status, submit_portrait_batch
from test_api_and_jobs import TINY_DATA_URL


def card(title):
    return {"requestId": str(uuid.uuid4()), "title": title, "prompt": " " + title + "\n拍摄说明。 "}


class PortraitBatchJobsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        workspace = Path(tmp.name)
        self.db = StudioDB(workspace / "studio.db", workspace / "assets")
        patch = mock.patch.object(generator, "_start_generation_job")
        self.worker = patch.start()
        self.addCleanup(patch.stop)

    def submit(self, *cards):
        return submit_portrait_batch(self.db, {"items": list(cards)})["items"]

    def test_selected_cards_have_stable_ids_prompts_and_asset_categories(self):
        a, b = card("窗口近景"), card("桌边全身")
        result = self.submit(a, b)
        self.assertTrue(all(r["job"]["params"]["modelProfile"] == "draft" for r in result))
        self.assertEqual([row["job"]["id"] for row in result], [a["requestId"], b["requestId"]])
        self.assertEqual(self.worker.call_count, 2)
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"model": "fixture", "image": TINY_DATA_URL}) as bridge:
            for call, c in zip(self.worker.call_args_list, (a, b)):
                generator._execute_job(*call.args, **call.kwargs)
                self.assertEqual(bridge.call_args.args[0]["prompt"], clean_image_prompt(c["prompt"]))
                self.assertEqual(bridge.call_args.args[0]["references"], [])
                job = self.db.get_job(c["requestId"])
                self.assertEqual(job["status"], "completed")
                asset = self.db.get_asset(job["assetId"])
                self.assertEqual(asset["title"], c["title"])
                self.assertEqual(asset["prompt"], clean_image_prompt(c["prompt"]))
                self.assertIn("人像写真", asset["tags"])
                self.assertIn("收藏混搭", asset["tags"])
        self.assertEqual([r["job"]["status"] for r in self.submit(a,b)], ["completed","completed"])
        with self.assertRaisesRegex(generator.GenerationError, "已有成片"):
            generator.regenerate_job(self.db, a["requestId"], None)
        self.assertEqual(self.worker.call_count, 2)

    def test_concurrent_replay_and_request_key_conflicts(self):
        c = card("同一方案")
        with ThreadPoolExecutor(4) as pool:
            futures = [pool.submit(self.submit, c) for _ in range(4)]
            self.assertTrue(all(f.result()[0]["job"]["id"] == c["requestId"] for f in futures))
        self.assertEqual(self.worker.call_count, 1)
        d = card("已占用编号")
        self.db.create_job(job_id=d["requestId"], title=d["title"], mode="text2img", prompt=d["prompt"])
        for changed in ({**c, "prompt": c["prompt"].strip()}, {**c, "title": "改过的标题"}, d):
            self.assertIn("另一个方案", self.submit(changed)[0]["error"])
        self.assertEqual(self.worker.call_count, 1)

    def test_partial_submission_error_and_missing_id_lookup(self):
        a, bad, duplicate, last = (card(str(n)) for n in range(4))
        bad["prompt"] = "  "
        duplicate["prompt"] = a["prompt"].strip()
        rows = self.submit(a, bad, duplicate, last)
        self.assertEqual(["job" in r for r in rows], [True, False, False, True])
        self.assertIn("相同", rows[2]["error"])
        ids = [r["requestId"] for r in rows]
        stats = portrait_batch_status(self.db, list(reversed(ids)))["items"]
        self.assertEqual([v["requestId"] for v in stats], list(reversed(ids)))
        self.assertEqual(["job" in r for r in stats], [True, False, False, True])
        for cards in ([], [a,a], [card(str(n)) for n in range(9)], [{**bad, "requestId": None}]):
            with self.assertRaises(generator.GenerationError):
                self.submit(*cards)
        self.assertEqual(self.worker.call_count, 2)

    def test_concurrent_retry_from_task_center_or_card_follows_one_lineage(self):
        c = card("保留原词")
        original = self.submit(c)[0]["job"]
        self.db.update_job(original["id"], status="failed", error="测试失败")
        self.assertEqual(self.db.list_prompts()["items"][0]["prompt"], c["prompt"])

        def retry(request_id):
            try:
                return generator.regenerate_job(self.db, original["id"], None, request_id)
            except generator.GenerationError as error:
                self.assertEqual(error.status, 409)
                return None

        requests = [str(uuid.uuid4()), str(uuid.uuid4())]
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(retry, requests + requests))
        ids = {r["id"] for r in results if r is not None}
        self.assertEqual(len(ids), 1)
        retry_id = ids.pop()
        self.assertEqual(retry(retry_id)["id"], retry_id)
        self.assertEqual(self.worker.call_count, 2)
        self.assertEqual(self.submit(c)[0]["job"]["id"], retry_id)
        self.assertEqual(self.db.get_job(retry_id)["prompt"], original["prompt"])
        self.db.update_job(retry_id, status="failed", error="测试第二次失败")
        next_job = generator.regenerate_job(self.db, retry_id, None)
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"model":"fixture","image":TINY_DATA_URL}):
            generator._execute_job(*self.worker.call_args.args, **self.worker.call_args.kwargs)
        final = portrait_batch_status(self.db, [original["id"]])["items"][0]["job"]
        self.assertEqual(final["id"], next_job["id"])
        self.assertEqual(final["status"], "completed")
        self.assertEqual(self.db.list_prompts()["total"], 0)
        self.assertEqual(self.worker.call_count, 3)

    def test_edited_recovered_prompt_does_not_overwrite_card(self):
        c = card("保留原卡")
        original = self.submit(c)[0]["job"]
        self.db.update_job(original["id"], status="failed", error="测试失败")
        saved = self.db.list_prompts()["items"][0]
        self.db.update_prompt(saved["id"], {"prompt":"用户在提示词库另写的方案"})
        detached = generator.submit_library_prompt(self.db, saved["id"])
        self.assertNotIn("portraitMixId", detached["params"])
        self.assertEqual(self.submit(c)[0]["job"]["id"], original["id"])

    def test_registered_card_survives_worker_start_failure(self):
        self.worker.side_effect = RuntimeError("cannot start new thread")
        c = card("本机限流")
        row = self.submit(c)[0]
        self.assertEqual(row["job"]["status"], "failed")
        self.assertEqual(self.db.list_prompts()["items"][0]["prompt"], c["prompt"])
