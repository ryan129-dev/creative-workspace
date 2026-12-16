import unittest

from server.db import CONTENT_CATEGORIES
from server.image_prompt_cleanup import IMAGE_CLEAN_RULE
from server.prompt_categories import prompt_categories


class PromptCategoryTests(unittest.TestCase):
    def test_visual_primary_category_in_chinese_and_english(self):
        for expected, examples in (
            ("人像写真", ["一位男模特在影棚拍摄，穿蓝色大衣。", "Candid portrait of a woman on a night train.",
                      "人物照片", "生成一张人物半身照，棕色背景。", "a full body shot of a female model"]),
            ("人物插画", ["赛璐璐少女插画。", "Hand-drawn manga character with a green coat."]),
            ("三视图", ["同一角色正、侧、背并排展示。", "Model sheet with front view, side view and back view."]),
            ("无模特服装", ["将衣物分别铺开，制作一张无模特服装平铺图。", "Flat lay of a dress and matching shoes."]),
            ("日常分镜", ["四格连续分镜，同一个人依次起床、刷牙、出门。", "A storyboard of a girl boarding a train.",
                      "把人物重绘成一页漫画。五个生活瞬间始终是同一个人，下方并排两格分别洗脸和刷牙。"]),
            ("其他素材", ["城市建筑风景摄影。", "Watercolor still life of a vase in portrait orientation."]),
        ):
            self.assertIn(expected, CONTENT_CATEGORIES)
            for example in examples:
                with self.subTest(example=example):
                    self.assertEqual(prompt_categories("", example), [expected])

    def test_ten_dimensions_indicate_a_person_and_ignore_decorative_art(self):
        self.assertEqual(prompt_categories("手稿", "## 人物：短发，浅瞳。\n## 身材：高挑。\n"
                                          "## 服装：水彩印花长裙。\n## 场景：墙上有油画。\n"
                                          "## 画面质感：真实照片的颗粒。"), ["人像写真"])
        self.assertEqual(prompt_categories("照片", "## 人物：独自站立的女孩。\n## 画面质感：细线勾勒的动漫插画。"), ["人物插画"])
        self.assertEqual(prompt_categories("", "Photograph of a woman in a watercolor print dress, framed oil painting behind her."), ["人像写真"])
        self.assertEqual(prompt_categories("", "## 人物：\n## 服装：\n## 构图：空旷的建筑大厅。"), ["其他素材"])

    def test_output_and_positive_observations_override_reference_title_source_and_suffix(self):
        self.assertEqual(prompt_categories("三视图", "把图一的三视图拍成一张独立的真人摄影照片。", "三视图"), ["人像写真"])
        self.assertEqual(prompt_categories("无模特服装", "把参考图三视图拍成一张独立的真人摄影照片。沿用无模特服装平铺图的衣饰。"), ["人像写真"])
        self.assertEqual(prompt_categories("", "角色三视图仅作为造型参考。拍摄单张女性人像。"), ["人像写真"])
        self.assertEqual(prompt_categories("", "参考图：人物三视图。最终是单张女性肖像照片。"), ["人像写真"])
        self.assertEqual(prompt_categories("人像写真", "一只长毛黑犬的油画。", "人像写真"), ["其他素材"])
        self.assertEqual(prompt_categories("女孩", "一名女性的写实人像摄影，非插画，避免三视图。\n"
                                           "Negative prompt: storyboard, anime, mannequin\n" + IMAGE_CLEAN_RULE), ["人像写真"])
        self.assertEqual(prompt_categories("", "一盏台灯的静物摄影。\n" + IMAGE_CLEAN_RULE), ["其他素材"])
        self.assertEqual(prompt_categories("", "模糊片段", "服装提取"), ["无模特服装"])
        self.assertEqual(prompt_categories("", "", "TrueJPEG"), ["其他素材"])

    def test_explicit_pair_has_two_categories_and_a_human_model_is_a_portrait(self):
        self.assertEqual(prompt_categories("", "左右对照同一位模特：左侧真人照片，右侧手绘插画。"),
                         ["人像写真", "人物插画"])
        self.assertEqual(prompt_categories("模特", "模特站在一排挂有裙子的衣架前。"), ["人像写真"])
