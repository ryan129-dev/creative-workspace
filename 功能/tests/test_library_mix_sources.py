import unittest
from unittest.mock import Mock, patch

from server import portrait_remix as mix
from server.generator import GenerationError


class LibraryMixSourceTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()

    def test_invalid_or_stale_selected_records_fail_before_calling_model(self):
        with patch.object(mix.generator, "call_local_chatgpt") as model:
            for ids in (["one"], ["one", "one"], ["one", "prose"], ["one", "deleted"], "one", [None]):
                with self.subTest(ids=ids), self.assertRaises(GenerationError):
                    mix.create_portrait_batch(self.db, {"sourceKind": "prompts", "promptIds": ids})
            model.assert_not_called()
        self.db.list_assets.assert_not_called()

    def test_source_kinds_do_not_accept_identifiers_from_the_other_library(self):
        for data in ({"sourceKind": "prompts", "assetIds": []}, {"promptIds": []},
                     {"sourceKind": "assets", "promptIds": []}, {"sourceKind": "other"}):
            with self.subTest(data=data), self.assertRaises(GenerationError):
                mix.create_portrait_remix(self.db, data)
        self.db.fragment_sources.assert_not_called()
        self.db.list_assets.assert_not_called()
