import tempfile
import io
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from server.generator import GenerationError
from server.manual_publish import archive_images, draft_caption, export_images, prepare_manual_publish

class FakeDB:
    def __init__(self, root):
        self.root = root
    def get_asset(self, key):
        return {'id': key, 'title': '同名图片', 'imagePath': str(self.root / (key + '.png'))} if key in ('a','b') else None
    def resolve_path(self, value):
        return Path(value)

class ManualPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'a.png').write_bytes(b'first')
        (self.root / 'b.png').write_bytes(b'second')
        self.db = FakeDB(self.root)

    def test_export_preserves_bytes_selection_order_and_existing_files(self):
        one = export_images(self.db, ['b','a'], self.root)
        two = export_images(self.db, ['a'], self.root)
        self.assertNotEqual(one['directory'], two['directory'])
        self.assertEqual((Path(one['directory']) / one['files'][0]).read_bytes(), b'second')
        self.assertEqual((Path(one['directory']) / one['files'][1]).read_bytes(), b'first')
        self.assertTrue(one['files'][0].startswith('01-'))

    def test_caption_uses_titles_without_reading_images(self):
        (self.root / 'a.png').unlink()
        (self.root / 'b.png').unlink()
        with patch('server.manual_publish.configured_text_policy', return_value=('default', {'primary':'test'})), patch('server.manual_publish.call_local_chatgpt', return_value={'text':'{"title":"标题","body":"正文"}', 'model':'test-model'}) as call:
            result = draft_caption(self.db, ['b','a'], 'douyin')
        self.assertEqual(call.call_args.args[0]['references'], [])
        self.assertIn('同名图片', call.call_args.args[0]['prompt'])
        self.assertIn('抖音', call.call_args.args[0]['prompt'])
        self.assertEqual(result['model'], 'test-model')
        self.assertEqual(result['body'], '正文')

    def test_archive_fallback_preserves_order_and_bytes(self):
        data = archive_images(self.db, ['b', 'a'])
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            self.assertEqual(archive.read(names[0]), b'second')
            self.assertEqual(archive.read(names[1]), b'first')
            self.assertTrue(names[0].startswith('01-'))

    def test_images_and_caption_are_written_together(self):
        caption = {'title': '测试标题', 'body': '测试正文'}
        result = export_images(self.db, ['b', 'a'], self.root, caption=caption)
        folder = Path(result['directory'])
        self.assertEqual((folder / '文案.txt').read_text(encoding='utf-8'), '标题：\n测试标题\n\n正文：\n测试正文\n')
        self.assertEqual((folder / result['files'][0]).read_bytes(), b'second')

    def test_prepare_falls_back_to_archive_with_same_caption(self):
        caption = {'title': '测试标题', 'body': '测试正文', 'model': 'test-model'}
        with patch('server.manual_publish.draft_caption', return_value=caption), patch('server.manual_publish.export_images', side_effect=GenerationError('无权限', status=500)):
            result = prepare_manual_publish(self.db, ['a'], 'xiaohongshu')
        self.assertEqual(result['kind'], 'archive')
        with zipfile.ZipFile(io.BytesIO(result['data'])) as archive:
            self.assertEqual(archive.read('文案.txt').decode('utf-8'), '标题：\n测试标题\n\n正文：\n测试正文\n')
            self.assertEqual(archive.read(archive.namelist()[0]), b'first')

    def test_missing_and_duplicate_assets_rejected_before_export(self):
        for ids in ([], ['a','a'], ['a','missing']):
            with self.assertRaises(GenerationError):
                export_images(self.db, ids, self.root)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['a.png','b.png'])

    def test_large_selection_keeps_all_titles_and_order_in_both_exports(self):
        ids = [str(i) for i in reversed(range(101))]
        assets = {}
        for key in ids:
            path = self.root / f'{key}.png'
            path.write_bytes(key.encode())
            assets[key] = {'id': key, 'title': f'分镜{key}', 'imagePath': str(path)}
        downloads = self.root / 'Downloads'
        downloads.mkdir()
        expected = [f'{i:03d}-分镜{key}.png' for i, key in enumerate(ids, 1)]
        reply = {'text': '{"title":"试镜","body":"正文"}', 'model': 'test'}
        with patch.object(self.db, 'get_asset', side_effect=assets.get), \
             patch('server.manual_publish.Path.home', return_value=self.root), \
             patch('server.manual_publish.call_local_chatgpt', return_value=reply) as model:
            result = prepare_manual_publish(self.db, ids, 'xiaohongshu')
            prompt = model.call_args.args[0]['prompt']
            self.assertTrue(prompt.endswith('\n'.join(f'{i}. 分镜{key}' for i, key in enumerate(ids, 1))))
            self.assertEqual(result['files'], expected)
            folder = Path(result['directory'])
            self.assertEqual(sorted(p.name for p in folder.glob('*.png')), expected)
            self.assertTrue((folder / '文案.txt').is_file())
            downloads.rename(self.root / '已导出')
            fallback = prepare_manual_publish(self.db, ids, 'douyin')
        with zipfile.ZipFile(io.BytesIO(fallback['data'])) as archive:
            self.assertEqual(archive.namelist(), [*expected, '文案.txt'])
            self.assertEqual([archive.read(name) for name in expected], [key.encode() for key in ids])
