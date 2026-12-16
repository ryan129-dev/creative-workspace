"""The prompt manager previews sources without consuming pending work, and can archive it explicitly."""
import json
from pathlib import Path
import tempfile
import unittest

from server import app
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin


class FragmentManagementApiTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        self.db = StudioDB(root / "studio.db", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))

    def call(self, method, path, body=None):
        status, data, _ = FakeHandlerMixin.invoke(self.handler, method, path, body)
        return status, json.loads(data)

    def test_retired_management_routes_leave_pending_prompt_alone(self):
        item = self.db.create_prompt("待拍", "构图：半身像")
        for method, path in [("GET","/api/prompts/sources"), ("GET","/api/mix/prompt-sources"),
                             ("GET","/api/prompts/mix-sources"), ("POST","/api/prompts/archive-fragments"),
                             ("POST","/api/prompts/sources"), ("POST","/api/prompts/sources/delete")]:
            with self.subTest(path=path, method=method):
                status, _, _ = FakeHandlerMixin.invoke(self.handler, method, path, {} if method == "POST" else None)
                self.assertEqual(status, 404)
        self.assertEqual(self.db.get_prompt(item["id"]), item)
