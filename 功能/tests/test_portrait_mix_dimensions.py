import unittest

from server.portrait_dimensions import (
    DIMENSIONS, format_portrait_description, portrait_mix_parts, split_mix_dimensions, split_portrait_mix_dimensions,
)


class PortraitMixDimensionTests(unittest.TestCase):
    def test_old_plain_and_recognized_headings_join_under_the_ten_axes(self):
        lines = [
            "上衣：蓝色夹克", "人物：短发", "肤色与妆容：暖色，淡妆", "皮肤：细腻",
            "腹部：线条自然", "腿部：修长", "胸背带：银扣", "腰包：翻盖", "包：帆布",
            "手套：针织", "短裙：百褶", "面料质感：棉质", "相关道具：手提灯",
            "烘焙细节：奶油", "搅打成峰形", "手势：握住提梁", "光线：暖光",
        ]
        expected = {
            "person": "短发\n肤色与妆容：暖色，淡妆\n皮肤：细腻", "body": "腹部：线条自然\n腿部：修长", "pose": "手势：握住提梁",
            "outfit": "上衣：蓝色夹克\n胸背带：银扣\n腰包：翻盖\n包：帆布\n手套：针织\n短裙：百褶\n面料质感：棉质",
            "scene": "相关道具：手提灯", "light": "暖光",
        }
        for prefix in ("", "## "):
            with self.subTest(prefix=prefix):
                text = "\n".join(prefix + line if "：" in line else line for line in lines)
                result = split_portrait_mix_dimensions(text)
                self.assertEqual(result, expected)
                self.assertEqual(list(result), [k for k in DIMENSIONS if k in expected])

    def test_archive_headings_and_aspect_ratio_in_continuation(self):
        prompt = "## 1. 构图（Composition）\n16:9 横幅。\n## 2. 光线\n侧光。\n【额外说明】\n未知段文字"
        self.assertEqual(split_portrait_mix_dimensions(prompt), {"light": "侧光。", "composition": "16:9 横幅。"})
        self.assertEqual(split_portrait_mix_dimensions("烘焙细节：背景是白墙。"), {})
        self.assertEqual(split_portrait_mix_dimensions("背景为白墙。"), {"scene": "背景为白墙。"})
        self.assertEqual(split_portrait_mix_dimensions("背景为白墙。", allow_prose=False), {})

    def test_local_parts_share_aliases_and_discard_unknown_subsections(self):
        parts = {"d/胸背带": "银扣", "d/腰包": "翻盖", "d/服装与配饰": "围巾",
                 "person": "短发\n烘焙细节：奶油", "d/烘焙细节": "奶油", "d/手枪": "金属道具"}
        self.assertEqual(portrait_mix_parts(parts), {
            "person": "短发", "outfit": "胸背带：银扣\n腰包：翻盖\n服装与配饰：围巾", "scene": "手枪：金属道具",
        })

    def test_short_values_keep_their_subject_after_saving_and_reopening(self):
        text = "## 上衣：白色\n## 下装：深蓝色\n## 包：灰色\n## 姿势：靠墙站立"
        expected = {"pose": "靠墙站立", "outfit": "上衣：白色\n下装：深蓝色\n包：灰色"}
        saved = "\n".join(f"## {DIMENSIONS[k]}：{v}" for k, v in expected.items())
        self.assertEqual(split_portrait_mix_dimensions(text), expected)
        self.assertEqual(split_portrait_mix_dimensions(saved), expected)
        self.assertEqual(portrait_mix_parts(expected), expected)
        disabled = lambda *ref: ref == ("d/上衣", "白色")
        self.assertNotIn("白色", split_portrait_mix_dimensions(saved, is_disabled=disabled)["outfit"])
        self.assertNotIn("白色", portrait_mix_parts(expected, is_disabled=disabled)["outfit"])

    def test_identical_descriptions_on_separate_detailed_axes_keep_distinct_ids(self):
        text = "## 上衣：暖色\n## 下装：暖色\n## 道具：暖色"
        result = split_portrait_mix_dimensions(text, is_disabled=lambda *ref: ref == ("d/上衣", "暖色"))
        self.assertEqual(result, {"outfit": "下装：暖色", "scene": "道具：暖色"})

    def test_narrative_colons_stay_with_parent_and_prefix_can_contribute(self):
        prompt = ("背景为白墙。\n身材：人物为丰满自然沙漏型身材：腰线明显。\n"
                  "服装：左侧人物穿深藏青色女仆长裙：领口为白色。\n"
                  "右侧人物穿同样的长裙：袖口也为白色。\n烘焙细节：奶油。")
        expected = {"body": "人物为丰满自然沙漏型身材：腰线明显。",
                    "outfit": "左侧人物穿深藏青色女仆长裙：领口为白色。\n右侧人物穿同样的长裙：袖口也为白色。",
                    "scene": "背景为白墙。"}
        self.assertEqual(split_portrait_mix_dimensions(prompt), expected)
        self.assertEqual(portrait_mix_parts(expected), expected)

    def test_unknown_inline_label_is_prose_in_an_explicit_parent(self):
        text = "白色上衣：涤纶，肩部收紧。"
        expected = {"outfit": text}
        self.assertEqual(split_portrait_mix_dimensions("## 服装：" + text + "\n烘焙细节：奶油。"), expected)
        self.assertEqual(portrait_mix_parts({"outfit": text + "\n烘焙细节：奶油。"}), expected)
        self.assertEqual(split_portrait_mix_dimensions("## 服装：道具：衣襟有一枚别针。"),
                         {"outfit": "道具：衣襟有一枚别针。"})

    def test_disabled_original_and_combined_ids_and_preview_dependencies(self):
        text = "## 上衣：蓝色夹克\n## 腰包：帆布包\n## 手势：摆手"
        old_parts = split_mix_dimensions(text)
        self.assertIn("d/上衣", old_parts)
        for parse in (lambda **kw: split_portrait_mix_dimensions(text, **kw),
                      lambda **kw: portrait_mix_parts(old_parts, **kw)):
            refs = {}
            self.assertEqual(parse(dependencies=refs)["outfit"], "上衣：蓝色夹克\n腰包：帆布包")
            self.assertIn(("d/上衣", "蓝色夹克"), refs["outfit"])
            self.assertIn(("outfit", "蓝色夹克\n帆布包"), refs["outfit"])
            self.assertIn(("outfit", "上衣：蓝色夹克\n腰包：帆布包"), refs["outfit"])
            self.assertEqual(parse(is_disabled=lambda *part: part == ("d/上衣", "蓝色夹克"))["outfit"], "腰包：帆布包")
            self.assertEqual(parse(is_disabled=lambda *part: part == ("outfit", "蓝色夹克\n帆布包")), {"pose": "手势：摆手"})

    def test_an_old_disabled_parent_is_still_checked_after_splitting(self):
        text = "## 1. 人物\n短发\n皮肤：自然\n## 2. 姿态\n坐着"
        old = split_mix_dimensions(text)
        refs = {}
        split_portrait_mix_dimensions(text, dependencies=refs)
        self.assertIn(("person", old["person"]), refs["person"])
        self.assertEqual(split_portrait_mix_dimensions(text, is_disabled=lambda *p: p == ("person", old["person"])),
                         {"pose": "坐着"})


