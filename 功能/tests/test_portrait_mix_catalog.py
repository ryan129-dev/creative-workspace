"""Exercise portrait projection through the independent mix page's HTTP contract."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import app, fragment_store, text_models, unified_mix
from server.db import StudioDB
from test_api_and_jobs import FakeHandlerMixin, TINY_PNG


class PortraitMixCatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = StudioDB(root / "studio.db", root / "assets", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))
        self.prompt = "## 构图：中景\n## 手势：抬起右手\n## 站姿：靠墙而立\n## 潮汐周期：八小时"
        asset = self.db.save_bundle_asset(title="站姿", image_bytes=TINY_PNG, prompt=self.prompt)
        self.key = "asset:" + asset["id"]
        self.local = {"mode": "text2img", "id": "local:example", "title": "原稿",
                      "parts": {"构图": "中景", "d/手势": "抬起右手", "站姿": "靠墙而立",
                                "潮汐周期": "八小时", "光线": "", "表情": None}}

    def request(self, method, path, body=None, expected=200):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, method, path, body)
        data = json.loads(raw)
        self.assertEqual(status, expected, data)
        return data

    def catalog(self):
        return self.request("GET", "/api/mix/catalog?profile=portrait")

    def preview(self, **extra):
        records = {row["id"]: row["revision"] for row in self.catalog()["items"]}
        return self.request("POST", "/api/mix/preview", {
            "profile": "portrait", "axes": ["composition", "pose"], "records": records, **extra})

    def test_sources_import_owner_and_standard_order(self):
        self.db.save_bundle_asset(title="潮汐图表", image_bytes=TINY_PNG, prompt="## 潮汐周期：一天")
        catalog = self.catalog()
        self.assertEqual(list(catalog["dimensions"].items()), list(unified_mix.DIMENSIONS.items()))
        self.assertEqual([row["id"] for row in catalog["items"]], [self.key])
        expected = catalog["items"][0]["parts"]
        self.assertEqual(set(expected), {"pose", "composition"})
        self.assertIn("抬起右手", expected["pose"])
        self.assertIn("靠墙而立", expected["pose"])
        self.assertEqual(expected["composition"], "中景")
        imported = self.request("POST", "/api/mix/local-catalog", {"profile": "portrait", "items": [
            self.local, {**self.local, "requiresReference": True}, {**self.local, "parts": {"潮汐周期": "一天"}}]})
        self.assertEqual(imported["items"], [{**self.local, "parts": expected}])
        result = self.preview(local=[self.local], owners={"pose": self.local["id"], "composition": self.key})
        plan = result["plans"][0]
        self.assertEqual([d["key"] for d in plan["dimensions"]], ["pose", "composition"])
        self.assertEqual([d["recordId"] for d in plan["dimensions"]], [result["aliases"][self.local["id"]], self.key])
        self.assertNotIn("八小时", plan["prompt"])
        self.assertEqual(self.db.list_prompts()["total"], 0)
        for axes in (["d/手势"], ["camera"], []):
            self.request("POST", "/api/mix/preview", {"profile": "portrait", "axes": axes,
                         "records": {self.key: catalog["items"][0]["revision"]}}, expected=400)

    def test_pinned_pose_and_original_composition_are_saved_verbatim(self):
        material = text_models.save(self.db, {"kind": "pose", "prompt": "姿态：安坐\n表情：微笑"})
        result = self.preview(textPoseId=material["id"], owners={"pose": self.key})
        plan = result["plans"][0]
        self.assertEqual([(d["key"], d["sourceId"]) for d in plan["dimensions"]],
                         [("pose", material["id"]), ("composition", self.key)])
        self.assertNotIn("表情", plan["prompt"])
        self.assertNotIn("creativeAxes", plan)
        self.assertNotIn("corpus", plan)
        self.assertEqual([d["text"] for d in plan["dimensions"]], ["安坐", "中景"])
        row = {k: plan[k] for k in ("versionId", "title", "prompt", "lineageToken")}
        data = {"groupId": result["groupId"], "sourceKind": "unified", "items": [row]}
        saved = self.request("POST", "/api/portrait-remix/intake", data)
        self.assertEqual(saved, self.request("POST", "/api/portrait-remix/intake", data))
        self.assertEqual(self.db.get_prompt(saved["items"][0]["promptId"])["prompt"], plan["prompt"])
        self.assertEqual(self.db.list_prompts()["total"], 1)

    def test_non_portrait_review_remains_available_for_signed_custom_dimensions(self):
        data = self.request("POST", "/api/mix/preview", {
            "profile": "dynamic", "axes": ["d/图案"], "records": {},
            "local": [{"id": "local:cloth", "mode": "text2img", "parts": {"d/图案": "蓝色条纹"}}]})
        reply = {"items": [{"index": 0, "summary": "条纹", "changes": {"d/图案": "蓝色细条纹"}}]}
        with patch("server.mix_polish._model_response", return_value=(reply, {})):
            new = self.request("POST", "/api/mix/refine", {"groupId": data["groupId"], "plan": data["plans"][0]})
        self.assertEqual(new["dimensions"][0]["text"], "蓝色细条纹")

    def test_switching_outfit_source_only_swaps_its_original_text(self):
        base = {k: label + "原文" for k, label in unified_mix.DIMENSIONS.items()}
        base["outfit"] = "钴蓝色短外套，单排银扣。"
        other = "灰白色格纹背心，搭配百褶长裙。"
        local = [{**self.local, "id": "local:base", "parts": base},
                 {**self.local, "id": "local:same", "parts": {"outfit": base["outfit"]}},
                 {**self.local, "id": "local:other", "parts": {"outfit": other}}]
        material = text_models.save(self.db, {"kind": "pose", "prompt": "姿态：安坐\n表情：微笑"})
        options = {"axes": list(base), "local": local, "textPoseId": material["id"]}
        owners = dict.fromkeys(base.keys() - {"pose", "expression", "outfit"}, "local:base")
        with patch("server.generator.call_local_chatgpt") as model:
            first = self.preview(**options, owners={**owners, "outfit": "local:base"})["plans"][0]
            current = next(d["fragmentId"] for d in first["dimensions"] if d["key"] == "outfit")
            result = self.preview(**options, owners=owners, excludeOutfit=current,
                                  fixedRevision=first["fixedRevision"])
            plan = result["plans"][0]
            self.assertEqual(plan["fixedRevision"], first["fixedRevision"])
            self.assertEqual(len(result["choices"]["outfit"]), 2)
            self.assertNotIn("creativeAxes", plan)
            self.assertNotIn("corpus", plan)
            self.assertEqual(plan["prompt"], first["prompt"].replace(base["outfit"], other))
            for original, selected in zip(first["dimensions"], plan["dimensions"], strict=True):
                if original["key"] == "outfit":
                    self.assertEqual(selected["recordId"], result["aliases"]["local:other"])
                    self.assertEqual(selected["text"], other)
                else:
                    self.assertEqual(selected, original)
                self.assertEqual(selected["sourceText"], selected["text"])
            self.assertEqual(self.db.list_prompts()["total"], 0)
            row = {k: plan[k] for k in ("versionId", "title", "prompt", "lineageToken")}
            saved = self.request("POST", "/api/portrait-remix/intake", {
                "groupId": result["groupId"], "sourceKind": "unified", "items": [row]})
            self.assertEqual(self.db.get_prompt(saved["items"][0]["promptId"])["prompt"], plan["prompt"])
            model.assert_not_called()
        self.assertEqual(self.db.list_jobs(), [])

    def test_pinned_swap_rejects_missing_revision_and_concurrent_text_edit(self):
        with patch("server.generator.call_local_chatgpt", side_effect=AssertionError("unexpected model")):
            pose = text_models.save(self.db, {"kind": "pose", "prompt": "姿态：安坐\n表情：微笑"})
            options = {"profile": "portrait", "axes": ["pose", "outfit"], "records": {}, "textPoseId": pose["id"],
                       "local": [{**self.local, "id": "local:" + name, "parts": {"服装": name}}
                                 for name in ("蓝衣", "白衣")]}
            first = self.request("POST", "/api/mix/preview", options)["plans"][0]
            swap = {**options, "owners": {"pose": pose["id"]}, "excludeOutfit": first["dimensions"][1]["fragmentId"]}
            self.request("POST", "/api/mix/preview", swap, expected=409)
            swap["fixedRevision"] = first["fixedRevision"]
            unchanged = self.request("POST", "/api/mix/preview", swap)["plans"][0]
            self.assertEqual(unchanged["dimensions"][0], first["dimensions"][0])
            text_models.manage(self.db, {"id": pose["id"], "kind": "pose", "previousBody": pose["identity"],
                                         "previousTitle": pose["title"], "title": pose["title"],
                                         "prompt": "姿态：站立\n表情：微笑"})
            self.request("POST", "/api/mix/preview", swap, expected=409)
            fresh = self.request("POST", "/api/mix/preview", options)["plans"][0]
            self.assertEqual(fresh["dimensions"][0]["text"], "站立")
            self.assertNotEqual(first["fixedRevision"], fresh["fixedRevision"])
            self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_intake_replay_preserves_receipt_but_group_resolves_current_queue(self):
        preview = self.preview()
        row = {k: preview["plans"][0][k] for k in ("versionId", "title", "prompt", "lineageToken")}
        payload = {"groupId": preview["groupId"], "sourceKind": "unified", "items": [row]}
        route = "/api/portrait-remix/intake"
        detail = "/api/mix/groups?id=" + preview["groupId"]
        receipt = self.request("POST", route, payload)
        saved = self.request("GET", detail)["items"][0]
        self.assertEqual(saved["versionId"], row["versionId"])
        self.assertEqual(saved["currentPromptId"], receipt["items"][0]["promptId"])
        self.assertEqual(saved["status"], "pending")
        self.db.delete_prompt(saved["currentPromptId"])
        self.assertEqual(self.request("POST", route, payload), receipt)
        removed = self.request("GET", detail)["items"][0]
        self.assertEqual(removed["status"], "removed")
        self.assertIsNone(removed["currentPromptId"])
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_filtered_catalog_only_decodes_selected_records(self):
        job = self.db.create_job(mode="text2img", title="历史", prompt="## 姿态：站立",
                                 params={"sentinel": "history"})
        self.db.update_job(job["id"], status="completed")
        with self.db._connect() as conn:
            conn.execute("UPDATE assets SET params_json=?", (json.dumps({"sentinel": "asset"}),))
        rows = {r["id"]: r for r in self.catalog()["items"]}
        history = "history:" + job["id"]
        # Unselected metadata must not be read or decoded during a preview.
        for key, skip in ((history, "asset"), (self.key, "history")):
            with patch("server.unified_mix.json.loads", wraps=json.loads) as loads:
                self.assertEqual(unified_mix.catalog(self.db, "portrait", record_ids={key}), [rows[key]])
                self.assertFalse(any(skip in c.args[0] for c in loads.call_args_list))
        self.assertEqual(unified_mix.catalog(self.db, "portrait", record_ids={}), [])

    def test_completed_mix_links_the_image_instead_of_a_consumed_prompt(self):
        preview = self.preview()
        row = {k: preview["plans"][0][k] for k in ("versionId", "title", "prompt", "lineageToken")}
        payload = {"groupId": preview["groupId"], "sourceKind": "unified", "items": [row]}
        receipt = self.request("POST", "/api/portrait-remix/intake", payload)
        job = self.db.create_job(mode="text2img", title=row["title"], prompt=row["prompt"],
                                 params={"libraryPromptId": receipt["items"][0]["promptId"]})
        asset = self.db.save_bundle_asset(title=row["title"], prompt=row["prompt"], image_bytes=TINY_PNG)
        self.db.update_job(job["id"], status="completed", asset_id=asset["id"])
        self.assertEqual(self.request("POST", "/api/portrait-remix/intake", payload), receipt)
        current = self.request("GET", "/api/mix/groups?id=" + preview["groupId"])["items"][0]
        self.assertIsNone(current["currentPromptId"])
        self.assertEqual((current["status"], current["assetId"]), ("completed", asset["id"]))

    def test_swap_requires_fixed_context_an_existing_outfit_and_a_distinct_alternative(self):
        local = {**self.local, "parts": {"服装": "白衬衫", "场景": "广场"}}
        opts = {"profile": "portrait", "axes": ["outfit", "scene"], "records": {}, "local": [local],
                "owners": {"scene": local["id"]}, "excludeOutfit": fragment_store.fragment_id("outfit", "白衬衫")}
        for changes, code in (({}, 409), ({"excludeOutfit": "f" * 64}, 409),
                              ({"owners": {}}, 400), ({"axes": ["scene"]}, 400)):
            with self.subTest(changes=changes):
                self.request("POST", "/api/mix/preview", {**opts, **changes}, expected=code)
        self.assertEqual(self.db.list_jobs(), [])
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_outfit_only_preview_cannot_be_rewritten_before_signed_intake(self):
        local = {**self.local, "parts": {"相机参数": "50mm", "服装": "白衬衫"}}
        result = self.preview(axes=["outfit"], local=[local])
        plan = result["plans"][0]
        self.assertEqual([d["text"] for d in plan["dimensions"]], ["白衬衫"])
        row = {k: plan[k] for k in ("versionId", "title", "prompt", "lineageToken")}
        row["prompt"] = row["prompt"].replace("白衬衫", "短夹克")
        self.request("POST", "/api/portrait-remix/intake",
                     {"groupId": result["groupId"], "sourceKind": "unified", "items": [row]}, expected=400)
        self.assertEqual(self.db.list_prompts()["total"], 0)

    def test_disabled_old_axis_stays_blocked_after_projection_and_before_intake(self):
        result = self.preview(axes=["pose"])
        plan = result["plans"][0]
        fid = fragment_store.fragment_id("d/手势", "抬起右手")
        self.assertIn(fid, plan["dimensions"][0]["originalFragmentIds"])
        with self.db._connect() as conn:
            fragment_store.disable_fragment(conn, fid)
        remaining = self.catalog()["items"][0]["parts"]["pose"]
        self.assertIn("靠墙而立", remaining)
        self.assertNotIn("抬起右手", remaining)
        local = self.request("POST", "/api/mix/local-catalog", {"profile": "portrait", "items": [self.local]})
        self.assertEqual(local["items"][0]["parts"]["pose"], remaining)
        row = {k: plan[k] for k in ("versionId", "title", "prompt", "lineageToken")}
        self.request("POST", "/api/portrait-remix/intake",
                     {"groupId": result["groupId"], "sourceKind": "unified", "items": [row]}, expected=409)
        one = self.preview(axes=["pose"], local=[self.local], owners={"pose": self.local["id"]})
        self.assertEqual(one["plans"][0]["dimensions"][0]["text"], remaining)

    def test_old_rejected_combination_is_blocked_only_as_a_whole(self):
        old = "## 手势：张开左手\n## 取景：全身"
        asset = self.db.save_bundle_asset(title="原词", image_bytes=TINY_PNG, prompt=old)
        key = "asset:" + asset["id"]
        records = {r["id"]: r["revision"] for r in self.catalog()["items"] if r["id"] == key}
        options = {"profile": "portrait", "records": records, "axes": ["pose", "composition"]}
        open_plan = self.request("POST", "/api/mix/preview", options)
        job = self.db.create_job(mode="text2img", title="拒绝记录", prompt=old)
        self.db.update_job(job["id"], status="failed", params={"errorCode": "CONTENT_REJECTED"}, error="服务拒绝")
        self.request("POST", "/api/mix/preview", options, expected=409)
        row = {k: open_plan["plans"][0][k] for k in ("versionId", "title", "prompt", "lineageToken")}
        saved = self.request("POST", "/api/portrait-remix/intake", {
            "groupId": open_plan["groupId"], "sourceKind": "unified", "items": [row]})
        self.assertEqual(saved["omittedVersionIds"], [row["versionId"]])
        subset = self.request("POST", "/api/mix/preview", {**options, "axes": ["pose"]})
        self.assertEqual([d["key"] for d in subset["plans"][0]["dimensions"]], ["pose"])
