"""The studio and the queue use the same persisted versions, including after a write retry."""

import copy
import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from server import app, generator, mix_intake
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin


def plan(phrase):
    return {"dimensions": [{"key": "scene", "text": phrase}], "summary": phrase, "prompt": phrase}


class MixIntakeApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.db = StudioDB(root / "studio.db", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))
        self.group = str(uuid.uuid4())
        polish = patch.object(mix_intake, "polish_mix_plans", side_effect=lambda plans, options: (plans, []))
        self.polish = polish.start()
        self.addCleanup(polish.stop)

    def req(self, method, path, payload=None):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, method, path, payload)
        return status, json.loads(raw)

    def test_batch_then_new_version_keeps_all_text_and_reuses_manual_item(self):
        manual = self.db.create_prompt("旧标题", "窗边侧光")
        self.db.create_prompt("其他项目", "单独的一条记录")
        with patch.object(mix_intake, "create_portrait_batch", return_value={
            "items": [plan("窗边侧光"), plan("沿街回眸")]
        }):
            status, one = self.req("POST", "/api/portrait-remix/batch", {"mixGroupId": self.group, "count": 4})
        self.assertEqual(status, 200)
        self.assertEqual((one["intake"]["added"], one["intake"]["existing"]), (1, 1))
        self.assertEqual(manual["id"], one["items"][0]["promptId"])
        with patch.object(mix_intake, "create_portrait_remix", return_value=plan("俯拍新方案")):
            _, changed = self.req("POST", "/api/portrait-remix", {"mixGroupId": self.group})
        _, group = self.req("GET", "/api/prompts?mixGroup=" + self.group)
        self.assertEqual({row["prompt"] for row in group["items"]}, {"窗边侧光", "沿街回眸", "俯拍新方案"})
        self.assertNotEqual(changed["versionId"], one["items"][0]["versionId"])
        self.assertEqual(self.db.get_prompt(manual["id"])["title"], "旧标题")

    def test_storage_retry_does_not_repeat_text_generation_or_resurrect_a_removed_prompt(self):
        self.polish.side_effect = lambda plans, options: ([plan("润色后原样恢复")], [])
        with patch.object(mix_intake, "create_portrait_remix", return_value=copy.deepcopy(plan("测试原词"))) as model:
            with patch.object(self.db, "intake_mix", side_effect=sqlite3.OperationalError("busy")):
                status, output = self.req("POST", "/api/portrait-remix", {"mixGroupId": self.group})
            self.assertEqual(status, 200)
            self.assertIn("intakeError", output)
            self.assertEqual(output["prompt"], "润色后原样恢复")
            entry = {key: output[key] for key in ("prompt", "title", "versionId")}
            data = {"groupId": self.group, "items": [entry]}
            status, receipt = self.req("POST", "/api/portrait-remix/intake", data)
            self.assertEqual(status, 200)
            self.db.delete_prompt(receipt["items"][0]["promptId"])
            status, again = self.req("POST", "/api/portrait-remix/intake", data)
            self.assertEqual((status, again["items"][0]["promptId"]), (200, receipt["items"][0]["promptId"]))
            self.assertEqual(self.db.list_prompts()["total"], 0)
            self.assertEqual(model.call_count, 1)
            self.polish.assert_called_once()

    def test_only_final_words_reach_cards_queue_and_image_job(self):
        old = plan("支点重复的草稿")
        other = plan("另一条草稿")
        final = "靠桌的手托住鬓角，另一只手垂过扶手前沿。"
        self.polish.side_effect = lambda plans, options: ([plan(final), plan(final + "\u200b")], [])
        with patch.object(mix_intake, "create_portrait_batch", return_value={"items": [old, other]}):
            status, batch = self.req("POST", "/api/portrait-remix/batch", {"mixGroupId": self.group, "count": 4})
        self.assertEqual(status, 200)
        self.polish.assert_called_once_with([old, other], {"count": 4})
        self.assertEqual(len(batch["items"]), 1)
        self.assertIn("最终保留 1 个", batch["notice"])
        card = batch["items"][0]
        self.assertIn("靠桌的手", card["title"])
        self.assertEqual((card["prompt"], card["dimensions"][0]["text"]), (final, final))
        self.assertEqual([p["prompt"] for p in self.db.list_prompts()["items"]], [final])
        with patch.object(generator, "_start_generation_job") as worker:
            status, submitted = self.req("POST", "/api/portrait-remix/generate", {
                "items": [{"requestId": card["versionId"], "title": card["title"], "prompt": final}]
            })
        self.assertEqual(status, 202)
        worker.assert_called_once()
        job = self.db.get_job(submitted["items"][0]["job"]["id"])
        self.assertEqual(job["prompt"], final)

    def test_reroll_rejects_repeated_final_text_before_writing_versions(self):
        self.polish.side_effect = lambda plans, options: ([plan("原方案")], [])
        for path, source, args, generated in [
            ("/api/portrait-remix", "create_portrait_remix", {"previous": plan("原方案")}, plan("新草稿")),
            ("/api/portrait-remix/batch", "create_portrait_batch",
             {"count": 1, "exclude": [plan("原方案")]}, {"items": [plan("新草稿")]}),
        ]:
            with self.subTest(path=path), patch.object(mix_intake, source, return_value=generated):
                status, output = self.req("POST", path, {"mixGroupId": self.group, **args})
                self.assertEqual(status, 409)
                self.assertIn("相同", output["error"])
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_polish_conflict_is_explained_and_raw_text_is_not_saved(self):
        conflict = "锁定的姿态要求举起手，构图要求同一只手插袋，请放开其中一项。"
        self.polish.side_effect = generator.GenerationError(conflict, status=409)
        with patch.object(mix_intake, "create_portrait_remix", return_value=plan("冲突中的草稿")):
            status, output = self.req("POST", "/api/portrait-remix", {"mixGroupId": self.group})
        self.assertEqual((status, output["error"]), (409, conflict))
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_bad_group_is_rejected_before_the_model(self):
        with patch.object(mix_intake, "create_portrait_batch") as model:
            status, _ = self.req("POST", "/api/portrait-remix/batch", {"mixGroupId": "invalid"})
            self.assertEqual(status, 400)
            model.assert_not_called()
