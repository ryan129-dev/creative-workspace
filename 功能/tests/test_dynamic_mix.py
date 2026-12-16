import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import unified_mix
from server.db import StudioDB
from server.generator import GenerationError
from server.portrait_dimensions import split_mix_dimensions
from server.prompt_hash import prompt_hash
from test_api_and_jobs import TINY_PNG


class DynamicMixTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.db = StudioDB(root / 'studio.db', root / 'assets')
        self.silver = self.db.save_bundle_asset(title='银白人像', image_bytes=TINY_PNG, liked=True, prompt='## 构图：大特写\n## 流体形态：银带翻卷\n内缘锐利\n## 手势：指尖微弯')
        description = '## 构图：低处仰视\n## 锁链：金环逐节缩小'
        asset = self.db.save_bundle_asset(title='法相', prompt=description, mode='img2img', image_bytes=TINY_PNG,
            params={'descriptionPromptHash':prompt_hash(description),'referencesMeta':[{'name':'old.png'}]})
        self.sword = 'asset:' + asset['id']

    def preview(self, axes, **other):
        rows = unified_mix.catalog(self.db)
        return unified_mix.preview(self.db, {'profile':'dynamic','records':{r['id']:r['revision'] for r in rows},
                                             'axes':axes, **other})

    def test_cross_source_exact_selection_polish_and_intake(self):
        keys = ['d/流体形态','d/锁链','composition']
        result = self.preview(keys, owners={'composition':self.sword})
        plan = result['plans'][0]
        self.assertEqual([d['recordId'] for d in plan['dimensions']], ['asset:' + self.silver['id'],self.sword,self.sword])
        self.assertEqual(split_mix_dimensions(plan['prompt']), dict(zip(keys,['银带翻卷\n内缘锐利','金环逐节缩小','低处仰视'])))
        self.assertNotIn('手势',plan['prompt'])
        self.assertEqual(self.db.list_prompts()['total'],0)
        context = {'plan':plan,'groupId':result['groupId']}
        with patch('server.mix_polish._model_response',return_value=({'items':[{'index':0,'summary':'金环','changes':{'d/锁链':'金环从近至远缩小'}}]}, {'textModel':'test'})):
            polished = unified_mix.refine(self.db,context)
        self.assertEqual(split_mix_dimensions(polished['prompt'])['d/锁链'],'金环从近至远缩小')
        entry = {k:polished[k] for k in ('versionId','title','prompt','lineageToken')}
        receipt = self.db.intake_mix(result['groupId'],[entry],source_kind='unified')
        saved = self.db.get_prompt(receipt['items'][0]['promptId'])
        self.assertEqual(saved['prompt'],polished['prompt'])
        with self.assertRaises(GenerationError):
            unified_mix.validate_refinement(self.db,{**context,'plan':{**plan,'dimensions':plan['dimensions'][:-1]}})

    def test_single_axis_owner_and_invalid_selection(self):
        plan = self.preview(['d/手势'])['plans'][0]
        self.assertEqual([d['label'] for d in plan['dimensions']],['手势'])
        with self.assertRaises(GenerationError):
            self.preview(['d/手势'],owners={'d/手势':self.sword})
        with self.assertRaises(GenerationError):
            self.preview([])
    def test_older_format_and_preexisting_pending_prompt(self):
        self.assertEqual(split_mix_dimensions('主体：杯子\n釉面纹理：冰裂纹'),{'d/主体':'杯子','d/釉面纹理':'冰裂纹'})
        self.assertNotIn('d/16',split_mix_dimensions('16:9 横幅，树影落在墙上。'))
        self.assertNotIn('d/竖幅 9',split_mix_dimensions('竖幅 9:16 单人肖像。'))
        pending = self.db.create_prompt('独立待拍', '## 新维度：一段原词')
        StudioDB(self.db.db_path, self.db.assets_dir)
        self.assertIsNotNone(self.db.get_prompt(pending['id']))
        self.assertNotIn(pending['id'], {s['id'] for s in unified_mix.catalog(self.db)})
