"""Exercise the studio image recipe routes using real task and asset persistence."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import app, generator
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin, TINY_DATA_URL, TINY_PNG, UPLOADED_DATA_URL


class TestWorkbenchImageRecipes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))
        self.upload = {"kind": "upload", "name": "衣物.png", "dataUrl": UPLOADED_DATA_URL}
        self.presets = {item["id"]: item for item in app.load_style_presets()}
        patch = mock.patch.object(generator, "call_local_chatgpt", return_value={"model": "test-image", "image": TINY_DATA_URL})
        self.bridge = patch.start()
        self.addCleanup(patch.stop)

    def post(self, path, data):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, "POST", path, data)
        return status, json.loads(raw)

    def finish(self, submitted):
        status, response = submitted
        self.assertEqual(status, 202, response)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.db.get_job(response["id"])
            if job["status"] not in ("queued", "running"):
                self.assertEqual(job["status"], "completed", job["error"])
                return job, self.db.get_asset(job["assetId"])
            time.sleep(.01)
        self.fail("image job did not finish")

    def test_uploaded_reference_presets_keep_inputs_size_category_and_rerun(self):
        recipes = [
            ("warm-brown-cel", "1024x1024", "风格转换", "赛璐璐"),
            ("three-view", "1024x1024", "三视图", "三视图"),
            ("outfit-extract", "1024x1536", "服装提取", "无模特服装"),
            ("outfit-try-on", "1024x1024", "模特试穿", "三视图"),
        ]
        for index, (key, size, group, tag) in enumerate(recipes):
            with self.subTest(recipe=key):
                extra = "保留蓝色刺绣。" if index % 2 else ""
                job, output = self.finish(self.post("/api/jobs", {"inputMode": "image-to-image", "recipe": key,
                    "prompt": extra, "references": [self.upload]}))
                request = self.bridge.call_args.args[0]
                self.assertEqual((job["mode"], request["size"], request["references"]), ("img2img", size, [UPLOADED_DATA_URL]))
                self.assertEqual(request["prompt"], job["prompt"])
                self.assertEqual(request["prompt"].count(generator.BUILTIN_IMAGE_RULE), 1)
                self.assertNotIn(self.upload["dataUrl"], json.dumps(job["params"]))
                self.assertEqual(output["sourceGroup"], group)
                self.assertIn(tag, output["tags"])
                self.assertIsNone(job["params"]["baseAssetId"])
                if key == "outfit-try-on":
                    self.assertEqual(job["params"]["modelPromptSource"], generator.DEFAULT_OUTFIT_PROMPT_TITLE)
                    base = generator.outfit_image_recipe("try-on", self.presets["three-view"])[0]
                    self.assertEqual(request["prompt"], generator._with_recipe_direction(base, extra))
                if extra:
                    self.assertIn(extra, job["prompt"])
                elif key in self.presets:
                    self.assertEqual(job["prompt"], generator.asset_style_prompt(self.presets[key]))
                rerun, again = self.finish(self.post("/api/jobs/" + job["id"] + "/regenerate", {"model": "gpt-image-2"}))
                self.assertEqual(rerun["prompt"], job["prompt"])
                self.assertEqual(rerun["params"]["referencesMeta"], job["params"]["referencesMeta"])
                self.assertEqual((again["sourceGroup"], again["tags"]), (group, output["tags"]))
                self.assertEqual(self.bridge.call_args.args[0]["references"], request["references"])
        self.assertEqual(self.db.list_assets()["total"], len(recipes) * 2)

    def test_same_uploaded_outfit_is_not_queued_twice(self):
        payload = {"inputMode": "image-to-image", "recipe": "outfit-try-on", "references": [self.upload]}
        with mock.patch.object(generator, "_start_generation_job"):
            self.assertEqual(self.post("/api/jobs", payload)[0], 202)
            self.assertEqual(self.post("/api/jobs", payload)[0], 409)
            other = {**self.upload, "dataUrl": TINY_DATA_URL}
            self.assertEqual(self.post("/api/jobs", {**payload, "references": [other]})[0], 202)

    def test_studio_reuses_asset_recipe_and_archived_text_style(self):
        asset = self.db.save_bundle_asset(title="外套", prompt="原词", image_bytes=TINY_PNG)
        ref = {"kind": "asset", "assetId": asset["id"]}
        key = "warm-brown-cel"
        job, _ = self.finish(self.post("/api/jobs", {"inputMode": "image-to-image", "recipe": key, "references": [ref]}))
        self.assertEqual(job["params"]["sourceAssetId"], asset["id"])
        self.assertEqual(self.bridge.call_args.args[0]["references"], [TINY_DATA_URL])
        self.assertEqual(job["prompt"], generator.asset_style_prompt(self.presets[key]))
        subject = "穿蓝色外套的人。"
        job, _ = self.finish(self.post("/api/jobs", {"inputMode": "text-to-image", "recipe": key, "prompt": subject}))
        self.assertEqual(self.bridge.call_args.args[0]["references"], [])
        self.assertEqual(job["prompt"], generator.builtin_image_prompt(self.presets[key]["prompt"], subject))
        job, _ = self.finish(self.post("/api/jobs", {"inputMode": "image-to-image", "recipe": "basic-image",
            "prompt": subject, "references": [ref, self.upload, self.upload]}))
        self.assertEqual(self.bridge.call_args.args[0]["references"], [TINY_DATA_URL, UPLOADED_DATA_URL, UPLOADED_DATA_URL])
        self.assertEqual(job["prompt"], subject)
        self.assertEqual(self.db.get_asset(asset["id"])["prompt"], "原词")

    def test_invalid_mode_and_reference_count_do_not_enqueue(self):
        for mode, key, refs in [
                ("text-to-image", "warm-brown-cel", [self.upload]),
                ("image-to-image", "basic-image", []),
                ("text-to-image", "outfit-try-on", []),
                ("text-to-image", "noir-illustration", []),
                ("text-to-image", "photoreal", []),
                ("image-to-image", "warm-brown-cel", [self.upload, self.upload]),
                ("image-to-image", "three-view", [self.upload, self.upload]),
                ("image-to-image", "unknown", [self.upload])]:
            status, _ = self.post("/api/jobs", {"inputMode": mode, "recipe": key, "references": refs, "prompt": "要求"})
            self.assertEqual(status, 400, (mode, key))
        self.assertEqual(self.db.list_jobs(), [])
        self.bridge.assert_not_called()
