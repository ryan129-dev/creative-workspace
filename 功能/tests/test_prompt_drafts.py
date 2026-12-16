import json
import unittest
from unittest import mock

from server import generator


class TestPromptDrafts(unittest.TestCase):
    @mock.patch.object(generator, "call_local_chatgpt")
    def test_supports_one_and_ten_independent_drafts(self, bridge):
        brief = "画一组表现风吹过麦田的插画。"
        profile, policy = generator.configured_text_policy(None)
        for count in (1, 10):
            with self.subTest(count=count):
                items = [{"title": f"麦田 {i}", "prompt": f"第 {i} 块麦田。\n  傍晚逆光。"} for i in range(count)]
                bridge.side_effect = [{"text": "```json\n" + json.dumps({"items": items[i:i+3]}) + "\n```",
                                       "model": "actual-text-model", "modelSource": "provider"}
                                      for i in range(0, count, 3)]
                drafts = generator.generate_library_drafts(brief, count)
                self.assertEqual(drafts, {
                    "items": items, "textProfile": profile, "textModel": "actual-text-model", "textModelSource": "provider",
                })
                payload, = bridge.call_args.args
                self.assertEqual((payload["action"], payload["modelPolicy"], payload["prompt"]), ("text", policy, brief))
                self.assertIn(str(count), payload["instructions"])
                self.assertEqual(bridge.call_count, (count + 2) // 3)
                bridge.reset_mock()

    @mock.patch.object(generator, "call_local_chatgpt")
    def test_invalid_input_does_not_call_model(self, bridge):
        for brief in (None, ["主题"], " \u200b", "\ud800"):
            with self.subTest(brief=brief), self.assertRaises(generator.GenerationError) as error:
                generator.generate_library_drafts(brief, 1)
            self.assertEqual(error.exception.status, 400)
        for count in (None, False, 0, 11, 1.5, "2"):
            with self.subTest(count=count), self.assertRaises(generator.GenerationError) as error:
                generator.generate_library_drafts("主题", count)
            self.assertEqual(error.exception.status, 400)
        bridge.assert_not_called()

    @mock.patch.object(generator, "call_local_chatgpt")
    def test_rejects_incomplete_duplicate_and_invalid_output(self, bridge):
        first = {"title": "逆光", "prompt": "远景 下的麦田。"}
        for response in (
            None, "文字", "{}", '["一条"]', '{"items":{}}', '{"items":[null]}',
        ):
            with self.subTest(response=response), self.assertRaises(generator.GenerationError) as error:
                bridge.return_value = {"text": response}
                generator.generate_library_drafts("麦田", 2)
            self.assertEqual(error.exception.status, 502)
        for response in (
            json.dumps({"items": [first]}),
            json.dumps({"items": [first, {**first, "prompt": "远景   下的麦田。\u200b"}]}),
            json.dumps({"items": [first, {"title": "夕照", "prompt": " \u200b"}]}),
            json.dumps({"items": [first, {"title": None, "prompt": "空白"}]}),
            json.dumps({"items": [first, {"title": "\ud800", "prompt": "麦浪细节。"}]}),
        ):
            with self.subTest(response=response):
                bridge.return_value = {"text": response}
                result = generator.generate_library_drafts("麦田", 2)
                self.assertEqual(result["items"], [first])
                self.assertIn("1/2", result["warnings"][0])

    @mock.patch.object(generator, "call_local_chatgpt")
    def test_eight_drafts_keep_both_sides_of_a_failed_chunk(self, bridge):
        first = [{"title": f"题{i}", "prompt": f"正文{i}"} for i in range(3)]
        last = [{"title": "最后", "prompt": "尾行"}]
        bridge.side_effect = [
            {"text": json.dumps({"items": first})}, generator.GenerationError("请求等待超时", 504),
            {"text": json.dumps({"items": [first[0], *last]})},
        ]
        result = generator.generate_library_drafts("测试", 8)
        self.assertEqual(result["items"], first + last)
        self.assertEqual(len(result["warnings"]), 2)
        self.assertEqual(bridge.call_count, 3)

    @mock.patch.object(generator, "call_local_chatgpt")
    def test_account_and_content_errors_stop_remaining_requests(self, bridge):
        for code in ("RATE_LIMIT", "AUTH_EXPIRED", "CONTENT_REJECTED"):
            with self.subTest(code=code):
                bridge.reset_mock()
                bridge.side_effect = generator.GenerationError("上游拒绝", 502, {"errorCode": code})
                with self.assertRaises(generator.GenerationError):
                    generator.generate_library_drafts("测试", 8)
                bridge.assert_called_once()

    @mock.patch.object(generator, "call_local_chatgpt")
    def test_preserves_bridge_error_for_caller(self, bridge):
        error = generator.GenerationError("请求等待超时，请稍后再试", 504)
        bridge.side_effect = error
        with self.assertRaises(generator.GenerationError) as raised:
            generator.generate_library_drafts("秋日麦田", 3)
        self.assertIs(raised.exception, error)
        bridge.assert_called_once()
