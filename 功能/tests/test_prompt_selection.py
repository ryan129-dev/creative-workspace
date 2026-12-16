"""Bulk actions preserve prompt identity and each selected revision."""
import json
import sqlite3
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from server import app, generator
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin, TINY_PNG


def uid():
    return str(uuid.uuid4())


class PromptSelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))
        worker = patch.object(generator, "_start_generation_job")
        self.worker = worker.start()
        self.addCleanup(worker.stop)

    def select(self, row, image=False):
        item = {key: row[key] for key in ("id", "updatedAt")}
        if image:
            item["requestId"] = uid()
        return item

    def call(self, action, items, **extra):
        status, data, _ = FakeHandlerMixin.invoke(
            self.handler, "POST", "/api/prompts/selection", {"action": action, "items": items, **extra})
        return status, json.loads(data)

    def batch(self, action, items, **extra):
        status, data = self.call(action, items, **extra)
        self.assertEqual(status, 200, data)
        return data["items"]

    def test_completed_or_rejected_rows_replay_without_new_jobs(self):
        prompts = [self.db.create_prompt(i, i) for i in ("窗边", "街角")]
        selections = [self.select(p, True) for p in prompts]
        sent = self.batch("generate", selections)
        self.assertEqual([r["status"] for r in sent], ["submitted", "submitted"])
        a, b = [r["job"] for r in sent]
        self.assertEqual([j["params"]["modelProfile"] for j in (a,b)], ["draft", "draft"])
        asset = self.db.save_bundle_asset(title="窗边", prompt=a["prompt"], image_bytes=TINY_PNG)
        self.db.update_job(a["id"], status="completed", asset_id=asset["id"])
        self.db.update_job(b["id"], status="failed", error="审核拒绝", params={**b["params"], "errorCode":"CONTENT_REJECTED"})
        self.assertEqual(self.db.list_prompts()["total"], 0)
        repeated = self.batch("generate", selections)
        self.assertEqual([r["status"] for r in repeated], ["existing", "existing"])
        self.assertEqual([r["job"]["id"] for r in repeated], [a["id"], b["id"]])
        self.assertEqual(self.worker.call_count, 2)

    def test_last_chunk_uses_total_output_count(self):
        item = self.db.create_prompt("最后一张", "落叶")
        row = self.batch("generate", [self.select(item, True)], outputCount=101)[0]
        self.assertEqual(row["job"]["params"]["modelProfile"], "draft")

    def test_single_and_bulk_concurrent_delivery_share_job_and_replay(self):
        row = self.db.create_prompt("同时提交", "一张照片")
        bulk = self.select(row, True)
        gate = threading.Barrier(2)

        def single():
            gate.wait()
            return generator.submit_library_prompt(self.db, row["id"], uid())

        def batch():
            gate.wait()
            return self.batch("generate", [bulk])[0]["job"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(single)
            b = pool.submit(batch)
            job = a.result(timeout=5)
            self.assertEqual(job["id"], b.result(timeout=5)["id"])
        self.db.update_job(job["id"], status="failed", error="暂时无法连接")
        self.assertEqual(self.batch("generate", [bulk])[0]["job"]["id"], job["id"])
        self.assertEqual(self.worker.call_count, 1)
        self.assertTrue(self.db.get_prompt(row["id"]))

    def test_batch_keeps_reference_and_mix_group_and_returns_item_errors(self):
        asset = self.db.save_bundle_asset(title="参考", prompt="参考词", image_bytes=TINY_PNG)
        failed = self.db.create_job(mode="img2img", title="原词", prompt="原图生图", status="failed", error="暂时离线",
                                    params={"referencesMeta":[{"kind":"asset","assetId":asset["id"]}],"size":"1024x1024"})
        recovered = self.db.list_prompts()["items"][0]
        stale = self.db.create_prompt("旧版本", "旧文本")
        self.db.update_prompt(stale["id"], {"title":"刚改过"})
        vanished = self.db.create_prompt("待移除", "移除文本")
        self.db.delete_prompt(vanished["id"])
        rows = self.batch("generate", [self.select(p, True) for p in (stale, vanished, recovered)])
        self.assertEqual([r["status"] for r in rows], ["changed", "missing", "submitted"])
        job = rows[-1]["job"]
        self.assertEqual((job["mode"], job["params"]["referencesMeta"][0]["assetId"], job["params"]["sourceJobId"]),
                         ("img2img", asset["id"], failed["id"]))
        group, version = uid(), uid()
        receipt = self.db.intake_mix(group,[{"versionId":version,"prompt":"独立混搭","title":"组合"}],source_kind="prompts")
        mix = self.db.get_prompt(receipt["items"][0]["promptId"])
        selected = self.select(mix, True)
        self.assertEqual(self.batch("generate",[selected],mixGroup=uid())[0]["status"], "error")
        item = self.batch("generate",[selected],mixGroup=group)[0]
        self.assertEqual(item["job"]["params"]["portraitMixId"], version)

    def test_failed_diagnostic_lookup_does_not_stop_later_submissions(self):
        prompts = [self.db.create_prompt(str(i), f"拍摄方案{i}") for i in range(8)]
        unavailable = prompts[3]["id"]
        self.db.delete_prompt(unavailable)
        get_prompt = self.db.get_prompt
        def lookup(pid):
            if pid == unavailable:
                lookup.attempts += 1
                if lookup.attempts > 1:
                    raise sqlite3.OperationalError("fixture")
            return get_prompt(pid)
        lookup.attempts = 0
        with patch.object(self.db, "get_prompt", side_effect=lookup):
            rows = self.batch("generate", [self.select(p, True) for p in prompts])
        self.assertEqual([r["status"] for r in rows], ["submitted"]*3 + ["error"] + ["submitted"]*4)
        self.assertEqual(self.worker.call_count, 7)

    def test_malformed_batch_is_rejected_before_submission(self):
        row = self.db.create_prompt("标题", "句子")
        first = self.select(row, True)
        for bad in ([first,first], [first,{"id":uid(),"requestId":first["requestId"],"updatedAt":"v"}],
                    [first,{"id":"wrong"}], [first]*101, []):
            self.assertEqual(self.call("generate",bad)[0], 400)
        self.assertEqual(self.db.list_jobs(), [])
        self.assertEqual(self.call("delete",[self.select(row)],mixGroup=uid())[0],400)
        self.assertTrue(self.db.get_prompt(row["id"]))

    def test_atomic_delete_preserves_shared_fragments_active_changed_and_missing(self):
        shared = "光线：侧光"
        gone, keep = [self.db.create_prompt(str(n), shared+"\n场景：场景"+str(n)) for n in (1,2)]
        active = self.db.create_prompt("在途", "生成中")
        old = self.db.create_prompt("旧内容", "旧词")
        self.db.update_prompt(old["id"], {"prompt":"编辑后的词"})
        absent = self.db.create_prompt("已移出", "移出")
        self.db.delete_prompt(absent["id"])
        job=generator.submit_library_prompt(self.db, active["id"], uid())
        items = [self.select(p) for p in (gone,old,active,absent)]
        with patch("server.fragment_store.prune_unused", side_effect=sqlite3.OperationalError("busy")):
            with self.assertLogs(app.LOGGER, level="ERROR"):
                self.assertEqual(self.call("delete", items)[0], 503)
        self.assertTrue(self.db.get_prompt(gone["id"]))
        result = self.batch("delete", items)
        self.assertEqual([r["status"] for r in result], ["deleted","changed","busy","missing"])
        self.assertTrue(self.db.get_prompt(keep["id"]))
        self.assertTrue(self.db.get_job(job["id"]))
        self.assertIsNone(self.db.get_prompt(gone["id"]))
        self.assertEqual(self.db.fragment_stats()["fragments"], 0)
        self.assertEqual(self.batch("delete",items)[0]["status"], "missing")

    def test_edit_between_selection_check_and_job_registration_is_not_submitted(self):
        row = self.db.create_prompt("选中时", "相同正文")
        register = self.db.create_job
        def edit_then_register(**kwargs):
            self.db.update_prompt(row["id"],{"title":"同时编辑了标题"})
            return register(**kwargs)
        with patch.object(self.db, "create_job", side_effect=edit_then_register):
            result = self.batch("generate",[self.select(row,True)])[0]
        self.assertEqual(result["status"],"changed")
        self.worker.assert_not_called()
