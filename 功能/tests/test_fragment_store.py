import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from server import fragment_store
from server.db import StudioDB
from server.image_prompt_cleanup import clean_image_prompt
from server.prompt_hash import prompt_hash
from test_api_and_jobs import TINY_PNG


class FragmentStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = StudioDB(root / "work.db", root / "assets")

    def reload(self):
        return StudioDB(self.db.db_path, self.db.assets_dir)

    def test_upgrade_removes_only_unrestricted_prompt_sources_and_preserves_shared_parts(self):
        pending = self.db.create_prompt("待拍", "场景：雨天")
        with self.db._connect() as conn:
            conn.execute("DELETE FROM fragment_migrations WHERE version=4")
            for key, kind in ((pending["id"], "prompt"), ("asset:liked", "asset"), ("blocked", "prompt")):
                fragment_store._store(conn, key, kind, "样例", "旧版", "hash", {"scene": "雨天"})
            fragment_store.restrict_source(conn, "blocked")
            fragment_store.disable_fragment(conn, "old-block")
        db = self.reload()
        with db._connect() as conn:
            self.assertEqual(dict(conn.execute("SELECT id, restricted FROM fragment_sources")),
                             {"asset:liked": 0, "blocked": 1})
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM fragment_members").fetchone()[0], 1)
        self.assertEqual(db.get_prompt(pending["id"]), pending)
        self.assertEqual(db.fragment_blocks()[1], {"old-block"})
        self.assertEqual(db.fragment_sources()[0]["parts"], {"scene": "雨天"})
        self.assertEqual(self.reload().fragment_stats(), db.fragment_stats())

    def test_migrating_old_queue_separates_explicit_refusals_retry_and_awaiting_candidates(self):
        denied = self.db.create_prompt("被拒", "姿态：侧身\n质感：细纹")
        retry = self.db.create_prompt("可重跑", "动作：站立\n场景：花园")
        mix = self.db.intake_mix(str(uuid4()), [{"versionId": str(uuid4()), "title": "混搭子代", "prompt": "服装：新衣\n表情：平静"}])
        self.db.create_prompt("可以拆", "构图：横向\n镜头参数：定焦")
        # Seed as pre-feature data. Ordinary submission would already process its terminal event.
        with self.db._connect() as conn:
            conn.execute("DELETE FROM fragment_migrations")
            conn.execute("DELETE FROM fragment_sources")
            for row, err in [(denied, "参考素材或本次组合未通过 ChatGPT 内容安全检查；请调整提示词或参考素材，不会自动重试"), (retry, "服务暂时繁忙")]:
                jid = str(uuid4())
                conn.execute("""INSERT INTO jobs(id,mode,title,prompt,prompt_hash,status,error,created_at,updated_at)
                                VALUES(?,'text2img',?,?,?,'failed',?,'2026-12-08','2026-12-08')""",
                             (jid, row["title"], row["prompt"], prompt_hash(row["prompt"]), err))
                conn.execute("UPDATE prompts SET source_job_id=? WHERE id=?", (jid, row["id"]))
        db = self.reload()
        self.assertIsNone(db.get_prompt(denied["id"]))
        self.assertIsNotNone(db.get_prompt(retry["id"]))
        self.assertIsNotNone(db.get_prompt(mix["items"][0]["promptId"]))
        self.assertEqual(db.fragment_sources(), [])
        self.assertIn("可以拆", {r["title"] for r in db.list_prompts()["items"]})
        self.assertEqual(db.fragment_stats()["restrictedSources"], 0)
        self.assertEqual(self.reload().fragment_stats(), db.fragment_stats())

    def test_only_liked_matched_completed_artwork_can_supply_a_new_generation(self):
        text = "场景：海岸\n光线：日光"
        job = self.db.create_job(mode="text2img", title="试拍", prompt=text)
        asset = self.db.save_bundle_asset(title="成片", prompt=text, image_bytes=TINY_PNG)
        self.assertEqual(self.db.fragment_sources(), [])
        self.db.update_job(job["id"], status="completed", asset_id=asset["id"])
        self.db.update_asset(asset["id"], liked=True)
        self.assertEqual(self.db.fragment_sources()[0]["id"], "asset:" + asset["id"])
        self.db.update_asset(asset["id"], prompt="场景：事后改为森林")
        self.assertEqual(self.db.fragment_sources(), [])
        self.db.update_asset(asset["id"], prompt=text)
        self.assertEqual(self.db.fragment_stats()["fragments"], 2)
        self.db.update_asset(asset["id"], liked=False)
        self.assertEqual(self.db.fragment_sources(), [])

    def test_cleaned_liked_asset_uses_effective_input_and_keeps_edit_detection(self):
        raw = "构图：半身构图。\n场景：书房。\n光线：柔光，叠加蓝色水印。"
        effective = clean_image_prompt(raw)
        prompt = self.db.create_prompt("原文", raw)
        job = self.db.create_job(mode="text2img", title="拍摄", prompt=raw,
                                 params={"effectiveImagePrompt": effective, "libraryPromptId": prompt["id"]})
        asset = self.db.save_bundle_asset(title="成片", prompt=effective, image_bytes=TINY_PNG)
        self.db.update_job(job["id"], status="completed", asset_id=asset["id"])
        source_id = "asset:" + asset["id"]
        with self.db._connect() as conn:
            self.assertTrue(fragment_store.source_has_success(conn, source_id))
        self.db.update_asset(asset["id"], liked=True)
        source = next(row for row in self.db.fragment_sources() if row["id"] == source_id)
        self.assertEqual(source["sourceHash"], prompt_hash(effective))
        self.assertIn("柔光", source["parts"]["light"])
        self.assertNotIn("水印", source["parts"]["light"])
        self.db.update_asset(asset["id"], prompt="构图：手动改为远景")
        self.assertNotIn(source_id, {row["id"] for row in self.db.fragment_sources()})
        with self.db._connect() as conn:
            self.assertFalse(fragment_store.source_has_success(conn, source_id))

    def test_import_stays_pending_and_does_not_duplicate_on_rescan(self):
        source = {"title": "一条新词", "source": "原始创作", "prompt": "镜头参数：长焦\n构图：偏右"}
        self.assertEqual(self.db.import_prompts([source]), {"inserted": 1, "skipped": 0})
        self.assertEqual(self.db.list_prompts()["total"], 1)
        self.assertEqual(self.db.fragment_stats()["fragments"], 0)
        self.assertEqual(self.db.import_prompts([source]), {"inserted": 0, "skipped": 1})


    def test_unverified_imports_remain_pending_without_auto_eligibility(self):
        for source in ("旧图库创作批次 · 生成失败", "历史导入 · 筛选跳过"):
            self.db.import_prompts([{"title": source, "prompt": "场景：" + source, "source": source}])
        self.assertEqual(self.db.fragment_stats()["eligibleSources"], 0)
        self.assertEqual(self.db.fragment_stats()["restrictedSources"], 0)
        self.assertEqual(self.db.list_prompts()["total"], 2)

    def test_editing_and_saving_a_prompt_does_not_register_a_mix_source(self):
        row = self.db.create_prompt("原文", "场景：雨天")
        self.db.update_prompt(row["id"], {"prompt": "场景：雨后"})
        self.assertEqual(self.db.get_prompt(row["id"])["prompt"], "场景：雨后")
        self.assertEqual(self.reload().fragment_sources(), [])

    def test_favorite_asset_pauses_only_after_independent_rejections_on_its_current_version(self):
        text = "这是历史输入"
        a = self.db.save_bundle_asset(title="旧素材", prompt=text, image_bytes=TINY_PNG, liked=True)
        sid = "asset:" + a["id"]
        with self.db._connect() as conn:
            for n in range(3):
                conn.execute("INSERT INTO fragment_source_outcomes VALUES (?,?,?,0)",
                             (sid, prompt_hash(text), str(n)))
        self.assertIn(a["id"], self.db.fragment_blocks()[0])
        self.db.update_asset(a["id"], prompt="改后的输入")
        self.assertNotIn(a["id"], self.db.fragment_blocks()[0])
