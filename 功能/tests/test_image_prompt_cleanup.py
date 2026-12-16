import unittest

from server.image_prompt_cleanup import IMAGE_CLEAN_RULE, LEGACY_IMAGE_RULE, clean_image_prompt, strip_image_rules


class ImagePromptCleanupTests(unittest.TestCase):
    def test_archive_tattoo_section_removes_its_directions_and_url_but_retains_following_sections(self):
        source = (
            '服装：靛蓝外套；胸口织标有字母 A。\n\n'
            '纹身：右手手腕有精细的小写“true jpeg”，打字机风格。\n'
            '左手写有“https://truejpeg.com/”，黑色细线。\n\n'
            '构图：平视半身。\n\n画面质感：保留布料织纹。'
        )
        result = clean_image_prompt(source)
        self.assertEqual(result, '服装：靛蓝外套；胸口织标有字母 A。\n\n构图：平视半身。\n\n'
                         '画面质感：保留布料织纹。\n\n' + IMAGE_CLEAN_RULE)
        self.assertEqual(clean_image_prompt(result), result)

    def test_inline_markings_leave_independent_clothing_pose_and_scene_directions(self):
        source = '服装：蓝色外套，右手有花朵纹身，手持白伞。\n构图：人物靠左，右下角加 True_JPEG 水印，窗外有雨。'
        self.assertEqual(strip_image_rules(clean_image_prompt(source)),
                         '服装：蓝色外套，手持白伞。\n构图：人物靠左，窗外有雨。')
        source = '纹身：左手腕有小字。服装：红色帽子。\n## 水印\n以打字机字体写 True-JPEG。\n## 构图\n中景。'
        self.assertEqual(strip_image_rules(clean_image_prompt(source)), '服装：红色帽子。\n## 构图\n中景。')

    def test_en_and_negative_and_legitimate_text(self):
        source = ('A tattooed singer wearing a red hat, add a True-JPEG watermark, keep the EXIT sign.\n'
                  'No tattoos, no watermarks. 画面无文字、水印或界面。人物：没有纹身的手握着书。')
        result = clean_image_prompt(source)
        self.assertIn('A singer wearing a red hat, keep the EXIT sign.', result)
        self.assertNotIn('True-JPEG', result)
        self.assertIn('No tattoos, no watermarks.', result)
        self.assertIn('画面无文字、水印或界面。', result)
        self.assertIn('没有纹身的手握着书', result)
        self.assertEqual(clean_image_prompt(result), result)

    def test_freeform_subjects_and_unrelated_items_survive(self):
        cases = {
            'A musician shows a tattoo on her arm in a bookshop.': 'A musician in a bookshop.',
            'Portrait of a tattoo artist at work.': 'Portrait of a tattoo artist at work.',
            '造型：带纹身、白衬衣、银耳环。': '造型：白衬衣、银耳环。',
            '女演员展示肩部浅色刺青，拿着一本书。': '女演员，拿着一本书。',
        }
        for original, expected in cases.items():
            self.assertEqual(strip_image_rules(clean_image_prompt(original)), expected)

    def test_skin_ink_verbs_unicode_brand_variants_and_apparel(self):
        cases = {
            '不带纹身的裁缝。': '不带纹身的裁缝。',
            '一名穿红上衣的女性，右臂纹有玫瑰，站在窗边。': '一名穿红上衣的女性，站在窗边。',
            '肖像带着精致的玫瑰纹身，坐在阳台。': '肖像，坐在阳台。',
            '手腕上刻着“True–JPEG”，远处有条狗。': '远处有条狗。',
            '她左小腿刺有一朵花，手持白伞。': '她，手持白伞。',
            '蓝夹克的右臂处刺有银色花纹，裙摆是水波纹。': '蓝夹克的右臂处刺有银色花纹，裙摆是水波纹。',
            '带着白伞的女子手腕上刻着“True—JPEG”，旁边是街灯。': '带着白伞的女子，旁边是街灯。',
            '卧室里有皮椅，右下角写 True JPEG，桌面有书。': '卧室里有皮椅，桌面有书。',
        }
        for original, expected in cases.items():
            with self.subTest(original=original):
                self.assertEqual(strip_image_rules(clean_image_prompt(original)), expected)

    def test_clean_and_legacy_prompts_and_existing_rules(self):
        original = '服装：夹克刺绣 LOGO。\n画面：书店招牌保留文字。'
        for tail in ('', LEGACY_IMAGE_RULE, '\n\n' + IMAGE_CLEAN_RULE,
                     LEGACY_IMAGE_RULE + IMAGE_CLEAN_RULE + '\n\n' + LEGACY_IMAGE_RULE):
            with self.subTest(tail=tail):
                self.assertEqual(strip_image_rules(original + tail), original)
                self.assertEqual(clean_image_prompt(original + tail), original + '\n\n' + IMAGE_CLEAN_RULE)
        self.assertEqual(strip_image_rules(LEGACY_IMAGE_RULE + ' 后文'), LEGACY_IMAGE_RULE + ' 后文')
        self.assertEqual(clean_image_prompt('水印：右上角的小号文字标。'), IMAGE_CLEAN_RULE)
