"""Moderation is attributed to exact requests; source prose is never inferred from error categories."""
import tempfile
import unittest
import uuid
from unittest.mock import patch
from pathlib import Path

from server import fragment_rejections as rejections, generator, mix_intake, unified_mix
from server.db import StudioDB
from server.fragment_store import fragment_id
from server.portrait_dimensions import DIMENSIONS
from server.prompt_hash import prompt_hash
from test_api_and_jobs import TINY_PNG


def uid():
    return str(uuid.uuid4())


class FragmentRejectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.db = StudioDB(root / "studio.db", root / "assets")

    def card(self, group, origins, final, version=None):
        dims = [{"key": axis, "sourceId": origin["id"], "sourceHash": prompt_hash(origin["prompt"]),
                 "sourceText": text, "text": text} for axis, origin, text in origins]
        plan = {"versionId": version or uid(), "title": "测试混搭", "prompt": final, "summary": "测试混搭", "dimensions": dims}
        token = rejections.lineage_token(self.db, group, "prompts", plan)
        return {k: plan[k] for k in ("versionId", "title", "prompt")} | {"lineageToken": token}

    def submit(self, group, card, *, mode="text2img", refs=None):
        rec = self.db.intake_mix(group, [card], source_kind="prompts")["items"][0]
        return self.db.create_job(mode=mode, prompt=card["prompt"], title="拍摄",
                                  params={"portraitMixId": rec["versionId"], "libraryPromptId": rec["promptId"],
                                          "referencesMeta": refs or []})

    def reject(self, job, *, excerpt=None):
        params = {**job["params"], "errorCode": "CONTENT_REJECTED"}
        if excerpt:
            params["rejectedPromptExcerptHash"] = prompt_hash(excerpt)
        return self.db.update_job(job["id"], status="failed", params=params, error="服务审核未通过")

    def test_direct_rejection_stops_retry_and_preserves_later_edits(self):
        row = self.db.create_prompt("拍摄1", "构图：水平构图\n光线：侧光")
        job = self.db.create_job(mode="text2img", title="原稿", prompt=row["prompt"], params={"libraryPromptId": row["id"]})
        failed = self.reject(job)
        self.assertIsNone(self.db.get_prompt(row["id"]))
        self.assertEqual(self.db.fragment_sources(), [])
        self.assertIn("审核", generator.generation_rerun_blocker(self.db, failed))
        with self.assertRaisesRegex(generator.GenerationError, "审核"):
            generator.regenerate_job(self.db, job["id"], None, uid())
        self.db.create_job(mode="text2img", title="旧回执", prompt=row["prompt"], status="failed", error="网关故障")
        self.assertEqual(self.db.list_prompts()["total"], 0)
        newer = self.db.create_prompt("可编辑原词", "构图：近景\n光线：柔光")
        old = self.db.create_job(mode="text2img", title="旧版本", prompt=newer["prompt"], params={"libraryPromptId":newer["id"]})
        changed = self.db.update_prompt(newer["id"], {"prompt":"构图：远景\n光线：面光"})
        self.reject(old)
        self.assertEqual(self.db.get_prompt(newer["id"])["prompt"], changed["prompt"])
        self.assertEqual(self.db.fragment_sources(), [])

    def test_original_submitted_directly_to_studio_does_not_populate_mixing_sources(self):
        original = "构图：窗边半身像\n光线：明亮日光"
        job = self.db.create_job(mode="text2img", title="直接创作", prompt=original)
        self.reject(job)
        self.assertEqual(self.db.list_prompts()["total"], 0)
        self.assertEqual(self.db.fragment_sources(), [])
        with self.db._connect() as conn:
            self.assertTrue(rejections.request_blocked(conn, "text2img", original, {}))

    def test_studio_rejection_consumes_matching_pending_and_blocks_only_whole_recipe(self):
        parts = {axis: label + "样例" for axis, label in DIMENSIONS.items()}
        prompt = "\n".join(DIMENSIONS[axis] + "：" + body for axis, body in parts.items())
        row = self.db.create_prompt("已在待拍", prompt)
        job = self.db.create_job(mode="text2img", title="创作台粘贴同一原词", prompt=prompt)
        self.reject(job)
        self.assertIsNone(self.db.get_prompt(row["id"]))
        self.assertEqual(self.db.fragment_sources(), [])
        blocked = rejections.blocked_combinations(self.db)
        self.assertIn(rejections.combination_key(parts), blocked)
        self.assertNotIn(rejections.combination_key({**parts, "light": "另一种布光"}), blocked)

    def test_studio_rejection_preserves_edited_or_still_owned_queue_entry(self):
        for in_flight in (False, True):
            with self.subTest(in_flight=in_flight):
                text = "场景：旧场景" + str(in_flight) + "\n光线：暖光"
                row = self.db.create_prompt("待拍", text)
                if in_flight:
                    self.db.create_job(mode="text2img", title="待拍生成中", prompt=text,
                                       params={"libraryPromptId": row["id"]})
                studio = self.db.create_job(mode="text2img", title="创作台", prompt=text)
                if not in_flight:
                    self.db.update_prompt(row["id"], {"prompt": "场景：新稿\n光线：日光"})
                self.reject(studio)
                expected = text if in_flight else "场景：新稿\n光线：日光"
                self.assertEqual(self.db.get_prompt(row["id"])["prompt"], expected)

    def test_studio_rejection_does_not_consume_a_later_save_of_identical_text(self):
        text = "表情：浅笑\n动作：转身"
        original = self.db.create_prompt("原待拍", text)
        job = self.db.create_job(mode="text2img", title="创作台", prompt=text)
        self.db.delete_prompt(original["id"])
        replacement = self.db.create_prompt("后来重新保存", text)
        self.reject(job)
        self.assertIsNotNone(self.db.get_prompt(replacement["id"]))

    def test_rejection_after_user_deletes_original_does_not_restore_it(self):
        row = self.db.create_prompt("已删除原词", "光线：直射阳光\n场景：开阔海岸")
        job = self.db.create_job(mode="text2img", title=row["title"], prompt=row["prompt"],
                                 params={"libraryPromptId": row["id"]})
        self.assertTrue(self.db.delete_prompt(row["id"]))
        self.reject(job)
        self.assertIsNone(self.db.get_prompt(row["id"]))
        self.assertEqual(self.db.fragment_sources(), [])

    def test_deleted_source_cannot_restore_text_but_attributed_fragments_remain_disabled(self):
        a = self.db.create_prompt("待删除原词", "场景：橙色反光板前\n光线：看向镜头的直闪")
        b = self.db.save_bundle_asset(title="其他来源", image_bytes=TINY_PNG, liked=True, prompt= "场景：晴朗海岸\n光线：看向镜头的直闪")
        job = self.db.create_job(mode="text2img", title=a["title"], prompt=a["prompt"],
                                 params={"libraryPromptId": a["id"]})
        self.db.delete_prompt(a["id"])
        self.reject(job, excerpt="看向镜头的直闪")
        self.assertEqual([(r["id"], r["parts"]) for r in unified_mix.catalog(self.db)],
                         [("asset:" + b["id"], {"scene": "晴朗海岸"})])
        self.assertEqual(self.db.fragment_blocks()[1], {fragment_id("light", "看向镜头的直闪")})

    def test_historical_attribution_hash_disables_just_the_matching_dimension(self):
        row = self.db.create_prompt("原词", "构图：平视半身\n光线：林间柔光")
        self.db.save_bundle_asset(title="同一光线", image_bytes=TINY_PNG, liked=True, prompt= "构图：全身\n光线：林间柔光")
        job = self.db.create_job(mode="text2img", title=row["title"], prompt=row["prompt"],
                                 params={"libraryPromptId": row["id"]})
        self.reject(job, excerpt="林间柔光")
        sources = unified_mix.catalog(self.db)
        self.assertEqual(len(sources), 1)
        self.assertTrue(all(set(src["parts"]) == {"composition"} for src in sources))
        self.assertEqual(self.db.fragment_blocks()[1], {fragment_id("light", "林间柔光")})

    def test_failure_with_reference_does_not_restrict_text_or_other_reference(self):
        row = self.db.create_prompt("共用原词", "相机：85mm\n服装：蓝色外套")
        refs = [{"kind":"asset","assetId":"ref-a"}]
        job = self.db.create_job(mode="img2img", title="参考组合", prompt=row["prompt"],
                                 params={"libraryPromptId":row["id"], "referencesMeta":refs})
        self.reject(job)
        self.assertEqual(self.db.fragment_sources(), [])
        with self.db._connect() as conn:
            self.assertTrue(rejections.request_blocked(conn, "img2img", row["prompt"], {"referencesMeta":refs}))
            self.assertFalse(rejections.request_blocked(conn, "text2img", row["prompt"], {}))
            self.assertFalse(rejections.request_blocked(conn, "img2img", row["prompt"], {"referencesMeta":[{"assetId":"ref-b"}]}))
        retriable = self.db.create_job(mode="img2img", title="其他参考", prompt=row["prompt"],
                                       params={"referencesMeta":[{"assetId":"ref-b"}]}, status="failed", error="网络中断")
        self.assertEqual(self.db.list_prompts()["items"][0]["sourceJobId"], retriable["id"])

    def test_successful_original_survives_independent_rejection(self):
        row=self.db.create_prompt("成功原文", "姿势：站姿\n表情：微笑")
        asset = self.db.save_bundle_asset(title="已拍", prompt=row["prompt"], image_bytes=TINY_PNG)
        self.db.create_job(title="成功", mode="text2img", prompt=row["prompt"], status="completed", asset_id=asset["id"])
        job = self.db.create_job(mode="text2img", title="独立尝试", prompt=row["prompt"])
        self.reject(job)
        self.assertIn("asset:" + asset["id"], {r["id"] for r in unified_mix.catalog(self.db)})

    def test_write_retry_preserves_authentic_lineage_and_pending_prompts(self):
        a=self.db.create_prompt("第一份", "构图：近景\n光线：侧光")
        b=self.db.create_prompt("第二份", "构图：半身\n光线：落日")
        group=uid()
        origins=[("composition",a,"近景"),("light",b,"落日")]
        card=self.card(group, origins, "构图：近景\n光线：落日")
        # Changes between text generation and a later write-only retry must survive.
        self.db.update_prompt(b["id"], {"prompt":"构图：平视\n光线：柔光"})
        tampered=dict(card, prompt="换掉署名关联的正文")
        with self.assertRaisesRegex(ValueError,"不匹配"):
            self.db.intake_mix(group, [tampered], source_kind="prompts")
        self.assertIsNotNone(self.db.get_prompt(a["id"]))
        job=self.submit(group,card)
        self.assertIsNotNone(self.db.get_prompt(a["id"]))
        self.assertIsNotNone(self.db.get_prompt(b["id"]))
        self.reject(job)
        expected=rejections.combination_key({"composition":"近景","light":"落日"})
        self.assertEqual(rejections.blocked_combinations(self.db),{expected})
        self.assertEqual(self.db.fragment_sources(), [])
        # Intake replay returns its old receipt but cannot recreate its consumed queue item.
        same=self.db.intake_mix(group,[card],source_kind="prompts")["items"][0]
        self.assertIsNone(self.db.get_prompt(same["promptId"]))

    def test_shared_axes_remain_until_provider_identifies_an_exact_submitted_fragment(self):
        a=self.db.create_prompt("a", "光线：逆光\n姿势：坐姿")
        b=self.db.create_prompt("b", "光线：逆光\n姿势：站姿")
        group=uid()
        card=self.card(group,[("light",a,"逆光"),("pose",b,"站姿")],"光线：逆光\n姿势：站姿")
        self.reject(self.submit(group,card),excerpt="逆光")
        with self.db._connect() as conn:
            fid=fragment_id("light","逆光")
            self.assertEqual(conn.execute("SELECT disabled,body FROM fragments WHERE id=?",(fid,)).fetchone()[:],(1,""))
        for src in self.db.fragment_sources():
            self.assertNotIn("light",src["parts"])
            self.assertIn("pose",src["parts"])

    def test_source_pause_counts_combinations_not_number_of_callbacks_or_jobs(self):
        a=self.db.create_prompt("a", "光线：侧光\n姿势：坐姿")
        origins=[self.db.create_prompt(str(i),f"服装：衣服{i}\n姿势：站姿") for i in range(3)]
        for i,b in enumerate(origins):
            group=uid()
            card=self.card(group,[("light",a,"侧光"),("outfit",b,f"衣服{i}")],f"光线：侧光\n服装：衣服{i}")
            job=self.submit(group,card)
            self.reject(job)
            with self.db._connect() as conn:
                version=self.db._mix_version_for_job(conn, conn.execute("SELECT * FROM jobs WHERE id=?",(job["id"],)).fetchone())
                rejections.record_outcome(conn,conn.execute("SELECT * FROM jobs WHERE id=?",(job["id"],)).fetchone(),version)
            with self.db._connect() as conn:
                paused = {source for source, _ in rejections.paused_sources(conn)}
            self.assertEqual(a["id"] in paused, i >= 2)
            self.assertNotIn(b["id"], paused)


    def test_blocked_final_or_blocked_recipe_can_only_omit_the_affected_batch_rows(self):
        a = self.db.create_prompt("来源A", "构图：水平构图")
        b = self.db.create_prompt("来源B", "服装：夹克")
        origins = [("composition", a, "水平构图"), ("outfit", b, "夹克")]
        original = "构图：水平构图\n服装：夹克"
        group = uid()
        self.reject(self.submit(group, self.card(group, origins, original)))
        another_group = uid()
        blocked_combo = self.card(another_group, origins, "模型给出不同措辞")
        blocked_output = {"versionId": uid(), "title": "不同来源", "prompt": original}
        kept = {"versionId": uid(), "title": "新组合", "prompt": "海边站姿"}
        receipt = self.db.intake_mix(another_group, [blocked_combo, blocked_output, kept], source_kind="prompts")
        self.assertEqual(receipt["added"], 1)
        self.assertEqual(set(receipt["omittedVersionIds"]), {blocked_combo["versionId"], blocked_output["versionId"]})
        self.assertEqual([row["versionId"] for row in receipt["items"]], [kept["versionId"]])
        drafts = [{"dimensions":[{"key":"scene","text":text}], "summary":"摄影", "prompt":text}
                  for text in [original, "另一种场景"]]
        with patch.object(mix_intake, "create_portrait_batch", return_value={"items":drafts}), \
             patch.object(mix_intake, "polish_mix_plans", return_value=(drafts,[])):
            result = mix_intake.generate_and_store_mix(self.db, {"count": 4}, batch=True)
        self.assertEqual([r["prompt"] for r in result["items"]], ["另一种场景"])
        self.assertIn("跳过 1 条", result["notice"])

    def test_worker_persists_only_an_attributed_input_excerpt_and_preserves_ordinary_failures(self):
        error = generator.GenerationError("审核拒绝", details={
            "errorCode":"CONTENT_REJECTED", "diagnostics":{"rejectedPromptExcerpt":"侧光"}})
        job = self.db.create_job(mode="text2img", title="测试", prompt="成年，侧光", params={"size":"1024x1024"})
        with patch.object(generator,"call_local_chatgpt",side_effect=error):
            generator._execute_job(self.db,job,[],[],{},"测试")
        saved=self.db.get_job(job["id"])
        self.assertEqual(saved["params"]["errorCode"],"CONTENT_REJECTED")
        self.assertEqual(saved["params"]["rejectedPromptExcerptHash"],prompt_hash("侧光"))
        self.assertEqual(self.db.list_prompts()["total"],0)
        job = self.db.create_job(mode="text2img", title="普通故障", prompt="别的描述", params={"size":"1024x1024"})
        with patch.object(generator,"call_local_chatgpt",side_effect=generator.GenerationError("限流")):
            generator._execute_job(self.db,job,[],[],{},"测试")
        self.assertEqual(self.db.list_prompts()["items"][0]["sourceJobId"], job["id"])
