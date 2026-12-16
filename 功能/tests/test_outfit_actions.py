"""HTTP and image-bridge regression checks for outfit extraction and try-on."""

import base64
import json
import struct
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

from test_api_and_jobs import FakeHandlerMixin
from server import app, generator
from server.image_prompt_cleanup import clean_image_prompt
from server.db import StudioDB


MODEL_TITLE = "Sofa Fashion Portrait · 882"


def solid_png(rgb):
    """Make a valid one-pixel RGB PNG, distinct for each reference and result."""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\0" + rgb)) + chunk(b"IEND", b"")


def data_url(raw):
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


PORTRAIT = solid_png(b"\xff\x00\x00")
GARMENT = solid_png(b"\x00\xff\x00")
MODEL = solid_png(b"\x00\x00\xff")
TRY_ON = solid_png(b"\xff\xff\x00")


class TestOutfitActions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "资产/工作台生成", workspace_root=root)
        self.handler = app.make_handler(app.StudioContext(self.db, root))
        self.portrait = self.db.save_bundle_asset(title="人像", prompt="原有正文", image_bytes=PORTRAIT)
        patch = mock.patch.object(generator, "call_local_chatgpt")
        self.bridge = patch.start()
        self.addCleanup(patch.stop)

    def request(self, method, url, body=None):
        status, raw, _ = FakeHandlerMixin.invoke(self.handler, method, url, body)
        return status, json.loads(raw)

    def submit(self, asset, action):
        return self.request("POST", f"/api/assets/{asset['id']}/outfit", {"action": action})

    def wait_job(self, submitted):
        self.assertEqual(submitted[0], 202, submitted[1])
        job_id = submitted[1]["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.db.get_job(job_id)
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(.01)
        self.fail(f"job {job_id} did not finish")

    def assert_result(self, job, source, action, ref_ids, group, image):
        self.assertEqual((job["status"], job["mode"]), ("completed", "img2img"), job["error"])
        params = job["params"]
        self.assertEqual((params["outfitAction"], params["sourceAssetId"]), (action, source["id"]))
        refs = [{"kind": "asset", "assetId": ref} for ref in ref_ids]
        self.assertEqual(params["referencesMeta"], refs)
        output = self.db.get_asset(job["assetId"])
        self.assertEqual(output["sourceGroup"], group)
        self.assertEqual(output["params"]["references"], refs)
        self.assertEqual(output["params"]["jobId"], job["id"])
        self.assertEqual(output["prompt"], clean_image_prompt(job["prompt"]))
        self.assertEqual(self.db.resolve_path(output["imagePath"]).read_bytes(), image)
        self.assertEqual(self.db.resolve_path(output["promptPath"]).read_text(), clean_image_prompt(job["prompt"]))
        self.assertEqual(json.loads(self.db.resolve_path(output["metaPath"]).read_text())["params"], output["params"])
        return output

    def test_extract_then_try_on_and_rerun_with_original_references(self):
        self.bridge.side_effect = [
            {"image": data_url(GARMENT), "model": "unit-test-image"},
            {"image": data_url(TRY_ON), "model": "unit-test-image"},
            {"image": data_url(TRY_ON), "model": "gpt-image-2"},
            {"image": data_url(GARMENT), "model": "gpt-image-2"},
        ]
        status, detail = self.request("GET", f"/api/assets/{self.portrait['id']}")
        self.assertEqual((status, detail["outfitAction"]), (200, "extract"))
        extract = self.wait_job(self.submit(self.portrait, "extract"))
        garment = self.assert_result(extract, self.portrait, "extract", [self.portrait["id"]], "服装提取", GARMENT)
        self.assertIn("无模特服装", garment["tags"])
        status, garment_detail = self.request("GET", f"/api/assets/{garment['id']}")
        self.assertEqual((status, garment_detail["outfitAction"], garment_detail["tryOnModelTitle"]),
                         (200, "try-on", MODEL_TITLE))

        try_on = self.wait_job(self.submit(garment, "try-on"))
        refs = [garment["id"]]
        result = self.assert_result(try_on, garment, "try-on", refs, "模特试穿", TRY_ON)
        self.assertEqual(len(self.db.list_jobs()), 2)
        self.assertEqual(self.db.list_assets()["total"], 3)  # portrait, garment, finished sheet
        self.assertEqual(self.bridge.call_count, 2)  # one extraction and one try-on
        self.assertEqual(result["params"]["modelPromptSource"], MODEL_TITLE)
        self.assertEqual(result["params"]["outfitLayout"], "three-view")
        self.assertNotIn("modelAssetId", result["params"])
        for trait in ("超白冷调瓷肌", "流畅V型鹅蛋脸", "狭长微醺的狐狸眼", "裸粉色的水润唇", "空气刘海", "髋部宽圆", "170 cm"):
            self.assertIn(trait, try_on["prompt"])
        self.assertIn("唯一参考图", try_on["prompt"])
        preset = next(p for p in app.load_style_presets() if p["id"] == "three-view")
        self.assertEqual(try_on["prompt"], generator.OUTFIT_MODEL_PROMPT + "\n\n" + generator.asset_style_prompt(preset))
        for detail in ("胸上近景贴底", "双肩和上臂外轮廓完整入画", "肩臂可跨区",
                       "三人脚底共用地线", "腰线、衣摆对齐", "从头到鞋完整"):
            self.assertIn(detail, try_on["prompt"])
        self.assertEqual(try_on["params"]["size"], preset["size"])
        for old_direction in ("固定 2:3 竖幅", "人物位于画面水平中央", "头部略低并轻轻侧偏", "神情沉静", "身体稍向后靠", "双手放在身后"):
            self.assertNotIn(old_direction, try_on["prompt"])
        for excluded in ("黑色细长矩形眼镜", "50 mm", "嘴唇轻轻嘟起", "白色的雪纺吊带短裙", "布艺沙发"):
            self.assertNotIn(excluded, try_on["prompt"])
        self.assertIn("模特试穿", result["tags"])
        self.assertIn("三视图", result["tags"])
        self.assertNotIn("人像写真", result["tags"])
        self.assertNotIn("无模特服装", result["tags"])
        status, sheets = self.request("GET", "/api/assets?category=三视图")
        self.assertEqual((status, [item["id"] for item in sheets["items"]]), (200, [result["id"]]))
        self.assertEqual(self.request("GET", f"/api/assets/{result['id']}")[1]["outfitAction"], "extract")

        for original, source, action, ref_ids, group, image in (
            (try_on, garment, "try-on", refs, "模特试穿", TRY_ON),
            (extract, self.portrait, "extract", [self.portrait["id"]], "服装提取", GARMENT),
        ):
            again = self.wait_job(self.request("POST", f"/api/jobs/{original['id']}/regenerate",
                                               {"model": "gpt-image-2"}))
            asset = self.assert_result(again, source, action, ref_ids, group, image)
            self.assertEqual(again["params"]["sourceJobId"], original["id"])
            self.assertEqual(again["params"]["requestedModel"], "gpt-image-2")
            self.assertEqual(again["prompt"], original["prompt"])
            self.assertEqual(asset["tags"], self.db.get_asset(original["assetId"])["tags"])
            if action == "try-on":
                self.assertEqual(again["params"]["modelPromptSource"], MODEL_TITLE)
                self.assertEqual(again["params"]["outfitLayout"], "three-view")

        payloads = [call.args[0] for call in self.bridge.call_args_list]
        for payload in payloads:
            self.assertTrue(payload["prompt"].endswith(generator.BUILTIN_IMAGE_RULE))
            self.assertEqual(payload["prompt"].count(generator.BUILTIN_IMAGE_RULE), 1)
        self.assertEqual([p["action"] for p in payloads], ["generate"] * 4)
        self.assertEqual([p["size"] for p in payloads], ["1024x1536", "1024x1024", "1024x1024", "1024x1536"])
        self.assertEqual([p["references"] for p in payloads], [
            [data_url(PORTRAIT)], [data_url(GARMENT)],
            [data_url(GARMENT)], [data_url(PORTRAIT)],
        ])
        self.assertEqual([p["modelPolicy"]["primary"] for p in payloads[-2:]], ["gpt-image-2"] * 2)
        self.assertEqual(self.db.resolve_path(self.portrait["imagePath"]).read_bytes(), PORTRAIT)

    def test_liked_models_do_not_change_new_try_on_identity_or_add_a_reference(self):
        liked = self.db.save_bundle_asset(title="银灰短卷发人像", prompt="成年女性，银灰短卷发，深棕眼睛。",
                                          liked=True, tags=["人像写真"], image_bytes=MODEL)
        garment = self.db.save_bundle_asset(title="外套", prompt="", tags=["无模特服装"], image_bytes=GARMENT)
        self.bridge.return_value = {"image": data_url(TRY_ON), "model": "unit-test-image"}
        job = self.wait_job(self.submit(garment, "try-on"))
        self.assertEqual(job["status"], "completed", job["error"])
        self.assertEqual(job["params"]["modelPromptSource"], MODEL_TITLE)
        self.assertNotIn("modelLikedAssetId", job["params"])
        self.assertNotIn("pendingModelPrompt", job["params"])
        self.assertIn("狭长微醺的狐狸眼", job["prompt"])
        self.assertNotIn(liked["prompt"], job["prompt"])
        self.bridge.assert_called_once()
        payload = self.bridge.call_args.args[0]
        self.assertEqual((payload["action"], payload["prompt"], payload["references"]),
                         ("generate", job["prompt"], [data_url(GARMENT)]))

    def test_completed_portrait_try_on_reruns_with_its_original_format_and_category(self):
        garment = self.db.save_bundle_asset(title="衬衣", prompt="", tags=["无模特服装"], image_bytes=GARMENT)
        original = self.db.create_job(
            mode="img2img", title="衬衣 · 模特试穿", status="completed", prompt="旧版竖幅单人试穿",
            params={"outfitAction": "try-on", "sourceAssetId": garment["id"], "modelPromptSource": "镜前时装 · True JPEG No.047",
                    "size": "1024x1536", "referencesMeta": [{"kind": "asset", "assetId": garment["id"]}]},
        )
        self.bridge.return_value = {"image": data_url(TRY_ON), "model": "gpt-image-2"}
        again = self.wait_job(self.request("POST", f"/api/jobs/{original['id']}/regenerate", {"model": "gpt-image-2"}))
        output = self.assert_result(again, garment, "try-on", [garment["id"]], "模特试穿", TRY_ON)
        self.assertEqual(again["params"]["modelPromptSource"], original["params"]["modelPromptSource"])
        self.assertNotIn("outfitLayout", again["params"])
        self.assertIn("人像写真", output["tags"])
        self.assertNotIn("三视图", output["tags"])
        self.bridge.assert_called_once()
        payload = self.bridge.call_args.args[0]
        self.assertEqual((payload["prompt"], payload["size"], payload["references"]),
                         (clean_image_prompt(original["prompt"]), "1024x1536", [data_url(GARMENT)]))

    def test_legacy_try_on_rerun_uses_frozen_liked_identity_or_pending_source_snapshot(self):
        garment = self.db.save_bundle_asset(title="外套", prompt="", tags=["无模特服装"], image_bytes=GARMENT)
        identity = "成年女性，银灰短卷发，深棕眼睛和浅雀斑。"
        snapshot = identity + "她穿橘色斗篷，双手交叉抱肩，闭眼大笑。"
        base = "旧任务保存的服装试穿要求。"
        for pending in (False, True):
            with self.subTest(pending=pending):
                params = {"outfitAction": "try-on", "sourceAssetId": garment["id"],
                          "modelLikedAssetId": "old-like", "modelPromptAssetId": "old-source",
                          "modelPromptSource": "旧银发人像", "size": "1024x1536",
                          "referencesMeta": [{"kind": "asset", "assetId": garment["id"]}]}
                if pending:
                    params["pendingModelPrompt"] = snapshot
                    prompt = base
                else:
                    params["modelIdentity"] = identity
                    prompt = identity + "\n\n" + base
                original = self.db.create_job(mode="img2img", title="旧试穿", status="failed", prompt=prompt, params=params)
                self.bridge.reset_mock()
                responses = [{"image": data_url(TRY_ON), "model": "gpt-image-2"}]
                if pending:
                    responses.insert(0, {"text": json.dumps({"identity": identity}), "model": "unit-test-text"})
                self.bridge.side_effect = responses
                again = self.wait_job(self.request("POST", f"/api/jobs/{original['id']}/regenerate", {"model": "gpt-image-2"}))
                self.assertEqual(again["status"], "completed", again["error"])
                self.assertEqual(again["params"]["modelIdentity"], identity)
                for key in ("modelPromptSource", "modelPromptAssetId", "modelLikedAssetId"):
                    self.assertEqual(again["params"][key], params[key])
                payloads = [call.args[0] for call in self.bridge.call_args_list]
                self.assertEqual([p["action"] for p in payloads], ["text", "generate"] if pending else ["generate"])
                if pending:
                    self.assertIn(snapshot, payloads[0]["prompt"])
                    self.assertFalse(payloads[0].get("references"))
                    self.assertNotIn("pendingModelPrompt", again["params"])
                    self.assertIn(identity, again["prompt"])
                    self.assertIn(base, again["prompt"])
                else:
                    self.assertEqual(again["prompt"], original["prompt"])
                self.assertEqual(payloads[-1]["prompt"], clean_image_prompt(again["prompt"]))
                self.assertEqual(payloads[-1]["references"], [data_url(GARMENT)])

    def test_three_view_reference_try_on_without_favoriting_and_frozen_rerun(self):
        garment = self.db.save_bundle_asset(title="外套", prompt="", tags=["无模特服装"], image_bytes=GARMENT)
        model = self.db.save_bundle_asset(title="短发模特", prompt="", tags=["人像写真"], image_bytes=MODEL)
        route = f"/api/assets/{garment['id']}/outfit"
        body = {"action": "try-on", "modelAssetId": model["id"]}
        self.assertEqual(self.request("POST", route, body)[0], 409)
        selection = {"action": "add_tag", "assetIds": [model["id"]], "tag": "三视图"}
        self.assertEqual(self.request("POST", "/api/assets/selection", selection)[0], 200)
        category = self.request("GET", "/api/assets?category=三视图")[1]
        self.assertEqual([x["id"] for x in category["items"]], [model["id"]])
        self.assertEqual(category["categoryCounts"]["人像写真"], 1)
        self.assertFalse(category["items"][0]["starred"])
        self.bridge.return_value = {"model": "test", "image": data_url(TRY_ON)}
        job = self.wait_job(self.request("POST", route, body))
        self.assertEqual(job["status"], "completed", job["error"])
        self.assertEqual(job["params"]["modelAssetId"], model["id"])
        self.assertEqual(job["params"]["modelPromptSource"], model["title"])
        self.assertEqual(job["params"]["baseAssetId"], garment["id"])
        self.assertEqual(self.bridge.call_args.args[0]["references"], [data_url(GARMENT), data_url(MODEL)])
        layout = next(p for p in app.load_style_presets() if p["id"] == "three-view")
        self.assertIn(layout["viewLayout"], job["prompt"])
        self.assertNotIn("170 cm", job["prompt"])
        self.assertNotIn("九头身", job["prompt"])
        self.assertIn("图二提供试穿模特", job["prompt"])
        selection["action"] = "remove_tag"
        self.assertEqual(self.request("POST", "/api/assets/selection", selection)[0], 200)
        self.assertEqual(self.request("POST", route, body)[0], 409)
        self.db.resolve_path(model["imagePath"]).unlink()
        self.db.resolve_path(garment["imagePath"]).unlink()
        rerun = self.wait_job(self.request("POST", f"/api/jobs/{job['id']}/regenerate", {"model": "gpt-image-2"}))
        self.assertEqual(rerun["status"], "completed", rerun["error"])
        self.assertEqual(rerun["params"]["referencesMeta"], job["params"]["referencesMeta"])
        self.assertEqual(self.bridge.call_args.args[0]["references"], [data_url(GARMENT), data_url(MODEL)])

    def test_text_model_collection_prompt_mix_and_try_on(self):
        from server import unified_mix
        from server.portrait_dimensions import DIMENSIONS
        missing = {"prompt":"  "}
        self.assertEqual(self.request("POST", "/api/text-models", missing)[0], 422)
        self.bridge.assert_not_called()
        self.bridge.return_value = {"model":"test", "text":'{"quotes":[]}'}
        self.assertEqual(self.request("POST", "/api/text-models", {"prompt":"场景：只有一张桌子"})[0], 422)
        self.assertEqual(self.request("GET", "/api/text-models")[1]["items"], [])
        identity = "人物：短黑发，方脸。\n\n身材：肩宽。"
        self.bridge.return_value = {"model":"test", "text":json.dumps({"quotes":[{"axis":"person","quote":"短黑发，方脸。"},{"axis":"body","quote":"肩宽。"}]})}
        source = {"prompt":"人物：短黑发，方脸。\n身材：肩宽。\n场景：走廊。", "title":"短发模特"}
        code, model = self.request("POST", "/api/text-models", source)
        self.assertEqual(code, 200, model)
        self.assertEqual(source["prompt"], self.bridge.call_args.args[0]["prompt"])
        self.assertEqual(model["identity"], identity)
        self.assertEqual(self.request("POST", "/api/text-models", source)[1]["id"], model["id"])
        self.assertEqual(self.bridge.call_count, 2)
        other = "人物：金发。\n场景：海边。\n服装：黑色长裙。"
        _, composed = self.request("POST","/api/text-models/compose",{"id":model["id"],"prompt":other})
        self.assertIn("海边", composed["prompt"])
        self.assertIn(identity, composed["prompt"])
        self.assertNotIn("金发", composed["prompt"])
        full = "\n".join(label+"：示例"+label for label in DIMENSIONS.values())
        self.db.save_bundle_asset(title="十维",prompt=full,image_bytes=MODEL,mode="text2img")
        donor = next(r for r in unified_mix.catalog(self.db) if r["title"]=="十维")
        data = unified_mix.preview(self.db,{"textModelId":model["id"],"records":{donor["id"]:donor["revision"]}})
        plan = data["plans"][0]
        for d in plan["dimensions"]:
            self.assertEqual(d["sourceId"],model["id"] if d["key"] in ("person","body") else donor["id"])
        self.assertIn(identity,plan["prompt"])
        unified_mix.validate_refinement(self.db,{"groupId":data["groupId"],"plan":plan})
        self.bridge.return_value = {"model":"test","image":data_url(TRY_ON)}
        garment = self.db.save_bundle_asset(title="外套", prompt="",tags=["无模特服装"],image_bytes=GARMENT)
        job = self.wait_job(self.request("POST",f"/api/assets/{garment['id']}/outfit",
                                         {"action":"try-on","modelAssetId":model["id"]}))
        self.assertEqual(job["status"],"completed",job["error"])
        self.assertEqual(job["params"]["modelReferenceMode"],"text")
        call = self.bridge.call_args.args[0]
        self.assertEqual(call["references"],[data_url(GARMENT)])
        self.assertIn(identity,call["prompt"])
        self.assertNotIn("图二",call["prompt"])

    def test_verbatim_favorites_status_is_per_prompt_and_kind(self):
        original = "眼神：含笑。\n门后是  warm grey 墙面。\n动作：回身。"
        source = {"prompt":original,"kind":"scene"}
        def saved(raw=original):
            return self.request("POST","/api/text-models/status",{"prompt":raw})[1]["saved"]
        self.assertEqual(saved(),[])
        for changed in ("暖灰墙面","门后是 warm grey 墙面。"):
            self.bridge.return_value = {"text":json.dumps({"quotes":[{"axis":"scene","quote":changed}]})}
            self.assertEqual(self.request("POST","/api/text-models",source)[0],422)
            self.assertEqual(saved(),[])
        quote = "门后是  warm grey 墙面。"
        self.bridge.return_value = {"text":json.dumps({"quotes":[{"axis":"scene","quote":quote}]})}
        code,scene = self.request("POST","/api/text-models",source)
        self.assertEqual(code,200)
        self.assertEqual(scene["identity"],"场景："+quote)
        self.assertEqual(saved(),["scene"])
        self.assertEqual(saved(original+" 其他文字"),[])
        self.assertEqual(self.request("POST","/api/text-models",source)[1]["id"],scene["id"])
        self.assertEqual(self.bridge.call_count,3)
        self.bridge.return_value = {"text":json.dumps({"quotes":[{"axis":"expression","quote":"含笑。"},{"axis":"pose","quote":"回身。"}]})}
        pose=self.request("POST","/api/text-models",dict(source,kind="pose"))[1]
        self.assertEqual(pose["identity"],"姿态：回身。\n\n表情：含笑。")
        combined=self.request("POST","/api/text-models/compose",{"id":pose["id"],"kind":"pose","prompt":"场景：石墙。"})[1]["prompt"]
        self.assertIn("姿态：回身。",combined)
        self.assertIn("表情：含笑。",combined)
        self.assertEqual(saved(),["scene","pose"])
        self.assertEqual(self.request("POST","/api/text-models/remove",{"kind":"scene","id":scene["id"],
            "previousTitle":scene["title"],"previousBody":scene["identity"]})[0],200)
        self.assertEqual(saved(),["pose"])

    def test_identical_prompt_assets_toggle_each_kind_independently(self):
        from server import text_models
        prompt = "黑发，站在白墙旁，回头。"
        a = self.db.save_bundle_asset(title="资产甲", prompt=prompt, image_bytes=MODEL)
        b = self.db.save_bundle_asset(title="资产乙", prompt=prompt, image_bytes=GARMENT)
        def action(asset, path, kind="model"):
            return self.request("POST","/api/text-models"+path,
                                {"sourceKey":"asset:"+asset["id"],"prompt":prompt,"title":asset["title"],"kind":kind})
        def marks(asset):
            return set(action(asset,"/status")[1]["saved"])
        def render(payload, **_):
            instructions=payload["instructions"]
            axis, quote=("scene","白墙旁") if "使用 scene" in instructions else ("pose","回头") if "身体动作" in instructions else ("person","黑发")
            return {"text":json.dumps({"quotes":[{"axis":axis,"quote":quote}]})}
        self.bridge.side_effect=render
        for kind in ("model","scene","pose"):
            self.assertEqual(action(a,"",kind)[0],200)
        def images(kind="model"):
            return self.request("GET","/api/text-models?kind="+kind)[1]["items"][0]["sourceImages"]
        for kind in ("model","scene","pose"):
            self.assertEqual(images(kind),[{"id":a["id"],"title":a["title"],"imageUrl":a["imageUrl"]}])
        self.assertEqual(marks(b),set())
        self.assertEqual(marks(a),{"model","scene","pose"})
        self.assertEqual(action(b,"")[0],200)
        self.assertEqual(self.bridge.call_count,3)
        self.assertEqual({i["id"] for i in images()}, {a["id"],b["id"]})
        self.assertEqual(len(self.request("GET","/api/text-models")[1]["items"]),1)
        for kind in ("scene","pose","model"):
            self.assertEqual(action(a,"/unstar",kind)[0],200)
            self.assertNotIn(kind,marks(a))
            self.assertEqual(marks(b),{"model"})
        self.assertEqual(len(self.request("GET","/api/text-models")[1]["items"]),1)
        self.assertEqual([i["id"] for i in images()],[b["id"]])
        self.assertEqual(action(b,"/unstar")[0],200)
        self.assertEqual(action(b,"/unstar")[0],200)
        self.assertEqual(self.request("GET","/api/text-models")[1]["items"],[])
        # Pre-upgrade rows had no owner ID. A unique title and exact prompt identifies the asset.
        self.assertEqual(action(a,"")[0],200)
        with self.db._connect() as conn:
            conn.execute("DROP TABLE text_material_favorites")
            text_models.init_favorite_sources(conn)
        self.assertEqual(marks(a),{"model"})
        self.assertEqual(marks(b),set())
        self.db.update_asset(b["id"],title=a["title"])
        with self.db._connect() as conn:
            conn.execute("DROP TABLE text_material_favorites")
            text_models.init_favorite_sources(conn)
        self.assertEqual(marks(a),set())
        self.assertEqual(images(),[])
        self.assertEqual(marks(b),set())
        self.assertEqual(len(self.request("GET","/api/text-models")[1]["items"]),1)

    def test_style_cover_for_draft_is_separate_from_favorite_sources(self):
        asset = self.db.save_bundle_asset(title="方形样图", prompt="", image_bytes=MODEL)
        status, item = self.request("POST","/api/text-models",{"kind":"style","prompt":"构图：方形四视图"})
        self.assertEqual(status,200)
        data = {"kind":"style","id":item["id"],"assetId":asset["id"]}
        def cover(body):
            return self.request("POST","/api/text-models/cover",body)[0]
        def row():
            return self.request("GET","/api/text-models?kind=style")[1]["items"][0]
        self.assertEqual(cover(data),200)
        self.assertEqual(cover(data),200)
        self.assertEqual(row()["coverImage"]["imageUrl"],asset["imageUrl"])
        self.assertEqual(row()["sourceImages"],[])
        self.assertEqual(cover({**data,"assetId":None}),409)
        self.assertEqual(cover({**data,"previousAssetId":asset["id"],"assetId":"missing"}),404)
        self.assertEqual(cover({**data,"previousAssetId":asset["id"],"assetId":None}),200)
        self.assertNotIn("coverImage",row())

    def test_uploaded_outfit_duplicate_check_respects_chosen_model(self):
        models = [self.db.save_bundle_asset(title=n, prompt="", tags=["三视图"], image_bytes=b)
                  for n,b in (("蓝", MODEL), ("红", PORTRAIT))]
        payload = {"inputMode": "image-to-image", "recipe": "outfit-try-on",
                   "references": [{"kind": "upload", "name": "衣服", "dataUrl": data_url(GARMENT)}]}
        with mock.patch.object(generator, "_start_generation_job"):
            for model in models:
                choice = {**payload, "modelAssetId": model["id"]}
                status, job = self.request("POST", "/api/jobs", choice)
                self.assertEqual(status, 202, job)
                self.assertIsNone(job["params"]["baseAssetId"])
                self.assertEqual(self.request("POST", "/api/jobs", choice)[0], 409)
            self.assertEqual(self.request("POST", "/api/jobs", payload)[0], 202)

    def test_task_choice_uses_exact_active_tag(self):
        for tags, group, expected in [
            (["其他"], "无模特服装", "extract"),
            (["无模特服装参考"], "服装提取", "extract"),
            (["衣见", "无模特服装"], "手动上传", "try-on"),
        ]:
            with self.subTest(tags=tags, source_group=group):
                item = self.db.save_bundle_asset(title="展示用样本", prompt="", image_bytes=GARMENT,
                                                 tags=tags, source_group=group)
                status, detail = self.request("GET", f"/api/assets/{item['id']}")
                self.assertEqual((status, detail["outfitAction"]), (200, expected))
        self.bridge.assert_not_called()

    def test_reject_stale_category_and_missing_references_before_queueing(self):
        garment = self.db.save_bundle_asset(title="衣服", prompt="", image_bytes=GARMENT, tags=["无模特服装"])
        self.assertEqual(self.submit(self.portrait, "try-on")[0], 409)
        self.assertEqual(self.submit(garment, "extract")[0], 409)
        self.assertEqual(self.submit(self.portrait, "bad-operation")[0], 400)
        self.assertEqual(self.submit({"id": "not-found"}, "extract")[0], 404)
        self.db.resolve_path(garment["imagePath"]).unlink()
        self.assertEqual(self.submit(garment, "try-on")[0], 404)
        self.db.resolve_path(self.portrait["imagePath"]).unlink()
        self.assertEqual(self.submit(self.portrait, "extract")[0], 404)
        self.assertEqual(self.db.list_jobs(), [])
        self.bridge.assert_not_called()

    def test_duplicate_active_submission_is_rejected_and_failure_can_be_retried(self):
        started = threading.Event()
        release = threading.Event()

        def fail_after_release(_payload):
            started.set()
            if not release.wait(5):
                raise AssertionError("mock was never released")
            raise generator.GenerationError("图片端失败", status=502)

        self.bridge.side_effect = fail_after_release
        first = self.submit(self.portrait, "extract")
        try:
            self.assertEqual(first[0], 202, first[1])
            self.assertTrue(started.wait(3))
            self.assertEqual(self.submit(self.portrait, "extract")[0], 409)
        finally:
            release.set()
        self.assertEqual(self.wait_job(first)["status"], "failed")
        self.assertEqual(len(self.db.list_jobs()), 1)
        self.assertEqual(self.db.list_assets()["total"], 1)
        self.bridge.side_effect = None
        self.bridge.return_value = {"image": data_url(GARMENT), "model": "unit-test-image"}
        retry = self.wait_job(self.submit(self.portrait, "extract"))
        self.assertEqual(retry["status"], "completed")
        self.assertEqual(self.bridge.call_count, 2)
