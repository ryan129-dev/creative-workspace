"""Check final wording, locked dimensions and attribution at the polish-provider boundary."""

import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from server import generator, mix_polish
from server.portrait_remix import DIMENSIONS


def sample_plan(number=0, *, composition="半身构图，托腮的手腕清楚可见。"):
    values = {
        "person": "一位短发成年女性", "body": "肩部放松", "expression": "安静地看向桌面",
        "pose": "靠桌的手托住鬓角，指尖藏在头发里。", "outfit": "烟灰色上衣",
        "scene": f"书店靠窗的第 {number + 1} 张桌子", "light": "暖色窗光",
        "composition": composition, "camera": "50mm，平视",
        "texture": "自然低饱和",
    }
    dimensions = [
        {"key": key, "label": label, "text": values[key], "sourceText": "摘自收藏：" + values[key],
         "sourceId": f"source-{i}", "sourceTitle": f"样本 {i}"} for i, (key, label) in enumerate(DIMENSIONS.items())
    ]
    prompt = "\n\n".join(f"{part['label']}：{part['text']}" for part in dimensions)
    return {"dimensions": dimensions, "summary": "书店窗边托腮", "prompt": prompt + "\n\n" + generator.BUILTIN_IMAGE_RULE,
            "textModel": "fixture-first", "textProfile": "fixture-mix-profile"}


def provider_reply(items):
    return {"text": json.dumps({"items": items}, ensure_ascii=False),
            "model": "fixture-second", "modelSource": "reported"}


class MixPolishTests(unittest.TestCase):
    def setUp(self):
        bridge = patch.object(generator, "call_local_chatgpt")
        self.addCleanup(bridge.stop)
        self.bridge = bridge.start()

    def test_all_final_prompts_are_reviewed_in_short_text_only_calls_including_single_and_eight(self):
        for count in (1, 4, 8):
            with self.subTest(count=count):
                self.bridge.reset_mock()
                plans = [sample_plan(i) for i in range(count)]
                expected = deepcopy(plans)
                self.bridge.return_value = provider_reply([{"index": i, "changes": {}} for i in reversed(range(count))])
                accepted, notices = mix_polish.polish_mix_plans(plans, {})
                self.assertEqual(self.bridge.call_count, (count + 1) // 2)
                received = []
                for call in self.bridge.call_args_list:
                    payload = call.args[0]
                    self.assertEqual(payload["action"], "text")
                    self.assertEqual(payload["references"], [])
                    rows = json.loads(payload["prompt"])["rows"]
                    self.assertLessEqual(len(rows), 2)
                    received.extend(rows)
                received.sort(key=lambda row: row["index"])
                self.assertEqual([row["prompt"] for row in received], [plan["prompt"] for plan in expected])
                self.assertEqual([row["index"] for row in received], list(range(count)))
                self.assertEqual(len(accepted), count)
                self.assertFalse(notices)
                for plan, original in zip(accepted, expected):
                    self.assertEqual(plan["prompt"], original["prompt"])
                    self.assertEqual(plan["dimensions"], original["dimensions"])
                    self.assertEqual(plan["summary"], original["summary"])
                    self.assertEqual(plan["textModel"], "fixture-first")
                    self.assertEqual(plan["polish"]["textModel"], "fixture-second")
                    self.assertEqual(plan["polish"]["textModelSource"], "reported")

    def test_edit_matches_dimensions_without_losing_locks_sources_or_fixed_suffix(self):
        draft = sample_plan(composition="完整拍到托腮手的全部指尖。")
        before = deepcopy(draft)
        rewritten = "上半身入画，托腮的手腕可见，指尖自然收在鬓发后。"
        self.bridge.return_value = provider_reply([{"index": 0, "changes": {"composition": rewritten},
                                                    "summary": "窗边托腮，指尖隐在头发里。"}])
        accepted, notices = mix_polish.polish_mix_plans(
            [draft], {"keep": ["pose"], "focus": {"outfit": "烟灰色"}, "previous": before},
        )
        request = json.loads(self.bridge.call_args.args[0]["prompt"])
        self.assertEqual(set(request["keep"]), {"outfit", "pose"})
        self.assertEqual(request["focus"], {"outfit": "烟灰色"})
        self.assertFalse(notices)
        plan, = accepted
        expected = deepcopy(before["dimensions"])
        composition = next(dim for dim in expected if dim["key"] == "composition")
        old = composition["text"]
        composition["text"] = rewritten
        self.assertEqual(plan["dimensions"], expected)
        self.assertEqual(plan["prompt"], before["prompt"].replace(old, rewritten))
        self.assertEqual(plan["summary"], "窗边托腮，指尖隐在头发里。")
        self.assertEqual(plan["prompt"].count(generator.BUILTIN_IMAGE_RULE), 1)

    def test_true_conflict_and_illegal_changes_to_explicit_or_focus_locks_are_not_accepted(self):
        question = "「姿态」要求指尖藏在头发里，「构图」要求看见全部指尖，请放开其中哪一项？"
        options = {"keep": ["pose", "composition"], "focus": {"outfit": "烟灰色"}}
        for row, marker in (
            ({"index": 0, "question": question}, question),
            ({"index": 0, "conflict": question, "changes": {}}, question),
            ({"index": 0, "changes": {"pose": "双手插袋"}, "summary": "双手插袋"}, "姿态"),
            ({"index": 0, "changes": {"outfit": "红色上衣"}, "summary": "红色上衣"}, "服装"),
        ):
            with self.subTest(row=row):
                self.bridge.return_value = provider_reply([row])
                with self.assertRaises(generator.GenerationError) as err:
                    mix_polish.polish_mix_plans([sample_plan(composition="全部指尖完整入画。")], options)
                self.assertEqual(err.exception.status, 409)
                self.assertIn(marker, str(err.exception))

    def test_partial_answers_keep_the_right_sibling_and_explain_the_conflict(self):
        plans = [sample_plan(i) for i in range(3)] + [sample_plan(3, composition="全部指尖完整入画。")]
        reason = "姿态要把指尖藏在头发里，构图要求全部露出，请放开构图。"
        self.bridge.return_value = provider_reply([
            {"index": 3, "question": reason}, {"index": 1, "changes": {}},
            {"index": 0, "changes": {}}, {"index": 0, "changes": {}},
        ])
        accepted, notices = mix_polish.polish_mix_plans(plans, {"keep": ["pose", "composition"]})
        self.assertEqual([plan["prompt"] for plan in accepted], [plans[1]["prompt"]])
        self.assertIn(reason, " ".join(notices))

    def test_malformed_changes_do_not_become_a_new_dimension_or_a_second_footer(self):
        for changes in ({"hands": "右手垂下"}, {"pose": "  "}, {"pose": generator.BUILTIN_IMAGE_RULE},
                        {"pose": "托腮。\n\n服装：红色上衣"}, {"composition": None}):
            with self.subTest(changes=changes):
                self.bridge.return_value = provider_reply([{"index": 0, "changes": changes, "summary": "候选摘要"}])
                with self.assertRaises(generator.GenerationError) as err:
                    mix_polish.polish_mix_plans([sample_plan()], {})
                self.assertEqual(err.exception.status, 502)


if __name__ == "__main__":
    unittest.main()