class PortraitDescriptionFormatTests(unittest.TestCase):
    def test_order_sparse_fields_and_exact_readback(self):
        text = ("提示词如下\n```markdown\n## 手势：手持花束。\n## 皮肤：（无可见信息）\n"
                "## 人物：无妆。\n## 画面质感：有轻微颗粒。\n## 腰包：灰色\n"
                "## 烘焙细节：白色奶油。\n## 相机参数：无法从图中可靠判断。\n"
                "```\n这就是这张图的描述。")
        plan = format_portrait_description(text)
        self.assertEqual([line.split("：")[0] for line in plan.splitlines() if line.startswith("##")],
                         ["## " + label for label in DIMENSIONS.values()])
        self.assertIn("## 相机参数：\n\n", plan)
        self.assertEqual(split_portrait_mix_dimensions(plan), {
            "person": "无妆。", "pose": "手势：手持花束。", "outfit": "腰包：灰色", "texture": "有轻微颗粒。",
        })
        self.assertEqual(format_portrait_description(plan), plan)

    def test_rejects_unlabelled_or_empty_observations(self):
        for text in (None, "", "背景是白墙，采用侧光。", "## 烘焙细节：背景是白墙。",
                     "## 妆容：—\n## 构图：N/A\n## 浅色边框：背景是白墙。\n## 场景：未提供。"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                format_portrait_description(text)

    def test_keep_partial_observations_and_empty_individual_bodies(self):
        plan = format_portrait_description("## 场景：\n```\n背景是白墙。\n```\n## 身材：\n未知\n仅上半身可见。\n"
                                           "## 表情：无明显笑意。\n## 衣着：\n## 腹部：未知\n## 相机参数：型号不详，浅景深。")
        parts = split_portrait_mix_dimensions(plan)
        self.assertEqual(parts, {"body": "仅上半身可见。", "expression": "无明显笑意。",
                                 "scene": "背景是白墙。", "camera": "型号不详，浅景深。"})
        self.assertEqual(format_portrait_description(plan), plan)
