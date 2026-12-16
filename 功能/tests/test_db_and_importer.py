"""Tests for StudioDB prompt+image persistence, starring/liking, filtering, and asset importing."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from server.db import StudioDB
from server.importer import import_workspace_assets


# Valid 1x1 PNG bytes
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\nIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestDbAndImporter(unittest.TestCase):
    def test_legacy_image_models_merge_into_three_views_without_rewriting_other_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = StudioDB(root / "studio.db", root / "assets")
            for tags in (["模特", "古装"], ["三视图", "模特", "古装"]):
                asset = db.save_bundle_asset(title="人物", prompt="角色原词", image_bytes=TINY_PNG,
                                             starred=True, liked=True, tags=tags)
                self.assertEqual(asset["tags"], ["三视图", "古装"])
                meta_path = db.resolve_path(asset["metaPath"])
                original = json.loads(meta_path.read_text())
                original["extra"] = "保留自定义信息"
                meta_path.write_text(json.dumps({**original, "tags": tags}))
                with db._connect() as conn:
                    conn.execute("UPDATE assets SET tags_json=? WHERE id=?", (json.dumps(tags), asset["id"]))
                db = StudioDB(db.db_path, db.assets_dir)
                self.assertEqual(db.get_asset(asset["id"]), asset)
                self.assertEqual(json.loads(meta_path.read_text()), original)
            db = StudioDB(db.db_path, db.assets_dir)
            result = db.list_assets(category="三视图")
            self.assertEqual(result["total"], 2)
            self.assertNotIn("模特", result["categoryCounts"])
            self.assertNotIn("模特", result["filteredTagCounts"])

    def test_existing_prompt_versions_are_preserved_without_new_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "studio.db"
            assets_dir = root / "assets"
            db = StudioDB(db_path, assets_dir)
            original = "  原文\r\n 尾行 "
            asset = db.save_bundle_asset(title="非空", prompt=original, image_bytes=TINY_PNG)
            with closing(sqlite3.connect(db_path)) as conn, conn:
                self.assertIsNone(conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'prompt_versions'",
                ).fetchone())
                conn.execute(
                    "CREATE TABLE prompt_versions (id INTEGER PRIMARY KEY, asset_id TEXT, prompt TEXT, source TEXT, created_at TEXT)"
                )
                conn.execute(
                    "INSERT INTO prompt_versions VALUES (?, ?, ?, ?, ?)",
                    (1, asset["id"], original, "import", "2026-01-01"),
                )

            db = StudioDB(db_path, assets_dir)
            prompt_file = db.resolve_path(asset["promptPath"])
            self.assertEqual(prompt_file.read_bytes(), original.encode("utf-8"))
            prompt_file.write_bytes("手动文件原文\r\n".encode("utf-8"))
            db.update_asset(asset["id"], starred=True)
            self.assertEqual(prompt_file.read_bytes(), "手动文件原文\r\n".encode("utf-8"))

            db.update_asset(asset["id"], prompt="新稿")
            self.assertEqual(prompt_file.read_bytes(), "新稿".encode("utf-8"))
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("SELECT id, prompt FROM prompt_versions").fetchall(), [(1, original)])

    def test_save_bundle_preserves_verbatim_prompt_and_syncs_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = StudioDB(root / "studio.db", root / "assets")
            verbatim = "  第一行：保留前导空格\n第二行，标点！？\n  结尾空格  "
            asset = db.save_bundle_asset(
                title="测试人像",
                prompt=verbatim,
                image_bytes=TINY_PNG,
                mode="text2img",
                source_group="工作台·文生图",
                tags=["人像", "喜欢", "人像"],
            )
            self.assertEqual(asset["prompt"], verbatim)
            self.assertTrue(asset["hasPrompt"])
            self.assertTrue(asset["liked"])
            self.assertEqual(asset["tags"], ["人像"])
            self.assertFalse(asset["starred"])

            # Verify prompt.txt on disk is byte-for-byte identical
            prompt_file = db.resolve_path(asset["promptPath"])
            self.assertEqual(prompt_file.read_bytes().decode("utf-8"), verbatim)

            # Toggle star and verify filtering
            updated = db.update_asset(asset["id"], starred=True, tags=["人像", "胶片"])
            self.assertIsNotNone(updated)
            self.assertTrue(updated["starred"])
            self.assertEqual(updated["tags"], ["人像", "胶片"])

            starred_res = db.list_assets(starred=True)
            self.assertEqual(starred_res["total"], 1)
            self.assertEqual(starred_res["items"][0]["id"], asset["id"])

            liked_res = db.list_assets(liked=True, query="胶片")
            self.assertEqual(liked_res["total"], 1)

            meta = json.loads(db.resolve_path(asset["metaPath"]).read_text(encoding="utf-8"))
            self.assertTrue(meta["starred"])
            self.assertTrue(meta["liked"])
            self.assertEqual(meta["tags"], ["人像", "胶片"])

    def test_importer_matches_prompts_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            curated_dir = ws / "资产" / "提示词图库" / "精选图文"
            curated_dir.mkdir(parents=True)
            (curated_dir / "001-demo.png").write_bytes(TINY_PNG)
            (curated_dir / "001-demo.txt").write_text("Demo prompt line 1\nLine 2", encoding="utf-8")
            (curated_dir / "catalog.json").write_text(
                json.dumps([{"id": "001-demo", "title": "示例图文", "image": "assets/001-demo.png", "tags": ["测试"]}], ensure_ascii=False),
                encoding="utf-8",
            )

            yijian_dir = ws / "资产" / "衣见与穿搭" / "历史成片"
            yijian_dir.mkdir(parents=True)
            import zlib, struct

            def make_png(rgb: tuple[int, int, int]) -> bytes:
                def chunk(tag: bytes, data: bytes) -> bytes:
                    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
                ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
                idat = zlib.compress(b"\x00" + bytes(rgb))
                return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")

            (yijian_dir / "20261030-104357-秋日穿搭-AUT-0003-f50e58438aa3.png").write_bytes(make_png((12, 34, 56)))

            db = StudioDB(ws / "功能" / "data" / "studio.db", ws / "资产" / "工作台生成", workspace_root=ws)
            first = import_workspace_assets(db, ws)
            self.assertEqual(first["inserted"], 2)
            self.assertEqual(first["errors"], 0)

            listed = db.list_assets()
            self.assertEqual(listed["total"], 2)
            with_prompt = db.list_assets(has_prompt=True)
            self.assertEqual(with_prompt["total"], 1)
            self.assertEqual(with_prompt["items"][0]["prompt"], "Demo prompt line 1\nLine 2")

            # User stars the imported asset; re-importing must preserve starred state
            aid = with_prompt["items"][0]["id"]
            db.update_asset(aid, starred=True, liked=True)
            second = import_workspace_assets(db, ws)
            self.assertEqual(second["inserted"], 0)
            self.assertEqual(second["skipped"], 2)
            kept = db.get_asset(aid)
            self.assertTrue(kept["starred"])
            self.assertTrue(kept["liked"])


if __name__ == "__main__":
    unittest.main()
