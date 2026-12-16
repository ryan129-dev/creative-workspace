import base64
import hashlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from test_api_and_jobs import FakeHandlerMixin, TINY_PNG, TINY_DATA_URL
from server import app, generator
from server.db import StudioDB
from server.image_prompt_cleanup import clean_image_prompt, strip_image_rules


# A valid 1×2 PNG whose portrait aspect differs from the landscape layout.
PORTRAIT_PNG_BASE64 = (
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAACCAIAAAAW4yFwAAAAEElEQVR4nGNQcEhgMAgoAAAF6AGxvZBPZAAAAABJRU5ErkJggg=='
)


class TestStylePresets(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = StudioDB(root / 'data/db.sqlite', root / 'ws/资产/工作台生成', workspace_root=root / 'ws')
        self.ctx = app.StudioContext(self.db, root / 'ws')
        self.handler = app.make_handler(self.ctx)
        self.asset = self.db.save_bundle_asset(title='底图', prompt='', image_bytes=TINY_PNG)
        self.route = f'/api/assets/{self.asset["id"]}/style-convert'

    def tearDown(self):
        self.tmp.cleanup()

    def req(self, method, path, body=None):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, method, path, body)
        return status, json.loads(raw)

    def wait(self, job_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.db.get_job(job_id)
            if job['status'] not in ('queued', 'running'):
                return job
            time.sleep(.01)
        self.fail('job did not finish')

    def test_configuration_and_failure(self):
        status, data = self.req('GET', '/api/style-presets')
        self.assertEqual(status, 200)
        self.assertEqual([(p['id'], p['kind'], p['label']) for p in data['presets']], [
            ('warm-brown-cel', 'style', '赛璐璐'),
            ('three-view', 'layout', '三视图'),
        ])
        presets = {p['id']: p for p in app.load_style_presets()}
        self.assertEqual({p['module'] for p in presets.values() if p.get('studioStyle')}, {
            'warm-brown-cel',
        })
        for preset in presets.values():
            if preset['kind'] != 'layout':
                self.assertNotIn('size', preset)
        self.assertEqual(presets['three-view']['sizeMode'], '1:1')
        self.assertEqual(presets['three-view']['size'], '1024x1024')
        for contents in (None, '{bad', '{"presets":[{"id":"x"}]}'):
            path = Path(self.tmp.name) / 'bad.json'
            if contents is not None: path.write_text(contents)
            with mock.patch.object(app, 'STYLE_PRESETS_PATH', path), self.assertLogs('server.app', level='ERROR'):
                self.assertEqual(self.req('GET', '/api/style-presets')[0], 503)

    def test_prompts_fit_archive_contract(self):
        archives = {
            'warm-brown-cel': '预设配方-赛璐璐.md',
        }
        for preset in app.load_style_presets():
            with self.subTest(preset=preset['id']):
                filename = preset['archive']
                self.assertEqual(filename, Path(filename).name)
                archive = (app.STYLE_ARCHIVES_DIR / filename).read_text(encoding='utf-8')
                self.assertTrue(archive.strip())
                prompt = preset['prompt']
                length = len(prompt.replace('\n', ''))
                self.assertGreaterEqual(length, 200)
                self.assertLessEqual(length, 250)
                if preset['id'] in archives:
                    self.assertEqual(filename, archives[preset['id']])
                    self.assertNotIn('promptFrom', preset)
                    opening, treatment, exclusions, closing = prompt.splitlines()
                    self.assertIn(opening, archive)
                    self.assertIn(closing, archive)
                    self.assertTrue(treatment.strip())
                    self.assertEqual(len(exclusions.rstrip('。').split('、')), 4)

    def test_unusable_archive_isolated_to_one_recipe(self):
        root = Path(self.tmp.name)
        archives = root / 'references'
        archives.mkdir()
        (archives / '可用.md').write_text('档案正文', encoding='utf-8')
        (archives / '空.md').write_text(' \n', encoding='utf-8')
        (archives / '非文本.md').write_bytes(b'\xff')
        (archives / '目录.md').mkdir()
        outside = root / '目录外.md'
        outside.write_text('目录外正文', encoding='utf-8')
        path = root / 'presets.json'
        valid = {**app.load_style_presets()[0], 'archive': '可用.md', 'studioStyle': False}
        without_archive = {k: v for k, v in valid.items() if k != 'archive'}
        without_archive['id'] = 'invalid'
        with mock.patch.object(app, 'STYLE_PRESETS_PATH', path), mock.patch.object(app, 'STYLE_ARCHIVES_DIR', archives):
            path.write_text(json.dumps({'presets': [valid]}), encoding='utf-8')
            self.assertEqual(self.req('GET', '/api/style-presets')[0], 200)
            for field in ({}, {'archive': ''}, {'archive': None}, {'archive': '../目录外.md'},
                          {'archive': str(outside)}, {'archive': '不存在.md'}, {'archive': '目录.md'},
                          {'archive': '非文本.md'}, {'archive': '空.md'}):
                with self.subTest(field=field):
                    path.write_text(json.dumps({'presets': [valid, {**without_archive, **field}]}), encoding='utf-8')
                    with self.assertLogs('server.app', level='ERROR'):
                        status, catalog = self.req('GET', '/api/style-presets')
                        self.assertEqual((status, [p['id'] for p in catalog['presets']]), (200, [valid['id']]))
                        self.assertEqual(self.req('POST', self.route, {'presetId': 'invalid'})[0], 503)

    def test_style_preset_groups_are_exposed_independently_of_kind(self):
        status, data = self.req('GET', '/api/style-presets')
        self.assertEqual(status, 200)
        self.assertEqual({p['id']: p['group'] for p in data['presets']}, {
            'warm-brown-cel': 'illustration',
            'three-view': 'layout',
        })
        preset = next(p for p in app.load_style_presets() if p['id'] == 'warm-brown-cel')
        moved = {**preset, 'group': 'layout'}
        path = Path(self.tmp.name) / 'valid-group.json'
        path.write_text(json.dumps({'presets': [moved]}), encoding='utf-8')
        with mock.patch.object(app, 'STYLE_PRESETS_PATH', path):
            self.assertEqual(self.req('GET', '/api/style-presets'), (200, {'presets': [{**moved, 'prompt': generator.builtin_image_prompt(moved['prompt'])}]}))

    def test_style_preset_missing_group_is_rejected(self):
        presets = app.load_style_presets()
        del presets[1]['group']
        path = Path(self.tmp.name) / 'missing-group.json'
        path.write_text(json.dumps({'presets': presets}), encoding='utf-8')
        with mock.patch.object(app, 'STYLE_PRESETS_PATH', path), self.assertLogs('server.app', level='ERROR'):
            self.assertEqual([p['id'] for p in self.req('GET', '/api/style-presets')[1]['presets']], ['warm-brown-cel'])

    def test_style_preset_invalid_group_is_rejected(self):
        presets = app.load_style_presets()
        path = Path(self.tmp.name) / 'invalid-group.json'
        for group in ('fashion', '', None, ['photo']):
            with self.subTest(group=group):
                presets[1]['group'] = group
                path.write_text(json.dumps({'presets': presets}), encoding='utf-8')
                with mock.patch.object(app, 'STYLE_PRESETS_PATH', path), self.assertLogs('server.app', level='ERROR'):
                    self.assertEqual([p['id'] for p in self.req('GET', '/api/style-presets')[1]['presets']], ['warm-brown-cel'])

    def test_portrait_layout_preset_uses_fixed_request_size(self):
        preset = next(p for p in app.load_style_presets() if p['id'] == 'three-view')
        preset = {**preset, 'id': 'portrait-layout', 'label': '竖版排版测试', 'sizeMode': '2:3', 'size': '1024x1536'}
        path = Path(self.tmp.name) / 'portrait.json'
        path.write_text(json.dumps({'presets': [preset]}), encoding='utf-8')
        response = {'image': TINY_DATA_URL, 'model': 'actual-model'}
        with (
            mock.patch.object(app, 'STYLE_PRESETS_PATH', path),
            mock.patch.object(generator, 'call_local_chatgpt', return_value=response) as bridge,
        ):
            self.assertEqual(app.load_style_presets(), [preset])
            status, submitted = self.req('POST', self.route, {'presetId': preset['id']})
            self.assertEqual(status, 202)
            job = self.wait(submitted['jobId'])
        self.assertEqual(job['status'], 'completed')
        bridge.assert_called_once()
        self.assertEqual(bridge.call_args.args[0]['size'], '1024x1536')
        self.assertEqual(bridge.call_args.args[0]['references'], [TINY_DATA_URL])

    def test_layout_preset_rejects_other_sizes(self):
        preset = next(p for p in app.load_style_presets() if p['id'] == 'three-view')
        path = Path(self.tmp.name) / 'invalid-layout.json'
        for size in ('864x1536', '2048x2048'):
            with self.subTest(size=size):
                path.write_text(json.dumps({'presets': [{**preset, 'size': size}]}), encoding='utf-8')
                with mock.patch.object(app, 'STYLE_PRESETS_PATH', path), self.assertLogs('server.app', level='ERROR'):
                    self.assertEqual(self.req('GET', '/api/style-presets')[0], 503)

    def test_validation(self):
        with mock.patch.object(generator, '_start_generation_job') as start_generation:
            self.assertEqual(self.req('POST', '/api/assets/missing/style-convert', {'presetId': 'warm-brown-cel'})[0], 404)
            for value in (
                'ccd', 'photoreal', 'baroque-fantasy-cg', 'wookiee-25d', 'warm-brown-cel-standard',
                'noir-illustration', 'daily-storyboard', 'three-view-aligned', 'drapery-painting',
                'ccd-flash', 'dark-flash', 'film-warm', 'y2k-fashion', 'three-view-square',
                '2-5d', 'anime-thick', 'fantasy-particle-cg', 'retro-poster-fashion',
                'cream-backlight-cg', 'peach-line-25d', 'baroque-fantasy-cg-recreate',
                'drapery-painting-recreate', 'missing', '', None, [],
            ):
                with self.subTest(preset_id=value):
                    self.assertEqual(self.req('POST', self.route, {'presetId': value})[0], 400)
            for value in ('detail', '', None, []):
                with self.subTest(model_profile=value):
                    self.assertEqual(self.req('POST', self.route, {'presetId': 'warm-brown-cel', 'modelProfile': value})[0], 400)
            start_generation.assert_not_called()

    def test_output_and_layout(self):
        response = {'image': TINY_DATA_URL, 'model': 'actual-model', 'modelSource': 'provider'}
        cases = [
            ('warm-brown-cel', '1024x1024', '风格转换', ['风格转换', '赛璐璐']),
            ('three-view', '1024x1024', '三视图', ['三视图']),
        ]
        with mock.patch.object(generator, 'call_local_chatgpt', return_value=response) as bridge:
            for preset, size, group, tags in cases:
                bridge.reset_mock()
                status, submitted = self.req('POST', self.route, {'presetId': preset})
                self.assertEqual(status, 202)
                job = self.wait(submitted['jobId'])
                self.assertEqual((job['mode'], job['status']), ('img2img', 'completed'))
                bridge.assert_called_once()
                params = job['params']
                self.assertNotIn('contentPromptHash', params)
                self.assertNotIn('recreateArchive', params)
                config = next(p for p in app.load_style_presets() if p['id'] == preset)
                self.assertEqual(params['promptHash'], hashlib.sha256(job['prompt'].encode()).hexdigest())
                self.assertEqual((params['stylePreset'], params['sourceAssetId'], params['size'], params['modelProfile']), (preset, self.asset['id'], size, 'standard'))
                self.assertEqual(params['referencesMeta'], [{'kind': 'asset', 'assetId': self.asset['id']}])
                payload = bridge.call_args.args[0]
                self.assertEqual(payload['action'], 'generate')
                self.assertEqual(payload['prompt'], job['prompt'])
                self.assertEqual(payload['references'], [TINY_DATA_URL])
                self.assertEqual(payload['size'], size)
                expected_prompt = config['prompt']
                if config.get('studioStyle'):
                    opening, lighting, exclusions, ending = expected_prompt.splitlines()
                    expected_prompt = '\n'.join((
                        opening, '以附图为准，保留人物数量、五官、发型、服装、姿势、场景和构图，只转换画风。',
                        lighting, exclusions, ending,
                    ))
                self.assertEqual(payload['prompt'], clean_image_prompt(expected_prompt))
                self.assertEqual(payload['modelPolicy']['primary'], 'gpt-image-2.6-sunburst')
                asset = self.db.get_asset(job['assetId'])
                self.assertEqual(asset['sourceGroup'], group)
                self.assertEqual(asset['tags'], tags + ['from-' + self.asset['id'][:8]])
                meta = json.loads(self.db.resolve_path(asset['metaPath']).read_text())
                self.assertEqual(meta['params'], asset['params'])
                self.assertEqual(asset['params']['jobId'], job['id'])
                self.assertEqual(asset['params']['model'], 'actual-model')

    def test_studio_style_uses_selected_portrait_asset_and_its_aspect(self):
        source = self.db.save_bundle_asset(
            title='竖幅插画', prompt='原图提示词', image_bytes=base64.b64decode(PORTRAIT_PNG_BASE64),
        )
        ref = {'kind': 'asset', 'assetId': source['id']}
        with mock.patch.object(generator, 'call_local_chatgpt', return_value={
            'image': TINY_DATA_URL, 'model': 'test-image',
        }) as bridge:
            status, submitted = self.req('POST', '/api/jobs', {
                'inputMode': 'image-to-image', 'recipe': 'warm-brown-cel', 'references': [ref],
            })
            self.assertEqual(status, 202, submitted)
            job = self.wait(submitted['id'])
        self.assertEqual(job['status'], 'completed', job['error'])
        self.assertEqual(job['params']['sourceAssetId'], source['id'])
        self.assertEqual(job['params']['stylePreset'], 'warm-brown-cel')
        self.assertEqual(bridge.call_args.args[0]['size'], '864x1536')
        self.assertEqual(bridge.call_args.args[0]['references'], [f'data:image/png;base64,{PORTRAIT_PNG_BASE64}'])

    def test_square_layout_requests_fixed_size_from_portrait_reference(self):
        source = self.db.save_bundle_asset(
            title='竖幅底图', prompt='', image_bytes=base64.b64decode(PORTRAIT_PNG_BASE64),
        )
        self.assertEqual((source['width'], source['height']), (1, 2))
        preset_id = 'three-view'
        preset = next(p for p in app.load_style_presets() if p['id'] == preset_id)
        response = {'image': TINY_DATA_URL, 'model': 'actual-model', 'modelSource': 'provider'}
        with mock.patch.object(generator, 'call_local_chatgpt', return_value=response) as bridge:
            route = f'/api/assets/{source["id"]}/style-convert'
            status, submitted = self.req('POST', route, {'presetId': preset_id})
            self.assertEqual(status, 202)
            job = self.wait(submitted['jobId'])
            self.assertEqual(job['status'], 'completed')
        bridge.assert_called_once()
        payload = bridge.call_args.args[0]
        self.assertEqual(payload['size'], '1024x1024')
        self.assertEqual(payload['references'], [f'data:image/png;base64,{PORTRAIT_PNG_BASE64}'])
        self.assertEqual(payload['prompt'], clean_image_prompt(preset['prompt']))
        self.assertIn('头顶同高、头部等大', payload['prompt'])
        self.assertIn('重心压在一侧腿', payload['prompt'])
        self.assertIn('胸上近景贴底', payload['prompt'])
        self.assertIn('发顶、两侧发丝、双肩和上臂外轮廓完整入画', payload['prompt'])
        self.assertIn('肩臂可跨区与右侧轮廓连续重叠', payload['prompt'])
        self.assertIn('正、侧、背全身', payload['prompt'])
        self.assertIn('从头到鞋完整', payload['prompt'])

        params = job['params']
        self.assertEqual(params['size'], payload['size'])
        self.assertEqual(params['sourceAssetId'], source['id'])
        self.assertEqual(params['stylePreset'], preset_id)
        asset = self.db.get_asset(job['assetId'])
        self.assertEqual(asset['params']['size'], payload['size'])
        self.assertEqual(asset['params']['stylePreset'], preset_id)
        self.assertEqual(asset['prompt'], payload['prompt'])
        self.assertEqual(asset['sourceGroup'], '三视图')
        self.assertEqual(asset['tags'], ['三视图', f'from-{source["id"][:8]}'])

    def test_layout_reruns_retain_preset_and_category(self):
        for preset_id, label in [('three-view', '三视图'), ('daily-storyboard', '日常分镜')]:
            with self.subTest(preset=preset_id), mock.patch.object(generator, 'call_local_chatgpt', return_value={
                'image': TINY_DATA_URL, 'model': 'actual-model',
            }) as bridge:
                if preset_id == 'daily-storyboard':
                    original = self.db.create_job(
                        mode='img2img', title='旧日常分镜', status='completed', prompt='旧版分镜版式。',
                        params={'stylePreset': preset_id, 'presetKind': 'layout', 'layoutLabel': label,
                                'sourceAssetId': self.asset['id'], 'size': '1024x1536',
                                'referencesMeta': [{'kind': 'asset', 'assetId': self.asset['id']}]},
                    )
                else:
                    status, submitted = self.req('POST', self.route, {'presetId': preset_id})
                    self.assertEqual(status, 202)
                    original = self.wait(submitted['jobId'])
                self.assertEqual(original['params']['layoutLabel'], label)
                # A historical job has no layoutLabel and its old asset may have the wrong source group.
                old_params = {k: v for k, v in original['params'].items() if k != 'layoutLabel'}
                old_job = self.db.create_job(mode='img2img', title=original['title'], status='completed',
                                             prompt=original['prompt'], params=old_params)
                for previous in (old_job, original):
                    bridge.reset_mock()
                    status, submitted = self.req('POST', f'/api/jobs/{previous["id"]}/regenerate', {'model': 'gpt-image-2'})
                    self.assertEqual(status, 202)
                    rerun = self.wait(submitted['id'])
                    self.assertEqual((rerun['status'], rerun['prompt']), ('completed', original['prompt']))
                    bridge.assert_called_once()
                    self.assertEqual(bridge.call_args.args[0]['references'], [TINY_DATA_URL])
                    asset = self.db.get_asset(rerun['assetId'])
                    self.assertEqual((asset['sourceGroup'], asset['title']), (label, original['title']))
                    self.assertEqual(asset['tags'], [label, 'from-' + self.asset['id'][:8]])
                    for params in (asset['params'], rerun['params']):
                        self.assertEqual((params['stylePreset'], params['presetKind'], params['layoutLabel']),
                                         (preset_id, 'layout', label))
                        self.assertEqual(params['sourceAssetId'], self.asset['id'])

    def test_generic_rerun_uses_its_own_category_even_when_title_mentions_layout(self):
        original = self.db.create_job(
            mode='img2img', status='completed', title='底图 · 三视图', prompt='改变画面光线',
            params={'referencesMeta': [{'kind': 'asset', 'assetId': self.asset['id']}]},
        )
        with mock.patch.object(generator, 'call_local_chatgpt', return_value={
            'image': TINY_DATA_URL, 'model': 'gpt-image-2',
        }):
            status, submitted = self.req('POST', f'/api/jobs/{original["id"]}/regenerate', {'model': 'gpt-image-2'})
            self.assertEqual(status, 202)
            rerun = self.wait(submitted['id'])
        asset = self.db.get_asset(rerun['assetId'])
        self.assertEqual((asset['sourceGroup'], asset['tags']), ('工作台·图生图', ['图生图']))
        self.assertNotIn('layoutLabel', rerun['params'])

    def test_duplicate_concurrent_and_reuse(self):
        entered, release = threading.Event(), threading.Event()
        def generate(payload):
            entered.set()
            release.wait(5)
            return {'image': TINY_DATA_URL, 'model': 'actual-model'}
        try:
            with mock.patch.object(generator, 'call_local_chatgpt', side_effect=generate):
                barrier = threading.Barrier(3)
                results = []
                def submit():
                    barrier.wait()
                    results.append(self.req('POST', self.route, {'presetId': 'three-view'}))
                threads = [threading.Thread(target=submit) for _ in range(2)]
                for thread in threads: thread.start()
                barrier.wait()
                for thread in threads: thread.join()
                self.assertEqual(sorted(status for status, _ in results), [202, 409])
                self.assertTrue(entered.wait(2))
                job_id = next(data['jobId'] for status, data in results if status == 202)
                self.assertEqual(self.db.find_active_style_job(self.asset['id'], 'three-view')['id'], job_id)
                release.set()
                self.assertEqual(self.wait(job_id)['status'], 'completed')
                status, data = self.req('POST', self.route, {'presetId': 'three-view', 'modelProfile': 'draft'})
                self.assertEqual(status, 202)
                self.assertEqual(self.wait(data['jobId'])['status'], 'completed')
        finally:
            release.set()

    def test_failure_does_not_add_asset(self):
        with mock.patch.object(generator, 'call_local_chatgpt', side_effect=generator.GenerationError('上游出错')):
            status, data = self.req('POST', self.route, {'presetId': 'warm-brown-cel'})
            self.assertEqual(status, 202)
            job = self.wait(data['jobId'])
        self.assertEqual((job['status'], job['error']), ('failed', '上游出错'))
        self.assertEqual(self.db.list_assets(limit=10)['total'], 1)

    def test_illustration_conversion_ignores_fast_duplicate_click(self):
        body = {'presetId': 'warm-brown-cel'}
        with (
            mock.patch.object(app, 'time') as api_clock,
            mock.patch.object(generator, 'call_local_chatgpt', return_value={
                'image': TINY_DATA_URL, 'model': 'actual-model',
            }) as bridge,
        ):
            api_clock.monotonic.return_value = 100.0
            status, first = self.req('POST', self.route, body)
            self.assertEqual(status, 202)
            self.assertEqual(self.wait(first['jobId'])['status'], 'completed')
            api_clock.monotonic.return_value = 100.9
            self.assertEqual(self.req('POST', self.route, body)[0], 409)
            bridge.assert_called_once()
            api_clock.monotonic.return_value = 101.1
            status, next_job = self.req('POST', self.route, body)
            self.assertEqual(status, 202)
            self.assertEqual(self.wait(next_job['jobId'])['status'], 'completed')
            self.assertEqual(bridge.call_count, 2)

    def test_saved_recreate_rerun_uses_original_prompt_and_model_selection(self):
        content = '一位工匠站在门前，右手执碗。'
        prompt = '\n'.join(('旧版厚涂档案开头。', content, '旧版侧光配方。', '旧版排除句。', '旧版档案收束句。'))
        historical = {
            'presetKind': 'recreate', 'stylePreset': 'drapery-painting-recreate',
            'sourceAssetId': self.asset['id'], 'recreateArchive': '画风档案-块面厚涂.md',
            'recreateLabel': '块面厚涂', 'contentPromptHash': hashlib.sha256(content.encode()).hexdigest(),
            'promptHash': hashlib.sha256(prompt.encode()).hexdigest(),
        }
        original = self.db.create_job(
            mode='text2img', status='completed', title='工坊 · 块面厚涂 · 重画', prompt=prompt,
            params={**historical, 'size': '1024x1536', 'referencesMeta': [], 'model': 'gpt-image-2.6-sunburst'},
        )
        with mock.patch.object(generator, 'call_local_chatgpt', return_value={
            'image': TINY_DATA_URL, 'model': 'gpt-image-2',
        }) as bridge:
            status, submitted = self.req('POST', f'/api/jobs/{original["id"]}/regenerate', {'model': 'gpt-image-2'})
            self.assertEqual(status, 202)
            rerun = self.wait(submitted['id'])
        bridge.assert_called_once()
        payload = bridge.call_args.args[0]
        self.assertEqual((payload['action'], payload['prompt'], payload['references']), ('generate', clean_image_prompt(prompt), []))
        self.assertEqual(payload['modelPolicy'], {'primary': 'gpt-image-2', 'fallbacks': []})
        self.assertEqual(payload['size'], '1024x1536')
        self.assertEqual((rerun['mode'], rerun['status'], rerun['prompt']), ('text2img', 'completed', prompt))
        self.assertEqual(rerun['params']['sourceJobId'], original['id'])
        self.assertEqual(rerun['params']['model'], 'gpt-image-2')
        asset = self.db.get_asset(rerun['assetId'])
        self.assertEqual((asset['sourceGroup'], asset['prompt']), ('重画', clean_image_prompt(prompt)))
        self.assertEqual(asset['tags'], ['重画', '块面厚涂', 'from-' + self.asset['id'][:8]])
        for key, value in historical.items():
            self.assertEqual(rerun['params'][key], value)
            self.assertEqual(asset['params'][key], value)
        self.assertEqual(self.db.get_job(original['id']), original)

    def test_historical_recreate_without_saved_prompt_cannot_rerun(self):
        original = self.db.create_job(mode='text2img', status='failed', title='旧任务', prompt='',
                                      params={'presetKind': 'recreate'})
        with mock.patch.object(generator, '_start_generation_job') as schedule:
            status, _ = self.req('POST', f'/api/jobs/{original["id"]}/regenerate', {'model': 'gpt-image-2'})
            self.assertEqual(status, 409)
            schedule.assert_not_called()

    def test_studio_style_generates_from_subject_and_saves_the_resolved_archive(self):
        subject = '一位工匠在窗边整理铜器。\n桌上留出一块空地。'
        status, catalog = self.req('GET', '/api/style-presets')
        self.assertEqual(status, 200)
        presets = {p['module']: p for p in catalog['presets']}
        for module in (key for key, preset in presets.items() if preset.get('studioStyle')):
            with self.subTest(module=module), mock.patch.object(
                generator, 'call_local_chatgpt', return_value={'image': TINY_DATA_URL, 'model': 'image-model'}
            ) as bridge:
                preset = presets[module]
                opening, light, exclusions, closing = strip_image_rules(preset['prompt']).splitlines()
                expected = clean_image_prompt('\n'.join((opening, subject, light, exclusions, closing)))
                status, submitted = self.req('POST', '/api/jobs', {
                    'prompt': subject, 'styleModule': module, 'size': '1024x1536', 'references': [],
                })
                self.assertEqual(status, 202)
                job = self.wait(submitted['id'])
                self.assertEqual((job['status'], job['mode']), ('completed', 'text2img'))
                bridge.assert_called_once()
                payload = bridge.call_args.args[0]
                self.assertEqual((payload['action'], payload['references'], payload['prompt']),
                                 ('generate', [], expected))
                self.assertEqual((job['prompt'], payload['size']), (expected, '1024x1536'))
                asset = self.db.get_asset(job['assetId'])
                self.assertEqual((asset['sourceGroup'], asset['prompt']), ('工作台·文生图', expected))
                self.assertEqual(asset['tags'], ['文生图', preset['label']])
                for params in (job['params'], asset['params']):
                    self.assertEqual(params['studioStyleModule'], module)
                    self.assertEqual(params['studioStyleLabel'], preset['label'])
                    self.assertEqual(params['studioStyleArchive'], preset['archive'])
                    self.assertEqual(params['referencesMeta'], [])
                    self.assertNotIn('sourceAssetId', params)

    def test_studio_style_keeps_an_already_composed_prompt_on_reuse_and_rerun(self):
        preset = next(p for p in app.load_style_presets() if p['id'] == 'warm-brown-cel')
        opening, light, exclusions, closing = preset['prompt'].splitlines()
        expected = '\n'.join((opening, '修复师弯腰靠近工作台。', light, exclusions, closing))
        with mock.patch.object(generator, 'call_local_chatgpt', side_effect=[
            {'image': TINY_DATA_URL, 'model': 'image-model'},
            {'image': TINY_DATA_URL, 'model': 'gpt-image-2'},
        ]) as bridge:
            status, submission = self.req('POST', '/api/jobs', {'prompt': expected, 'styleModule': preset['module']})
            self.assertEqual(status, 202)
            original = self.wait(submission['id'])
            self.assertEqual(original['status'], 'completed')
            status, submission = self.req('POST', f'/api/jobs/{original["id"]}/regenerate', {'model': 'gpt-image-2'})
            self.assertEqual(status, 202)
            rerun = self.wait(submission['id'])
        self.assertEqual(rerun['status'], 'completed')
        resolved = clean_image_prompt(expected)
        self.assertEqual([c.args[0]['prompt'] for c in bridge.call_args_list], [resolved, resolved])
        self.assertEqual(generator.builtin_image_prompt(preset['prompt'], resolved), resolved)
        self.assertEqual(bridge.call_args.args[0]['references'], [])
        self.assertEqual((rerun['params']['sourceJobId'], rerun['params']['model']), (original['id'], 'gpt-image-2'))
        self.assertEqual(self.db.get_asset(rerun['assetId'])['tags'], ['文生图', preset['label']])
        for key in ('studioStyleModule', 'studioStyleLabel', 'studioStyleArchive'):
            self.assertEqual(rerun['params'][key], original['params'][key])

    def test_studio_style_rejects_unknown_module_or_reference_without_starting_a_job(self):
        with mock.patch.object(generator, '_start_generation_job') as start:
            for module in ('three-view', 'noir', 'ccd', 'warm-brown-cel-standard', 'baroque-fantasy-cg', 'unknown-style'):
                with self.subTest(module=module):
                    status, _ = self.req('POST', '/api/jobs', {'prompt': '窗下的半身像', 'styleModule': module})
                    self.assertEqual(status, 400)
            for module in (p['module'] for p in app.load_style_presets() if p.get('studioStyle')):
                with self.subTest(module_with_reference=module):
                    status, _ = self.req('POST', '/api/jobs', {
                        'prompt': '窗下的半身像', 'styleModule': module,
                        'references': [{'kind': 'asset', 'assetId': self.asset['id']}],
                    })
                    self.assertEqual(status, 400)
            start.assert_not_called()
        self.assertEqual(self.db.list_jobs(), [])

    def test_studio_style_allows_optional_clarification_without_changing_the_subject(self):
        draft = '一位工匠在窗边整理铜器。'
        reply = {'understood': draft, 'explicit': [draft], 'implicit': [], 'missing': [], 'assumptions': [],
                 'question': '', 'clarifiedPrompt': draft, 'changes': [], 'unchanged': True}
        for module in (p['module'] for p in app.load_style_presets() if p.get('studioStyle')):
            with self.subTest(module=module), mock.patch.object(
                generator, 'call_local_chatgpt', return_value={'text': json.dumps(reply), 'model': 'text-model'}
            ) as bridge:
                status, result = self.req('POST', '/api/prompt/assist', {
                    'action': 'enhance', 'prompt': draft, 'module': module,
                })
                self.assertEqual(status, 200)
                self.assertEqual(result['clarifiedPrompt'], draft)
                bridge.assert_called_once()
                self.assertEqual(bridge.call_args.args[0]['action'], 'text')
