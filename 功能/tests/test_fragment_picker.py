"""Regression tests for partial sources, block attribution and shared excerpts."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import portrait_remix as mix
from server.db import StudioDB
from server.fragment_rejections import combination_key
from server.generator import GenerationError
from test_portrait_remix import LikedPortraits
from test_api_and_jobs import TINY_PNG


class FragmentPickerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "db", root / "assets")

    def add(self, title, parts):
        return self.db.save_bundle_asset(title=title, image_bytes=TINY_PNG, liked=True, tags=["人像写真"], prompt= "\n".join(f"{mix.DIMENSIONS[key]}：{body}" for key, body in parts.items()))

    @staticmethod
    def bridge(plan, instructions):
        def row(inputs):
            return {"summary": "拍摄安排", "changes": {k: d["text"] for k, d in inputs["dimensions"].items()
                                                       if k not in inputs["keep"]}}
        if "rows" in plan:
            return {"items": [{**row(inputs), "index": inputs["index"]} for inputs in plan["rows"]]}, {}
        return row(plan), {}

    def test_partial_donors_complete_one_plan_report_missing_axes_and_count_unique_fragments(self):
        axes = list(mix.DIMENSIONS)
        text = {axis: axis + "样例" for axis in axes}
        a = self.add("前半", {k: text[k] for k in axes[:5]})
        b = self.add("后半", {k: text[k] for k in axes[5:]})
        c = self.add("重合来源", {k: text[k] for k in axes[:2]})
        opts = {"sourceKind": "assets", "assetIds": [a["id"], b["id"]], "count": 4}
        with patch.object(mix, "_model_response", side_effect=self.bridge) as model:
            plans = mix.create_portrait_batch(self.db, opts)
            self.assertEqual(len(plans["items"]), 1)
            for dim in plans["items"][0]["dimensions"]:
                owner = a if dim["key"] in axes[:5] else b
                self.assertEqual((dim["sourceId"], dim["sourceHash"]), (owner["id"], mix.prompt_hash(owner["prompt"])))
                self.assertEqual(dim["fragmentId"], mix.fragment_id(dim["key"], text[dim["key"]]))
            with self.assertRaisesRegex(GenerationError, "场景.*光线.*构图.*相机参数.*画面质感"):
                mix.create_portrait_batch(self.db, {**opts, "assetIds": [a["id"], c["id"]]})
            self.assertEqual(model.call_count, 1)

    def test_previously_rejected_combination_is_never_sent_or_used_as_a_base(self):
        axes = list(mix.DIMENSIONS)
        original = {k: k + "原词" for k in axes}
        self.add("人物", {k: original[k] for k in axes[:5]})
        self.add("场景", {k: original[k] for k in axes[5:]})
        options = {"sourceKind": "assets", "count": 1}
        with patch.object(mix, "_model_response", side_effect=self.bridge) as model:
            prior = mix.create_portrait_remix(self.db, options)
            with self.db._connect() as conn:
                conn.execute("INSERT INTO fragment_rejected_requests VALUES(?,?,?)",
                             ("rejected-job", "an-image-request", combination_key(original)))
            for call in (mix.create_portrait_batch, mix.create_portrait_remix):
                with self.assertRaises(GenerationError):
                    call(self.db, options)
            self.add("新景别", {"composition": "更宽的景别"})
            with self.assertRaisesRegex(GenerationError, "上一版组合"):
                mix.create_portrait_remix(self.db, {**options, "previous": prior, "keep": ["person"]})
            self.assertEqual(model.call_count, 1)
            for call in (mix.create_portrait_batch, mix.create_portrait_remix):
                result = call(self.db, options)
                slots = result["items"][0]["dimensions"] if "items" in result else result["dimensions"]
                self.assertEqual(next(d["sourceText"] for d in slots if d["key"] == "composition"), "更宽的景别")
                self.assertEqual(next(d["sourceText"] for d in slots if d["key"] == "light"), original["light"])

    def test_partial_source_that_only_repeats_a_full_original_does_not_create_a_remix(self):
        body = {k: k + "共同原词" for k in mix.DIMENSIONS}
        self.add("整词", body)
        self.add("只有同一片段", {"light": body["light"]})
        with patch.object(mix, "_model_response") as model, self.assertRaisesRegex(GenerationError, "没有不同"):
            mix.create_portrait_batch(self.db, {"sourceKind": "assets"})
        model.assert_not_called()

    def test_favorite_selector_respects_disabled_fragments_and_restricted_origins(self):
        liked = LikedPortraits()
        old = mix.split_dimensions(liked.items[0]["prompt"])["light"]
        blocked_id = mix.fragment_id("light", old)
        with patch.object(liked, "fragment_blocks", return_value=({"p1"}, {blocked_id})):
            sources = mix._source_pool(liked, {})
            self.assertNotIn("p1", sources)
            self.assertNotIn("light", sources["p0"].parts)
            self.assertIn("person", sources["p0"].parts)
            with self.assertRaises(GenerationError):
                mix._source_pool(liked, {"assetIds": ["p1", "p2"]})
