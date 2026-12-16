"""Verbatim swaps inside the selected source pool, independent of archived creation requests."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import fragment_rejections, fragment_store, generator, mix_corpus, text_models, unified_mix
from server.db import StudioDB
from test_api_and_jobs import TINY_PNG


class MixCorpusTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = StudioDB(root / "db", root / "assets", workspace_root=root)
        self.keys = []
        self.primary = self.add("白色翻领短衫")
        self.second = self.add("暗红色折裥长裙")
        self.painting = self.add("银色披肩", "人物插画", "赛璐璐插画")
        self.views = self.add("三视图制式套装", "三视图", "三视图，浅灰棚拍")
        self.day = self.add("自然光花裙", "人像写真", "胶片摄影，只有自然光")

    def add(self, outfit, tag="人像写真", texture="便携 CCD 直闪写真，写实摄影而非插画"):
        prompt = f"## 人物：一名成年女性\n## 服装：{outfit}\n## 场景：{outfit}的搭配背景\n## 画面质感：{texture}"
        asset = self.db.save_bundle_asset(title=outfit, image_bytes=TINY_PNG, prompt=prompt, tags=[tag], liked=True)
        key = "asset:" + asset["id"]
        self.keys.append(key)
        return key

    def preview(self, axes=("outfit", "texture"), **extra):
        records = {r["id"]: r["revision"] for r in unified_mix.catalog(self.db, "portrait")
                   if r["id"] in self.keys}
        opts = {"profile": "portrait", "axes": list(axes), "records": records,
                "owners": {"outfit": self.primary}, **extra}
        result = unified_mix.preview(self.db, opts)
        return {"groupId": result["groupId"], "plan": result["plans"][0]}

    def test_outfit_only_uses_different_original_and_never_exits_the_selection(self):
        self.add("暗红色折裥长裙")
        self.add("未选的黄色上衣")
        self.keys = [self.primary, self.second, self.keys[-2]]
        before = self.preview(["outfit"])["plan"]["dimensions"][0]
        with patch("server.generator.call_local_chatgpt") as model:
            for _ in range(4):
                plan = self.preview(["outfit"], owners={}, excludeOutfit=before["fragmentId"])["plan"]
                selected, = plan["dimensions"]
                self.assertEqual(selected["text"], selected["sourceText"])
                self.assertEqual(selected["text"], "暗红色折裥长裙")
                self.assertIn(selected["recordId"], self.keys[1:])
                self.assertNotIn("corpus", plan)
            model.assert_not_called()
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_mixed_pool_matches_style_but_honors_manual_choices(self):
        opts = {"texture": self.painting}
        selection = self.preview(owners=opts)
        self.assertEqual([d["recordId"] for d in selection["plan"]["dimensions"]], [self.painting]*2)
        self.assertNotIn("corpus", selection["plan"])
        fixed = self.preview(owners={**opts, "outfit": self.primary})
        self.assertEqual([d["recordId"] for d in fixed["plan"]["dimensions"]], [self.primary, self.painting])
        style = text_models.save(self.db, {"kind": "style", "prompt": "画面质感：日式赛璐璐插画"})
        plan = self.preview(owners={}, textStyleId=style["id"])["plan"]
        self.assertEqual([d["recordId"] for d in plan["dimensions"]], [self.painting, style["id"]])

    def test_auto_swap_follows_chosen_style_and_manual_outfit_takes_priority(self):
        old = fragment_store.fragment_id("outfit", "白色翻领短衫")
        for manual in (None, self.day, self.painting):
            owners = {"texture": self.primary}
            if manual:
                owners["outfit"] = manual
            plan = self.preview(owners=owners, excludeOutfit=old)["plan"]
            outfit, style = plan["dimensions"]
            self.assertEqual(outfit["recordId"], manual or self.second)
            self.assertEqual(style["recordId"], self.primary)
        with self.assertRaisesRegex(generator.GenerationError, "其他服装"):
            self.preview(owners={"outfit": self.primary, "texture": self.primary}, excludeOutfit=old)

    def test_style_donor_cannot_change_after_filtering(self):
        bridge = self.add("海蓝色长裙", texture="自然光与机顶直闪")
        rows = {r["id"]: r for r in unified_mix.catalog(self.db, "portrait")}
        pool = [[(k, rows[k]["parts"]["texture"])] for k in (bridge, self.primary, self.day)]
        with patch("server.mix_corpus.random.choice", side_effect=lambda values: values[0]):
            result = mix_corpus.matching_pools({"texture": pool, "outfit": pool}, rows, {})
        self.assertEqual(result["texture"], [pool[0]])
        self.assertEqual(result["outfit"], pool)

    def test_rephrasing_the_same_pose_can_be_detected_locally(self):
        a = "她侧坐在矮堤的平顶上，左胯坐实，上身略向后倾，右手撑在身后。双膝并拢朝画面右侧。"
        b = "侧坐在低矮的宽石台边，左胯坐实，双膝并拢斜向画面右侧。右手撑在身后半掌远的台面上。"
        self.assertTrue(mix_corpus.repeated_pose(a, b))
        self.assertFalse(mix_corpus.repeated_pose(a, "站在圆窗左侧，右手撑在身后，扬起下巴，肩膀向画面右侧转去。"))

    def test_only_blocked_outfit_cannot_trigger_reroll_of_other_dimensions(self):
        self.keys = [self.primary, self.second]
        plan = self.preview(owners={"texture": self.primary, "outfit": self.primary})["plan"]
        outfit, style = plan["dimensions"]
        with patch("server.fragment_rejections.blocked_combinations", return_value={
                fragment_rejections.combination_key({"outfit": "暗红色折裥长裙", "texture": style["text"]})}):
            with self.assertRaisesRegex(generator.GenerationError, "其他可用服装"):
                self.preview(owners={"texture": self.primary}, excludeOutfit=outfit["fragmentId"])

    def test_local_outfit_rechecks_disabled_fragment(self):
        self.keys = [self.primary]
        entry = {"mode": "text2img", "id": "local:blue", "title": "蓝",
                 "parts": {"服装": "钴蓝真丝衬衫", "人物": "一名成年女性", "画面质感": "CCD 直闪写真"}}
        previous = fragment_store.fragment_id("outfit", "白色翻领短衫")
        def change():
            return self.preview(["outfit"], local=[entry], owners={}, excludeOutfit=previous)
        self.assertEqual(change()["plan"]["dimensions"][0]["text"], "钴蓝真丝衬衫")
        with self.db._connect() as conn:
            fragment_store.disable_fragment(conn, fragment_store.fragment_id("outfit", "钴蓝真丝衬衫"))
        with self.assertRaisesRegex(generator.GenerationError, "其他服装"):
            change()

    def test_near_copy_detected_without_rejecting_new_designs_in_same_style(self):
        text = "雾蓝色针织短开衫，宽袖口高高卷起，斜开襟沿肩头绕过一圈，背面有一行银扣。"
        self.assertTrue(mix_corpus.similar(text, text.replace("银扣", "铜扣")))
        self.assertFalse(mix_corpus.similar(text, "雾蓝色缎面裙从腰侧折出斜向裙褶，硬纱在裙脚撑出梯形轮廓。"))
