"""The candidate picker and text generation endpoints operate on the same prompt pool."""

import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from server import app, generator
from server.db import StudioDB
from server.portrait_remix import DIMENSIONS
from test_api_and_jobs import FakeHandlerMixin, TINY_PNG


class LibraryMixPaths(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))
        self.sources = [self.db.create_prompt(f"人像 {i}", "\n".join(
            f"{label}：{label}的样例 {i}" for label in DIMENSIONS.values())) for i in range(3)]
        self.db.create_prompt("散文", "短发人物站在窗边。")

    def request(self, method, path, body=None):
        status, data, _ = FakeHandlerMixin.invoke(self.handler, method, path, body)
        return status, json.loads(data)

    def test_retired_pool_is_rejected_before_generating_or_queueing(self):
        group = str(uuid.uuid4())
        options = {"count": 1, "mixGroupId": group, "sourceKind": "prompts"}
        with patch.object(generator, "call_local_chatgpt") as model:
            for path in ["/api/portrait-remix", "/api/portrait-remix/batch"]:
                self.assertEqual(self.request("POST", path, options)[0], 400)
            request = {"requestId": str(uuid.uuid4()), "batch": True, "options": options}
            self.assertEqual(self.request("POST", "/api/portrait-remix/requests", request)[0], 400)
            model.assert_not_called()
        self.assertEqual(self.db.list_prompts()["total"], 4)
        self.assertEqual(self.db.list_jobs(), [])

    def test_eight_survive_interrupted_mixing_and_a_truncated_polish_reply_without_duplicates(self):
        group = str(uuid.uuid4())
        for entry in self.sources:
            self.db.save_bundle_asset(title=entry["title"], prompt=entry["prompt"], image_bytes=TINY_PNG, liked=True, tags=["人像写真"])
        calls = []

        def model(payload, **_):
            rows = json.loads(payload["prompt"])["rows"]
            ids = [r["index"] for r in rows]
            self.assertLessEqual(len(ids), 2)
            review = "prompt" in rows[0]
            calls.append((review, ids))
            if not review and ids == [2, 3]:
                raise generator.GenerationError("连接中断", status=504)
            if review and ids == [4, 5]:
                # Row 4 is usable even though the provider omitted its sibling.
                return {"text": json.dumps({"items": [{"index": 4, "changes": {}}]}), "model": "test-text"}
            items = [{"index": r["index"], "changes": {}} if review else
                     {"index": r["index"], "summary": "测试", "changes": dict.fromkeys(r["dimensions"])}
                     for r in rows]
            return {"text": json.dumps({"items": items}), "model": "test-text"}

        with patch.object(generator, "call_local_chatgpt", side_effect=model):
            status, mixed = self.request("POST", "/api/portrait-remix/batch", {
                "count": 8, "mixGroupId": group, "sourceKind": "assets"})
        self.assertEqual(status, 200, mixed)
        self.assertEqual(mixed["intake"]["added"], 8)
        self.assertEqual(len({p["prompt"] for p in mixed["items"]}), 8)
        self.assertEqual(sorted(ids for review, ids in calls if not review and len(ids) == 1), [[2], [3]])
        self.assertEqual([ids for review, ids in calls if review and len(ids) == 1], [[5]])
        self.assertEqual(len(self.request("GET", "/api/prompts?mixGroup=" + group)[1]["items"]), 8)

    def test_invalid_candidate_page_and_retry_source_do_not_write(self):
        payload = {"groupId": str(uuid.uuid4()), "sourceKind": "unknown",
                   "items": [{"versionId": str(uuid.uuid4()), "title": "模拟", "prompt": "正文"}]}
        self.assertEqual(self.request("POST", "/api/portrait-remix/intake", payload)[0], 400)
        self.assertEqual(self.db.list_prompts()["total"], 4)
