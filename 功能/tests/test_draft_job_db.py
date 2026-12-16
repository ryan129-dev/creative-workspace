import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from server.db import PromptConflictError, StudioDB


class DraftJobDBTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = StudioDB(root / "studio.db", root / "assets")
        self.drafts = [{"title": title, "prompt": title + "的原文"} for title in ("晨光", "午后", "夜景")]

    def job(self, status="completed", mode="prompt_drafts"):
        return self.db.create_job(
            mode=mode, title="雨后书店", prompt="书店的一天", status=status,
            params={"count": 3, "drafts": self.drafts} if status == "completed" else {"count": 3},
        )

    def test_filters_and_interrupted_recovery(self):
        queued, running, completed = [self.job(status) for status in ("queued", "running", "completed")]
        self.job(mode="text2img")
        text_page = self.db.task_page(kind="text", query="雨后")
        self.assertEqual(text_page["total"], 3)
        self.assertCountEqual([j["id"] for j in text_page["items"]], [j["id"] for j in (queued, running, completed)])
        self.assertEqual(self.db.task_page(kind="image")["total"], 1)
        self.assertEqual(len(self.db.list_task_jobs()), 4)
        self.assertEqual(sum(row["total"] for row in self.db.task_status_counts() if row["mode"] == "prompt_drafts"), 3)
        self.db.recover_interrupted_jobs()
        for job, expected in ((queued, "cancelled"), (running, "unknown")):
            actual = self.db.get_job(job["id"])
            self.assertEqual(actual["status"], expected)
            self.assertIn("提示词草稿", actual["error"])
        self.assertEqual(self.db.get_job(completed["id"]), completed)
        self.assertEqual(self.db.task_page(status="active", kind="text")["total"], 0)
        self.assertEqual(self.db.task_page(status="attention", kind="text")["total"], 1)

    def test_save_selected_drafts_preserves_result_and_marks_duplicate_or_retried_indexes(self):
        job = self.job()
        self.db.create_prompt("已有", "相同  正文")
        items = [
            {"index": 2, "title": "库内重复", "prompt": "相同 正文"},
            {"index": 0, "title": "改过标题", "prompt": "  保留\n换行  "},
        ]
        result = self.db.save_job_drafts(job["id"], items)
        self.assertEqual(result["savedIndexes"], [0, 2])
        self.assertEqual(result["skipped"], 1)
        [inserted] = result["items"]
        self.assertEqual((inserted["title"], inserted["prompt"], inserted["source"]), ("改过标题", "  保留\n换行  ", "AI 生成"))
        self.assertEqual(self.db.get_job(job["id"])["params"]["drafts"], self.drafts)
        retry = [dict(items[1], prompt="另一次编辑")]
        self.assertEqual(self.db.save_job_drafts(job["id"], retry), {"items": [], "skipped": 1, "savedIndexes": [0, 2]})
        reopened_db = StudioDB(self.db.db_path, self.db.assets_dir)
        rest = reopened_db.save_job_drafts(job["id"], [dict(self.drafts[1], index=1)])
        self.assertEqual(rest["savedIndexes"], [0, 1, 2])
        self.assertEqual(reopened_db.list_prompts()["total"], 3)

    def test_invalid_input_rolls_back_the_whole_batch(self):
        job = self.job()
        valid = dict(self.drafts[0], index=0)
        for bad in (dict(valid, index=-1), dict(valid, index=3), dict(valid, index=True),
                    dict(valid, index=1, prompt=" "), {"index": 1}, valid):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.db.save_job_drafts(job["id"], [valid, bad])
            self.assertEqual(self.db.list_prompts()["total"], 0)
            self.assertNotIn("savedIndexes", self.db.get_job(job["id"])["params"])
        with self.assertRaises(KeyError):
            self.db.save_job_drafts("missing", [valid])
        for unavailable in (self.job("running"), self.job(mode="text2img")):
            with self.assertRaises(PromptConflictError):
                self.db.save_job_drafts(unavailable["id"], [valid])

    def test_concurrent_edits_cannot_save_the_same_draft_twice(self):
        job = self.job()
        inputs = [
            [dict(self.drafts[0], index=0, prompt="第一种改法"), dict(self.drafts[1], index=1)],
            [dict(self.drafts[0], index=0, prompt="第二种改法"), dict(self.drafts[2], index=2)],
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda batch: self.db.save_job_drafts(job["id"], batch), inputs))
        self.assertEqual(sum(len(r["items"]) for r in results), 3)
        self.assertEqual(sum(r["skipped"] for r in results), 1)
        self.assertEqual(self.db.list_prompts()["total"], 3)
        self.assertEqual(self.db.get_job(job["id"])["params"]["savedIndexes"], [0, 1, 2])
