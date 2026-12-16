import base64
import json
import struct
import subprocess
import tempfile
import time
import unittest
import uuid
import zlib
from pathlib import Path
from unittest import mock

from server import app, generator, image_upscale
from server.db import StudioDB, detect_image_info
from test_api_and_jobs import FakeHandlerMixin


def png(width, height):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    row = b"\0" + bytes((20, 80, 160, 128)) * width
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b"")


class TestImageUpscale(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "db", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))
        self.raw = png(16, 4)
        self.asset = self.db.save_bundle_asset(title="测试图", prompt="", image_bytes=self.raw)
        self.ref = {"kind": "asset", "assetId": self.asset["id"]}

    def post(self, payload, path="/api/jobs"):
        status, result, _ = FakeHandlerMixin.invoke(self.handler, "POST", path, payload)
        return status, json.loads(result)

    def upscale(self, tier, asset=None):
        source = asset or self.asset
        return self.post({"outputResolution": tier}, f"/api/assets/{source['id']}/ai-upscale")

    def finish(self, receipt):
        status, job = receipt
        self.assertEqual(status, 202, job)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            current = self.db.get_job(job["id"])
            if current["status"] not in ("queued", "running"):
                self.assertEqual(current["status"], "completed", current["error"])
                return current, self.db.get_asset(current["assetId"])
            time.sleep(.02)
        self.fail("放大任务超时")

    def test_prompt_uhd_request_and_verified_bundle(self):
        prompt = "构图：16:9 横版，4K（3840 × 2160）。"
        item = self.db.create_prompt("粒子摄影", prompt)
        image = "data:image/png;base64," + base64.b64encode(self.raw).decode()
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"image": image, "model": "test"}) as bridge:
            job, asset = self.finish(self.post({"updatedAt": item["updatedAt"]}, f"/api/prompts/{item['id']}/generate"))
        self.assertEqual(bridge.call_args.args[0]["size"], "1536x1024")
        self.assertEqual(job["params"]["modelOutputSize"], "16x4")
        self.assertEqual(job["params"]["upscaleModel"], image_upscale.AI_MODEL)
        self.assertEqual(asset["params"]["outputSize"], "3840x2160")
        self.assertEqual(detect_image_info(self.db.resolve_path(asset["imagePath"]).read_bytes())[2:], (3840, 2160))

    def test_prompt_uhd_exact_downscale_and_wording(self):
        native = png(3840, 2160)
        self.assertIs(image_upscale.fit_generated_png(native, (3840, 2160)), native)
        larger = png(3900, 2200)
        self.assertEqual(detect_image_info(image_upscale.fit_generated_png(larger, (3840, 2160)))[2:], (3840, 2160))
        for prompt in ["４Ｋ（３８４０Ｘ２１６０）", "4k (3840 x 2160 px)", "4K（3840×2160）"]:
            params = {"outputResolution": "8K"}
            generator.apply_prompt_output_size(prompt, params)
            self.assertEqual(params, {"targetOutputSize": "3840x2160", "size": "1536x1024"})
        for prompt in ["4K 质感", "14K（3840×2160）", "4K（3840×21600）", "4K 灯光，1024x1024 出图"]:
            params = {"size": "1024x1024"}
            generator.apply_prompt_output_size(prompt, params)
            self.assertEqual(params, {"size": "1024x1024"})

    def test_prompt_uhd_wrong_pixels_never_saved(self):
        image = "data:image/png;base64," + base64.b64encode(self.raw).decode()
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"image": image, "model": "test"}), \
                mock.patch.object(generator, "fit_generated_png", return_value=self.raw), \
                mock.patch.object(self.db, "save_bundle_asset") as save:
            status, receipt = self.post({"inputMode": "text-to-image", "recipe": "basic-image",
                                         "prompt": "粒子微距，4K（3840×2160）。"})
            self.assertEqual(status, 202)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                job = self.db.get_job(receipt["id"])
                if job["status"] not in ("queued", "running"):
                    break
                time.sleep(.02)
            self.assertEqual(job["status"], "failed")
            self.assertIn("实际 16×4", job["error"])
            self.assertFalse(job["assetId"])
            save.assert_not_called()

    def test_all_tiers_files_and_local_rerun(self):
        with mock.patch.object(generator, "call_local_chatgpt", side_effect=AssertionError) as bridge:
            for tier, edge in (("2K", 2048), ("4K", 4096), ("8K", 8192)):
                job, result = self.finish(self.upscale(tier))
                self.assertEqual(result["params"]["baseAssetId"], self.asset["id"])
                self.assertEqual(result["sourceGroup"], "AI 超分")
                actual = self.db.resolve_path(result["imagePath"]).read_bytes()
                self.assertEqual(detect_image_info(actual)[2:], (edge, edge // 4))
                self.assertEqual((result["width"], result["height"]), (edge, edge // 4))
                self.assertEqual(actual[25], 6)  # RGBA PNG
                self.assertEqual(job["params"]["outputSize"], f"{edge}x{edge // 4}")
                self.assertEqual(job["params"]["model"], "realesrgan-x4plus")
                self.assertEqual(result["params"]["model"], job["params"]["model"])
            alpha = subprocess.check_output(["/opt/homebrew/bin/ffmpeg", "-v", "error", "-i", "pipe:0",
                                             "-vf", "alphaextract,crop=1:1:100:100", "-pix_fmt", "gray",
                                             "-f", "rawvideo", "pipe:1"], input=actual)
            self.assertEqual(alpha, bytes([128]))
            # Jobs created by the earlier interpolator have no model metadata.
            previous = dict(job["params"])
            del previous["model"]
            self.db.update_job(job["id"], params=previous)
            retry = {"requestId": str(uuid.uuid4())}
            path = f"/api/jobs/{job['id']}/regenerate"
            rerun, result = self.finish(self.post(retry, path))
            self.assertEqual(rerun["params"]["model"], image_upscale.AI_MODEL)
            self.assertEqual(self.post(retry, path)[1]["id"], rerun["id"])
            self.assertEqual((result["width"], result["height"]), (8192, 2048))
            bridge.assert_not_called()
        self.assertEqual(self.db.resolve_path(self.asset["imagePath"]).read_bytes(), self.raw)

    def test_upload_and_generated_recipes(self):
        raw = png(4, 8)
        url = "data:image/png;base64," + base64.b64encode(raw).decode()
        upload = {"kind": "upload", "name": "竖幅.png", "dataUrl": url}
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"image": url, "model": "test"}) as bridge:
            for recipe in ("basic-image", "three-view", "outfit-try-on"):
                payload = {"inputMode": "image-to-image", "recipe": recipe, "outputResolution": "2K",
                           "references": [upload], "prompt": "保留构图"}
                job, result = self.finish(self.post(payload))
                self.assertEqual((result["width"], result["height"]), (1024, 2048))
                if recipe == "three-view":
                    again, _ = self.finish(self.post({}, f"/api/jobs/{job['id']}/regenerate"))
                    self.assertEqual(again["params"]["outputSize"], "1024x2048")
            self.assertEqual(bridge.call_count, 4)

    def test_skin_highlight_and_chroma_flecks_are_reduced_inside_face(self):
        ffmpeg = ["/opt/homebrew/bin/ffmpeg", "-v", "error", "-y", "-filter_complex_threads", "1"]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / "sample.png"
            pixels = bytearray(bytes([192, 149, 129]) * (96 * 96))
            def put(x, y, rgb):
                offset = (y * 96 + x) * 3
                pixels[offset:offset + 3] = bytes(rgb)
            for y in range(46, 49):
                for x in range(45, 48):
                    put(x, y, (248, 245, 242))
            put(52, 50, (185, 150, 144))
            put(4, 4, (248, 245, 242))
            put(34, 35, (248, 245, 242))  # Catchlight inside the protected eye.
            subprocess.run([*ffmpeg, "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "96x96", "-i", "pipe:0",
                            "-frames:v", "1", source], input=pixels, check=True)
            with mock.patch.object(image_upscale, "_face_regions", return_value=[(.2, .2, .6, .6, .31, .33, .09, .07)]):
                matte = image_upscale._portrait_reference(ffmpeg, source, folder, 96, 96)
            raw = subprocess.check_output([*ffmpeg, "-i", matte, "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"])
            def point(x, y):
                offset = (y * 96 + x) * 3
                return raw[offset:offset + 3]
            self.assertLess(sum(point(46, 47)), sum((248, 245, 242)) - 65)
            self.assertLess(abs(point(52, 50)[2] - point(51, 50)[2]), 12)
            for x, y in [(4, 4), (34, 35)]:
                self.assertLess(max(abs(a - b) for a, b in zip(point(x, y), (248, 245, 242))), 4)

    def test_missing_model_fails_without_creating_an_interpolated_asset(self):
        with mock.patch.object(image_upscale, "_AI_RUNTIME", Path(self.db.db_path).parent / "missing"):
            status, receipt = self.upscale("2K")
            self.assertEqual(status, 202)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                job = self.db.get_job(receipt["id"])
                if job["status"] not in ("queued", "running"):
                    break
                time.sleep(.02)
            self.assertEqual(job["status"], "failed")
            self.assertIn("缺少", job["error"])
            self.assertFalse(job["assetId"])

    def test_reject_invalid_inputs(self):
        base = {"inputMode": "image-to-image", "recipe": "upscale", "references": [self.ref]}
        for change in ({}, {"outputResolution": "1K"}, {"outputResolution": []},
                       {"outputResolution": "2K", "references": [self.ref, self.ref]},
                       {"outputResolution": "2K", "references": [], "inputMode": "text-to-image", "recipe": "basic-image"}):
            self.assertEqual(self.post({**base, **change})[0], 400)
        self.assertEqual(self.post({**base, "outputResolution": "2K"})[0], 400)
        self.assertEqual(self.upscale("1K")[0], 400)
        self.assertEqual(self.upscale("2K", {"id": "missing"})[0], 404)
        large = self.db.save_bundle_asset(title="已是 2K", prompt="", image_bytes=png(2048, 2))
        status, error = self.upscale("2K", large)
        self.assertEqual(status, 400)
        self.assertIn("已达到", error["error"])
        self.assertEqual(self.db.list_jobs(), [])
