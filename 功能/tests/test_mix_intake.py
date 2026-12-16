"""Version receipts, global queue deduplication and shared image-job lineage."""
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from server.db import PromptConflictError, StudioDB
from server.prompt_hash import prompt_hash
from test_api_and_jobs import TINY_PNG


def uid():
    return str(uuid.uuid4())


def item(body, title="混搭"):
    return {"versionId": uid(), "title": title, "prompt": body}


class MixIntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "assets")
        self.group = uid()

    def intake(self, *items):
        return self.db.intake_mix(self.group, list(items))

    def job(self, body, **params):
        return self.db.create_job(mode="text2img", title="图", prompt=body, params=params)

    def finish(self, job):
        asset = self.db.save_bundle_asset(title="图", prompt=job["prompt"], image_bytes=TINY_PNG, mode="text2img")
        self.db.update_job(job["id"], status="completed", asset_id=asset["id"])

    def test_global_dedupe_group_filter_and_pagination(self):
        old = self.db.create_prompt("原来的标题", "甲 乙")
        a, b, c = item("甲\n乙"), item("丙"), item("丙")
        saved = self.intake(a, b, c)
        entries = saved["items"]
        self.assertEqual((saved["added"], saved["existing"]), (1, 2))
        self.assertEqual(entries[0]["promptId"], old["id"])
        self.assertEqual(entries[1]["promptId"], entries[2]["promptId"])
        self.assertEqual(self.db.get_prompt(old["id"]), old)
        self.assertEqual(self.db.get_prompt(entries[1]["promptId"])["source"], "收藏混搭")
        group2 = uid()
        other = self.db.intake_mix(group2, [item("甲 乙"), item("丁")])
        self.assertEqual((other["added"], other["existing"]), (1, 1))
        self.db.create_prompt("混搭", "额外")
        page = self.db.list_prompts("", 1, 1, mix_group=self.group)
        self.assertEqual((page["total"], len(page["items"])), (2, 1))
        self.assertEqual(self.db.list_prompts("混搭", mix_group=self.group)["total"], 1)
        self.assertEqual(self.db.list_prompts("丁", mix_group=self.group)["total"], 0)
        self.assertEqual(self.db.mix_version_for_prompt(old["id"], "甲 乙"), a["versionId"])

    def test_replay_survives_edit_delete_reopen_and_concurrent_retries(self):
        a, b = item("甲"), item("乙")
        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(lambda _: self.intake(a, b), range(6)))
        self.assertTrue(all(r == receipts[0] for r in receipts))
        first, second = [r["promptId"] for r in receipts[0]["items"]]
        self.db.update_prompt(first, {"prompt": "改稿"})
        self.db.delete_prompt(second)
        reopened = StudioDB(self.db.db_path, self.db.assets_dir)
        self.assertEqual(reopened.intake_mix(self.group, [a, b]), receipts[0])
        self.assertEqual(reopened.list_prompts(mix_group=self.group)["total"], 0)
        self.assertEqual(reopened.list_prompts()["total"], 1)
        self.assertIsNone(reopened.mix_version_for_prompt(first, "改稿"))
        self.assertEqual(reopened.mix_versions([a["versionId"]])[a["versionId"]],
                         {"promptId": first, "groupId": self.group, "promptHash": prompt_hash("甲")})
        new = self.intake(item("乙"))
        self.assertEqual(new["added"], 1)
        self.assertNotEqual(new["items"][0]["promptId"], second)

    def test_conflicts_and_validation_roll_back_the_entire_batch(self):
        original = item("第一条")
        self.intake(original)
        transient = item("另一条")
        for conflict in (dict(original, title="换标题"), dict(original, prompt="换原词")):
            with self.assertRaises(PromptConflictError):
                self.intake(transient, conflict)
        with self.assertRaises(PromptConflictError):
            self.db.intake_mix(uid(), [original])
        non_v4 = str(uuid.uuid5(uuid.NAMESPACE_DNS, "mix"))
        with self.assertRaises(ValueError):
            self.db.intake_mix(non_v4, [transient])
        for invalid in (dict(transient, versionId="abc"), dict(transient, versionId=non_v4),
                        dict(transient, prompt=" "), transient):
            with self.assertRaises(ValueError):
                self.intake(transient, invalid)
        self.assertEqual(self.db.mix_versions([transient["versionId"]]), {})
        self.assertEqual(self.db.list_prompts()["total"], 1)

    def test_linked_library_and_mix_card_jobs_share_latest_exact_version(self):
        a, b = item("同一个词"), item("同一个词")
        prompt_id = self.intake(a, b)["items"][0]["promptId"]
        self.assertEqual(self.db.latest_mix_version_jobs([a["versionId"]]), {})
        first = self.job("同一个词", libraryPromptId=prompt_id)
        self.assertEqual(self.db.mix_version_for_job(first["id"]), a["versionId"])
        self.db.update_job(first["id"], status="failed")
        second = self.job("带风格的词", portraitMixId=b["versionId"], sourceJobId=first["id"])
        for version in (a, b):
            self.assertEqual(self.db.latest_mix_version_jobs([version["versionId"]])[version["versionId"]]["id"],
                             second["id"])
        self.db.update_prompt(prompt_id, {"prompt": "新词"})
        edited_job = self.job("新词", libraryPromptId=prompt_id)
        self.assertIsNone(self.db.mix_version_for_job(edited_job["id"]))
        self.assertEqual(self.db.latest_mix_version_jobs([a["versionId"]])[a["versionId"]]["id"], second["id"])

    def test_intake_adopts_inflight_generic_job_and_success_receipt_persists(self):
        job = self.job("在途")
        a = item("在途")
        received = self.intake(a)
        prompt_id = received["items"][0]["promptId"]
        self.assertEqual(self.db.mix_version_for_job(job["id"]), a["versionId"])
        self.assertEqual(self.db.latest_mix_version_jobs([a["versionId"]])[a["versionId"]]["id"], job["id"])
        self.assertIsNone(self.db.latest_consumed_mix_job(prompt_id))
        request = uid()
        self.db.remember_mix_request(request, prompt_id, job["id"])
        self.db.remember_mix_request(request, prompt_id, job["id"])
        self.finish(job)
        self.assertIsNone(self.db.get_prompt(prompt_id))
        self.assertEqual(self.intake(a), received)
        self.assertEqual(self.db.latest_consumed_mix_job(prompt_id)["id"], job["id"])
        self.assertEqual(self.db.mix_request_job(request, prompt_id)["status"], "completed")
        with self.assertRaises(PromptConflictError):
            self.db.mix_request_job(request, uid())
        with self.assertRaises(PromptConflictError):
            self.db.remember_mix_request(request, uid(), job["id"])
        fresh = item("在途")
        self.intake(fresh)
        self.assertEqual(self.db.latest_mix_version_jobs([fresh["versionId"]]), {})

    def test_inflight_edit_then_failure_preserves_edit_and_recovers_old_group_membership(self):
        a = item("原稿")
        saved = self.intake(a)
        original = saved["items"][0]["promptId"]
        job = self.job("原稿", libraryPromptId=original)
        self.db.update_prompt(original, {"prompt": "作者的改稿"})
        self.db.update_job(job["id"], status="failed")
        recovered, = self.db.list_prompts(mix_group=self.group)["items"]
        self.assertEqual((recovered["prompt"], recovered["source"]), ("原稿", "生图失败"))
        self.assertNotEqual(recovered["id"], original)
        self.assertEqual(self.db.get_prompt(original)["prompt"], "作者的改稿")
        self.assertEqual(self.intake(a), saved)
        self.assertEqual(self.db.mix_versions([a["versionId"]])[a["versionId"]]["promptId"], recovered["id"])
        self.assertEqual(self.db.mix_version_for_prompt(recovered["id"], "原稿"), a["versionId"])
