import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from server import portrait_remix as mix
from server.generator import GenerationError
from test_portrait_remix import LikedPortraits


def answer_rows(payload, **_):
    rows = json.loads(payload["prompt"])["rows"]
    items = [{"index": row["index"], "summary": f"拍法 {row['index']}",
              "changes": {k: None for k in row["dimensions"] if k not in row["keep"]}}
             for row in reversed(rows)]
    return {"text": json.dumps({"items": items}), "model": "fixture"}


class PortraitBatchTests(unittest.TestCase):
    def setUp(self):
        self.pool = LikedPortraits()
        blocked = patch.object(mix, "blocked_combinations", return_value=set())
        blocked.start()
        self.addCleanup(blocked.stop)
        bridge = patch.object(mix.generator, "call_local_chatgpt", side_effect=answer_rows)
        self.addCleanup(bridge.stop)
        self.bridge = bridge.start()

    def batch(self, **data):
        return mix.create_portrait_batch(self.pool, data)

    def test_eight_traceable_plans_use_bounded_calls_and_preserve_source_order(self):
        plans = self.batch(count=8, assetIds=["p0", "p1", "p2", "p3"])["items"]
        self.assertEqual(self.bridge.call_count, 4)
        groups = []
        for call in self.bridge.call_args_list:
            payload = call.args[0]
            self.assertEqual(payload["references"], [])
            self.assertEqual(payload["instructions"], mix.BATCH_REMIX_INSTRUCTIONS)
            groups.append([row["index"] for row in json.loads(payload["prompt"])["rows"]])
        self.assertEqual(sorted(groups), [[0, 1], [2, 3], [4, 5], [6, 7]])
        self.assertEqual(len(plans), 8)
        self.assertEqual(len({plan["prompt"] for plan in plans}), 8)
        self.assertEqual([p["summary"] for p in plans], [f"拍法 {i}" for i in range(8)])
        axes = ["pose", "composition", "scene", "outfit", "light", "expression", "person", "body", "texture"]
        signatures = []
        for plan in plans:
            slots = {d["key"]: d for d in plan["dimensions"]}
            self.assertEqual(list(slots), list(mix.DIMENSIONS))
            self.assertGreaterEqual(len({dim["sourceId"] for dim in slots.values()}), 2)
            for dim in slots.values():
                self.assertEqual(dim["sourceText"], dim["text"])
                self.assertIn(dim["text"], self.pool.items[int(dim["sourceId"][1:])]["prompt"])
            sig = tuple(slots[k]["text"] for k in axes)
            self.assertTrue(all(sum(a != b for a, b in zip(sig, old)) >= 2 for old in signatures))
            signatures.append(sig)

    def test_lock_and_focus_exhaust_distinct_outfits_and_reroll_excludes_group(self):
        seed = self.batch(count=1)["items"][0]
        keep = [k for k in mix.DIMENSIONS if k not in ("outfit", "light")]
        light = next(d for d in seed["dimensions"] if d["key"] == "light")
        settings = {"previous": seed, "keep": keep, "focus": {"light":light["text"][:2]}}
        result = self.batch(count=8, **settings)
        self.assertEqual(len(result["items"]), 4)  # 5 different outfits, one already used by the base plan.
        self.assertIn("4 个", result["notice"])
        for plan in result["items"]:
            for old, current in zip(seed["dimensions"], plan["dimensions"]):
                if old["key"] == "outfit":
                    self.assertNotEqual(current["sourceText"], old["sourceText"])
                else:
                    self.assertEqual(old, current)
        self.bridge.reset_mock()
        with self.assertRaisesRegex(GenerationError, "增加来源"):
            self.batch(count=1, exclude=result["items"], **settings)
        self.bridge.assert_not_called()

    def test_actual_text_duplicates_and_row_conflicts_do_not_displace_good_siblings(self):
        def conflict(payload, **kwargs):
            reply = answer_rows(payload, **kwargs)
            items = json.loads(reply["text"])["items"]
            for row in items:
                if row["index"] == 0:
                    row.clear()
                    row.update(index=0, conflict="请放开构图")
                elif row["index"] <= 2:
                    row["changes"] = dict.fromkeys(mix.DIMENSIONS, "同一个整理结果")
            reply["text"] = json.dumps({"items":items})
            return reply
        self.bridge.side_effect = conflict
        result = self.batch(count=4)
        self.assertEqual([p["summary"] for p in result["items"]], ["拍法 1", "拍法 3"])
        self.assertIn("请放开构图", result["notice"])

    def test_outfits_used_on_other_locked_poses_remain_available_for_a_single_swap(self):
        seed = self.batch(count=1)["items"][0]
        source_slots = {d["key"]:d for d in seed["dimensions"]}
        siblings = []
        for asset in self.pool.items:
            sibling = deepcopy(seed)
            slots = {d["key"]:d for d in sibling["dimensions"]}
            # The same source pose has already been reconciled differently in the sibling.
            slots["pose"]["text"] = source_slots["pose"]["text"] + "，背向镜头转肩"
            outfit = mix.split_dimensions(asset["prompt"])["outfit"]
            slots["outfit"].update(text=outfit, sourceText=outfit, sourceId=asset["id"], sourceTitle=asset["title"])
            siblings.append(sibling)
        keep = [key for key in mix.DIMENSIONS if key != "outfit"]
        plan = self.batch(count=1, previous=seed, keep=keep, exclude=siblings)["items"][0]
        slots = {d["key"]:d for d in plan["dimensions"]}
        self.assertNotEqual(slots["outfit"]["text"], source_slots["outfit"]["text"])
        self.assertTrue(all(slots[k] == source_slots[k] for k in keep))

    def test_one_reroll_does_not_match_any_previous_row(self):
        group = self.batch(count=4)["items"]
        newer = self.batch(count=1, exclude=group)["items"][0]
        self.assertNotIn(newer["prompt"], [p["prompt"] for p in group])
        self.assertEqual(len(group), 4)

    def test_partial_model_reply_retains_only_rows_with_unambiguous_provenance(self):
        def malformed(payload, **kwargs):
            items = json.loads(answer_rows(payload, **kwargs)["text"])["items"]
            replies = []
            for row in items:
                if row["index"] == 1:
                    continue
                if row["index"] == 2:
                    del row["changes"]["outfit"]
                replies.append(row)
                if row["index"] == 0:
                    replies.append(row)
            return {"text": json.dumps({"items": replies}), "model": "fixture"}
        self.bridge.side_effect = malformed
        result = self.batch(count=4)
        self.assertEqual([p["summary"] for p in result["items"]], ["拍法 3"])
        for number in (1, 2, 3):
            self.assertIn(f"方案 {number}：", result["notice"])
        self.assertEqual(self.bridge.call_count, 5)

    def test_denied_chunk_is_not_retried_and_other_chunks_are_returned(self):
        def refuse(payload, **kwargs):
            ids = [row["index"] for row in json.loads(payload["prompt"])["rows"]]
            if 2 in ids:
                raise GenerationError("内容审核拒绝", status=502, details={
                    "outcome": "unknown", "diagnostics": {"httpStatus": 200, "upstreamCode": "content_policy_violation"}})
            return answer_rows(payload, **kwargs)

        self.bridge.side_effect = refuse
        result = self.batch(count=8)
        self.assertEqual(self.bridge.call_count, 4)
        self.assertEqual([p["summary"] for p in result["items"]], [f"拍法 {i}" for i in (0, 1, 4, 5, 6, 7)])
        self.assertIn("内容审核拒绝", result["notice"])

    def test_invalid_requests_and_incomplete_or_mismatched_replies(self):
        for data in ({"count":True}, {"count":3}, {"exclude":[None]}, {"keep":["person"]}):
            with self.assertRaises(GenerationError):
                self.batch(**data)
        self.bridge.assert_not_called()
        self.bridge.side_effect = None
        for items in ([], [{"index":0, "summary":"缺少未锁定维度", "changes":{}}],
                      [{"index":True, "summary":"无效索引", "changes":{}}]):
            self.bridge.return_value = {"text":json.dumps({"items":items}), "model":"fixture"}
            with self.assertRaises(GenerationError) as error:
                self.batch(count=1)
            self.assertEqual(error.exception.status, 502)


if __name__ == "__main__":
    unittest.main()
