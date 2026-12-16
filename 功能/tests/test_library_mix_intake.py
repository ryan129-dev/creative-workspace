"""A library mix shares the prompt queue while recording the selected kind of source."""

import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from server import generator, mix_intake
from server.db import PromptConflictError, StudioDB
from server.portrait_batch_jobs import submit_portrait_batch


def uid():
    return str(uuid.uuid4())


def version(body, title="十维混搭 · 测试"):
    return {"versionId": uid(), "title": title, "prompt": body}


class LibraryMixIntakeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = StudioDB(root / "studio.db", root / "assets")

    def test_snapshot_and_dedup_leave_old_content_and_source_untouched(self):
        old = self.db.create_prompt("作者标题", "原句 原句")
        body = version("原句\n原句")
        new = version("新组合")
        group = uid()
        receipt = self.db.intake_mix(group, [body, new], source_kind="prompts")
        self.assertEqual((receipt["added"], receipt["existing"]), (1, 1))
        self.assertEqual(self.db.mix_source_prompts(), [
            {"id": receipt["items"][1]["promptId"], "title": new["title"], "prompt": new["prompt"], "source": "十维混搭"},
            {field: old[field] for field in ("id", "title", "prompt", "source")},
        ])
        self.assertEqual(self.db.intake_mix(group, [body, new], source_kind="prompts"), receipt)
        with self.assertRaises(PromptConflictError):
            self.db.intake_mix(group, [new])
        with self.assertRaises(ValueError):
            self.db.intake_mix(uid(), [version("应被拒绝")], source_kind="other")

    def test_title_and_write_only_retry_use_the_prompt_source(self):
        draft = {"dimensions": [{"key": "scene", "text": "临窗"}], "prompt": "协调好的全文", "summary": "侧光"}
        with patch.object(mix_intake, "create_portrait_batch", return_value={"items": [draft]}) as remix, \
             patch.object(mix_intake, "polish_mix_plans", return_value=([draft], [])) as polish, \
             patch.object(self.db, "intake_mix", side_effect=sqlite3.OperationalError("busy")), \
             self.assertLogs(mix_intake.LOGGER, "ERROR"):
            response = mix_intake.generate_and_store_mix(self.db, {"sourceKind": "prompts", "count": 1}, batch=True)
        self.assertIn("intakeError", response)
        card = response["items"][0]
        entry = {k: card[k] for k in ("versionId", "title", "prompt")}
        self.assertEqual(entry["title"], "十维混搭 · 临窗")
        receipt = mix_intake.store_mix(self.db, response["mixGroupId"], [entry], source_kind="prompts")
        self.assertEqual(self.db.get_prompt(receipt["items"][0]["promptId"])["source"], "十维混搭")
        remix.assert_called_once()
        polish.assert_called_once()

    def test_old_database_and_new_group_share_a_job_with_correct_initiating_provenance(self):
        old_card = version("新旧来源抽到相同的词", title="原收藏标题")
        old_group = uid()
        prompt_id = self.db.intake_mix(old_group, [old_card])["items"][0]["promptId"]
        # Simulate the schema immediately before this feature.
        with closing(sqlite3.connect(self.db.db_path)) as conn, conn:
            conn.execute("ALTER TABLE mix_prompt_versions DROP COLUMN source_kind")
        db = StudioDB(self.db.db_path, self.db.assets_dir)
        self.assertEqual(db.mix_source_kind(old_card["versionId"]), "assets")
        group = uid()
        card = version(old_card["prompt"])
        current = db.intake_mix(group, [card], source_kind="prompts")["items"][0]
        self.assertEqual(current["promptId"], prompt_id)
        self.assertFalse(current["created"])
        self.assertEqual(db.get_prompt(prompt_id)["source"], "收藏混搭")
        with patch.object(generator, "_start_generation_job") as worker:
            job = generator.submit_library_prompt(db, prompt_id, uid(), mix_group=group)
            self.assertEqual(job["params"]["portraitMixId"], card["versionId"])
            self.assertEqual(job["params"]["mixSourceKind"], "prompts")
            self.assertEqual(db.mix_version_for_job(job["id"]), card["versionId"])
            self.assertEqual(worker.call_args.kwargs["source_group"], "十维混搭")
            self.assertEqual(generator.submit_library_prompt(db, prompt_id, uid(), mix_group=old_group)["id"], job["id"])
            worker.assert_called_once()
            db.update_job(job["id"], status="failed")
            retry = generator.regenerate_job(db, job["id"], None, uid())
            self.assertEqual(retry["params"]["mixSourceKind"], "prompts")
            self.assertEqual(retry["params"]["portraitMixId"], card["versionId"])
            self.assertEqual(worker.call_count, 2)

    def test_explicit_version_uses_that_card_even_if_an_earlier_source_owns_the_body(self):
        old = version("同一天空")
        self.db.intake_mix(uid(), [old])
        new = version(old["prompt"])
        group = uid()
        prompt_id = self.db.intake_mix(group, [new], source_kind="prompts")["items"][0]["promptId"]
        with patch.object(generator, "_start_generation_job") as worker:
            with self.assertRaises(generator.GenerationError):
                generator.submit_library_prompt(self.db, prompt_id, uid(), mix_group=uid())
            worker.assert_not_called()
            submitted = submit_portrait_batch(self.db, {"items": [
                {"requestId": new["versionId"], "title": new["title"], "prompt": new["prompt"]},
            ]})
            job = submitted["items"][0]["job"]
            self.assertEqual(job["title"], old["title"])
            self.assertEqual(job["params"]["mixSourceKind"], "prompts")
            self.assertEqual(worker.call_args.kwargs["source_group"], "十维混搭")

