"""Recovery and rescan invariants for the file-backed asset index."""

import base64
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import app, db as storage, generator
from server.db import AssetDeleteError, BundleIndexError, StudioDB
from server.importer import import_workspace_assets
from test_api_and_jobs import FakeHandlerMixin
from test_db_and_importer import TINY_PNG


class AssetPersistenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.open_db()

    def open_db(self, name="studio.db"):
        return StudioDB(self.root / "data" / name, self.root / "资产" / "工作台生成", self.root)

    def save(self, title="A", prompt="", **kw):
        return self.db.save_bundle_asset(title=title, prompt=prompt, image_bytes=TINY_PNG, **kw)

    def scan(self):
        return import_workspace_assets(self.db, self.root)

    def sql(self, text):
        with self.db._connect() as conn:
            conn.executescript(text)

    def test_same_image_distinct_assets_even_after_rebuilding_index(self):
        a = self.save()
        b = self.save("B", "原词\r\n第二行 ", liked=True, tags=["标签"])
        self.assertEqual(self.scan()["skipped"], 2)
        self.assertEqual(self.db.get_asset(a["id"])["prompt"], "")
        rebuilt = self.open_db("new.db")
        self.assertEqual(import_workspace_assets(rebuilt, self.root)["inserted"], 2)
        for original in (a, b):
            item = rebuilt.get_asset(original["id"])
            for key in ("title", "prompt", "tags", "liked", "imagePath"):
                self.assertEqual(item[key], original[key])

    def test_delete_failure_retains_link_then_retries(self):
        a = self.save()
        aid = a["id"]
        job = self.db.create_job(mode="text2img", title="A", prompt="q", status="completed", asset_id=aid)
        with patch("server.db.shutil.rmtree", side_effect=PermissionError):
            result = self.db.delete_selected_assets([aid])
            self.assertEqual((result["deletedCount"], result["failedIds"]), (0, [aid]))
            with self.assertRaises(AssetDeleteError):
                self.db.delete_asset(aid)
        self.db = self.open_db()
        self.db.recover_interrupted_jobs()
        self.db.resolve_path(a["promptPath"]).write_text("不要回填")
        self.assertEqual(self.scan()["skipped"], 1)
        self.assertEqual(self.db.get_asset(aid)["prompt"], "")
        self.assertEqual(self.db.get_job(job["id"])["assetId"], aid)
        self.assertEqual(self.db.delete_selected_assets([aid])["deletedIds"], [aid])
        self.assertIsNone(self.db.get_job(job["id"])["assetId"])
        self.assertEqual(self.scan()["inserted"], 0)
        self.assertIsNone(self.db.get_asset(aid))

    def test_http_reports_retryable_upload_and_delete_failures(self):
        handler = app.make_handler(app.StudioContext(self.db, self.root))
        data = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode()
        with patch.object(Path, "rename", side_effect=PermissionError):
            status, raw, _ = FakeHandlerMixin.invoke(handler, "POST", "/api/assets/upload", {"dataUrl": data})
        self.assertEqual(status, 503)
        self.assertIn("扫描", json.loads(raw)["error"])
        self.scan()
        asset, = self.db.list_assets()["items"]
        path = "/api/assets/" + asset["id"]
        with patch("server.db.shutil.rmtree", side_effect=PermissionError):
            status, raw, _ = FakeHandlerMixin.invoke(handler, "DELETE", path, None)
        self.assertEqual(status, 500)
        self.assertIn("重试删除", json.loads(raw)["error"])
        self.assertEqual(FakeHandlerMixin.invoke(handler, "DELETE", path, None)[0], 200)

    def test_scan_cannot_reinsert_deleted_asset_from_stale_read(self):
        a = self.save()
        upsert = self.db.upsert_imported_asset

        def race(**kw):
            self.db.delete_asset(a["id"])
            return upsert(**kw)

        with patch.object(self.db, "upsert_imported_asset", side_effect=race):
            self.assertEqual(self.scan()["skipped"], 1)
        self.assertIsNone(self.db.get_asset(a["id"]))

    def test_restart_finishes_deletion_only_after_files_are_gone(self):
        a = self.save()
        aid = a["id"]
        job = self.db.create_job(mode="text2img", title="A", prompt="q", status="completed", asset_id=aid)
        self.sql("CREATE TRIGGER reject_delete BEFORE DELETE ON assets BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.delete_asset(aid)
        self.assertFalse(self.db.resolve_path(a["imagePath"]).exists())
        self.assertEqual(self.db.get_job(job["id"])["assetId"], aid)
        self.sql("DROP TRIGGER reject_delete")
        self.db = self.open_db()
        self.db.recover_interrupted_jobs()
        self.assertIsNone(self.db.get_asset(aid))
        self.assertIsNone(self.db.get_job(job["id"])["assetId"])

    def test_scan_does_not_restore_cleared_prompt_from_stale_file(self):
        a = self.save(prompt="old")
        path = self.db.resolve_path(a["promptPath"])
        with patch("server.db.atomic_write_bytes", side_effect=PermissionError), self.assertRaises(storage.BundleSyncError):
            self.db.update_asset(a["id"], prompt="")
        self.db = self.open_db()
        self.assertEqual(self.scan()["updated"], 0)
        self.assertEqual(self.db.get_asset(a["id"])["prompt"], "")
        self.assertEqual(path.read_text(), "old")
        self.db.sync_asset_bundle(a["id"])
        self.assertEqual(path.read_bytes(), b"")

    def test_partial_write_never_appears_in_scan(self):
        write = storage.atomic_write_bytes

        def fail(path, data):
            if path.name == "prompt.txt":
                raise PermissionError
            write(path, data)

        with patch("server.db.atomic_write_bytes", side_effect=fail), self.assertRaises(PermissionError):
            self.save(prompt="p")
        self.assertEqual(list(self.db.assets_dir.iterdir()), [])
        scanned = self.scan()
        self.assertEqual((scanned["inserted"], scanned["errors"]), (0, 0))

    def test_restart_after_final_file_before_publication(self):
        write = storage.atomic_write_bytes

        def crash_after_write(path, data):
            write(path, data)
            if path.name == "meta.json":
                raise SystemExit

        with patch("server.db.atomic_write_bytes", side_effect=crash_after_write), self.assertRaises(SystemExit):
            self.save(prompt="完整原词")
        self.db = self.open_db()
        self.db.recover_interrupted_jobs()
        restored, = self.db.list_assets()["items"]
        self.assertEqual(restored["prompt"], "完整原词")
        self.assertEqual(self.scan()["skipped"], 1)

    def test_incomplete_interrupted_draft_is_reported_and_retained(self):
        write = storage.atomic_write_bytes

        def interrupt(path, data):
            if path.name == "prompt.txt":
                raise SystemExit
            write(path, data)

        with patch("server.db.atomic_write_bytes", side_effect=interrupt), self.assertRaises(SystemExit):
            self.save(prompt="半成品")
        self.db = self.open_db()
        self.db.recover_interrupted_jobs()
        result = self.scan()
        self.assertEqual((result["inserted"], result["errors"]), (0, 1))
        self.assertEqual(self.db.list_assets()["total"], 0)
        draft, = self.db.assets_dir.glob(".pending-*")
        self.assertEqual((draft / "image.png").read_bytes(), TINY_PNG)

    def test_interrupted_publication_before_rename_recovers_upload(self):
        with patch.object(Path, "rename", side_effect=PermissionError), self.assertRaises(BundleIndexError):
            self.save(prompt="p", mode="imported")
        self.assertEqual(self.db.list_assets()["total"], 0)
        scanned = self.scan()
        self.assertEqual((scanned["inserted"], scanned["skipped"], scanned["errors"]), (1, 0, 0))
        asset, = self.db.list_assets()["items"]
        self.assertEqual((asset["mode"], asset["prompt"]), ("imported", "p"))
        self.assertEqual(self.db.resolve_path(asset["imagePath"]).read_bytes(), TINY_PNG)
        self.assertEqual(self.scan()["inserted"], 0)

    def test_normal_publication_rolls_back_index_if_queue_consumption_fails(self):
        self.db.create_prompt("A", "p")
        job = self.db.create_job(mode="text2img", title="A", prompt="p", params={"size": "auto"})
        self.sql("CREATE TRIGGER reject_consume BEFORE DELETE ON prompts BEGIN SELECT RAISE(ABORT,'test'); END")
        response = {"image": "data:image/png;base64," + base64.b64encode(TINY_PNG).decode(), "model": "stub"}
        with patch.object(generator, "call_local_chatgpt", return_value=response) as bridge:
            generator._execute_job(self.db, job, [], [], {}, "fixture")
            self.assertEqual(self.db.list_assets()["total"], 0)
            self.assertEqual(self.db.get_job(job["id"])["status"], "unknown")
            self.assertEqual(self.db.list_prompts()["total"], 1)
            self.sql("DROP TRIGGER reject_consume")
            self.assertEqual(self.scan()["inserted"], 1)
            self.assertEqual(self.scan()["inserted"], 0)
            bridge.assert_called_once()
        result = self.db.get_job(job["id"])
        self.assertEqual((result["status"], result["params"]["model"]), ("completed", "stub"))
        self.assertEqual(self.db.get_asset(result["assetId"])["params"]["jobId"], job["id"])
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_recovery_finishes_job_and_prompt_in_one_transaction(self):
        self.db.create_prompt("A", "p")
        job = self.db.create_job(mode="text2img", title="A", prompt="p", params={"size": "auto"})
        self.sql("CREATE TRIGGER reject_image BEFORE INSERT ON assets BEGIN SELECT RAISE(ABORT,'test'); END")
        response = {"image": "data:image/png;base64," + base64.b64encode(TINY_PNG).decode(), "model": "stub"}
        with patch.object(generator, "call_local_chatgpt", return_value=response) as bridge:
            generator._execute_job(self.db, job, [], [], {}, "fixture")
            self.assertEqual(self.db.list_assets()["total"], 0)
            self.assertEqual(self.db.get_job(job["id"])["status"], "unknown")
            self.sql("""DROP TRIGGER reject_image;
                        CREATE TRIGGER reject_complete BEFORE UPDATE ON jobs
                        WHEN NEW.status='completed' BEGIN SELECT RAISE(ABORT,'test'); END""")
            self.assertEqual(self.scan()["errors"], 1)
            self.assertEqual(self.db.list_assets()["total"], 0)
            self.assertEqual(self.db.list_prompts()["total"], 1)
            self.sql("DROP TRIGGER reject_complete")
            self.db = self.open_db()
            self.db.recover_interrupted_jobs()
            self.scan()
            self.db.recover_interrupted_jobs()
            self.assertEqual(bridge.call_count, 1)
        asset, = self.db.list_assets()["items"]
        completed = self.db.get_job(job["id"])
        self.assertEqual((completed["assetId"], completed["status"]), (asset["id"], "completed"))
        self.assertEqual(completed["params"]["model"], "stub")
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_damaged_or_unjournaled_output_cannot_complete_a_job(self):
        job = self.db.create_job(mode="text2img", title="A", prompt="p", status="running")
        self.sql("CREATE TRIGGER reject_image BEFORE INSERT ON assets BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(BundleIndexError):
            self.save(prompt="p", params={"jobId": job["id"]})
        self.sql("DROP TRIGGER reject_image")
        folder, = self.db.assets_dir.iterdir()
        image = folder / "image.png"
        image.write_bytes(TINY_PNG + b"changed")
        copy = self.db.assets_dir / "not-the-output"
        copy.mkdir()
        (copy / "image.png").write_bytes(TINY_PNG)
        (copy / "prompt.txt").write_text("p")
        (copy / "meta.json").write_text(json.dumps({"id": copy.name, "params": {"jobId": job["id"]}}))
        self.db.recover_interrupted_jobs()
        self.assertEqual(self.scan()["errors"], 1)
        self.db.recover_interrupted_jobs()
        self.assertIsNone(self.db.get_asset(folder.name))
        self.assertEqual(self.db.get_job(job["id"])["status"], "unknown")
        image.write_bytes(TINY_PNG)
        self.scan()
        self.assertEqual(self.db.get_job(job["id"])["assetId"], folder.name)
