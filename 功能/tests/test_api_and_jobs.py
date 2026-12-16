"""In-process HTTP handler, delete, AI prompt assist & async job tests for Image Studio."""

from __future__ import annotations

import base64
import io
import json
import sqlite3
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from server import app as server_app
from server import generator
from server.db import StudioDB
from server.image_prompt_cleanup import clean_image_prompt


TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\nIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
TINY_DATA_URL = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
UPLOADED_DATA_URL = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


class FakeHandlerMixin:
    """Drive BaseHTTPRequestHandler methods directly without opening a TCP socket."""

    @staticmethod
    def invoke(handler_cls, method: str, path: str, body: dict | None = None) -> tuple[int, bytes, dict]:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
        headers = {
            "Host": "127.0.0.1:8780",
            "Origin": "http://127.0.0.1:8780",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(raw_body))

        instance = handler_cls.__new__(handler_cls)
        instance.path = path
        instance.headers = headers
        instance.rfile = io.BytesIO(raw_body)
        instance.wfile = io.BytesIO()
        instance.server = SimpleNamespace(server_port=8780)
        captured_status = [200]
        captured_headers: dict[str, str] = {}

        def send_response(code, message=None):
            captured_status[0] = code

        def send_header(key, value):
            captured_headers[key] = value

        def end_headers():
            pass

        instance.send_response = send_response
        instance.send_header = send_header
        instance.end_headers = end_headers

        getattr(instance, f"do_{method}")()
        return captured_status[0], instance.wfile.getvalue(), captured_headers


