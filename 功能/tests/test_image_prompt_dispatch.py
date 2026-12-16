"""Exercise the final image request with the same paths that the workbench uses."""
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from server import app, generator
from server.db import StudioDB
from server.image_prompt_cleanup import clean_image_prompt
from server.prompt_hash import prompt_hash
from test_api_and_jobs import FakeHandlerMixin, TINY_DATA_URL, UPLOADED_DATA_URL


SOURCE = '人物：一名成年陶艺师。\n纹身：手腕内侧有一行小写 "true jpeg"。\n场景：蓝色陶杯摆在木桌上。'


class ImagePromptDispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "db.sqlite", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))
        self.bridge = self.enterContext(patch.object(generator, "call_local_chatgpt",
                                                     return_value={"model": "fixture-image", "image": TINY_DATA_URL}))
        # Drive the actual conversion, file and database work inline without network or races.
        def run(db, job, refs, tags, policy, source_group=None):
            generator._execute_job(db, job, refs, tags, policy,
                                   source_group or ("工作台·图生图" if refs else "工作台·文生图"))
        self.enterContext(patch.object(generator, "_start_generation_job", side_effect=run))

    def post(self, path, payload, expected=202):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, "POST", path, payload)
        data = json.loads(raw)
        self.assertEqual(status, expected, data)
        return data

    def test_library_single_and_batch_send_clean_prompt_and_consume_original(self):
        for batch in (False, True):
            with self.subTest(batch=batch):
                # Original wording from a queue populated before image cleanup was introduced.
                with self.db._connect() as conn:
                    item = self.db._insert_prompt(conn, "原题", SOURCE, "手动", prompt_hash(SOURCE))
                request_id = str(uuid.uuid4())
                if batch:
                    receipt = self.post("/api/prompts/selection", {"action": "generate", "items": [
                        {"id": item["id"], "updatedAt": item["updatedAt"], "requestId": request_id}]}, 200)
                    job_id = receipt["items"][0]["job"]["id"]
                else:
                    job_id = self.post("/api/prompts/" + item["id"] + "/generate", {"requestId": request_id, "updatedAt": item["updatedAt"]})["id"]
                job = self.db.get_job(job_id)
                sent = self.bridge.call_args.args[0]
                self.assertEqual(job["status"], "completed", job["error"])
                self.assertEqual(sent["action"], "generate")
                self.assertEqual(sent["references"], [])
                self.assertEqual(sent["prompt"], clean_image_prompt(SOURCE))
                self.assertNotIn("手腕内侧有一行", sent["prompt"])
                self.assertIn("蓝色陶杯摆在木桌上", sent["prompt"])
                self.assertIn("水印", sent["prompt"])
                self.assertEqual(job["params"]["libraryPromptHash"], prompt_hash(SOURCE))
                asset = self.db.get_asset(job["assetId"])
                self.assertEqual(asset["prompt"], sent["prompt"])
                self.assertEqual(asset["tags"], ["文生图", *job["params"]["promptCategories"]])
                self.assertEqual(asset["params"]["promptCategories"], job["params"]["promptCategories"])
                self.assertIsNone(self.db.get_prompt(item["id"]))

    def test_recovered_prompt_reclassifies_after_edit_and_direct_task_retry_keeps_its_category(self):
        original = "手绘水彩少女插画。"
        item = self.db.create_prompt("山间", original)
        route = "/api/prompts/" + item["id"] + "/generate"
        self.bridge.side_effect = generator.GenerationError("暂时不可用")
        failed = self.db.get_job(self.post(route, {"requestId": str(uuid.uuid4()), "updatedAt": item["updatedAt"]})["id"])
        self.assertEqual((failed["status"], failed["params"]["promptCategories"]), ("failed", ["人物插画"]))
        self.assertEqual(self.db.get_prompt(item["id"])["categories"], ["人物插画"])
        self.bridge.side_effect = None
        item = self.db.update_prompt(item["id"], {"prompt": "古建筑的雪夜风景摄影。"})
        edited = self.db.get_job(self.post(route, {"requestId": str(uuid.uuid4()), "updatedAt": item["updatedAt"]})["id"])
        self.assertEqual(edited["status"], "completed", edited["error"])
        self.assertEqual(self.db.get_asset(edited["assetId"])["tags"], ["文生图", "其他素材"])
        original_again = self.db.get_job(self.post("/api/jobs/" + failed["id"] + "/regenerate", {})["id"])
        self.assertEqual(original_again["prompt"], original)
        self.assertEqual(self.db.get_asset(original_again["assetId"])["tags"], ["文生图", "人物插画"])

    def test_studio_uses_matching_library_title_but_an_edited_draft_uses_its_new_subject(self):
        item = self.db.create_prompt("人物插画", "浅蓝色铺满背景，主体位于中央。")
        for prompt, expected in (
            (item["prompt"], "人物插画"), ("同一角色三视图，正侧背并排。", "三视图"),
        ):
            job = self.db.get_job(self.post("/api/jobs", {"recipe": "basic-image", "inputMode": "text-to-image",
                                                          "prompt": prompt})["id"])
            self.assertEqual(job["status"], "completed", job["error"])
            self.assertNotIn("libraryPromptId", job["params"])
            self.assertEqual(self.db.get_asset(job["assetId"])["tags"], ["文生图", expected])

    def test_old_submitted_library_job_classifies_on_completion_and_old_retry_keeps_recipe_tags(self):
        policy = generator.image_policy("standard")
        source = "成年女性，站在路灯下，真实人像摄影。"
        item = self.db.create_prompt("夜景", source)
        old = self.db.create_job(mode="text2img", title=item["title"], prompt=source,
                                 params={"size":"1024x1024", "libraryPromptId": item["id"]})
        generator._execute_job(self.db, old, [], ["文生图"], policy, "工作台·文生图")
        done = self.db.get_job(old["id"])
        self.assertEqual(self.db.get_asset(done["assetId"])["tags"], ["文生图", "人像写真"])
        # Explicit workflow categories take priority when a failed recipe is recovered into the queue.
        converted = generator.submit_generation_job(self.db, {
            "title":"旧版式", "prompt":source, "references":[{"kind":"upload", "dataUrl":UPLOADED_DATA_URL}],
        }, conversion={"stylePreset":"three-view", "presetKind":"layout", "layoutLabel":"三视图",
                       "conversionTags":["三视图", "特定工作流"]})
        failed = self.db.create_job(mode="img2img", title="重试版式", prompt=source,
                                    params=converted["params"])
        self.db.update_job(failed["id"], status="failed", error="临时错误")
        queue = self.db.get_prompt_by_text(source)
        self.assertEqual(queue["categories"], ["三视图"])
        repeated = self.db.get_job(self.post("/api/prompts/" + queue["id"] + "/generate",
                                             {"requestId":str(uuid.uuid4()), "updatedAt":queue["updatedAt"]})["id"])
        self.assertEqual(repeated["status"], "completed", repeated["error"])
        self.assertEqual(self.db.get_asset(repeated["assetId"])["tags"], ["三视图", "特定工作流"])

    def test_two_references_one_output_uses_standard_even_with_a_stale_profile(self):
        upload = {"kind": "upload", "name": "参考.png", "dataUrl": UPLOADED_DATA_URL}
        response = self.post("/api/jobs", {"inputMode": "image-to-image", "recipe": "basic-image",
                                           "prompt": SOURCE, "references": [upload, upload], "size": "1536x1024",
                                           "modelProfile": "draft"})
        job = self.db.get_job(response["id"])
        self.assertEqual(job["status"], "completed", job["error"])
        sent = self.bridge.call_args.args[0]
        self.assertEqual(sent["prompt"], clean_image_prompt(SOURCE))
        self.assertEqual(sent["references"], [UPLOADED_DATA_URL, UPLOADED_DATA_URL])
        self.assertEqual(sent["size"], "1536x1024")
        self.assertEqual(sent["modelPolicy"], generator.image_policy("standard"))

    def test_historical_series_tasks_remain_readable_without_dispatch_or_rerun(self):
        original = self.db.create_job(mode="img2img", title="旧组照", prompt="历史提示词",
                                      params={"photoSeriesId": "legacy"}, status="queued")
        generator._execute_job(self.db, original, [], [], {}, "")
        stored = self.db.get_job(original["id"])
        self.assertEqual((stored["status"], stored["prompt"]), ("cancelled", "历史提示词"))
        with self.assertRaisesRegex(generator.GenerationError, "仅供查看"):
            generator.regenerate_job(self.db, original["id"], "gpt-image-2")
        self.bridge.assert_not_called()
        self.assertEqual(len(self.db.list_jobs()), 1)

    def test_legacy_queue_keeps_its_input_but_fresh_rerun_cleans_it(self):
        policy = generator.image_policy("standard")
        prior = self.db.create_job(mode="text2img", title="旧任务", prompt=SOURCE,
                                   params={"requestedModel": policy["primary"], "size": "1024x1024"})
        generator._execute_job(self.db, prior, [], ["文生图"], policy, "工作台·文生图")
        self.assertEqual(self.bridge.call_args.args[0]["prompt"], SOURCE)
        response = self.post("/api/jobs/" + prior["id"] + "/regenerate", {"requestId": str(uuid.uuid4())})
        newer = self.db.get_job(response["id"])
        self.assertEqual(newer["status"], "completed", newer["error"])
        self.assertEqual(self.bridge.call_count, 2)
        self.assertEqual(self.bridge.call_args.args[0]["prompt"], clean_image_prompt(SOURCE))
        self.assertEqual(self.db.get_job(prior["id"])["prompt"], SOURCE)
        self.assertEqual(newer["params"]["sourceJobId"], prior["id"])

    def test_late_bound_outfit_identity_is_cleaned_only_for_the_image_call(self):
        self.bridge.side_effect = lambda req, **kwargs: (
            {"model": "fixture-text", "text": json.dumps({"identity":"成年女性，短发。\n纹身：腕部的黑色燕子图案。"},
                                                          ensure_ascii=False)}
            if req["action"] == "text" else {"model": "fixture-image", "image": TINY_DATA_URL})
        submitted = generator.submit_generation_job(
            self.db, {"prompt": "试穿参考图中的蓝色外套。", "title": "试穿", "references": []},
            outfit={"outfitAction": "try-on", "pendingModelPrompt": SOURCE})
        done = self.db.get_job(submitted["id"])
        self.assertEqual(done["status"], "completed", done["error"])
        text_input, image_input = [call.args[0] for call in self.bridge.call_args_list]
        self.assertEqual((text_input["action"], text_input["prompt"]), ("text", SOURCE))
        self.assertEqual(image_input["action"], "generate")
        self.assertNotIn("腕部的黑色燕子图案", image_input["prompt"])
        self.assertIn("短发", image_input["prompt"])
        self.assertIn("蓝色外套", image_input["prompt"])

    def test_rejection_blocks_replaying_both_source_and_actual_image_text(self):
        self.bridge.side_effect = generator.GenerationError("内容安全检查拒绝", status=400,
                                                             details={"errorCode": "CONTENT_REJECTED"})
        first = self.post("/api/jobs", {"prompt": SOURCE})
        self.assertEqual(self.db.get_job(first["id"])["status"], "failed")
        self.assertEqual(self.bridge.call_args.args[0]["prompt"], clean_image_prompt(SOURCE))
        for text in (SOURCE, clean_image_prompt(SOURCE)):
            self.post("/api/jobs", {"prompt": text}, expected=409)
        self.assertEqual(self.bridge.call_count, 1)

    def test_existing_rejection_still_blocks_the_original_before_cleanup(self):
        params = {"size": "1024x1024", "requestedModel": "fixture-image"}
        old = self.db.create_job(mode="text2img", title="历史任务", prompt=SOURCE, params=params)
        self.db.update_job(old["id"], status="failed", error="内容安全检查拒绝",
                           params={**params, "errorCode": "CONTENT_REJECTED"})
        self.post("/api/jobs", {"prompt": SOURCE}, expected=409)
        self.bridge.assert_not_called()
