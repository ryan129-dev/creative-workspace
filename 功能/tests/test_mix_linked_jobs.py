import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from server import generator
from server.db import StudioDB
from server.portrait_batch_jobs import portrait_batch_status, submit_portrait_batch
from test_api_and_jobs import TINY_PNG


def key():
    return str(uuid.uuid4())


class MixLinkedJobsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "assets")
        worker = mock.patch.object(generator, "_start_generation_job")
        self.worker = worker.start()
        self.addCleanup(worker.stop)

    def save(self, title="静物肖像", prompt="  窗前\n自然光 "):
        card = {"requestId": key(), "title": title, "prompt": prompt}
        result = self.db.intake_mix(key(), [{"versionId": card["requestId"], "title": title, "prompt": prompt}])
        return card, result["items"][0]["promptId"]

    def card(self, card):
        return submit_portrait_batch(self.db, {"items": [card]})["items"][0]

    def status(self, card):
        return portrait_batch_status(self.db, [card["requestId"]])["items"][0]

    def manager(self, prompt_id, request_id=None):
        return generator.submit_library_prompt(self.db, prompt_id, request_id or key())

    def finish(self, job):
        asset = self.db.save_bundle_asset(title=job["title"], prompt=job["prompt"], image_bytes=TINY_PNG,
                                          mode=job["mode"], params={"jobId": job["id"]})
        self.db.update_job(job["id"], status="completed", asset_id=asset["id"])

    def test_manager_first_and_duplicate_cards_share_through_consumption(self):
        body = "  窗前\n自然光 "
        saved = self.db.create_prompt("我自己的标题", body)
        a, aid = self.save("新卡", "窗前 自然光")
        b, bid = self.save("另一组方案", "窗前   自然光")
        self.assertEqual(aid, bid)
        self.assertEqual(aid, saved["id"])
        self.assertEqual(self.status(a), {"requestId": a["requestId"], "job": None})
        request = key()
        job = self.manager(aid, request)
        self.assertEqual((job["id"], job["prompt"], job["title"]), (request, body, saved["title"]))
        self.assertEqual(self.card(b)["job"]["id"], request)
        self.assertEqual(self.status(a)["job"]["id"], request)
        self.finish(job)
        self.assertIsNone(self.db.get_prompt(aid))
        self.assertEqual(self.card(a)["job"]["status"], "completed")
        self.assertEqual(self.manager(aid)["id"], request)
        c, cid = self.save(prompt="窗前 自然光")
        self.assertNotEqual(cid, aid)
        self.assertIsNone(self.status(c)["job"])
        self.assertEqual(self.worker.call_count, 1)

    def test_card_first_replay_after_failure_and_cross_entry_retry(self):
        a, aid = self.save()
        original = self.card(a)["job"]
        request = key()
        self.assertEqual(self.manager(aid, request)["id"], original["id"])
        self.db.update_job(original["id"], status="failed")
        self.assertEqual(self.manager(aid, request)["id"], original["id"])
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(self.db.get_prompt(aid)["prompt"], a["prompt"])
        retry = self.manager(aid)
        self.assertEqual(self.status(a)["job"]["id"], retry["id"])
        self.assertEqual(retry["params"]["sourceJobId"], original["id"])
        self.assertEqual(self.card(a)["job"]["id"], retry["id"])
        self.finish(retry)
        self.assertEqual(self.worker.call_count, 2)
        self.assertIsNone(self.db.get_prompt(aid))

    def test_parallel_first_submission_starts_only_one_worker(self):
        a, aid = self.save()
        b, _ = self.save("另一组")
        with ThreadPoolExecutor(6) as pool:
            actions = [pool.submit(self.card, a), pool.submit(self.manager, aid), pool.submit(self.card, b),
                       pool.submit(self.manager, aid), pool.submit(self.card, a), pool.submit(self.manager, aid)]
            results = [f.result() for f in actions]
        self.assertEqual(len({r.get("job", r)["id"] for r in results}), 1)
        self.assertEqual(self.worker.call_count, 1)

    def test_edited_or_deleted_unsent_card_cannot_generate_old_draft(self):
        a, aid = self.save()
        self.db.update_prompt(aid, {"prompt": "用户改稿"})
        self.assertIn("修改或移出", self.card(a)["error"])
        self.assertIn("另一个方案", self.card({**a, "prompt": "篡改正文"})["error"])
        new_job = self.manager(aid)
        self.assertNotIn("portraitMixId", new_job["params"])
        self.assertIsNone(self.status(a)["job"])
        b, bid = self.save(prompt="另一条词")
        self.db.delete_prompt(bid)
        self.assertIn("修改或移出", self.card(b)["error"])
        self.assertEqual(self.worker.call_count, 1)

    def test_reused_inflight_job_is_visible_and_task_center_retry_stays_linked(self):
        body = "其他创作入口已排队的提示词"
        original = self.db.create_job(mode="text2img", title="原题", prompt=body)
        a, aid = self.save(prompt=body)
        self.assertEqual(self.status(a)["job"]["id"], original["id"])
        self.assertEqual(self.card(a)["job"]["id"], original["id"])
        self.db.update_job(original["id"], status="failed")
        retry = generator.regenerate_job(self.db, original["id"], None, key())
        self.assertEqual(self.manager(aid)["id"], retry["id"])
        self.assertEqual(self.status(a)["job"]["id"], retry["id"])
        self.assertEqual(retry["params"]["libraryPromptId"], aid)
        self.finish(retry)
        self.assertIsNone(self.db.get_prompt(aid))
        self.assertEqual(self.worker.call_count, 1)

    def test_edit_inflight_preserves_user_draft_and_retry_original_text(self):
        a, aid = self.save()
        original = self.card(a)["job"]
        self.db.update_prompt(aid, {"prompt": "另一版描述"})
        self.db.update_job(original["id"], status="failed")
        self.assertEqual(self.db.get_prompt(aid)["prompt"], "另一版描述")
        recovered = self.db.mix_versions([a["requestId"]])[a["requestId"]]["promptId"]
        self.assertNotEqual(recovered, aid)
        retry = self.manager(recovered)
        self.assertEqual((retry["prompt"], self.status(a)["job"]["id"]), (a["prompt"], retry["id"]))
        self.finish(retry)
        self.assertEqual([p["prompt"] for p in self.db.list_prompts()["items"]], ["另一版描述"])

    def test_concurrent_retry_from_manager_and_task_center(self):
        a, aid = self.save()
        original = self.manager(aid)
        self.db.update_job(original["id"], status="failed")
        with ThreadPoolExecutor(4) as pool:
            submitted = [pool.submit(self.manager, aid) for _ in range(2)]
            submitted += [pool.submit(generator.regenerate_job, self.db, original["id"], None, key())
                          for _ in range(2)]
            ids = {f.result()["id"] for f in submitted}
        self.assertEqual(ids, {self.status(a)["job"]["id"]})
        self.assertEqual(self.worker.call_count, 2)

    def test_same_text_mix_and_failed_image_keep_independent_inputs(self):
        asset = self.db.save_bundle_asset(title="参考", prompt="另一条词", image_bytes=TINY_PNG, mode="text2img")
        body = "请根据参考图转换画风"
        refs = [{"kind": "asset", "assetId": asset["id"]}]
        failed = self.db.create_job(mode="img2img", title="图生图", prompt=body, status="failed",
                                    params={"referencesMeta": refs, "size": "1024x1024"})
        recovered, = self.db.list_prompts()["items"]
        a, aid = self.save(prompt=body)
        self.assertNotEqual(recovered["id"], aid)
        job = self.card(a)["job"]
        self.assertEqual((job["mode"], job["params"]["referencesMeta"]), ("text2img", []))
        self.assertEqual(self.manager(aid)["id"], job["id"])
        retry = self.manager(recovered["id"])
        self.assertEqual((retry["mode"], retry["params"]["sourceJobId"]), ("img2img", failed["id"]))
        self.assertEqual((retry["params"]["referencesMeta"][0]["assetId"], retry["params"]["size"]),
                         (asset["id"], "1024x1024"))
        self.finish(retry)
        self.assertEqual(self.db.get_prompt(aid)["activeJobId"], job["id"])
        self.finish(job)
        self.assertEqual(self.db.list_prompts()["total"], 0)
