"""Regression coverage for editable standalone prompts and historical imports."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from server.app import StudioContext, make_handler
from server.db import StudioDB
from server.generator import GenerationError
from test_api_and_jobs import FakeHandlerMixin


class TestPromptLibrary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "assets")
        self.handler = make_handler(StudioContext(self.db, root))

    def req(self, method, path, body=None):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, method, path, body)
        return status, json.loads(raw)

    def test_crud_persists_and_preserves_text(self):
        prompt = "灯下的人\n  举起茶杯。\n"
        status, item = self.req("POST", "/api/prompts", {"title": "  夜读 ", "prompt": prompt})
        self.assertEqual(status, 201)
        self.assertEqual(set(item), {"id", "title", "prompt", "source", "createdAt", "updatedAt", "sourceJobId", "activeJobId", "categories"})
        self.assertEqual((item["title"], item["prompt"], item["source"]), ("夜读", prompt, "手动"))
        route = "/api/prompts/" + item["id"]
        status, renamed = self.req("PATCH", route, {"title": "灯下", "updatedAt": item["updatedAt"]})
        self.assertEqual((status, renamed["title"], renamed["prompt"]), (200, "灯下", prompt))
        status, edited = self.req("PATCH", route, {"prompt": "灯灭了。", "updatedAt": renamed["updatedAt"]})
        self.assertEqual((status, edited["title"], edited["prompt"]), (200, "灯下", "灯灭了。"))
        reopened = StudioDB(self.db.db_path, self.db.assets_dir)
        self.assertEqual(reopened.list_prompts(), {"items": [edited], "total": 1})
        self.assertEqual(self.req("DELETE", route, {"updatedAt": edited["updatedAt"]}), (200, {"deleted": True, "id": item["id"]}))
        self.assertEqual(reopened.list_prompts(), {"items": [], "total": 0})
        self.assertEqual(self.req("DELETE", route, {"updatedAt": edited["updatedAt"]})[0], 404)
        self.assertEqual(self.req("PATCH", route, {"title": "改名", "updatedAt": edited["updatedAt"]})[0], 404)
        self.assertEqual(self.db.list_assets(limit=1)["total"], 0)

    def test_matching_literal_queries_and_paginated_count(self):
        self.db.import_prompts([
            {"title": "Glass", "prompt": "物件 A_50% ", "source": "窗边"},
            {"title": "木桌", "prompt": "GLASS C", "source": "桌面"},
            {"title": "白布", "prompt": "布料", "source": "glass"},
        ])
        def search(**params):
            status, result = self.req("GET", "/api/prompts?" + urlencode(params))
            self.assertEqual(status, 200)
            return result
        page = search(q="gLass", offset=1, limit=1)
        all_items = search(q="glass")
        self.assertEqual((page["total"], len(page["items"])), (3, 1))
        self.assertEqual(page["items"], all_items["items"][1:2])
        self.assertEqual(search(q="A_50%")["items"][0]["title"], "Glass")
        self.assertEqual(search(q="_")["total"], 1)
        self.assertEqual(search(q="%")["total"], 1)
        self.assertEqual(search(q="' OR 1=1 --")["total"], 0)
        self.assertEqual(search(q="glass", offset=5), {"items": [], "total": 3})

    def test_category_applies_before_paging_and_follows_content_edits(self):
        items = self.db.create_prompts([
            {"title": "习作一", "prompt": "窗边年轻女子的真人写真"},
            {"title": "习作二", "prompt": "一只白瓷花瓶的静物摄影"},
            {"title": "习作三", "prompt": "逆光下的男性肖像摄影"},
        ], "manual")["items"]
        def by_category(category, **options):
            return self.req("GET", "/api/prompts?" + urlencode({"category": category, **options}))
        status, page = by_category("人像写真", q="习作", offset=1, limit=1)
        self.assertEqual((status, page["total"], page["items"]), (200, 2, [items[0]]))
        changed = self.db.update_prompt(items[0]["id"], {"prompt": "角色的正侧背三视图"})
        self.assertEqual(changed["categories"], ["三视图"])
        self.assertEqual(by_category("人像写真")[1]["items"], [items[2]])
        self.assertEqual(by_category("三视图")[1]["items"], [changed])
        self.assertEqual(self.db.get_prompt_by_text(changed["prompt"]), changed)
        self.assertIsNone(self.db.get_prompt_by_text(items[0]["prompt"]))
        self.assertEqual(by_category("未知分类")[0], 400)

    def test_failed_queue_entry_uses_category_snapshot_until_edited(self):
        self.db.create_job(mode="text2img", title="试拍", prompt="窗前的静物", status="failed",
                           params={"promptCategories": ["人物插画"]})
        item, = self.db.list_prompts(category="人物插画")["items"]
        self.assertEqual(item["categories"], ["人物插画"])
        edited = self.db.update_prompt(item["id"], {"prompt": "书桌上白瓷花瓶的静物摄影"})
        self.assertEqual(edited["categories"], ["其他素材"])
        self.assertEqual(self.db.list_prompts(category="人物插画")["total"], 0)

    def test_batch_preserves_originals_and_skips_existing_and_repeated_entries(self):
        original = self.db.create_prompt("旧条目", "树上的鸟")
        prompt = "  夜里的\n  火车站。\n"
        items = [
            {"title": "旧条目的新标题", "prompt": "树上的鸟 "},
            {"title": "  夜车  ", "prompt": prompt},
            {"title": "相同内容", "prompt": "夜里的 火车站。"},
            {"title": "田野", "prompt": "风吹过绿色的田野"},
        ]
        batch = {"items": items, "mode": "ai"}
        status, saved = self.req("POST", "/api/prompts/batch", batch)
        self.assertEqual((status, saved["skipped"]), (201, 2))
        self.assertEqual([(p["title"], p["prompt"], p["source"]) for p in saved["items"]],
                         [("夜车", prompt, "AI 生成"), ("田野", items[3]["prompt"], "AI 生成")])
        self.assertEqual(self.req("POST", "/api/prompts/batch", batch), (200, {"items": [], "skipped": 4}))
        self.assertIn(original, self.db.list_prompts()["items"])

    def test_batch_rejects_invalid_rows_atomically_and_enforces_limits(self):
        row = {"title": "原文", "prompt": "一盏路灯"}
        for items in (None, [], [row] * 101, [row, {}], [row, {**row, "source": "外部"}],
                      [row, {"title": "空", "prompt": "\u200b  "}]):
            with self.subTest(items=len(items) if isinstance(items, list) else None):
                self.assertEqual(self.req("POST", "/api/prompts/batch", {"items": items, "mode": "manual"})[0], 400)
                self.assertEqual(self.db.list_prompts()["total"], 0)
        for payload in ({"items": [row]}, {"items": [row], "mode": []}, {"items": [row], "mode": "other"}):
            self.assertEqual(self.req("POST", "/api/prompts/batch", payload)[0], 400)
        status, saved = self.req("POST", "/api/prompts/batch", {"items": [row] * 100, "mode": "manual"})
        self.assertEqual((status, saved["skipped"], saved["items"][0]["source"]), (201, 99, "手动"))

    def test_parallel_batch_submission_returns_unique_new_items(self):
        items = [{"title": str(n), "prompt": f"提示词 {n}"} for n in range(3)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.db.create_prompts(items, "manual"), range(2)))
        self.assertEqual(sorted((len(r["items"]), r["skipped"]) for r in results), [(0, 3), (3, 0)])
        self.assertEqual(self.db.list_prompts()["total"], 3)

    def test_drafts_return_to_client_without_saving_and_surface_provider_error(self):
        result = {"items": [{"title": "晨光", "prompt": "晨光投向窗台。"}], "textModel": "test-model"}
        request = {"brief": "窗边的光线", "count": 1}
        with mock.patch("server.app.generate_library_drafts", return_value=result) as generate:
            self.assertEqual(self.req("POST", "/api/prompts/draft", {"brief": "缺少条数"})[0], 400)
            generate.assert_not_called()
            self.assertEqual(self.req("POST", "/api/prompts/draft", request), (200, result))
            generate.assert_called_once_with(request["brief"], request["count"])
        with mock.patch("server.app.generate_library_drafts", side_effect=GenerationError("模型暂时不可用", status=503)):
            self.assertEqual(self.req("POST", "/api/prompts/draft", request), (503, {"error": "模型暂时不可用"}))
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_validation_local_origin_and_duplicate_conflicts(self):
        _, first = self.req("POST", "/api/prompts", {"title": "A", "prompt": " 白 衣\n"})
        route = "/api/prompts/" + first["id"]
        for fields in ({}, {"title": "A"}, {"title": "", "prompt": "x"}, {"title": 2, "prompt": "x"},
                       {"title": "A", "prompt": "\u200b \t"}, {"title": "A", "prompt": "x", "source": "伪造"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.req("POST", "/api/prompts", fields)[0], 400)
        for fields in ({}, {"source": "改来源"}, {"prompt": None}, {"title": "\t"}, {"prompt": ["wrong"]}):
            with self.subTest(fields=fields):
                self.assertEqual(self.req("PATCH", route, {**fields, "updatedAt": first["updatedAt"]})[0], 400)
        for query in ("limit=-1", "limit=1001", "offset=-1", "offset=invalid", "offset=9999999999999999999999"):
            self.assertEqual(self.req("GET", "/api/prompts?" + query)[0], 400)
        for method, path, fields in (
            ("GET", "/api/prompts", None), ("POST", "/api/prompts", {"title": "A", "prompt": "x"}),
            ("POST", "/api/prompts/batch", {}), ("POST", "/api/prompts/draft", {}),
            ("PATCH", route, {"title": "X"}), ("DELETE", route, None),
        ):
            with self.subTest(method=method), mock.patch.object(self.handler, "_check_local_origin", return_value=False):
                self.assertEqual(self.req(method, path, fields)[0], 403)
        duplicate = {"title": "另一个标题", "prompt": "白\u200b    衣"}
        status, reused = self.req("POST", "/api/prompts", duplicate)
        self.assertEqual((status, reused["id"], reused["deduplicated"]), (200, first["id"], True))
        _, second = self.req("POST", "/api/prompts", {"title": "B", "prompt": "蓝衣"})
        status, merged = self.req("PATCH", "/api/prompts/" + second["id"], {**duplicate, "updatedAt": second["updatedAt"]})
        self.assertEqual((status, merged["id"], merged["title"], merged["deduplicated"]), (200, first["id"], "A", True))
        self.assertEqual(self.db.list_prompts()["total"], 1)

    def test_import_does_not_resurrect_user_edits_or_deletions(self):
        entries = [
            {"title": "已有", "prompt": "白色  外衣", "source": "图库"},
            {"title": "编辑", "prompt": "\n 红色外衣 \n", "source": "图库"},
            {"title": "删除", "prompt": "蓝色外衣", "source": "图库"},
            {"title": "重复来源", "prompt": "蓝色外衣", "source": "文件夹"},
        ]
        manual = self.db.create_prompt("手动标题", "白色 外衣")
        self.assertEqual(self.db.import_prompts(entries), {"inserted": 2, "skipped": 2})
        items = {p["title"]: p for p in self.db.list_prompts()["items"]}
        self.assertEqual(items["手动标题"], manual)
        self.assertEqual(items["编辑"]["prompt"], entries[1]["prompt"])
        self.db.update_prompt(items["编辑"]["id"], {"prompt": "橙色外衣"})
        self.db.delete_prompt(items["删除"]["id"])
        self.db.delete_prompt(manual["id"])
        reopened = StudioDB(self.db.db_path, self.db.assets_dir)
        self.assertEqual(reopened.import_prompts(entries), {"inserted": 0, "skipped": 4})
        self.assertEqual([p["prompt"] for p in reopened.list_prompts()["items"]], ["橙色外衣"])

    def test_import_rolls_back_interrupted_run_and_deduplicates_concurrent_runs(self):
        entries = [{"title": str(n), "source": "语料", "prompt": f"原文 {n}"} for n in range(3)]
        def interrupted():
            yield entries[0]
            raise RuntimeError("读取中断")
        with self.assertRaises(RuntimeError):
            self.db.import_prompts(interrupted())
        self.assertEqual(self.db.list_prompts()["total"], 0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.db.import_prompts, [entries, entries]))
        self.assertEqual(sorted(r["inserted"] for r in results), [0, 3])
        self.assertEqual(sorted(r["skipped"] for r in results), [0, 3])
        self.assertEqual(self.db.list_prompts()["total"], 3)
