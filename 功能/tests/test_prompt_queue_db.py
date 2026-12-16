"""Prompt queue consistency across job outcomes, migration, retries and edits."""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from contextlib import closing

from server.db import PromptConflictError, StudioDB
from server.prompt_hash import prompt_hash
from test_api_and_jobs import TINY_PNG


class PromptQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / 'studio.db', root / 'assets', workspace_root=root)
        self.same_time = '2026-10-01T12:00:00+00:00'

    def job(self, body, **kwargs):
        return self.db.create_job(mode=kwargs.pop('mode', 'text2img'), title='一张图', prompt=body,
                                  created_at=self.same_time, **kwargs)

    def asset(self, job):
        return self.db.save_bundle_asset(title='成片', prompt=job['prompt'], image_bytes=TINY_PNG,
                                         mode=job['mode'], params={'jobId': job['id']})

    def finish(self, job):
        asset = self.asset(job)
        self.db.update_job(job['id'], status='completed', asset_id=asset['id'])
        return asset

    def test_recent_attempt_wins_even_when_completion_arrives_in_reverse_order(self):
        first = self.job('一条\n 提示词')
        second = self.job('一条 提示词')
        asset = self.finish(second)
        self.db.delete_asset(asset['id'])
        self.db.update_job(first['id'], status='failed')
        self.assertEqual(self.db.list_prompts()['total'], 0)
        third = self.job('一条 提示词', mode='img2img', status='failed')
        entry, = self.db.list_prompts()['items']
        self.assertEqual((entry['source'], entry['sourceJobId']), ('生图失败', third['id']))
        self.db.update_job(first['id'], status='running')
        self.finish(first)
        self.assertEqual(self.db.get_prompt(entry['id'])['sourceJobId'], third['id'])
        self.finish(self.job('一条 提示词'))
        self.assertIsNone(self.db.get_prompt(entry['id']))

    def test_edited_library_version_is_preserved_and_request_is_atomic(self):
        item = self.db.create_prompt('旧图', '原来')
        params = {'libraryPromptId': item['id'], 'libraryPromptHash': prompt_hash(item['prompt'])}
        def submit(_):
            try:
                return self.job(item['prompt'], params=params)
            except PromptConflictError:
                return None
        with ThreadPoolExecutor(max_workers=6) as pool:
            submitted = list(filter(None, pool.map(submit, range(6))))
        self.assertEqual(len(submitted), 1)
        job = submitted[0]
        self.assertEqual(self.db.get_prompt(item['id'])['activeJobId'], job['id'])
        edited = self.db.update_prompt(item['id'], {'prompt': '改稿'})
        self.finish(job)
        self.assertEqual(self.db.get_prompt(item['id'])['prompt'], edited['prompt'])
        with self.assertRaises(PromptConflictError):
            self.job('原来', params=params)

    def test_ignore_nonimage_and_unknown_and_require_image_before_consuming(self):
        entry = self.db.create_prompt('将要生成', '场景')
        for mode in ('ai_describe', 'prompt_drafts', 'clarify'):
            self.job('不要收回', mode=mode, status='failed')
        for status in ('unknown', 'cancelled', 'partial'):
            self.job('不要收回', status=status)
        job = self.job('场景')
        self.db.update_job(job['id'], status='completed', asset_id='missing')
        self.assertEqual([p['id'] for p in self.db.list_prompts()['items']], [entry['id']])

    def test_restart_finds_a_bundle_committed_before_job_completion(self):
        entry = self.db.create_prompt('排队', '场景')
        job = self.job('场景', status='running')
        asset = self.asset(job)
        self.db.recover_interrupted_jobs()
        actual = self.db.get_job(job['id'])
        self.assertEqual((actual['status'], actual['assetId']), ('completed', asset['id']))
        self.assertIsNone(self.db.get_prompt(entry['id']))

    def test_migration_recovers_only_latest_unresolved_and_respects_later_deletions(self):
        self.job('未出', status='failed')
        latest = self.job('未出', status='failed', mode='img2img')
        self.job('已出', status='failed')
        self.finish(self.job('已出'))
        manual = self.db.create_prompt('再次创作', '已出')
        self.job('未知', status='unknown')
        with closing(sqlite3.connect(self.db.db_path)) as conn, conn:
            conn.execute("DELETE FROM prompts WHERE source='生图失败'")
            conn.execute('DROP INDEX idx_jobs_prompt_status')
            conn.execute('ALTER TABLE jobs DROP COLUMN library_prompt')
            conn.execute('ALTER TABLE jobs DROP COLUMN prompt_image_saved')
            conn.execute('ALTER TABLE jobs DROP COLUMN prompt_hash')
            conn.execute('ALTER TABLE prompts DROP COLUMN source_job_id')
        reopened = StudioDB(self.db.db_path, self.db.assets_dir)
        pending = {p['prompt']: p for p in reopened.list_prompts()['items']}
        self.assertEqual(set(pending), {'未出', '已出'})
        self.assertEqual(pending['未出']['sourceJobId'], latest['id'])
        self.assertEqual(pending['已出']['id'], manual['id'])
        reopened.delete_prompt(pending['未出']['id'])
        self.assertEqual(StudioDB(self.db.db_path, self.db.assets_dir).list_prompts()['total'], 1)

    def test_corrected_failure_inherits_references_and_snapshot_after_rewrite(self):
        failed = self.job('原始', mode='img2img', status='failed')
        item, = self.db.list_prompts()['items']
        manual = self.db.create_prompt('新标题', '新正文')
        merged = self.db.update_prompt(item['id'], {'prompt': '新正文'})
        self.assertEqual((merged['id'], merged['sourceJobId']), (manual['id'], failed['id']))
        params = {'libraryPromptId': merged['id'], 'libraryPromptHash': prompt_hash('新正文')}
        retry = self.job('新正文', params=params)
        self.db.update_prompt(merged['id'], {'prompt': '排队后编辑'})
        self.db.update_job(retry['id'], prompt='运行时加入身份描述\n新正文', status='failed')
        rows = {p['prompt']: p for p in self.db.list_prompts()['items']}
        self.assertEqual(set(rows), {'新正文', '排队后编辑'})
        self.assertEqual(rows['新正文']['sourceJobId'], retry['id'])
