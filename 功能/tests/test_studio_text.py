"""Exercise the same text recipes with typed input, asset references and uploads."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import app, generator
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin, TINY_DATA_URL, TINY_PNG


class TestStudioText(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))
        self.asset = self.db.save_bundle_asset(title="蓝色针织", prompt="保留原文", image_bytes=TINY_PNG)
        self.upload = {"kind": "upload", "dataUrl": TINY_DATA_URL, "name": "sample.png"}
        self.ref = {"kind": "asset", "assetId": self.asset["id"]}

    def submit(self, mode, recipe, prompt, refs, **extra):
        payload = {"inputMode": mode, "recipe": recipe, "prompt": prompt, "references": refs, **extra}
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, "POST", "/api/studio/text", payload)
        return status, json.loads(raw)

    def test_text_and_visual_recipes_use_only_selected_inputs(self):
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"text":"回答", "model":"test"}) as bridge:
            for mode, recipe, draft, refs, expected in [
                ("text-to-text", "basic-text", "帮我整理会议记录", [], "帮我整理会议记录"),
                ("image-to-text", "basic-text", "比较两张图", [self.upload, self.ref], "比较两张图"),
            ]:
                status, result = self.submit(mode, recipe, draft, refs)
                self.assertEqual((status,result["text"]), (200,"回答"))
                self.assertNotIn("parts", result)
                model_input = bridge.call_args.args[0]
                self.assertEqual(model_input["prompt"], expected)
                self.assertEqual(model_input["references"], [TINY_DATA_URL] * len(refs))
                self.assertEqual(model_input["instructions"], "")
        self.assertEqual(self.db.get_asset(self.asset["id"])["prompt"], "保留原文")
        self.assertEqual(self.db.list_jobs(), [])

    def test_recognition_formats_fixed_slots_and_returns_only_observed_mix_parts(self):
        raw = "## 服装：蓝色针织\n## 站姿：靠墙\n## 光线：\n## 潮汐周期：未知"
        headings = [f"## {label}：" for label in generator.DIMENSIONS.values()]
        self.assertEqual([line for line in generator.DESCRIBE_TASK.splitlines() if line.startswith("## ")], headings)
        with mock.patch.object(generator, "call_local_chatgpt", return_value={"text":raw, "model":"test"}) as bridge:
            for draft, ref in (("", self.ref), ("看针脚", self.upload)):
                status, result = self.submit("image-to-text", "describe", draft, [ref])
                self.assertEqual(status, 200, result)
                expected = generator.DESCRIBE_TASK + ("\n\n识图侧重点：" + draft if draft else "")
                model_input = bridge.call_args.args[0]
                self.assertEqual((model_input["prompt"], model_input["references"]), (expected, [TINY_DATA_URL]))
                slots = result["text"].split("\n\n")
                self.assertEqual([slot.split("：")[0] + "：" for slot in slots], headings)
                self.assertEqual(slots[8], "## 相机参数：")
                self.assertEqual(result["parts"]["outfit"], "蓝色针织")
                self.assertIn("靠墙", result["parts"]["pose"])
                self.assertEqual(set(result["parts"]), {"pose", "outfit"})
            bridge.return_value = {"text": "纯文字答复", "model": "test"}
            self.assertEqual(self.submit("image-to-text", "describe", "", [self.ref])[0], 502)
        self.assertEqual(self.db.get_asset(self.asset["id"])["prompt"], "保留原文")
        self.assertEqual(self.db.list_jobs(), [])

    def test_text_recipes_share_writing_results_without_publishing_or_saving(self):
        with mock.patch("server.manual_publish.call_local_chatgpt", return_value={"text":'{"title":"早春","body":"春日衣橱"}'}) as bridge:
            for platform, word in (("xiaohongshu", "小红书"), ("douyin", "抖音")):
                status, result = self.submit("text-to-text","manual-caption-"+platform,"燕麦大衣\n细针围巾",[])
                self.assertEqual(status,200)
                self.assertIn("春日衣橱",result["text"])
                sent = bridge.call_args.args[0]
                self.assertIn("为"+word,sent["prompt"])
                self.assertIn("1. 燕麦大衣\n2. 细针围巾",sent["prompt"])
                self.assertEqual(sent["references"],[])
        drafts = {"items":[{"title":"春装","prompt":"窗边的浅色短外套"}]}
        with mock.patch.object(generator,"call_local_chatgpt",return_value={"text":json.dumps(drafts)}) as bridge:
            status, result = self.submit("text-to-text","prompt-drafts","春装",[],count=1)
            self.assertEqual((status,result["text"]),(200,"春装\n窗边的浅色短外套"))
            self.assertEqual(bridge.call_args.args[0]["prompt"],"春装")
        answer = {"understood":"领型", "explicit":[], "implicit":[], "missing":[], "assumptions":[],
                  "question":"", "clarifiedPrompt":"窗边模特身上的翻领与肩线清晰", "changes":[], "unchanged":False}
        with mock.patch.object(generator,"call_local_chatgpt",return_value={"text":json.dumps(answer)}) as bridge:
            for mode, recipe, refs in [
                ("text-to-text", "polish", []), ("text-to-text", "clarify", []),
                ("image-to-text", "clarify", [self.upload]),
            ]:
                status, result = self.submit(mode, recipe, "领型", refs)
                self.assertEqual((status, result.get("text")), (200, answer["clarifiedPrompt"]))
                self.assertEqual(bridge.call_args.args[0]["references"], [TINY_DATA_URL] * len(refs))
        self.assertEqual(self.db.list_jobs(), [])

    def test_mismatched_modes_and_invalid_references_do_not_call_model(self):
        with mock.patch.object(generator,"call_local_chatgpt") as bridge:
            for mode, recipe, draft, refs in [
                ("text-to-text","polish","主题",[self.upload]), ("image-to-text","basic-text","主题",[]),
                ("text-to-text","polish","  ",[]), ("image-to-text","polish","",[self.upload]),
                ("image-to-text","polish","主题",[self.ref]), ("image-to-text","polish","主题",[]),
                ("image-to-text","describe","",[self.ref,self.upload]),
                ("image-to-text","prompt-drafts","主题",[self.upload]),
                ("text-to-text","describe","主题",[]), ("image-to-text","clarify","",[self.upload]),
            ]:
                self.assertEqual(self.submit(mode,recipe,draft,refs)[0],400)
            bridge.assert_not_called()
