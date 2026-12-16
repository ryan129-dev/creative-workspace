import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.import_pending_prompts import collect


class PendingPromptImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name) / "功能"
        self.data = self.project / "data"
        self.gallery = self.project.parent / "资产/提示词图库"
        self.db = self.make_database(self.data / "studio.db")

    def make_database(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE assets (prompt TEXT);
            CREATE TABLE jobs (id TEXT, title TEXT, prompt TEXT, mode TEXT, status TEXT, asset_id TEXT, created_at TEXT);
            CREATE TABLE prompt_versions (prompt TEXT);
        """)
        db.commit()
        return db

    @staticmethod
    def write_json(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_deleted_or_successful_prompts_take_priority_across_sources(self):
        self.write_json(self.gallery / "纯提示词/prompt-library.json", [
            {"title": "Original", "prompt": "  line one\nline two  "},
            {"title": "Deleted", "prompt": "deleted image"},
        ])
        self.write_json(self.gallery / "创作批次/x/batch.json", {"candidates": [
            {"id": "a", "title": "duplicate", "prompt": "line one line two", "imageStatus": "failed"},
            {"id": "b", "title": "ready", "prompt": "old work", "imageStatus": "ready"},
        ]})
        self.write_json(self.data / "archive/batches-day.json", {"batch_items": [
            {"title": "Old gallery", "prompt": "old work", "status": "failed"},
            {"title": "Skipped duplicate", "prompt": "prior asset", "status": "skipped", "error": "已有相同提示词的资产"},
            {"title": "Deleted task", "prompt": "finished work", "status": "done"},
            {"title": "Archive version", "prompt": "version B", "status": "failed"},
        ]})
        backup = self.make_database(self.data / "backups/day/studio.db")
        backup.execute("INSERT INTO assets VALUES (?)", ("deleted image",))
        backup.execute("INSERT INTO prompt_versions VALUES (?)", ("previous text",))
        backup.commit()
        for i, (prompt, status) in enumerate([
            ("previous text", "failed"), ("prior asset", "failed"), ("finished work", "failed"),
            ("absent result", "unknown"), ("new job", "failed"), ("succeeded on retry", "failed"),
            ("succeeded on retry", "completed"),
        ]):
            self.db.execute("INSERT INTO jobs VALUES (?, ?, ?, 'text2img', ?, NULL, '')",
                            (str(i), "Title", prompt, status))
        self.db.commit()
        entries = collect(self.project)
        self.assertEqual({e["prompt"] for e in entries}, {"  line one\nline two  ", "version B", "new job"})
        self.assertEqual(next(e for e in entries if e["title"] == "Original")["source"], "旧图库 · 纯提示词")

    def test_external_urls_and_different_versions_are_not_success_evidence(self):
        self.write_json(self.data / "prompt-batches/truejpeg-497.json", {"items": [
            {"sourceId": "7", "prompt": "version A", "sourceUrl": "https://example.org/#7"},
            {"sourceId": "9", "prompt": "never submitted", "sourceUrl": "https://example.org/#9"},
            {"sourceId": "10", "prompt": "unknown attempt", "sourceUrl": "https://example.org/#10"},
        ]})
        self.write_json(self.data / "archive/batches-day.json", {"batch_items": [
            {"source_id": "7", "title": "original", "prompt": "version A", "status": "failed"},
            {"source_id": "10", "title": "lost result", "prompt": "unknown attempt", "status": "unknown"},
            {"source_id": "7", "title": "rewrite", "prompt": "version B", "status": "done"},
            {"source_id": "8", "title": "skipped", "prompt": "filter skip", "status": "skipped",
             "error": "来源提示词命中明确成人内容词"},
        ]})
        entries = collect(self.project)
        self.assertEqual({e["prompt"]: e["source"] for e in entries}, {
            "version A": "TrueJPEG 原词 · 生成失败", "filter skip": "历史出图归档 · 筛选跳过",
            "never submitted": "TrueJPEG 原词 · 未提交",
        })

    def test_unsubmitted_gallery_candidates_require_a_definite_image_state(self):
        candidates = [{"id": key, "title": key, "prompt": key, "imageStatus": key}
                      for key in ("draft", "pending", "cancelled", "unknown", "running")]
        candidates.append({"id": "review", "title": "review", "prompt": "review", "imageStatus": "ready",
                           "review": "pending"})
        self.write_json(self.gallery / "创作批次/x/batch.json", {"candidates": candidates})
        self.assertEqual({e["prompt"] for e in collect(self.project)}, {"draft", "pending", "cancelled"})

    def test_experiment_receipts_require_matching_original_and_success_overrides_failure(self):
        folder = self.gallery / "实验产物/artifacts/ccd-reference-comparison-20261124"
        folder.mkdir(parents=True)
        for variant, text, status in [("A", "trial one", "failed"), ("B", "trial one", "ready"),
                                      ("C", "trial two", "failed")]:
            data = text.encode("utf-8")
            name = variant + ".txt"
            (folder / name).write_bytes(data)
            self.write_json(folder / (variant + "-result.json"), {
                "status": status, "promptName": name, "promptSha256": hashlib.sha256(data).hexdigest(),
            })
        self.assertEqual([e["prompt"] for e in collect(self.project)], ["trial two"])
        (folder / "C.txt").write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不匹配"):
            collect(self.project)

    def test_image_retries_are_not_imported_as_plain_text(self):
        self.db.executemany("INSERT INTO jobs VALUES (?, '标题', ?, 'img2img', ?, NULL, '')",
                            [("one", "提取穿搭", "failed"), ("two", "本地超分", "cancelled")])
        self.db.commit()
        self.assertEqual(collect(self.project), [])
