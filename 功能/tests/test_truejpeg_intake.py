import tempfile
import unittest
from pathlib import Path

from server.db import StudioDB
from server.image_prompt_cleanup import clean_image_prompt
from server.prompt_hash import prompt_hash


class TrueJpegIntakeTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db = StudioDB(Path(directory) / 'db', Path(directory) / 'assets')

    def test_both_add_paths_keep_attribution_in_title_and_dedupe_clean_body(self):
        body = '姿态：侧身望向舞台。\n纹身：手腕有 TRUE JPEG 字样和来源网址。\n服装：红色风衣。'
        row = self.db.create_prompt('TrueJPEG #301 · 人像', body)
        self.assertEqual(row['title'], 'TrueJPEG #301 · 人像')
        self.assertEqual(row['prompt'], clean_image_prompt(body))
        reply = self.db.create_prompts([{'title': '重复', 'prompt': body},
                                       {'title': 'TrueJPEG #302', 'prompt':'人物站在窗边。'}], 'manual')
        self.assertEqual(reply['skipped'], 1)
        self.assertEqual(reply['items'][0]['prompt'], clean_image_prompt('人物站在窗边。'))
        manual = self.db.create_prompt('速记', '保留 手写  格式')
        self.assertEqual(manual['prompt'], '保留 手写  格式')

    def test_history_import_uses_source_and_keeps_original_digest_for_replays(self):
        item = {'source':'TrueJPEG 原词', 'title':'窗边写真', 'prompt':'窗边半身照。'}
        self.assertEqual(self.db.import_prompts([item]), {'inserted':1, 'skipped':0})
        with self.db._connect() as conn:
            row = conn.execute('SELECT prompt FROM prompts').fetchone()
            self.assertEqual(row['prompt'], clean_image_prompt(item['prompt']))
        self.assertEqual(self.db.import_prompts([item]), {'inserted':0, 'skipped':1})

    def test_reimport_reuses_legacy_original_without_rewriting_it(self):
        body = '人物：工匠。\n纹身：True JPEG。'
        with self.db._connect() as conn:
            old = self.db._insert_prompt(conn,'TrueJPEG #19',body,'手动',prompt_hash(body))
        replay = self.db.create_prompt('TrueJPEG #19', body)
        self.assertEqual((replay['id'],replay['prompt'],replay['deduplicated']), (old['id'],body,True))
        self.assertEqual(self.db.create_prompts([{'title':'TrueJPEG #19','prompt':body}],'manual')['skipped'], 1)
