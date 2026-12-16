"""Older libraries keep their photos and videos after retiring AI Live."""
from pathlib import Path
import tempfile
import unittest

from server.app import StudioContext, make_handler
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin, TINY_PNG


class TestRetiredLiveJobs(unittest.TestCase):
    def test_old_client_and_interrupted_jobs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = StudioDB(root / "data/studio.db", root / "assets", workspace_root=root)
            asset = db.save_bundle_asset(title="参考图", prompt="", image_bytes=TINY_PNG)
            db.update_asset(asset["id"], liked=True)
            handler = make_handler(StudioContext(db, root))
            status, _, _ = FakeHandlerMixin.invoke(handler, "POST", f"/api/assets/{asset['id']}/ai-live", {})
            self.assertEqual(status, 404)
            self.assertEqual(db.task_page()["total"], 0)

            old = db.create_job(mode="ai_live", status="running", title="旧任务", prompt="", asset_id=asset["id"])
            video = root / "data/asset-live" / (old["id"] + ".mp4")
            video.parent.mkdir()
            video.write_bytes(b"archived video")
            db.recover_interrupted_jobs()
            self.assertEqual(db.get_job(old["id"])["status"], "cancelled")
            self.assertEqual(db.list_asset_task_jobs(asset["id"]), [])
            self.assertNotIn("liveUrl", db.get_asset(asset["id"]))
            self.assertEqual(db.resolve_path(asset["imagePath"]).read_bytes(), TINY_PNG)
            self.assertEqual(video.read_bytes(), b"archived video")
