"""Cleanup must preserve moderation decisions for the actual image request and its references."""
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from server import generator, unified_mix
from server.db import StudioDB
from test_api_and_jobs import TINY_PNG


class EffectiveRejectionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = StudioDB(root / "studio.db", root / "assets")
        self.base = "构图：水平构图\n光线：侧光"
        self.raw = self.base + "\n纹身：手腕上有蓝色燕子纹身。"
        self.variant = self.base + "\n纹身：左臂有一朵红玫瑰纹身。"
        self.start = self.enterContext(patch.object(generator, "_start_generation_job"))

    def reject_sent_job(self, job):
        failure = generator.GenerationError(
            "模拟模型明确拒绝", details={"errorCode": "CONTENT_REJECTED",
                                     "diagnostics": {"rejectedPromptExcerpt": "蓝色燕子"}},
        )
        with patch.object(generator, "call_local_chatgpt", side_effect=failure) as bridge:
            db, registered, refs, tags, policy = self.start.call_args.args
            generator._execute_job(db, registered, refs, tags, policy, "测试")
        sent = bridge.call_args.args[0]["prompt"]
        self.assertNotIn("蓝色燕子", sent)
        failed = self.db.get_job(job["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertNotIn("rejectedPromptExcerptHash", failed["params"])
        return sent

    def test_same_effective_request_blocked_in_generation_and_intake(self):
        source = self.db.create_prompt("原始来源", self.raw)
        job = generator.submit_library_prompt(self.db, source["id"], str(uuid.uuid4()))
        effective = self.reject_sent_job(job)
        self.assertIsNone(self.db.get_prompt(source["id"]))
        self.assertEqual(self.db.fragment_sources(), [])
        for wording in (self.raw, self.variant, effective):
            with self.subTest(wording=wording):
                with self.assertRaisesRegex(generator.GenerationError, "审核"):
                    generator.submit_generation_job(self.db, {"prompt": wording})
                version = str(uuid.uuid4())
                receipt = self.db.intake_mix(str(uuid.uuid4()),
                                             [{"versionId": version, "title": "混搭", "prompt": wording}])
                self.assertEqual(receipt.get("omittedVersionIds"), [version])
        self.assertEqual(self.start.call_count, 1)

    def test_attribution_uses_exact_excerpt_from_the_image_request(self):
        for key, excerpt, expected in (
            ("unique", "铜色扣环", {"light"}),
            ("repeated", "窗边", {"outfit", "light"}),
            ("spans_sections", "扣环。\n光线：窗边", {"outfit", "light"}),
        ):
            with self.subTest(key=key):
                prompt = f"服装：窗边的{key}夹克搭配铜色扣环。\n光线：窗边的{key}暖光。"
                asset = self.db.save_bundle_asset(title=key, prompt=prompt, image_bytes=TINY_PNG)
                row = self.db.create_prompt("TrueJPEG 试验 " + key, prompt)
                job = generator.submit_library_prompt(self.db, row["id"], str(uuid.uuid4()))
                failure = generator.GenerationError("审核拒绝", details={
                    "errorCode": "CONTENT_REJECTED", "diagnostics": {"rejectedPromptExcerpt": excerpt}
                })
                with patch.object(generator, "call_local_chatgpt", side_effect=failure):
                    db, registered, refs, tags, policy = self.start.call_args.args
                    generator._execute_job(db, registered, refs, tags, policy, "测试")
                self.assertIsNone(self.db.get_prompt(row["id"]))
                actual = next(src for src in unified_mix.catalog(self.db) if src["id"] == "asset:" + asset["id"])
                self.assertEqual(set(actual["parts"]), expected)
                if key == "unique":
                    self.assertEqual(self.db.get_job(job["id"])["params"]["rejectedPromptExcerpt"], excerpt)
                elif key == "repeated":
                    self.assertNotIn("rejectedPromptExcerptHash", self.db.get_job(job["id"])["params"])

    def test_effective_block_is_scoped_to_reference(self):
        original = self.db.save_bundle_asset(title="参考 A", prompt="", image_bytes=TINY_PNG)
        other = self.db.save_bundle_asset(title="参考 B", prompt="", image_bytes=TINY_PNG)
        ref_a = [{"kind": "asset", "assetId": original["id"]}]
        ref_b = [{"kind": "asset", "assetId": other["id"]}]
        job = generator.submit_generation_job(self.db, {"prompt": self.raw, "references": ref_a})
        self.reject_sent_job(job)
        with self.assertRaisesRegex(generator.GenerationError, "审核"):
            generator.submit_generation_job(self.db, {"prompt": self.variant, "references": ref_a})
        self.assertEqual(generator.submit_generation_job(self.db, {"prompt": self.variant, "references": ref_b})["mode"], "img2img")
        self.assertEqual(generator.submit_generation_job(self.db, {"prompt": self.variant})["mode"], "text2img")

    def test_exact_rejection_from_older_version_still_blocks_new_submission(self):
        self.db.create_job(mode="text2img", title="旧记录", prompt=self.raw, status="failed", error="拒绝",
                           params={"errorCode": "CONTENT_REJECTED"})
        with self.assertRaisesRegex(generator.GenerationError, "审核"):
            generator.submit_generation_job(self.db, {"prompt": self.raw})
        self.start.assert_not_called()