class TestApiAndJobs(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        db = StudioDB(root / "data" / "studio.db", root / "ws" / "资产" / "工作台生成", workspace_root=root / "ws")
        self.ctx = server_app.StudioContext(db=db, workspace_root=root / "ws")
        self.handler_cls = server_app.make_handler(self.ctx)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, bytes, dict]:
        return FakeHandlerMixin.invoke(self.handler_cls, method, path, body)

    def test_prompt_quick_generate_is_idempotent_and_consumes_only_the_successful_item(self):
        item = self.ctx.db.create_prompt("窗边一角", "  两把椅子，靠窗。\n")
        route = f"/api/prompts/{item['id']}/generate"
        request = {"requestId": str(uuid.uuid4()), "updatedAt": item["updatedAt"]}
        with mock.patch.object(generator, "_start_generation_job") as start:
            status, raw, _ = self._req("POST", route, request)
            submitted = json.loads(raw)
            self.assertEqual((status, submitted["id"], submitted["title"], submitted["mode"]),
                             (202, request["requestId"], item["title"], "text2img"))
            self.assertEqual(submitted["params"]["libraryPromptId"], item["id"])
            self.assertEqual(submitted["params"]["modelProfile"], "standard")
            self.assertEqual(submitted["prompt"], item["prompt"])
            for body in (request, {"updatedAt": item["updatedAt"]}):
                status, raw, _ = self._req("POST", route, body)
                self.assertEqual((status, json.loads(raw)["id"]), (202, submitted["id"]))
            start.assert_called_once()
            self.assertEqual(self.ctx.db.get_prompt(item["id"])["activeJobId"], submitted["id"])
            args = start.call_args
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"image": TINY_DATA_URL, "model": "test-image"}) as bridge:
            generator._start_generation_job(*args.args, **args.kwargs)
            finished = self._wait_prompt_job(submitted["id"])
        self.assertEqual(finished["status"], "completed", finished.get("error"))
        self.assertEqual(self.ctx.db.get_asset(finished["assetId"])["title"], item["title"])
        self.assertIsNone(self.ctx.db.get_prompt(item["id"]))
        bridge.assert_called_once()
        self.assertEqual(self._req("POST", route, {"updatedAt": item["updatedAt"]})[0], 404)
        status, raw, _ = self._req("POST", route, request)
        self.assertEqual((status, json.loads(raw)["id"]), (202, submitted["id"]))
        other = self.ctx.db.create_prompt("另一条", "另一段正文")
        self.assertEqual(self._req("POST", f"/api/prompts/{other['id']}/generate", request)[0], 409)
        self.assertEqual(self._req("POST", f"/api/prompts/{other['id']}/generate", {"requestId": "bad", "updatedAt": other["updatedAt"]})[0], 400)

    def test_concurrent_prompt_quick_generates_schedule_only_one_job(self):
        item = self.ctx.db.create_prompt("夜雨", "车窗外有雨。")
        path = f"/api/prompts/{item['id']}/generate"
        barrier = threading.Barrier(4)

        def click():
            barrier.wait(timeout=5)
            return self._req("POST", path, {"requestId": str(uuid.uuid4()), "updatedAt": item["updatedAt"]})

        with mock.patch.object(generator, "_start_generation_job") as start, ThreadPoolExecutor(4) as workers:
            clicks = [workers.submit(click) for _ in range(4)]
            responses = [future.result() for future in clicks]
        self.assertTrue(all(status in (202, 409) for status, _, _ in responses))
        accepted = {json.loads(raw)["id"] for status, raw, _ in responses if status == 202}
        self.assertEqual(len(accepted), 1)
        start.assert_called_once()

    def test_failed_prompt_quick_generate_keeps_original_image_and_current_edited_text(self):
        text = "把袖口绣成红色。"
        payload = {"prompt": text, "size": "1536x1024",
                   "references": [{"kind": "upload", "name": "原衣.png", "dataUrl": UPLOADED_DATA_URL}]}
        with mock.patch.object(generator, "call_local_chatgpt", side_effect=generator.GenerationError("模拟图片端失败")):
            status, raw, _ = self._req("POST", "/api/jobs", payload)
            self.assertEqual(status, 202)
            original = self._wait_prompt_job(json.loads(raw)["id"])
        self.assertEqual(original["status"], "failed")
        item, = self.ctx.db.list_prompts()["items"]
        self.assertEqual((item["prompt"], item["sourceJobId"]), (text, original["id"]))
        edited = "把袖口绣成蓝色。"
        item = self.ctx.db.update_prompt(item["id"], {"prompt": edited, "title": "新袖口"})
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"image": TINY_DATA_URL, "model": "test-image"}) as bridge:
            status, raw, _ = self._req("POST", f"/api/prompts/{item['id']}/generate", {"updatedAt": item["updatedAt"]})
            self.assertEqual(status, 202, raw)
            finished = self._wait_prompt_job(json.loads(raw)["id"])
        self.assertEqual((finished["status"], finished["mode"], finished["title"], finished["prompt"]),
                         ("completed", "img2img", "新袖口", edited))
        self.assertEqual((finished["params"]["sourceJobId"], finished["params"]["libraryPromptId"]),
                         (original["id"], item["id"]))
        actual = bridge.call_args.args[0]
        self.assertEqual((actual["prompt"], actual["size"], actual["references"]),
                         (clean_image_prompt(edited), payload["size"], [UPLOADED_DATA_URL]))
        self.assertIsNone(self.ctx.db.get_prompt(item["id"]))

    def test_recovered_missing_image_reference_requires_reselection(self):
        failed = self.ctx.db.create_job(mode="img2img", title="原版图生图", prompt="更换帽子",
                                        params={"referencesMeta": [{"kind": "upload", "name": "旧帽子.png"}]})
        self.ctx.db.update_job(failed["id"], status="failed", error="生成失败")
        item, = self.ctx.db.list_prompts()["items"]
        with mock.patch.object(generator, "_start_generation_job") as start:
            status, raw, _ = self._req("POST", f"/api/prompts/{item['id']}/generate", {"updatedAt": item["updatedAt"]})
            self.assertEqual(status, 409)
            self.assertIn("重新上传", json.loads(raw)["error"])
            start.assert_not_called()
        self.assertIsNotNone(self.ctx.db.get_prompt(item["id"]))

    def test_generation_rejects_unwritable_output_before_model_call(self) -> None:
        with mock.patch.object(generator.tempfile, 'TemporaryFile', side_effect=PermissionError('denied')), mock.patch.object(generator, 'call_local_chatgpt') as bridge:
            status, raw, _ = self._req('POST', '/api/jobs', {'prompt': '权限测试'})
        self.assertEqual(status, 503)
        self.assertIn('尚未提交生图', json.loads(raw)['error'])
        self.assertEqual(self.ctx.db.list_jobs(), [])
        bridge.assert_not_called()

    def test_permission_lost_after_generation_explains_save_failure(self) -> None:
        with mock.patch.object(generator, 'call_local_chatgpt', return_value={'image': TINY_DATA_URL, 'model': 'test-image'}), mock.patch.object(self.ctx.db, 'save_bundle_asset', side_effect=PermissionError('denied')):
            status, raw, _ = self._req('POST', '/api/jobs', {'prompt': '权限测试'})
            self.assertEqual(status, 202)
            job_id = json.loads(raw)['id']
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                job = self.ctx.db.get_job(job_id)
                if job['status'] == 'failed':
                    break
                time.sleep(.01)
            self.assertEqual(job['status'], 'failed')
            self.assertIn('生图服务已返回图片', job['error'])
            self.assertIn('未入库', job['error'])
            self.assertEqual(job['params']['model'], 'test-image')

    def test_content_categories_combine_with_tags_search_and_groups(self) -> None:
        def listed(query=""):
            status, body, _ = self._req("GET", "/api/assets" + query)
            self.assertEqual(status, 200)
            return json.loads(body)

        empty_counts = listed()["categoryCounts"]
        self.assertEqual(empty_counts, dict.fromkeys(["人像写真", "人物插画", "三视图", "无模特服装", "日常分镜",
                                                     "其他素材", "待归类"], 0))
        for title, group, tags in [
            ("室内合照", "下载导入", ["人像写真", "三视图", "batch-old"]),
            ("街头", "下载导入", ["人像写真", "街头", "礼服", "喜欢", "batch-old"]),
            ("室内样本", "手动上传", ["三视图参考", "batch-old"]),
            ("空标签", "手动上传", []),
        ]:
            self.ctx.db.save_bundle_asset(title=title, prompt="", source_group=group, tags=tags, image_bytes=TINY_PNG)
        single = listed("?category=人像写真&tag=batch-old&q=室内&source_group=下载导入")
        self.assertEqual([r["title"] for r in single["items"]], ["室内合照"])
        self.assertEqual(single["categoryCounts"], {**empty_counts, "人像写真": 2, "三视图": 1, "待归类": 2})
        self.assertEqual(listed("?tag=batch-old")["total"], 3)
        combination = "?category=人像写真&tag=街头&tag=礼服"
        self.assertEqual([r["title"] for r in listed(combination)["items"]], ["街头"])
        self.assertEqual(listed(combination)["filteredTagCounts"], {"人像写真": 1, "街头": 1, "礼服": 1, "batch-old": 1})
        self.assertEqual(listed(combination + "&tag=喜欢&tag=礼服")["total"], 1)
        self.assertEqual(listed(combination + "&liked=0&tag=喜欢")["total"], 0)
        self.assertEqual(listed("?category=三视图&tag=街头&tag=礼服")["total"], 0)
        self.assertEqual(listed("?tag=batch-old&tag=不存在")["total"], 0)
        self.assertEqual(listed("?tag=batch-old&tag=不存在")["filteredTagCounts"], {})
        self.assertEqual(self.ctx.db.list_assets(tag="batch-old")["total"], 3)
        for query in ("", "&q=人像写真 下载导入"):
            page = listed("?category=人像写真&tag=batch-old&limit=1&offset=1" + query)
            self.assertEqual((page["total"], len(page["items"])), (2, 1))
            self.assertEqual(page["filteredTagCounts"], {"人像写真": 2, "三视图": 1, "街头": 1, "礼服": 1, "batch-old": 2})
            self.assertEqual(dict((t["name"], t["count"]) for t in page["tags"])["batch-old"], 3)
        full = listed("?limit=1")
        self.assertEqual(full["filteredTagCounts"], {t["name"]: t["count"] for t in full["tags"]})
        missing = listed("?category=待归类&tag=batch-old&source_group=手动上传")
        self.assertEqual([r["title"] for r in missing["items"]], ["室内样本"])
        asset_id = missing["items"][0]["id"]
        action = {"assetIds": [asset_id], "action": "add_tag", "tag": "待归类"}
        self.assertEqual(self._req("POST", "/api/assets/selection", action)[0], 400)
        self.assertEqual(self._req("POST", "/api/assets/selection", {**action, "tag": "其他素材"})[0], 200)
        self.assertEqual(listed("?category=待归类")["categoryCounts"]["待归类"], 1)
        self.assertEqual(listed("?category=其他素材")["items"][0]["id"], asset_id)
        for name in ("漫剧", "漫剧人物", "漫剧场景", "神祇", "batch-old"):
            self.assertEqual(self._req("GET", "/api/assets?category=" + name)[0], 400)

    def test_reveal_uses_the_registered_image_and_reports_missing_files(self) -> None:
        asset = self.ctx.db.save_bundle_asset(title="访达样本", prompt="", image_bytes=TINY_PNG)
        url = f"/api/assets/{asset['id']}/reveal"
        image = self.ctx.db.resolve_path(asset["imagePath"])
        with mock.patch.object(server_app.sys, "platform", "darwin"), mock.patch.object(server_app.subprocess, "run") as launch:
            self.assertEqual(self._req("POST", url, {"path": "/ignored"})[0], 200)
            self.assertEqual(launch.call_args.args[0], ["/usr/bin/open", "-R", str(image)])
            launch.side_effect = OSError("Finder unavailable")
            self.assertEqual(self._req("POST", url)[0], 503)
            launch.reset_mock()
            image.unlink()
            self.assertEqual(self._req("POST", url)[0], 404)
            self.assertEqual(self._req("POST", "/api/assets/missing/reveal")[0], 404)
            launch.assert_not_called()

    def test_import_suggestions_preview_uses_actual_image_without_saving(self):
        route = "/api/assets/import-suggestions"
        garment = "米白色针织围巾，流苏沿底边垂下。"
        composition = "围巾在深色桌面中央平铺。"
        prompt = f"构图：{composition}\n\n服装：{garment}"
        expected = (
            "## 人物：\n\n## 身材：\n\n## 表情：\n\n## 姿态：\n\n"
            f"## 服装：{garment}\n\n## 场景：\n\n## 光线：\n\n## 构图：{composition}\n\n"
            "## 相机参数：\n\n## 画面质感："
        )
        response = {"title": " 米白流苏围巾 ", "prompt": prompt, "categories": ["模特", "漫剧", "漫剧人物", "漫剧场景", "神祇", "无模特服装"], "tags": [
            " 平铺穿搭 ", "针织", "平铺穿搭", "喜欢", "模特", "下载导入", "batch-test",
        ]}
        with mock.patch.object(generator, "call_local_chatgpt", return_value={
            "text": "```json\n" + json.dumps(response, ensure_ascii=False) + "\n```",
            "model": "served-vision", "modelSource": "response",
        }) as bridge:
            status, raw, _ = self._req("POST", route, {"dataUrl": TINY_DATA_URL})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw), {
            "title": "米白流苏围巾", "prompt": expected,
            "categories": ["无模特服装"], "tags": ["平铺穿搭", "针织"],
            "textProfile": "astra", "textModel": "served-vision", "textModelSource": "response",
        })
        bridge.assert_called_once()
        payload = bridge.call_args.args[0]
        self.assertIn(generator.DESCRIBE_TASK, payload["prompt"])
        self.assertEqual(payload["references"], [TINY_DATA_URL])
        self.assertEqual(payload["modelPolicy"], generator.configured_text_policy(None)[1])
        self.assertEqual(self.ctx.db.list_assets()["total"], 0)
        self.assertEqual(self.ctx.db.list_jobs(), [])
        self.assertEqual(list(self.ctx.db.assets_dir.iterdir()), [])

        # Saving the suggested draft preserves both visible axes and all ten headings.
        status, raw, _ = self._req("POST", "/api/assets/upload", {
            "dataUrl": TINY_DATA_URL, "title": "围巾", "prompt": expected, "tags": ["无模特服装"],
        })
        self.assertEqual(status, 200, raw)
        asset = json.loads(raw)
        self.assertEqual(asset["prompt"], expected)
        status, raw, _ = self._req("GET", "/api/mix/catalog?profile=portrait")
        self.assertEqual(status, 200, raw)
        record = next(row for row in json.loads(raw)["items"] if row["id"] == "asset:" + asset["id"])
        self.assertEqual(record["parts"], {"outfit": garment, "composition": composition})
        status, raw, _ = self._req("POST", "/api/mix/preview", {
            "profile": "portrait", "records": {record["id"]: record["revision"]},
            "axes": ["outfit", "composition"], "owners": {"outfit": record["id"]},
        })
        self.assertEqual(status, 200, raw)
        self.assertEqual([dim["text"] for dim in json.loads(raw)["plans"][0]["dimensions"]],
                         [garment, composition])

    def test_import_upload_preserves_user_supplied_prompt_verbatim(self):
        supplied = "  自写原词：不要整理\n\n  第二段\t\n"
        status, raw, _ = self._req("POST", "/api/assets/upload", {
            "dataUrl": TINY_DATA_URL, "title": "原词", "prompt": supplied,
        })
        self.assertEqual(status, 200, raw)
        asset = json.loads(raw)
        self.assertEqual(asset["prompt"], supplied)
        self.assertEqual(self.ctx.db.resolve_path(asset["promptPath"]).read_bytes(), supplied.encode())

    def test_import_suggestions_rejects_bad_images_and_model_output(self):
        route = "/api/assets/import-suggestions"
        with mock.patch.object(generator, "call_local_chatgpt") as bridge:
            for image in (None, {}, "data:image/png;base64,dGV4dA=="):
                with self.subTest(image=image):
                    self.assertEqual(self._req("POST", route, {"dataUrl": image})[0], 400)
            too_large = base64.b64encode(TINY_PNG.ljust(8_000_001, b"\0")).decode("ascii")
            self.assertEqual(self._req("POST", route, {"dataUrl": "data:image/png;base64," + too_large})[0], 400)
            bridge.assert_not_called()
            valid = {"title": "红色方块", "prompt": "构图：画面中央的红色方块。", "categories": [], "tags": []}
            bad_fields = ({"categories": "人像写真"}, {"tags": [123]}, {"title": []}, {"prompt": {}},
                          {"title": "  "}, {"prompt": "\n "}, {"prompt": "无法辨认。"}, {"prompt": "## 构图："})
            incomplete = [{k: v for k, v in valid.items() if k != field} for field in ("title", "prompt")]
            bad_values = [valid | fields for fields in bad_fields] + incomplete
            for output in ["无法辨认", "[]", *(json.dumps(item) for item in bad_values)]:
                with self.subTest(output=output):
                    bridge.return_value = {"text": output, "model": "served-vision"}
                    self.assertEqual(self._req("POST", route, {"dataUrl": TINY_DATA_URL})[0], 502)
            bridge.return_value = {"text": json.dumps(valid), "model": "served-vision"}
            status, raw, _ = self._req("POST", route, {"dataUrl": TINY_DATA_URL})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["categories"], [])
            self.assertEqual(json.loads(raw)["tags"], [])
            bridge.return_value = {"text": json.dumps(valid)}
            self.assertEqual(self._req("POST", route, {"dataUrl": TINY_DATA_URL})[0], 502)

    def test_upload_star_filter_zip_ai_prompt_and_delete(self) -> None:
        raw_description = "## 服装：针织长裙\n袖口有两条白线\n## 人物：短发"
        prompt = generator.format_portrait_description(raw_description)
        status, raw, _ = self._req(
            "POST",
            "/api/assets/upload",
            {
                "dataUrl": TINY_DATA_URL,
                "title": "手动资产A",
                "prompt": "",
                "tags": ["测试"],
                "starred": False,
                "liked": False,
            },
        )
        self.assertEqual(status, 200)
        created = json.loads(raw)
        aid = created["id"]
        self.assertFalse(created["hasPrompt"])

        path = f"/api/assets/{aid}"
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"text": raw_description, "model": "test"}):
            status, raw, _ = self._req("POST", f"{path}/ai-describe", {"async": True, "autoSave": True})
            self.assertEqual(status, 202)
            job = self._wait_prompt_job(json.loads(raw)["id"])
            self.assertEqual(job["status"], "completed")
            self.assertEqual(job["asset"]["prompt"], prompt)
            self.assertNotIn("preview" + "Token", job)

        # Toggle star & like via PATCH
        status, raw, _ = self._req("PATCH", f"/api/assets/{aid}", {"starred": True, "liked": True})
        self.assertEqual(status, 200)
        patched = json.loads(raw)
        self.assertTrue(patched["starred"])
        self.assertTrue(patched["liked"])

        # Search filtering with starred=1
        status, raw, _ = self._req("GET", "/api/assets?starred=1&q=手动资产A")
        self.assertEqual(status, 200)
        listed = json.loads(raw)
        self.assertEqual(listed["total"], 1)

        # Download ZIP bundle containing prompt.txt + image.png + meta.json
        status, zip_bytes, _ = self._req("GET", f"/api/assets/{aid}/bundle")
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            names = set(zf.namelist())
            self.assertEqual(names, {"image.png", "prompt.txt", "meta.json"})
            self.assertEqual(zf.read("prompt.txt").decode("utf-8"), prompt)
            self.assertEqual(zf.read("image.png"), TINY_PNG)

        # Delete asset and verify DB + files removed
        img_file = self.ctx.db.resolve_path(patched["imagePath"])
        self.assertTrue(img_file.is_file())
        status, raw, _ = self._req("DELETE", f"/api/assets/{aid}")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["deleted"])
        self.assertIsNone(self.ctx.db.get_asset(aid))
        self.assertFalse(img_file.exists())

    def _wait_prompt_job(self, job_id: str) -> dict:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status, raw, _ = self._req("GET", f"/api/jobs/{job_id}")
            self.assertEqual(status, 200)
            job = json.loads(raw)
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.01)
        self.fail("Background prompt job did not finish")

    def test_direct_save_cas_and_failures(self) -> None:
        asset = self.ctx.db.save_bundle_asset(title="原稿", prompt="原文字", image_bytes=TINY_PNG)
        route = f"/api/assets/{asset['id']}/ai-describe"
        for body in ({}, {"async": True}, {"autoSave": True}, {"async": True, "autoSave": True, "confirm": False}, {"async": True, "autoSave": True, "discard": True}, {"async": True, "autoSave": True, "dry_run": False}):
            status, raw, _ = self._req("POST", route, body)
            self.assertEqual(status, 400)
            self.assertIn("识图只支持异步直存", json.loads(raw)["error"])
        release = threading.Event()
        started = threading.Event()
        def bridge(*args, **kwargs):
            started.set()
            release.wait(3)
            return {"text": "## 场景：窗边", "model": "test"}
        with mock.patch.object(generator, "call_local_chatgpt", side_effect=bridge):
            status, raw, _ = self._req("POST", route, {"async": True, "autoSave": True})
            self.assertEqual(status, 202)
            self.assertTrue(started.wait(2))
            self.ctx.db.update_asset(asset["id"], prompt="手动新稿")
            release.set()
            job = self._wait_prompt_job(json.loads(raw)["id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("识图期间已更新", job["error"])
        self.assertEqual(self.ctx.db.get_asset(asset["id"])["prompt"], "手动新稿")
        with self.ctx.db._connect() as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='prompt_versions'").fetchone())
        with mock.patch.object(generator, "call_local_chatgpt", side_effect=generator.GenerationError("模型失败", status=502)):
            _, raw, _ = self._req("POST", route, {"async": True, "autoSave": True})
            self.assertEqual(self._wait_prompt_job(json.loads(raw)["id"])["status"], "failed")
        self.assertEqual(self.ctx.db.get_asset(asset["id"])["prompt"], "手动新稿")
        self.assertEqual(self.ctx.db.resolve_path(asset["imagePath"]).read_bytes(), TINY_PNG)

    def test_describe_database_failure_does_not_change_prompt(self) -> None:
        asset = self.ctx.db.save_bundle_asset(title="数据库失败", prompt="旧值", image_bytes=TINY_PNG)
        route = f"/api/assets/{asset['id']}/ai-describe"
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"text": "## 场景：窗边", "model": "test"}), mock.patch.object(self.ctx.db, "update_asset", side_effect=OSError("数据库故障")) as update:
            status, raw, _ = self._req("POST", route, {"async": True, "autoSave": True})
            self.assertEqual(status, 202)
            self.assertEqual(self._wait_prompt_job(json.loads(raw)["id"])["status"], "failed")
            update.assert_called_once()
        self.assertEqual(self.ctx.db.get_asset(asset["id"])["prompt"], "旧值")
        self.assertEqual(self.ctx.db.resolve_path(asset["imagePath"]).read_bytes(), TINY_PNG)

    def test_unstructured_description_fails_without_replacing_the_asset_or_bundle(self) -> None:
        asset = self.ctx.db.save_bundle_asset(title="留存原词", prompt="逐字保留的原稿", image_bytes=TINY_PNG)
        bundle = self.ctx.db.resolve_path(asset["imagePath"]).parent
        meta_before = (bundle / "meta.json").read_bytes()
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"text": "深色头发，站在窗前。", "model": "test"}):
            status, raw, _ = self._req("POST", f"/api/assets/{asset['id']}/ai-describe", {"async": True, "autoSave": True})
            self.assertEqual(status, 202)
            job = self._wait_prompt_job(json.loads(raw)["id"])
        self.assertEqual((job["status"], job["params"]["textModel"]), ("failed", "test"))
        self.assertIn("十维", job["error"])
        self.assertEqual(self.ctx.db.get_asset(asset["id"])["prompt"], asset["prompt"])
        self.assertEqual((bundle / "prompt.txt").read_text(), asset["prompt"])
        self.assertEqual((bundle / "meta.json").read_bytes(), meta_before)

    def test_describe_partial_and_resync_bundle(self) -> None:
        asset = self.ctx.db.save_bundle_asset(title="文件同步", prompt="旧稿", image_bytes=TINY_PNG)
        bundle = self.ctx.db.resolve_path(asset['imagePath']).parent
        route = f"/api/assets/{asset['id']}/ai-describe"
        sync_route = f"/api/assets/{asset['id']}/sync-bundle"
        description = "## 光线：右侧柔光"
        with mock.patch.object(generator, 'call_local_chatgpt', return_value={'text': description, 'model': 'test'}), mock.patch.object(self.ctx.db, '_sync_bundle_files', side_effect=OSError('disk error')):
            status, raw, _ = self._req('POST', route, {'async': True, 'autoSave': True})
            self.assertEqual(status, 202)
            job = self._wait_prompt_job(json.loads(raw)['id'])
            self.assertEqual(job['status'], 'partial')
            self.assertEqual(job['error'], '已入库，但资产文件同步失败。请点「重新同步」重试。')
            self.assertEqual(job['asset']['prompt'], generator.format_portrait_description(description))
            self.assertEqual(self.ctx.db.get_asset(asset['id'])['prompt'], job['asset']['prompt'])
            self.assertEqual((bundle / 'prompt.txt').read_text(), '旧稿')
            self.assertEqual(self._req('POST', sync_route, {})[0], 500)
        status, raw, _ = self._req('POST', sync_route, {})
        self.assertEqual(status, 200)
        updated = json.loads(raw)
        self.assertEqual((bundle / 'prompt.txt').read_text(), updated['prompt'])
        self.assertEqual(json.loads((bundle / 'meta.json').read_text())['params'], updated['params'])
        self.assertEqual(self.ctx.db.get_job(job['id'])['status'], 'completed')
        self.assertEqual(self._wait_prompt_job(job['id'])['status'], 'completed')
        self.assertEqual(self._req('POST', '/api/assets/absent/sync-bundle', {})[0], 404)

    def test_default_text_model_auto_saves_and_records_actual_model(self) -> None:
        asset = self.ctx.db.save_bundle_asset(
            title="直存", prompt="旧描述", image_bytes=TINY_PNG, params={"model": "original-image-model"},
        )
        path = f"/api/assets/{asset['id']}/ai-describe"
        with mock.patch.object(generator, "call_local_chatgpt", return_value={
            "text": "## 构图：瓷杯占据画面中央", "model": "gpt-6.2-sol", "modelSource": "provider",
        }) as bridge:
            status, raw, _ = self._req("POST", path, {"async": True, "autoSave": True})
            self.assertEqual(status, 202)
            job = json.loads(raw)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                status, raw, _ = self._req("GET", f"/api/jobs/{job['id']}")
                self.assertEqual(status, 200)
                job = json.loads(raw)
                if job["status"] not in ("queued", "running"):
                    break
                time.sleep(0.01)
            self.assertEqual(job["status"], "completed")
            self.assertEqual(bridge.call_args.args[0]["modelPolicy"], {
                "primary": "gpt-6.3-astra", "fallbacks": ["gpt-6.2-astra", "gpt-6.2-sol"],
            })
            self.assertEqual(job["params"]["requestedModel"], "gpt-6.3-astra")
            self.assertEqual(job["params"]["textModel"], "gpt-6.2-sol")
            self.assertEqual(bridge.call_args.args[0]["instructions"], "")
        updated = self.ctx.db.get_asset(asset["id"])
        meta = json.loads(self.ctx.db.resolve_path(updated["metaPath"]).read_text())
        self.assertEqual(updated["prompt"], generator.format_portrait_description("## 构图：瓷杯占据画面中央"))
        self.assertEqual(updated["params"]["textModel"], "gpt-6.2-sol")
        self.assertEqual(updated["params"]["textProfile"], "astra")
        self.assertEqual(updated["params"]["model"], "original-image-model")
        self.assertEqual(meta["params"], updated["params"])
        self.assertEqual(self._req("POST", path, {
            "async": True, "autoSave": True, "textProfile": "missing",
        })[0], 400)

    def test_explicit_sol_and_legacy_text_only_configuration(self) -> None:
        asset = self.ctx.db.save_bundle_asset(title="Sol 测试", prompt="", image_bytes=TINY_PNG)
        route = f"/api/assets/{asset['id']}/ai-describe"

        def check_request(body, expected):
            with mock.patch.object(generator, "call_local_chatgpt", return_value={
                "text": "## 场景：桌面静物", "model": "provider-model",
            }) as bridge:
                status, raw, _ = self._req("POST", route, {"async": True, "autoSave": True, **body})
                self.assertEqual(status, 202)
                job = self._wait_prompt_job(json.loads(raw)["id"])
                self.assertEqual(job["status"], "completed")
                self.assertEqual(bridge.call_args.args[0]["modelPolicy"], expected)
                self.assertEqual(job["params"]["textProfile"], "sol")
                self.assertEqual(job["params"]["requestedModel"], expected["primary"])
                self.assertEqual(job["params"]["textModel"], "provider-model")

        check_request({"textProfile": "sol"}, {"primary": "gpt-6.2-sol", "fallbacks": []})
        legacy = {"primary": "legacy-text", "fallbacks": []}
        config = {"image": {"primary": "fixture-image", "fallbacks": []}, "text": legacy}
        path = Path(self.tmp.name) / "legacy-models.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        with mock.patch.dict(os.environ, {"STUDIO_MODELS_FILE": str(path)}):
            check_request({}, legacy)
            status, raw, _ = self._req("GET", "/api/health")
            self.assertEqual(status, 200)
            models = json.loads(raw)["models"]
            self.assertEqual(models["defaultTextProfile"], "sol")
            self.assertEqual(models["text"]["primary"], "legacy-text")

    def test_legacy_generation_profile_is_available_and_records_its_model(self) -> None:
        status, raw, _ = self._req("GET", "/api/health")
        self.assertEqual(status, 200)
        models = json.loads(raw)["models"]
        self.assertEqual(models["defaultTextProfile"], "astra")
        self.assertEqual(models["text"]["primary"], "gpt-6.3-astra")
        self.assertEqual(models["legacy"]["primary"], "gpt-image-2")
        self.assertCountEqual(models["textProfiles"], ["sol", "astra"])
        with mock.patch.object(generator, "call_local_chatgpt", return_value={
            "image": TINY_DATA_URL, "model": "gpt-image-2", "modelSource": "provider",
        }) as bridge:
            status, raw, _ = self._req("POST", "/api/jobs", {"prompt": "旧版静物", "modelProfile": "legacy"})
            self.assertEqual(status, 202)
            job = self._completed_image_job(json.loads(raw)["id"])
        self.assertEqual(bridge.call_args.args[0]["modelPolicy"], {"primary": "gpt-image-2", "fallbacks": []})
        asset = self.ctx.db.get_asset(job["assetId"])
        meta = json.loads(self.ctx.db.resolve_path(asset["metaPath"]).read_text())
        self.assertEqual(job["params"]["model"], "gpt-image-2")
        self.assertEqual(meta["params"]["model"], "gpt-image-2")

    def test_clarification_results_and_validation(self) -> None:
        base = {"understood": "女孩在街上", "explicit": ["女孩", "街上"], "implicit": [], "missing": ["构图"], "assumptions": [], "question": "", "clarifiedPrompt": "女孩在街上", "changes": [], "unchanged": True}
        raw_draft = "  女孩在街上\n"
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"text": "```json\n" + json.dumps(base, ensure_ascii=False) + "\n```", "model": "gpt-6.3-astra", "modelSource": "provider"}) as bridge:
            status, raw, _ = self._req("POST", "/api/prompt/assist", {"action": "enhance", "prompt": raw_draft, "module": "anime", "clarification": "补充", "references": [{"kind": "upload", "dataUrl": TINY_DATA_URL}]})
            self.assertEqual(status, 200)
            result = json.loads(raw)
            self.assertEqual(result["clarifiedPrompt"], raw_draft)
            self.assertEqual(result["changes"], [])
            self.assertEqual(result["question"], "")
            payload = bridge.call_args.args[0]
            self.assertEqual(payload["action"], "text")
            self.assertIn("日系厚涂", payload["instructions"])
            self.assertIn("补充", payload["prompt"])
            self.assertEqual(payload["references"], [TINY_DATA_URL])
            self.assertEqual(payload["modelPolicy"], {"primary": "gpt-6.3-astra", "fallbacks": ["gpt-6.2-astra", "gpt-6.2-sol"]})
            self.assertEqual(result["textProfile"], "astra")
            self.assertEqual(result["textModel"], "gpt-6.3-astra")
            recorded = self.ctx.db.get_job(result["taskId"])["params"]
            self.assertEqual(recorded["textProfile"], "astra")
            self.assertEqual(recorded["requestedModel"], payload["modelPolicy"]["primary"])
            self.assertEqual(recorded["textModel"], result["textModel"])
            self.assertNotIn("tools", payload)
            self.assertEqual(bridge.call_count, 1)
            self.assertNotIn("prompt", result)
            self.assertNotIn("skillRun", result)
        fuzzy = {**base, "unchanged": False, "clarifiedPrompt": "女孩在街上行走", "assumptions": ["行走"], "changes": [{"before": "街上", "after": "街上行走", "reason": "最小假设"}]}
        conflict = {**fuzzy, "question": "白天还是夜晚？", "changes": [{"before": "白天夜晚", "after": "白天", "reason": "存在矛盾"}]}
        for obj in (fuzzy, conflict):
            with mock.patch.object(generator, "call_local_chatgpt", return_value={"text": json.dumps(obj, ensure_ascii=False)}):
                status, raw, _ = self._req("POST", "/api/prompt/assist", {"action": "enhance", "prompt": "女孩在街上"})
                self.assertEqual(status, 200)
                response = json.loads(raw)
                self.assertIn("女孩", response["clarifiedPrompt"])
                self.assertIn("街上", response["clarifiedPrompt"])
                self.assertLessEqual(len(response["clarifiedPrompt"]), len("女孩在街上") * 2)
                self.assertTrue(all(all(change[k] for k in ("before", "after", "reason")) for change in response["changes"]))
                if obj is conflict:
                    self.assertTrue(response["question"])
        for bad in ("not json", "{}", json.dumps({**base, "unchanged": False, "clarifiedPrompt": ""})):
            with mock.patch.object(generator, "call_local_chatgpt", return_value={"text": bad}):
                status, raw, _ = self._req("POST", "/api/prompt/assist", {"action": "enhance", "prompt": "原话"})
                self.assertEqual(status, 502)
                self.assertEqual(json.loads(raw)["error"], "澄清结果格式无效")

    def test_polish_returns_reusable_candidate_despite_inconsistent_unchanged_flag(self):
        draft = "两只杯子，浅色背景，无文字。"
        candidate = "浅色背景前只放两只杯子，杯口轮廓互不重叠。背景均匀明亮，使深色杯沿清楚可辨。画面无文字。"
        changes = [{"before": "两只杯子", "after": "杯口轮廓互不重叠", "reason": "两只杯子各自可辨认"}]
        result = {
            "understood": "两只杯子的静物图", "explicit": ["两只", "无文字"], "implicit": [],
            "missing": [], "assumptions": [], "question": "", "clarifiedPrompt": candidate,
            "changes": changes, "unchanged": True,
        }
        with mock.patch.object(generator, "call_local_chatgpt", return_value={
            "text": json.dumps(result, ensure_ascii=False), "model": "gpt-6.3-astra", "modelSource": "provider",
        }) as bridge:
            status, raw, _ = self._req("POST", "/api/prompt/assist", {
                "action": "polish", "prompt": draft, "module": "ccd", "clarification": "杯子为深色。",
            })
        self.assertEqual(status, 200)
        polished = json.loads(raw)
        self.assertFalse(polished["unchanged"])
        self.assertEqual((polished["clarifiedPrompt"], polished["changes"]), (candidate, changes))
        self.assertEqual(polished["textModel"], "gpt-6.3-astra")
        bridge.assert_called_once()
        payload = bridge.call_args.args[0]
        self.assertEqual(payload["action"], "text")
        self.assertEqual(payload["references"], [])
        self.assertIn("杯子为深色。", payload["prompt"])
        self.assertIn(draft, payload["prompt"])
        self.assertNotIn("CCD", payload["instructions"])
        self.assertIn("可选词汇参考：通用", payload["instructions"])
        self.assertIn(generator.POLISH_INSTRUCTIONS, payload["instructions"])
        self.assertNotRegex(payload["instructions"], "参考图|图片分工|图中主体|面料时")
        self.assertNotIn(generator.CLARIFY_INSTRUCTIONS, payload["instructions"])
        job = self.ctx.db.get_job(polished["taskId"])
        self.assertEqual((job["mode"], job["params"]["promptAction"], job["status"]), ("clarify", "polish", "completed"))

    def test_polish_keeps_clear_drafts_and_accepts_targeted_edits(self):
        cases = [
            ("  白底，两只杯子。  ", "白底，两只杯子。", "", True),
            ("要两只杯子。只放一只。", "要两只杯子。只放一只。", "最终放一只还是两只？", True),
            ("衣服别换头发扎起来", "衣服别换，头发扎起来。", "", False),
            ("背景暗点人脸要看清", "背景保持暗调，脸部五官清晰可辨。", "", False),
            ("按图一构图，分别画正面和侧面。", "按图一构图，分别画正面和侧面。", "", True),
        ]
        for draft, candidate, question, unchanged in cases:
            answer = {"understood": draft, "explicit": [], "implicit": [], "missing": [], "assumptions": [],
                      "clarifiedPrompt": candidate, "question": question, "unchanged": False, "changes": []}
            with self.subTest(draft=draft), mock.patch.object(generator, "call_local_chatgpt", return_value={
                "text": json.dumps(answer),
            }) as bridge:
                status, raw, _ = self._req("POST", "/api/prompt/assist", {"action": "polish", "prompt": draft})
                self.assertEqual(status, 200)
                result = json.loads(raw)
                self.assertEqual(result["unchanged"], unchanged)
                self.assertEqual(result["clarifiedPrompt"], draft if unchanged else candidate)
                self.assertEqual(result["question"], question)
                bridge.assert_called_once()
                self.assertEqual(bridge.call_args.args[0]["prompt"], draft)

    def test_polish_rejects_empty_or_echoed_instructions_and_does_not_retry_provider_errors(self):
        draft = "白底，两只杯子。"
        base = {"understood": draft, "explicit": [], "implicit": [], "missing": [], "assumptions": [],
                "question": "", "changes": [], "unchanged": True}
        body = {"action": "polish", "prompt": draft}
        clarification = "保留杯盖"
        for request, candidate in ((body, ""), ({**body, "clarification": clarification},
                                                draft + "\n\n用户补充说明：" + clarification)):
            with self.subTest(candidate=candidate), mock.patch.object(generator, "call_local_chatgpt", return_value={
                "text": json.dumps({**base, "clarifiedPrompt": candidate}),
            }) as bridge:
                status, raw, _ = self._req("POST", "/api/prompt/assist", request)
                self.assertEqual(status, 502)
                self.assertIn("润色稿", json.loads(raw)["error"])
                bridge.assert_called_once()
        for code, upstream_status in (("CONTENT_REJECTED", 400), ("RATE_LIMIT", 502), ("LOCAL_TIMEOUT", 504)):
            error = generator.GenerationError("上游未提供结果", status=upstream_status, details={"errorCode": code})
            with self.subTest(code=code), mock.patch.object(generator, "call_local_chatgpt", side_effect=error) as bridge:
                status, raw, _ = self._req("POST", "/api/prompt/assist", body)
                self.assertEqual((status, json.loads(raw)["errorCode"]), (upstream_status, code))
                bridge.assert_called_once()
        self.assertTrue(all(job["status"] == "failed" and job["params"]["promptAction"] == "polish"
                            for job in self.ctx.db.list_jobs()))

    def test_polish_requires_a_text_draft_without_images(self):
        upload = {"kind": "upload", "dataUrl": TINY_DATA_URL}
        cases = [
            {}, {"prompt": "   ", "clarification": "补充说明"},
            {"references": [upload]}, {"prompt": "草稿", "references": [upload]},
            {"prompt": {"kind": "upload"}}, {"prompt": "草稿", "references": upload},
            {"prompt": "草稿", "references": [{"kind": "asset", "assetId": "missing"}]},
        ]
        with mock.patch.object(generator, "resolve_references") as resolve, mock.patch.object(generator, "call_local_chatgpt") as bridge:
            for fields in cases:
                with self.subTest(fields=fields):
                    status, raw, _ = self._req("POST", "/api/prompt/assist", {"action": "polish", **fields})
                    self.assertEqual(status, 400)
                    self.assertIn("文字草稿", json.loads(raw)["error"])
            resolve.assert_not_called()
            bridge.assert_not_called()

    def test_clarification_tasks_preserve_sync_results_and_failures(self) -> None:
        draft = "澄清测试"
        asset = self.ctx.db.save_bundle_asset(title="参考图", prompt="", image_bytes=TINY_PNG)
        body = {"action": "enhance", "prompt": draft, "textProfile": "sol", "references": [{"kind": "asset", "assetId": asset["id"]}]}
        resolved = {"clarifiedPrompt": draft, "unchanged": True, "changes": [], "textModel": "mock-sol", "textModelSource": "response"}
        with mock.patch.object(server_app, "ai_assist_prompt", return_value=resolved) as clarify:
            status, raw, _ = self._req("POST", "/api/prompt/assist", body)
        self.assertEqual(status, 200)
        self.assertEqual(clarify.call_count, 1)
        response = json.loads(raw)
        completed_id = response.pop("taskId")
        self.assertEqual(response, resolved)

        failure = generator.GenerationError("模拟上游失败", status=502, details={"errorCode": "EXAMPLE"})
        with mock.patch.object(server_app, "ai_assist_prompt", side_effect=failure):
            status, raw, _ = self._req("POST", "/api/prompt/assist", body)
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(raw), {"error": "模拟上游失败", "errorCode": "EXAMPLE"})
        status, raw, _ = self._req("GET", "/api/jobs?scope=tasks")
        self.assertEqual(status, 200)
        jobs = {job["status"]: job for job in json.loads(raw)["items"]}
        self.assertEqual(jobs["completed"]["id"], completed_id)
        self.assertEqual(jobs["completed"]["mode"], "clarify")
        self.assertNotIn("promptAction", jobs["completed"]["params"])
        self.assertEqual(jobs["completed"]["textModel"], "mock-sol")
        self.assertEqual(jobs["completed"]["textModelSource"], "response")
        self.assertEqual(jobs["completed"]["sourceAsset"]["title"], "参考图")
        self.assertEqual(jobs["failed"]["error"], "模拟上游失败")
        status, raw, _ = self._req("GET", "/api/tasks/summary")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["byKind"]["text"], {
            "total": 2, "queued": 0, "running": 0, "completed": 1, "partial": 0, "failed": 1, "unknown": 0,
        })

    def test_task_summary_counts_all_pages(self) -> None:
        db = self.ctx.db
        old_active = db.create_job(mode="text2img", title="排队中", prompt="原稿")
        for number in range(64):
            db.create_job(mode="text2img", title=f"成片 {number}", prompt="原稿", status="completed")
        db.create_job(mode="text2img", title="已取消", prompt="原稿", status="cancelled")

        db.create_job(mode="ai_describe", title="部分完成的识图", prompt="", status="partial")

        status, body, _ = self._req("GET", "/api/tasks/summary")
        self.assertEqual(status, 200)
        summary = json.loads(body)
        self.assertEqual(summary["byKind"]["image"], {
            "total": 66, "queued": 1, "running": 0, "completed": 64, "partial": 0, "failed": 0, "unknown": 0,
        })
        self.assertEqual(summary["counts"]["total"], 67)
        self.assertEqual(summary["counts"]["partial"], 1)
        _, raw, _ = self._req("GET", "/api/jobs?scope=tasks")
        listed = json.loads(raw)["items"]
        self.assertEqual(len(listed), 62)
        self.assertIn(old_active["id"], {job["id"] for job in listed})

    def test_task_center_filters_search_and_pages_across_history(self) -> None:
        db = self.ctx.db
        older = db.create_job(mode='text2img', title='独特的旧失败', prompt='原稿', status='failed')
        db.create_job(mode='ai_describe', title='旧待核对', prompt='', status='unknown')
        for number in range(65):
            db.create_job(mode='text2img', title=f'成片 {number}', prompt='原稿', status='completed')
        active = db.create_job(mode='text2img', title='排队任务', prompt='原稿')
        status, raw, _ = self._req('GET', '/api/tasks?status=attention&kind=image&limit=1')
        page = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['items'][0]['id'], older['id'])
        _, raw, _ = self._req('GET', '/api/tasks?status=active')
        self.assertEqual(json.loads(raw)['items'][0]['id'], active['id'])
        _, raw, _ = self._req('GET', '/api/tasks?kind=text')
        self.assertEqual(json.loads(raw)['total'], 1)
        _, raw, _ = self._req('GET', '/api/tasks?status=completed&limit=20&offset=60')
        page = json.loads(raw)
        self.assertEqual(page['total'], 65)
        self.assertEqual(len(page['items']), 5)
        _, raw, _ = self._req('GET', '/api/tasks?q=' + older['id'])
        self.assertEqual(json.loads(raw)['items'][0]['id'], older['id'])
        _, raw, _ = self._req('GET', '/api/tasks?q=%25')
        self.assertEqual(json.loads(raw)['total'], 0)
        self.assertEqual(self._req('GET', '/api/tasks?status=wrong')[0], 400)

    def test_cancel_generation_cannot_cross_worker_claim(self) -> None:
        with mock.patch.object(generator, "_start_generation_job") as schedule:
            status, raw, _ = self._req("POST", "/api/jobs", {"prompt": "排队静物"})
        self.assertEqual(status, 202)
        job = json.loads(raw)
        path = f"/api/jobs/{job['id']}/cancel"
        status, raw, _ = self._req("POST", path, {})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["status"], "cancelled")
        self.assertEqual(self._req("POST", path, {})[0], 200)

        with mock.patch.object(generator, "call_local_chatgpt") as bridge:
            generator._execute_job(*schedule.call_args.args, source_group="测试")
        bridge.assert_not_called()
        self.assertEqual(self.ctx.db.get_job(job["id"])["status"], "cancelled")

        blocked = self.ctx.db.create_job(mode="text2img", title="不可取消", prompt="原稿", status="running")
        self.assertEqual(self._req("POST", f"/api/jobs/{blocked['id']}/cancel", {})[0], 409)
        self.assertEqual(self.ctx.db.get_job(blocked["id"])["status"], "running")
        self.assertEqual(self._req("POST", "/api/jobs/does-not-exist/cancel", {})[0], 404)

    def test_startup_recovers_interrupted_tasks(self) -> None:
        db = self.ctx.db
        interrupted = {
            (mode, status): db.create_job(mode=mode, title=mode, prompt="原稿", status=status)["id"]
            for mode in ("text2img", "img2img", "ai_describe")
            for status in ("queued", "running")
        }
        completed = db.create_job(mode="img2img", title="成片", prompt="原稿", status="completed")

        with mock.patch.object(server_app.StudioContext, "probe_models"):
            httpd, recovered = server_app.create_server(
                port=0, data_root=db.db_path.parent, workspace_root=self.ctx.workspace_root,
            )
        self.addCleanup(httpd.server_close)
        for (mode, status), job_id in interrupted.items():
            job = recovered.db.get_job(job_id)
            self.assertEqual(job["status"], "cancelled" if status == "queued" else "unknown")
            self.assertIn("识图" if mode == "ai_describe" else "生图", job["error"])
        self.assertEqual(recovered.db.get_job(completed["id"]), completed)
        status, raw, _ = self._req("GET", "/api/tasks/summary")
        self.assertEqual(status, 200)
        counts = json.loads(raw)["counts"]
        self.assertEqual((counts["queued"], counts["running"], counts["unknown"]), (0, 0, 3))

    def test_asset_queue_scope_and_description_history(self) -> None:
        asset = self.ctx.db.save_bundle_asset(title="白瓷杯", prompt="旧描述", image_bytes=TINY_PNG)
        asset_id = asset["id"]
        route = f"/api/assets/{asset_id}/ai-describe"
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"text": "## 构图：瓷杯居中", "model": "mock-sol"}):
            status, raw, _ = self._req("POST", route, {"async": True, "autoSave": True})
            self.assertEqual(status, 202)
            finished = self._wait_prompt_job(json.loads(raw)["id"])
        self.assertEqual(finished["status"], "completed")

        # Keep the second worker waiting until the cancellation commits.
        with mock.patch.object(generator.DESCRIPTION_WORKERS, "submit"):
            status, raw, _ = self._req("POST", route, {"async": True, "autoSave": True})
            self.assertEqual(status, 202)
            pending = json.loads(raw)
            status, raw, _ = self._req("POST", f"/api/jobs/{pending['id']}/cancel", {})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["status"], "cancelled")

        active = self.ctx.db.create_job(mode="img2img", title="风格任务", prompt="原稿", params={"sourceAssetId": asset_id, "stylePreset": "ccd"})
        self.ctx.db.create_job(mode="img2img", title="其他源图", prompt="原稿", params={"sourceAssetId": "other", "stylePreset": "ccd"})
        self.ctx.db.create_job(mode="img2img", title="既往风格", prompt="原稿", status="completed", params={"sourceAssetId": asset_id, "stylePreset": "ccd"})
        status, raw, _ = self._req("GET", f"/api/jobs?assetId={asset_id}")
        self.assertEqual(status, 200)
        items = json.loads(raw)["items"]
        self.assertEqual({job["id"] for job in items}, {active["id"], pending["id"]})
        self.assertTrue(all(job["sourceAsset"]["title"] == asset["title"] for job in items))
        _, raw, _ = self._req("GET", "/api/jobs?scope=tasks")
        description_jobs = {job["id"] for job in json.loads(raw)["items"] if job["mode"] == "ai_describe"}
        self.assertEqual(description_jobs, {finished["id"], pending["id"]})

    def test_prompt_assist_and_text2img_img2img_jobs(self) -> None:
        standard_policy = {"primary": "test-standard", "fallbacks": []}
        detail_policy = {"primary": "test-detail", "fallbacks": ["test-standard"]}
        with (
            mock.patch.object(generator, "image_policy", side_effect={"standard": standard_policy, "detail": detail_policy}.get),
            mock.patch.object(
                generator,
                "call_local_chatgpt",
                return_value={
                    "image": TINY_DATA_URL,
                    "model": "test-returned-model",
                    "modelSource": "provider",
                    "modelFallbacks": [],
                    "diagnostics": {"route": "images/generations"},
                },
            ) as bridge,
        ):
            # Submit text2img without title/size/tags
            status, raw, _ = self._req(
                "POST",
                "/api/jobs",
                {
                    "prompt": "Rainy record shop portrait\n35mm natural light",
                    "references": [],
                },
            )
            self.assertEqual(status, 202)
            job = json.loads(raw)
            self.assertEqual(job["mode"], "text2img")
            self.assertEqual(job["title"], "Rainy record shop portrait")

            deadline = time.monotonic() + 5.0
            final_job = job
            while time.monotonic() < deadline:
                _, jraw, _ = self._req("GET", f"/api/jobs/{job['id']}")
                final_job = json.loads(jraw)
                if final_job["status"] in ("completed", "failed", "unknown"):
                    break
                time.sleep(0.05)

            self.assertEqual(final_job["status"], "completed")
            aid = final_job["assetId"]
            self.assertIsNotNone(aid)
            asset = self.ctx.db.get_asset(aid)
            meta = json.loads(self.ctx.db.resolve_path(asset["metaPath"]).read_text())
            self.assertEqual(final_job["params"]["model"], "test-returned-model")
            self.assertEqual(asset["params"]["model"], final_job["params"]["model"])
            self.assertEqual(meta["params"]["model"], final_job["params"]["model"])
            self.assertEqual(bridge.call_args.args[0]["modelPolicy"]["primary"], job["params"]["requestedModel"])

            # Submit img2img using the generated asset as reference
            status, raw2, _ = self._req(
                "POST",
                "/api/jobs",
                {
                    "prompt": "改为暖黄夜景灯光",
                    "modelProfile": "detail",
                    "references": [{"kind": "asset", "assetId": aid}],
                },
            )
            self.assertEqual(status, 202)
            job2 = json.loads(raw2)
            self.assertEqual(job2["mode"], "img2img")

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                _, jraw, _ = self._req("GET", f"/api/jobs/{job2['id']}")
                final2 = json.loads(jraw)
                if final2["status"] in ("completed", "failed", "unknown"):
                    break
                time.sleep(0.05)
            self.assertEqual(final2["status"], "completed")
            self.assertEqual(final2["params"]["requestedModel"], detail_policy["primary"])
            self.assertEqual(bridge.call_args.args[0]["modelPolicy"], detail_policy)

    def test_asset_pages_preserve_order_and_apply_filters_before_offset(self) -> None:
        assets = [
            self.ctx.db.save_bundle_asset(
                title=f"第 {index} 项", prompt="Straße light", image_bytes=TINY_PNG,
                created_at="2026-01-01T00:00:00Z", starred=index != 1,
                liked=index == 3, tags=["精选"] if index != 1 else [],
            )
            for index in range(4)
        ]
        for query, expected in (
            ("", [3, 2, 0, 1]),
            ("&tag=精选&q=STRASSE+light", [3, 2, 0]),
        ):
            with self.subTest(query=query):
                ids = []
                for offset in range(0, len(expected) + 2, 2):
                    status, raw, _ = self._req(
                        "GET", f"/api/assets?sort=starred&limit=2&offset={offset}{query}",
                    )
                    self.assertEqual(status, 200)
                    data = json.loads(raw)
                    self.assertEqual(data["total"], len(expected))
                    self.assertEqual(data["stats"]["total"], len(assets))
                    self.assertLessEqual(len(data["items"]), 2)
                    ids.extend(item["id"] for item in data["items"])
                self.assertEqual(ids, [assets[index]["id"] for index in expected])

    def test_mix_asset_filter_matches_library_queries_even_for_ineligible_assets(self):
        def add(title, prompt, **meta):
            return self.ctx.db.save_bundle_asset(title=title, prompt=prompt, image_bytes=TINY_PNG,
                                                 created_at="2026-01-01T00:00:00Z", **meta)
        eligible = add("可混搭", "## 场景：长廊，Straße", liked=True, tags=["人像写真", "长廊"], source_group="导入")
        missing = add("长廊空稿", "", liked=True, tags=["长廊"], source_group="导入")
        edited = add("图生图", "## 场景：长廊，Straße", mode="img2img", starred=True,
                     tags=["人像写真", "修改"], source_group="工作台")
        catalog = json.loads(self._req("GET", "/api/mix/catalog?profile=portrait")[1])
        self.assertEqual([row["id"] for row in catalog["items"]], ["asset:" + eligible["id"]])
        for query in ("", "has_prompt=0", "liked=1&source_group=导入&sort=oldest", "tag=喜欢&tag=长廊",
                      "category=人像写真&q=STRASSE+长廊&sort=starred", "category=待归类&tag=长廊",
                      "starred=1&has_prompt=1&mode=img2img", "sort=starred&limit=1&offset=1", "q=不存在"):
            with self.subTest(query=query):
                expected = json.loads(self._req("GET", "/api/assets?" + query)[1])
                status, raw, _ = self._req("GET", "/api/mix/asset-filter?" + query)
                self.assertEqual(status, 200)
                compact = json.loads(raw)
                self.assertEqual(compact["items"], [{k: item[k] for k in ("id", "title", "hasPrompt")}
                                                   for item in expected["items"]])
                self.assertEqual({k: v for k, v in compact.items() if k != "items"},
                                 {k: expected[k] for k in ("stats", "total", "groups", "categoryCounts")})
                if not query:
                    self.assertEqual([row["id"] for row in compact["items"]], [edited["id"], missing["id"], eligible["id"]])
        self.assertEqual(self._req("GET", "/api/mix/asset-filter?category=未知分类")[0], 400)

    def test_mix_asset_filter_has_no_default_page_limit(self):
        with self.ctx.db._connect() as conn:
            conn.executemany("""INSERT INTO assets(id,title,image_path,sha256,created_at,updated_at)
                                VALUES(?,?,'image.png','digest','2026-01-01','2026-01-01')""",
                             [(str(n), "素材 " + str(n)) for n in range(1001)])
        for query in ("", "?q=素材", "?has_prompt=0"):
            with self.subTest(query=query):
                result = json.loads(self._req("GET", "/api/mix/asset-filter" + query)[1])
                self.assertEqual(len(result["items"]), 1001)
                self.assertEqual(result["items"][-1]["id"], "0")
                self.assertEqual(result["total"], 1001)
        self.assertEqual(len(json.loads(self._req("GET", "/api/assets")[1])["items"]), 300)

    def _completed_image_job(self, job_id: str) -> dict:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            status, raw, _ = self._req("GET", f"/api/jobs/{job_id}")
            self.assertEqual(status, 200)
            job = json.loads(raw)
            if job["status"] == "completed":
                return job
            self.assertIn(job["status"], ("queued", "running"), job)
            time.sleep(0.01)
        self.fail(f"Generation job did not complete: {job_id}")

    def test_queue_regenerate_pins_model_and_reuses_original_image_inputs(self) -> None:
        config_path = Path(self.tmp.name) / "models.json"
        config_path.write_text(json.dumps({
            "image": {
                "primary": "test-sunburst",
                "fallbacks": ["test-old"],
                "draft": {"primary": "test-flare", "fallbacks": ["test-old"]},
            },
            "text": {"primary": "test-text", "fallbacks": []},
        }), encoding="utf-8")
        reference = self.ctx.db.save_bundle_asset(title="底图", prompt="", image_bytes=TINY_PNG)
        prompt = "  保留原提示词的空白\r\n完整第二行  "

        def generate(payload):
            return {
                "image": TINY_DATA_URL,
                "model": payload["modelPolicy"]["primary"],
                "modelSource": "provider",
            }

        with (
            mock.patch.dict(os.environ, {"STUDIO_MODELS_FILE": str(config_path)}),
            mock.patch.object(generator, "call_local_chatgpt", side_effect=generate) as bridge,
        ):
            status, raw, _ = self._req("GET", "/api/health")
            self.assertEqual(status, 200)
            options = json.loads(raw)["models"]["imageOptions"]
            self.assertCountEqual([option["id"] for option in options], ["test-sunburst", "test-flare", "test-old"])
            self.assertTrue(all(option["label"] for option in options))
            status, raw, _ = self._req("POST", "/api/jobs", {
                "prompt": prompt,
                "size": "1024x1536",
                "references": [
                    {"kind": "upload", "name": "上传图.png", "dataUrl": UPLOADED_DATA_URL},
                    {"kind": "asset", "assetId": reference["id"]},
                ],
            })
            self.assertEqual(status, 202)
            original = self._completed_image_job(json.loads(raw)["id"])
            original_asset = self.ctx.db.get_asset(original["assetId"])
            original_stored_job = self.ctx.db.get_job(original["id"])
            self.assertEqual(original["params"]["model"], "test-sunburst")
            self.assertNotIn(UPLOADED_DATA_URL, json.dumps(original, ensure_ascii=False))

            # Reruns must recover uploaded inputs after the workbench is reopened.
            db = self.ctx.db
            reopened = StudioDB(db.db_path, db.assets_dir, workspace_root=self.ctx.workspace_root)
            self.ctx = server_app.StudioContext(db=reopened, workspace_root=self.ctx.workspace_root)
            self.handler_cls = server_app.make_handler(self.ctx)
            status, raw, _ = self._req("GET", "/api/jobs")
            self.assertEqual(status, 200)
            listed = next(job for job in json.loads(raw)["items"] if job["id"] == original["id"])
            self.assertTrue(listed["rerunnable"])

            path = f"/api/jobs/{original['id']}/regenerate"
            self.assertEqual(self._req("POST", path, {"model": "not-configured"})[0], 400)
            self.assertEqual(
                self._req("POST", f"/api/jobs/{uuid.uuid4()}/regenerate", {"model": "test-flare"})[0], 404,
            )
            request = {"model": "test-flare", "requestId": str(uuid.uuid4())}
            status, raw, _ = self._req("POST", path, request)
            self.assertEqual(status, 202)
            rerun_id = json.loads(raw)["id"]
            self.assertNotEqual(rerun_id, original["id"])
            status, raw, _ = self._req("POST", path, request)
            self.assertIn(status, (200, 202))
            self.assertEqual(json.loads(raw)["id"], rerun_id)
            rerun = self._completed_image_job(rerun_id)

        self.assertEqual(bridge.call_count, 2)
        self.assertEqual(bridge.call_args_list[1].args[0], {
            "action": "generate",
            "prompt": clean_image_prompt(prompt),
            "references": [UPLOADED_DATA_URL, TINY_DATA_URL],
            "size": "1024x1536",
            "modelPolicy": {"primary": "test-flare", "fallbacks": []},
        })
        self.assertEqual(rerun["mode"], "img2img")
        self.assertEqual(rerun["prompt"], prompt)
        self.assertEqual(rerun["params"]["sourceJobId"], original["id"])
        self.assertEqual(rerun["params"]["model"], "test-flare")
        self.assertNotEqual(rerun["assetId"], original["assetId"])
        self.assertEqual(self.ctx.db.get_job(original["id"]), original_stored_job)
        self.assertEqual(self.ctx.db.get_asset(original["assetId"]), original_asset)

    def test_one_click_rerun_uses_recorded_model_and_is_idempotent(self) -> None:
        config_path = Path(self.tmp.name) / 'models-rerun.json'
        config_path.write_text(json.dumps({'image': {'primary': 'current', 'fallbacks': ['original']}, 'text': {'primary': 'text', 'fallbacks': []}}))
        original = self.ctx.db.create_job(mode='text2img', title='原作', prompt='原始提示词',
            params={'size': '1024x1024', 'referencesMeta': [], 'requestedModel': 'original'}, status='completed')
        request = {'requestId': str(uuid.uuid4())}
        with mock.patch.dict(os.environ, {'STUDIO_MODELS_FILE': str(config_path)}), mock.patch.object(generator, '_start_generation_job') as start:
            status, raw, _ = self._req('POST', f'/api/jobs/{original["id"]}/regenerate', request)
            self.assertEqual(status, 202)
            job = json.loads(raw)
            self.assertEqual(job['params']['requestedModel'], 'original')
            self.assertEqual(job['prompt'], '原始提示词')
            self.assertEqual(job['params']['size'], '1024x1024')
            status, raw, _ = self._req('POST', f'/api/jobs/{original["id"]}/regenerate', request)
            self.assertEqual(status, 202)
            self.assertEqual(json.loads(raw)['id'], job['id'])
            start.assert_called_once()

    def test_one_click_rerun_uses_default_only_when_original_not_recorded(self) -> None:
        config_path = Path(self.tmp.name) / 'models-rerun.json'
        config_path.write_text(json.dumps({'image': {'primary': 'current', 'fallbacks': []}, 'text': {'primary': 'text', 'fallbacks': []}}))
        legacy = self.ctx.db.create_job(mode='text2img', title='旧作', prompt='内容', params={}, status='completed')
        removed = self.ctx.db.create_job(mode='text2img', title='旧模型', prompt='内容', params={'requestedModel': 'removed'}, status='completed')
        with mock.patch.dict(os.environ, {'STUDIO_MODELS_FILE': str(config_path)}), mock.patch.object(generator, '_start_generation_job'):
            status, raw, _ = self._req('POST', f'/api/jobs/{legacy["id"]}/regenerate', {})
            self.assertEqual(status, 202)
            self.assertEqual(json.loads(raw)['params']['requestedModel'], 'current')
            status, raw, _ = self._req('POST', f'/api/jobs/{removed["id"]}/regenerate', {})
            self.assertEqual(status, 409)
            self.assertIn('原任务使用的模型当前不可用', json.loads(raw)['error'])

    def test_queue_regenerate_keeps_unreplayable_legacy_upload_out_of_queue(self) -> None:
        original = self.ctx.db.create_job(
            mode="img2img", title="旧本地图任务", prompt="保留构图",
            params={"size": "1024x1536", "referencesMeta": [{"kind": "upload", "name": "旧图.png"}]},
            status="completed",
        )
        status, raw, _ = self._req("GET", "/api/jobs")
        self.assertEqual(status, 200)
        listed, = json.loads(raw)["items"]
        self.assertFalse(listed["rerunnable"])
        self.assertTrue(listed["rerunUnavailableReason"])

        _, health, _ = self._req("GET", "/api/health")
        configured_model = json.loads(health)["models"]["imageOptions"][0]["id"]
        path = f"/api/jobs/{original['id']}/regenerate"
        status, raw, _ = self._req("POST", path, {"model": configured_model})
        self.assertEqual(status, 409)
        self.assertTrue(json.loads(raw)["error"])
        self.assertEqual(self.ctx.db.list_jobs(), [original])

    def test_eight_asset_batch_reports_errors_and_continues(self):
        db = self.ctx.db
        ids = [db.save_bundle_asset(title=str(i), prompt="", image_bytes=TINY_PNG)["id"] for i in range(8)]
        sync = db._sync_bundle_files
        def sync_except_one(asset, **kwargs):
            if asset["id"] == ids[3]:
                raise PermissionError("fixture")
            return sync(asset, **kwargs)
        with mock.patch.object(db, "_sync_bundle_files", side_effect=sync_except_one):
            status, raw, _ = self._req("POST", "/api/assets/selection", {"action":"star", "assetIds":ids})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"updatedCount":8, "updatedIds":ids, "unsyncedIds":[ids[3]], "missingIds":[]})
        self.assertTrue(all(db.get_asset(aid)["starred"] for aid in ids))
        remove = db.delete_asset
        def remove_except_one(aid):
            if aid == ids[3]:
                raise sqlite3.OperationalError("fixture")
            return remove(aid)
        with mock.patch.object(db, "delete_asset", side_effect=remove_except_one):
            status, raw, _ = self._req("POST", "/api/assets/selection", {"action":"delete", "assetIds":ids})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"deletedCount":7, "deletedIds":ids[:3]+ids[4:], "failedIds":[ids[3]], "missingIds":[]})
        self.assertEqual(db.list_assets()["total"], 1)

    def test_concurrent_selection_tag_changes_preserve_unrelated_asset_state(self) -> None:
        asset = self.ctx.db.save_bundle_asset(title="样本", prompt="原文", image_bytes=TINY_PNG,
                                              tags=["已有", "旧分类"], starred=True)
        aid = asset["id"]
        intents = [
            {"action": "remove_tag", "tag": "旧分类"},
            {"action": "add_tag", "tag": "三视图"},
            {"action": "add_tag", "tag": "喜欢"},
        ]
        ready = threading.Barrier(len(intents))
        update_asset = self.ctx.db.update_asset

        def simultaneous_updates(asset_id, **kwargs):
            if asset_id == aid:
                ready.wait(timeout=5)
            return update_asset(asset_id, **kwargs)

        with mock.patch.object(self.ctx.db, "update_asset", side_effect=simultaneous_updates):
            with ThreadPoolExecutor(max_workers=len(intents)) as pool:
                futures = [
                    pool.submit(self._req, "POST", "/api/assets/selection", {**intent, "assetIds": [aid, "missing", aid]})
                    for intent in intents
                ]
                for future in futures:
                    status, raw, _ = future.result()
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(raw), {"updatedCount": 1, "updatedIds": [aid], "missingIds": ["missing"]})

        current = self.ctx.db.get_asset(aid)
        self.assertEqual(current["tags"], ["已有", "三视图"])
        self.assertTrue(current["liked"])
        self.assertTrue(current["starred"])
        self.assertEqual(self.ctx.db.resolve_path(current["imagePath"]).read_bytes(), TINY_PNG)
        self.assertEqual(self.ctx.db.resolve_path(current["promptPath"]).read_text(), "原文")
        meta = json.loads(self.ctx.db.resolve_path(current["metaPath"]).read_text())
        for key in ("tags", "liked", "starred"):
            self.assertEqual(meta[key], current[key])

    def test_selected_assets_star_tag_and_delete(self) -> None:
        ids = []
        for idx in range(3):
            status, raw, _ = self._req(
                "POST",
                "/api/assets/upload",
                {
                    "dataUrl": TINY_DATA_URL,
                    "title": f"选中项{idx}",
                    "prompt": f"prompt {idx}",
                },
            )
            self.assertEqual(status, 200)
            ids.append(json.loads(raw)["id"])

        status, raw, _ = self._req("POST", "/api/assets/selection", {"action": "star", "assetIds": ids[:2]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["updatedCount"], 2)

        status, raw, _ = self._req(
            "POST", "/api/assets/selection", {"action": "add_tag", "assetIds": ids, "tag": "精选"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["updatedCount"], 3)

        _, listed_raw, _ = self._req("GET", "/api/assets?starred=1&tag=精选")
        self.assertEqual(json.loads(listed_raw)["total"], 2)

        status, raw, _ = self._req("POST", "/api/assets/selection", {"action": "delete", "assetIds": ids[:2]})
        self.assertEqual(status, 200)
        res = json.loads(raw)
        self.assertEqual(res["deletedCount"], 2)
        self.assertIsNone(self.ctx.db.get_asset(ids[0]))
        self.assertIsNone(self.ctx.db.get_asset(ids[1]))
        self.assertIsNotNone(self.ctx.db.get_asset(ids[2]))


if __name__ == "__main__":
    unittest.main()
