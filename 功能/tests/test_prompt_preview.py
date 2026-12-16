"""The read-only catalog mirrors the prompt paths used by the regular workbench."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import app, generator
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin, TINY_PNG


class TestPromptPreview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))

    def catalog(self):
        with mock.patch.object(generator, "call_local_chatgpt", side_effect=AssertionError("preview invoked a model")):
            status, raw, _ = FakeHandlerMixin.invoke(self.handler, "GET", "/api/builtin-prompts")
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertNotIn("_exampleMatch", str(data))
        items = {entry["id"]: entry for entry in data["items"]}
        self.assertEqual(len(items), len(data["items"]))
        return items

    def test_catalog_uses_current_recipes_and_leaves_workspace_empty(self):
        items = self.catalog()
        for preset in app.load_style_presets():
            variants = items[preset["id"]]["variants"]
            self.assertEqual(variants[0]["parts"][0]["text"], generator.asset_style_prompt(preset))
            if preset.get("studioStyle"):
                text_variant = items[preset["id"] + "-text-to-image"]["variants"][0]
                self.assertEqual(text_variant["parts"][0]["text"], generator.builtin_image_prompt(preset["prompt"], "[你的主体与场景]"))
                self.assertEqual(text_variant["apply"], {"mode": "text-to-image", "recipe": preset["id"]})
            else:
                self.assertNotIn(preset["id"] + "-text-to-image", items)
            self.assertEqual(variants[0]["apply"], {"mode": "image-to-image", "recipe": preset["id"]})
        layout = next(p for p in app.load_style_presets() if p["id"] == "three-view")
        prompt = items["outfit-try-on"]["variants"][0]["parts"][0]["text"]
        self.assertEqual(prompt, generator.outfit_image_recipe("try-on", layout)[0])
        self.assertTrue(prompt.endswith(items["three-view"]["variants"][0]["parts"][0]["text"]))
        self.assertIn("170 cm", prompt)
        self.assertEqual(prompt.count(generator.BUILTIN_IMAGE_RULE), 1)
        self.assertIn(generator.DESCRIBE_TASK, [part["text"] for part in items["describe"]["variants"][0]["parts"]])
        self.assertEqual({v["label"] for v in items["manual-caption"]["variants"]}, {"小红书", "抖音"})
        self.assertEqual(self.db.list_jobs(), [])
        self.assertEqual(self.db.list_assets()["total"], 0)

    def test_cel_style_omits_warm_and_gray_terms_in_both_modes(self):
        items = self.catalog()
        for key in ("warm-brown-cel", "warm-brown-cel-text-to-image"):
            with self.subTest(key=key):
                entry = items[key]
                self.assertEqual(entry["title"], "赛璐璐")
                prompt = entry["variants"][0]["parts"][0]["text"]
                self.assertNotRegex(entry["summary"] + prompt, r"[暖棕褐灰黄橙红]|血色")
                self.assertIn("硬边阴影", prompt)

    def test_catalog_uses_four_ordered_modalities_and_action_metadata(self):
        items = self.catalog()
        modes = {"文生文": "text-to-text", "文生图": "text-to-image",
                 "图生图": "image-to-image", "图生文": "image-to-text"}
        self.assertEqual(list(dict.fromkeys(item["group"] for item in items.values())), list(modes))
        self.assertTrue({"legacy-model-identity", "clarify", "clarify-image"}.isdisjoint(items))
        for item in items.values():
            for variant in item["variants"]:
                self.assertEqual(variant["apply"]["mode"], modes[item["group"]])
                self.assertTrue(variant["apply"]["recipe"])
        for text_id, image_id in (("basic-text", "basic-text-vision"), ("basic-image", "basic-image-edit")):
            self.assertNotEqual(items[text_id]["group"], items[image_id]["group"])
            self.assertEqual(items[text_id]["variants"][0]["apply"]["recipe"], items[image_id]["variants"][0]["apply"]["recipe"])
        self.assertEqual(items["manual-caption"]["group"], "文生文")
        remix = items["portrait-remix"]
        self.assertEqual(remix["group"], "文生文")
        self.assertIn("勾选的维度", remix["variants"][0]["parts"][0]["text"])
        self.assertIn("只换服装", remix["variants"][0]["process"])
        self.assertIn("加入待拍", remix["variants"][0]["output"])
        self.assertNotIn("创作", json.dumps(remix, ensure_ascii=False))
        self.assertEqual(remix["variants"][0]["apply"]["view"], "mix")
        self.assertNotIn("portrait-create", items)
        self.assertNotIn("prompt-library-mix", items)
        self.assertEqual(items["describe"]["group"], "图生文")
        self.assertEqual(items["outfit-try-on"]["group"], "图生图")

    def test_polish_preview_matches_the_text_only_recipe(self):
        items = self.catalog()
        polish = items["polish"]
        self.assertEqual(polish["group"], "文生文")
        variant, = polish["variants"]
        self.assertEqual(variant["apply"], {"mode": "text-to-text", "recipe": "polish"})
        self.assertEqual([item["id"] for item in items.values() if any(
            v["apply"]["recipe"] == "polish" for v in item["variants"])], ["polish"])
        instructions, body = (part["text"] for part in variant["parts"])
        answer = {"understood": body, "explicit": [], "implicit": [], "missing": [], "assumptions": [],
                  "question": "", "clarifiedPrompt": body, "changes": [], "unchanged": True}
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"text": json.dumps(answer)}) as bridge:
            status, _, _ = FakeHandlerMixin.invoke(self.handler, "POST", "/api/studio/text", {
                "inputMode": "text-to-text", "recipe": "polish", "prompt": body, "references": [],
            })
        self.assertEqual(status, 200)
        sent = bridge.call_args.args[0]
        self.assertEqual((sent["instructions"], sent["prompt"], sent["references"]), (instructions, body, []))

    def test_merged_layout_can_show_an_exact_aligned_example(self):
        source = self.db.save_bundle_asset(title="来源", prompt="", image_bytes=TINY_PNG)
        result = self.db.save_bundle_asset(title="对齐样图", prompt="", image_bytes=TINY_PNG)
        layout = next(p for p in app.load_style_presets() if p["id"] == "three-view")
        self.db.create_job(mode="img2img", title="对齐样图", status="completed",
                           asset_id=result["id"], prompt=generator.asset_style_prompt(layout),
                           params={"stylePreset": "three-view-aligned", "size": layout["size"],
                                   "referencesMeta": [{"kind": "asset", "assetId": source["id"]}]})
        variant = self.catalog()["three-view"]["variants"][0]
        self.assertEqual(variant["example"]["imageUrl"], f"/api/assets/{result['id']}/image")

    def test_examples_prefer_exact_and_only_relax_the_cleanup_suffix(self):
        source = self.db.save_bundle_asset(title="来源", prompt="", image_bytes=TINY_PNG)
        result = self.db.save_bundle_asset(title="结果", prompt="", image_bytes=TINY_PNG)
        prompt, size, _ = generator.outfit_image_recipe("extract", None)
        params = {"outfitAction": "extract", "size": size, "referencesMeta": [{"kind": "asset", "assetId": source["id"]}]}
        def add_job(text, created):
            self.db.create_job(mode="img2img", title="示例", prompt=text, status="completed", params=params,
                               asset_id=result["id"], created_at=created)
        def example():
            return self.catalog()["outfit-extract"]["variants"][0].get("example")

        add_job("不同的构图", "2026-01-03")
        self.assertIsNone(example())
        add_job(prompt.removesuffix(generator.BUILTIN_IMAGE_RULE), "2026-01-02")
        self.assertIn("note", example())
        add_job(prompt, "2026-01-01")
        self.assertNotIn("note", example())
        self.assertEqual(example()["sourceImageUrl"], f"/api/assets/{source['id']}/image")
        self.assertEqual(example()["imageUrl"], f"/api/assets/{result['id']}/image")
