import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import deity_mix, unified_mix
from server.db import StudioDB
from server.generator import GenerationError
from server.portrait_dimensions import DEITY_DIMENSIONS, split_dimensions


from test_api_and_jobs import TINY_PNG


class DeityMixTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.db = StudioDB(root / "studio.db", root / "assets")
        for name, element in [("银雷", "雷"), ("金雷", "雷"), ("幽冰", "冰")]:
            parts = {key: name + label for key, label in DEITY_DIMENSIONS.items()}
            parts["element"] = element
            self.db.save_bundle_asset(title=name, image_bytes=TINY_PNG, prompt= "\n".join(label + "：" + parts[key]
                                                for key, label in DEITY_DIMENSIONS.items()))

    def preview(self):
        rows = unified_mix.catalog(self.db)
        return unified_mix.preview(self.db, {"profile": "deity", "count": 4,
                                   "records": {row["id"]: row["revision"] for row in rows}})

    def test_profile_draw_keeps_attribute_dependencies_and_signed_intake(self):
        result = self.preview()
        donors = {row["id"]: row["parts"] for row in unified_mix.catalog(self.db)}
        self.assertEqual(len({plan["prompt"] for plan in result["plans"]}), 4)
        for plan in result["plans"]:
            dims = {d["key"]: d for d in plan["dimensions"]}
            self.assertEqual(set(split_dimensions(plan["prompt"])), set(DEITY_DIMENSIONS))
            self.assertEqual(len({dims[key]["recordId"] for key in deity_mix.CONNECTED}), 1)
            self.assertEqual(dims["element"]["text"], donors[dims["apparition"]["recordId"]]["element"])
        plan = result["plans"][0]
        entry = {key: plan[key] for key in ("versionId", "prompt", "title", "lineageToken")}
        saved = self.db.intake_mix(result["groupId"], [entry], source_kind="unified")
        self.assertEqual(self.db.get_prompt(saved["items"][0]["promptId"])["prompt"], plan["prompt"])
        self.assertEqual(self.db.fragment_sources(), [])

    def test_missing_attribute_in_source_images(self):
        for asset in self.db.list_assets()["items"]:
            lines = asset["prompt"].splitlines()
            self.db.update_asset(asset["id"], prompt="\n".join(line for line in lines if not line.startswith("神祇属性：")))
        with self.assertRaises(GenerationError):
            self.preview()

    def test_polish_locks_relic_effect_and_apparition(self):
        result = self.preview()
        data = {"plan": result["plans"][0], "groupId": result["groupId"]}
        response = {"items": [{"index": 0, "changes": {"apparition": "石像"}, "summary": "改动"}]}
        with patch("server.mix_polish._model_response", return_value=(response, {"model": "test"})):
            with self.assertRaisesRegex(GenerationError, "锁定"):
                unified_mix.refine(self.db, data)
        response["items"][0]["changes"] = {"shot": "低机位，前景清晰"}
        with patch("server.mix_polish._model_response", return_value=(response, {"model": "test"})):
            reviewed = unified_mix.refine(self.db, data)
        self.assertEqual(split_dimensions(reviewed["prompt"])["shot"], "低机位，前景清晰")
        unified_mix.validate_refinement(self.db, {**data, "plan": reviewed})
