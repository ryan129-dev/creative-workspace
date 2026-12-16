"""Image request replay, reference ownership, local retries and upgrade regressions."""
import base64
import json
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from server import app, generator as gen
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin, TINY_PNG, UPLOADED_DATA_URL


def uid():
    return str(uuid.uuid4())


class GenerationReceipts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.reopen()
        self.handler = app.make_handler(app.StudioContext(self.db, self.root))
        start = patch.object(gen, "_start_generation_job")
        self.start = start.start()
        self.addCleanup(start.stop)
        bridge = patch.object(gen, "call_local_chatgpt", side_effect=AssertionError("unexpected bridge call"))
        self.bridge = bridge.start()
        self.addCleanup(bridge.stop)
        self.addCleanup(self.bridge.assert_not_called)
        self.a, self.b = [
            self.db.save_bundle_asset(title=label, prompt="", image_bytes=raw, mode="imported")
            for label, raw in (("A", TINY_PNG), ("B", base64.b64decode(UPLOADED_DATA_URL.split(",")[1])))
        ]

    def reopen(self):
        return StudioDB(self.root / "studio.db", self.root / "assets", workspace_root=self.root)

    def post(self, data):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, "POST", "/api/jobs", data)
        return status, json.loads(raw)

    def finish(self, job):
        asset = self.db.save_bundle_asset(title=job["title"], prompt=job["prompt"], mode=job["mode"],
                                          image_bytes=TINY_PNG, params={"jobId": job["id"]})
        self.db.update_job(job["id"], status="completed", asset_id=asset["id"])

    def test_two_extractions_plain_text_and_retry_ownership(self):
        for source in (self.a, self.b):
            job = gen.submit_outfit_job(self.db, source["id"], "extract", None)
            self.db.update_job(job["id"], status="failed")
        db = self.reopen()
        pending = {item["title"][0]: item for item in db.list_prompts()["items"]}
        self.assertEqual(set(pending), {"A", "B"})
        plain = db.create_prompt("独立原词", job["prompt"])
        self.assertEqual(db.create_prompt("同文", job["prompt"])["id"], plain["id"])
        self.assertEqual(db.list_prompts()["total"], 3)
        self.assertEqual(db.get_prompt_by_text(job["prompt"])["id"], plain["id"])
        retry_b = gen.submit_library_prompt(db, pending["B"]["id"], uid())
        self.assertIsNone(db.get_prompt(pending["A"]["id"])["activeJobId"])
        self.assertIsNone(db.get_prompt(plain["id"])["activeJobId"])
        self.assertEqual(retry_b["params"]["sourceAssetId"], self.b["id"])
        db.update_job(retry_b["id"], status="failed")
        self.assertEqual(db.list_prompts()["total"], 3)
        self.finish(gen.regenerate_job(db, retry_b["id"], None, uid()))
        self.assertIsNone(db.get_prompt(pending["B"]["id"]))
        self.assertEqual(db.get_prompt(pending["A"]["id"]), pending["A"])
        retry_a = gen.submit_library_prompt(db, pending["A"]["id"], uid())
        self.assertEqual(retry_a["params"]["referencesMeta"][0]["assetId"], self.a["id"])
        self.finish(retry_a)
        self.assertEqual(db.list_prompts()["items"], [plain])

    def test_local_upscale_retries_never_reach_image_bridge(self):
        original = gen.submit_asset_upscale(self.db, self.a["id"], {"outputResolution": "2K"})
        self.db.update_job(original["id"], status="failed")
        pending, = self.db.list_prompts()["items"]
        key = uid()
        retry = gen.submit_library_prompt(self.db, pending["id"], key)
        self.assertEqual(gen.submit_library_prompt(self.db, pending["id"], key)["id"], retry["id"])
        with patch.object(gen, "super_resolve_image", side_effect=ValueError("offline")):
            gen._execute_job(*self.start.call_args.args, **self.start.call_args.kwargs)
        self.assertEqual(self.db.get_job(retry["id"])["status"], "failed")
        direct = gen.regenerate_job(self.db, retry["id"], None, uid(), profile="standard")
        for job in (retry, direct):
            self.assertEqual((job["params"]["provider"], job["params"]["recipe"]), ("local", "upscale"))
        with patch.object(gen, "super_resolve_image", return_value=(TINY_PNG, "1x1")) as local:
            gen._execute_job(*self.start.call_args.args, **self.start.call_args.kwargs)
        local.assert_called_once_with(TINY_PNG, "2K")
        self.assertEqual(self.db.get_job(direct["id"])["status"], "completed")
        self.assertIsNone(self.db.get_prompt(pending["id"]))

    def test_request_replay_across_studio_recipes_and_parameters(self):
        upload = {"kind": "upload", "dataUrl": UPLOADED_DATA_URL}
        for recipe, refs in (("basic-image", []), ("basic-image", [upload]),
                             ("warm-brown-cel", []), ("warm-brown-cel", [upload]),
                             ("three-view", [upload]), ("outfit-extract", [upload]), ("outfit-try-on", [upload])):
            with self.subTest(recipe=recipe, refs=len(refs)):
                payload = {"recipe": recipe, "prompt": "蓝衣", "requestId": uid(), "references": refs}
                before = self.start.call_count
                for delivery in (payload, dict(reversed(list(payload.items())))):
                    status, job = self.post(delivery)
                    self.assertEqual(status, 202, job)
                    self.assertEqual(job["id"], payload["requestId"])
                self.assertEqual(self.post({**payload, "prompt": "红衣"})[0], 409)
                self.assertEqual(self.start.call_count, before + 1)
                self.assertNotIn(UPLOADED_DATA_URL, json.dumps(job))

    def test_saved_receipt_still_readable_if_archive_later_disappears(self):
        payload = {"recipe": "warm-brown-cel", "prompt": "蓝衣", "requestId": uid()}
        status, job = self.post(payload)
        self.assertEqual(status, 202)
        with patch.object(app, "STYLE_ARCHIVES_DIR", self.root / "missing"):
            self.assertEqual(self.post(payload)[1]["id"], job["id"])
            self.assertEqual(self.post({**payload, "prompt": "绿衣"})[0], 409)
            with self.assertLogs(app.LOGGER, level="ERROR"):
                self.assertEqual(self.post({**payload, "requestId": uid()})[0], 503)
        self.start.assert_called_once()

    def test_concurrent_studio_submissions_and_ordered_references(self):
        refs = [{"kind": "asset", "assetId": asset["id"]} for asset in (self.a, self.b)]
        payload = {"prompt": "双图", "requestId": uid(), "references": refs, "recipe": "basic-image"}
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(self.post, [payload] * 6))
        self.assertEqual({(s, job["id"]) for s, job in results}, {(202, payload["requestId"])})
        self.start.assert_called_once()
        self.assertEqual(self.post({**payload, "references": refs[::-1]})[0], 409)
        self.finish(results[0][1])
        self.assertEqual(gen.create_studio_image(self.reopen(), payload, app.studio_presets)["status"], "completed")
        self.start.assert_called_once()
        self.assertEqual(self.post({**payload, "requestId": uid()})[0], 202)
        self.assertEqual(self.start.call_count, 2)

    def test_upgrade_preserves_manual_text_and_the_surviving_reference_without_reviving_deletions(self):
        text = self.db.create_prompt("我的标题", "蓝色")
        refs = [{"kind": "asset", "assetId": self.b["id"]}]
        failed = self.db.create_job(mode="img2img", title="B", prompt="蓝色", status="failed",
                                    params={"referencesMeta": refs})
        self.db.create_job(mode="img2img", title="已删", prompt="已删", status="failed",
                           params={"referencesMeta": refs})
        # Model the pre-upgrade database after a failure overwrote a manual entry's
        # source pointer. The old single-column unique constraint still applies.
        with self.db._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ALTER TABLE jobs DROP COLUMN retry_root")
            conn.execute("DROP TABLE prompts")
            conn.execute("""CREATE TABLE prompts (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, prompt TEXT NOT NULL, prompt_hash TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, source_job_id TEXT)""")
            conn.execute("""INSERT INTO prompts SELECT ?,?,prompt,prompt_hash,'手动',?,?,id FROM jobs WHERE id=?""",
                         (text["id"], text["title"], text["createdAt"], text["updatedAt"], failed["id"]))
        db = self.reopen()
        self.assertEqual(db.get_prompt(text["id"])["title"], "我的标题")
        self.assertIsNone(db.get_prompt(text["id"])["sourceJobId"])
        retry, = [p for p in db.list_prompts()["items"] if p["sourceJobId"]]
        self.assertEqual((retry["title"], retry["sourceJobId"]), ("B", failed["id"]))
        self.assertEqual(db.list_prompts(), self.reopen().list_prompts())
        self.assertEqual(gen.submit_library_prompt(db, retry["id"], uid())["params"]["referencesMeta"], refs)
        self.assertIsNone(db.get_prompt(text["id"])["activeJobId"])

    def test_edited_reference_retry_and_same_text_original_do_not_merge(self):
        job = gen.submit_outfit_job(self.db, self.a["id"], "extract", None)
        self.db.update_job(job["id"], status="failed")
        old, = self.db.list_prompts()["items"]
        manual = self.db.create_prompt("手工", "蓝色")
        edited = self.db.update_prompt(old["id"], {"prompt": "蓝色"})
        self.assertEqual(edited["id"], old["id"])
        retry = gen.submit_library_prompt(self.db, edited["id"], uid())
        self.assertEqual(retry["params"]["sourceAssetId"], self.a["id"])
        self.finish(retry)
        self.assertEqual(self.db.list_prompts()["items"], [manual])
