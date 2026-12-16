import json
import unittest
from unittest.mock import patch

from server import portrait_remix as mix
from server.generator import GenerationError


class LikedPortraits:
    def __init__(self):
        self.items = [{"id": f"p{i}", "title": f"收藏{i}",
                       "prompt": "\n".join(f"{label}：{label}样本{i}" for label in mix.DIMENSIONS.values())}
                      for i in range(5)]
        self.pages = []

    def fragment_blocks(self):
        return set(), set()

    def list_assets(self, *, liked, category, has_prompt, offset, limit):
        if (liked, category, has_prompt) != (True, "人像写真", True):
            raise AssertionError("Mix may read only liked portraits with prompts")
        self.pages.append(offset)
        return {"items": self.items[offset:offset+min(2, limit)], "total": len(self.items)}


class PortraitRemixTests(unittest.TestCase):
    def setUp(self):
        self.pool = LikedPortraits()
        self.enter_mock(patch.object(mix, "blocked_combinations", return_value=set()))
        self.bridge = self.enter_mock(patch.object(mix.generator, "call_local_chatgpt", side_effect=self.coherent))

    def enter_mock(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    @staticmethod
    def coherent(payload, **_):
        parts = json.loads(payload["prompt"])
        changes = {key: slot["text"] for key, slot in parts["dimensions"].items() if key not in parts["keep"]}
        return {"text": json.dumps({"summary": "夜里的一幅人像。", "changes": changes}), "model": "text-fixture"}

    def test_parses_plain_markdown_combined_and_free_text_without_inventing_dimensions(self):
        plain = mix.split_dimensions("人物：短发的人\n皮肤：暖色\n表情与姿态：抿嘴坐着。\n服装：绿色夹克\n面料质感：棉质")
        self.assertEqual(plain["person"], "短发的人\n暖色")
        self.assertEqual(plain["pose"], plain["expression"])
        self.assertIn("棉质", plain["outfit"])
        markdown = mix.split_dimensions("## 1. 人物\n短发。\n皮肤：自然。\n## 2. 身材\n中等身形。")
        self.assertEqual(markdown, {"person": "短发。\n皮肤：自然。", "body": "中等身形。"})
        prose = mix.split_dimensions("傍晚的侧光照亮头发。背景为湿地。她身穿绿色夹克。")
        self.assertEqual(prose["scene"], "背景为湿地。")
        self.assertEqual(prose["outfit"], "她身穿绿色夹克。")
        self.assertNotIn("camera", prose)

    def test_whole_category_paginates_and_respects_selected_pool(self):
        result = mix.create_portrait_remix(self.pool, {})
        self.assertEqual(self.pool.pages, [0, 2, 4])
        self.assertEqual([slot["key"] for slot in result["dimensions"]], list(mix.DIMENSIONS))
        self.assertGreaterEqual(len({slot["sourceId"] for slot in result["dimensions"]}), 2)
        self.assertTrue(result["prompt"].endswith(mix.BUILTIN_IMAGE_RULE))
        self.assertEqual(result["textModel"], "text-fixture")
        self.assertEqual(self.bridge.call_args.args[0]["references"], [])
        self.assertEqual(self.bridge.call_args.args[0]["instructions"], mix.REMIX_INSTRUCTIONS)
        selected = mix.create_portrait_remix(self.pool, {"assetIds":["p3", "p4"]})
        self.assertEqual({it["sourceId"] for it in selected["dimensions"]}, {"p3", "p4"})

    def test_swap_one_keeps_the_other_nine_verbatim_even_when_model_rewrites_them(self):
        initial = mix.create_portrait_remix(self.pool, {})
        original = {d["key"]: d for d in initial["dimensions"]}
        def ignores_lock(payload, **kwargs):
            raw = self.coherent(payload, **kwargs)
            answer = json.loads(raw["text"])
            answer["changes"]["person"] = "model tried to rewrite"
            raw["text"] = json.dumps(answer)
            return raw
        self.bridge.side_effect = ignores_lock
        swapped = mix.create_portrait_remix(self.pool, {"previous": initial, "keep": list(mix.DIMENSIONS.keys()-{"outfit"})})
        payload = json.loads(self.bridge.call_args.args[0]["prompt"])
        self.assertEqual(payload["replacing"], {"key": "outfit", "oldText": original["outfit"]["text"]})
        self.assertNotEqual(payload["dimensions"]["outfit"]["text"], payload["replacing"]["oldText"])
        for d in swapped["dimensions"]:
            if d["key"] == "outfit":
                self.assertNotEqual(d["text"], original["outfit"]["text"])
                self.assertNotEqual(d["sourceId"], original["outfit"]["sourceId"])
            else:
                self.assertEqual(d, original[d["key"]])

    def test_focus_preserves_exact_source_and_conflicting_model_result_is_reported(self):
        initial = mix.create_portrait_remix(self.pool, {})
        focused = {"outfit": initial["dimensions"][4]["text"][:2]}
        second = mix.create_portrait_remix(self.pool, {"previous": initial, "focus": focused})
        self.assertEqual(second["dimensions"][4], initial["dimensions"][4])
        self.assertEqual(json.loads(self.bridge.call_args.args[0]["prompt"])["focus"], focused)
        self.bridge.side_effect = None
        self.bridge.return_value = {"text": '{"conflict":"露背与正面全身冲突，请放开构图。"}'}
        with self.assertRaisesRegex(GenerationError, "放开构图") as caught:
            mix.create_portrait_remix(self.pool, {"previous": initial, "focus": focused})
        self.assertEqual(caught.exception.status, 409)

    def test_rejects_unusable_pools_noop_and_stale_sources_before_bridge(self):
        for payload in ({"assetIds":["p1"]}, {"assetIds":["p1","unknown"]}, {"assetIds":"p1"}, {"keep":["outfit"]}):
            with self.assertRaises(GenerationError):
                mix.create_portrait_remix(self.pool, payload)
        self.bridge.assert_not_called()
        for asset in self.pool.items:
            asset["prompt"] = asset["prompt"].replace("服装样本" + asset["id"][1:], "绿色围巾")
        initial = mix.create_portrait_remix(self.pool, {})
        self.bridge.reset_mock()
        for kwargs in ({"keep": list(mix.DIMENSIONS)}, {"keep": list(mix.DIMENSIONS.keys()-{"outfit"})},
                       {"focus":{"outfit":"另一条裙子"}}):
            with self.assertRaises(GenerationError):
                mix.create_portrait_remix(self.pool, {"previous":initial, **kwargs})
        del self.pool.items[int(initial["dimensions"][0]["sourceId"][1:])]
        with self.assertRaisesRegex(GenerationError, "来源已变动"):
            mix.create_portrait_remix(self.pool, {"previous":initial, "keep":["person"]})
        self.bridge.assert_not_called()

    def test_duplicate_source_prompts_do_not_count_as_a_mix(self):
        for asset in self.pool.items[1:]:
            asset["prompt"] = self.pool.items[0]["prompt"]
        with self.assertRaisesRegex(GenerationError, "不同的维度原词"):
            mix.create_portrait_remix(self.pool, {})
        self.bridge.assert_not_called()

    def test_unusable_model_result_fails_without_partial_preview(self):
        for response in ("no json", "{}", '{"summary":"缺项","changes":{"outfit":"短裙"}}'):
            self.bridge.side_effect = None
            self.bridge.return_value = {"text": response, "model":"fixture"}
            with self.assertRaises(GenerationError) as caught:
                mix.create_portrait_remix(self.pool, {})
            self.assertEqual(caught.exception.status, 502)
            self.assertEqual(caught.exception.details["textModel"], "fixture")


if __name__ == "__main__":
    unittest.main()
