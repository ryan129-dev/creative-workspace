import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server import unified_mix as mix
from server.db import StudioDB
from server.generator import GenerationError
from server.fragment_store import disable_fragment
from test_api_and_jobs import TINY_PNG


class UnifiedMixTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = StudioDB(root / "studio.db", root / "assets")
        self.source = self.db.save_bundle_asset(title="喜欢的写真", prompt=self.word("A"), image_bytes=TINY_PNG, liked=True)
        self.pending = self.db.create_prompt("待拍", self.word("pending"))
        self.asset = self.db.save_bundle_asset(title="收藏插画", prompt=self.word("B"),
            image_bytes=TINY_PNG, liked=True, starred=True, tags=["人物插画"])

    def word(self, suffix):
        return "\n".join(f"{label}：{label} 原词 {suffix}" for label in mix.DIMENSIONS.values())

    def inputs(self):
        return {"count": 4, "records": {r["id"]: r["revision"] for r in mix.catalog(self.db)}}

    def test_filtered_inputs_and_read_only_trace(self):
        self.db.save_bundle_asset(title="改图",prompt=self.word("C"),mode="img2img",image_bytes=TINY_PNG)
        self.db.save_bundle_asset(title="依图",prompt=self.word("D"),params={"referencesMeta":[{"name":"参考图"}]},image_bytes=TINY_PNG)
        rows = mix.catalog(self.db)
        self.assertEqual({r["title"] for r in rows}, {"喜欢的写真","收藏插画"})
        asset = next(r for r in rows if r["id"] == "asset:" + self.asset["id"])
        self.assertEqual((asset["categories"],asset["starred"],asset["liked"]), (["人物插画"],True,True))
        opts = self.inputs()
        result = mix.preview(self.db,opts)
        self.assertEqual(len(result["plans"]),4)
        for plan in result["plans"]:
            self.assertEqual({d["recordId"] for d in plan["dimensions"]},opts["records"].keys())
            for d in plan["dimensions"]:
                self.assertIn([d["recordId"]],result["choices"][d["key"]])
                self.assertIn(d["sourceText"],plan["prompt"])
        self.assertEqual(self.db.list_prompts()["total"],1)
        self.db.update_asset(self.asset["id"],starred=False)
        with self.assertRaisesRegex(GenerationError,"变化"):
            mix.preview(self.db,opts)

    def test_queue_source_id_cannot_be_used_by_an_old_client(self):
        with self.assertRaisesRegex(GenerationError, "数据源已变化"):
            mix.preview(self.db, {"records": {self.pending["id"]: "old-revision"}})
        self.assertEqual(self.db.get_prompt(self.pending["id"]), self.pending)

    def test_typed_fragments_manage_and_lock_axes_during_creation(self):
        from server import text_models
        def answer(payload, **kwargs):
            instructions = payload.get("instructions", "")
            if "使用 person 或 body" in instructions:
                data = {"quotes":[{"axis":"person","quote":"黑发模特"}]}
            elif "使用 scene" in instructions:
                data = {"quotes":[{"axis":"scene","quote":"石阶和灰墙"}]}
            elif "身体动作、姿态" in instructions:
                data = {"quotes":[{"axis":"pose","quote":"倚墙站立"},{"axis":"expression","quote":"浅笑"}]}
            else:
                plan = json.loads(payload["prompt"])
                self.assertEqual(plan["creativeAxes"], ["outfit", "composition"])
                self.assertEqual(set(plan["keep"]), set(mix.DIMENSIONS) - {"outfit", "composition"})
                data = {"items":[{"index":0,"changes":{"outfit":"烟灰色短夹克"},"summary":"灰墙前的短夹克造型"}]}
            return {"text":json.dumps(data), "model":"test"}
        with patch("server.generator.call_local_chatgpt",side_effect=answer):
            items = {k:text_models.save(self.db,{"kind":k,"prompt":"黑发模特倚墙站立，浅笑，身后是石阶和灰墙。"})
                     for k in ("model","scene","pose")}
            items["style"] = text_models.save(self.db, {"kind":"style", "prompt":"画面质感：无描边的柔滑渐变\n光线：前上方柔光"})
            planned = mix.preview(self.db, {**self.inputs(), "count":1, "textModelId":items["model"]["id"],
                "textSceneId":items["scene"]["id"], "textPoseId":items["pose"]["id"], "textStyleId":items["style"]["id"]})
            plan = planned["plans"][0]
            final = mix.refine(self.db, {"groupId":planned["groupId"],"plan":plan})
            final_axes = {d["key"]:d for d in final["dimensions"]}
            for kind,item in items.items():
                for key,value in text_models.mix_parts(item).items():
                    self.assertEqual((final_axes[key]["text"],final_axes[key]["sourceId"]), (value,item["id"]))
            with self.db._connect() as conn:
                self.assertIsNone(text_models.get(conn,items["scene"]["id"]))
            with self.assertRaises(GenerationError):
                mix.preview(self.db,{**self.inputs(),"textSceneId":items["model"]["id"]})
            item = items["scene"]
            old = {"kind":"scene","id":item["id"],"previousTitle":item["title"],"previousBody":item["identity"]}
            changed = text_models.manage(self.db,{**old,"title":"石阶","prompt":item["identity"]})
            with self.assertRaises(GenerationError):
                text_models.manage(self.db,old,remove=True)
            text_models.manage(self.db,{**old,"previousTitle":changed["title"]},remove=True)
            with self.db._connect() as conn:
                self.assertIsNone(text_models.get(conn,item["id"],"scene"))
        partial = "姿态：回身"
        combined = text_models.compose("人物：短发\n姿态：坐下\n表情：微笑\n服装：衬衫",partial,"pose")
        self.assertNotIn("坐下",combined)
        self.assertIn("服装：衬衫",combined)
        self.assertIn("表情：微笑",combined)
        style = items["style"]
        combined = text_models.compose("服装：黑裙\n画面质感：油画笔触\n光线：闪光灯\n构图：侧面近景",
                                       style["identity"], "style", style["quotes_json"])
        self.assertEqual(combined, "服装：黑裙\n构图：侧面近景\n\n光线：前上方柔光\n\n画面质感：无描边的柔滑渐变")
        with patch("server.generator.call_local_chatgpt",return_value={"model":"test","text":'{"quotes":[]}'}):
            with self.assertRaisesRegex(GenerationError,"没有可复用"):
                text_models.save(self.db,{"kind":"pose","prompt":"只有白墙"})

    def test_labeled_material_roundtrip_and_overlapping_dimensions(self):
        from server import text_models
        with patch("server.generator.call_local_chatgpt", side_effect=AssertionError("已标维度应直接保存")):
            style = text_models.save(self.db, {"kind":"style","prompt":"构图：方形视图\n肩线对齐。\n身材：修长比例\n光线：柔光\n场景：灰棚"})
            scene = text_models.save(self.db, {"kind":"scene","prompt":"场景：雪地\n光线：漫射天光"})
            model = text_models.save(self.db, {"kind":"model","prompt":"人物：黑发\n身材：自然比例"})
            quotes = text_models.explicit_quotes(style["identity"], "style")
            self.assertEqual(text_models.grouped_quotes("style", quotes), text_models.mix_parts(style))
            preview = mix.preview(self.db, {**self.inputs(), "textModelId":model["id"], "textSceneId":scene["id"], "textStyleId":style["id"]})
        dims = {d["key"]:d["text"] for d in preview["plans"][0]["dimensions"]}
        self.assertEqual([dims[k] for k in ("composition","body","scene","light")], ["方形视图\n肩线对齐。","自然比例","雪地","柔光"])

    def test_refine_preserves_selected_fragments_and_intake_is_idempotent(self):
        result=mix.preview(self.db,self.inputs())
        original=result["plans"][0]
        def response(payload, **kwargs):
            data=json.loads(payload["prompt"])
            self.assertEqual(data["rows"], [{"index": 0, "prompt": original["prompt"]}])
            answer={"items":[{"index":0,"summary":"背对镜头，回望肩后","changes":{"pose":"转身回望肩后。"}}]}
            return {"text":json.dumps(answer),"model":"test-text"}
        with patch("server.generator.call_local_chatgpt",side_effect=response):
            final=mix.refine(self.db,{"groupId":result["groupId"],"plan":original})
        self.assertNotEqual(final["prompt"],original["prompt"])
        self.assertEqual([d["recordId"] for d in final["dimensions"]],[d["recordId"] for d in original["dimensions"]])
        row={k:final[k] for k in ("versionId","title","prompt","lineageToken")}
        saved=self.db.intake_mix(result["groupId"],[row],source_kind="unified")
        self.assertEqual(saved,self.db.intake_mix(result["groupId"],[row],source_kind="unified"))
        self.assertEqual(self.db.list_prompts(mix_group=result["groupId"])["total"],1)
        with self.db._connect() as conn:
            donors=json.loads(conn.execute("SELECT donors_json FROM fragment_mix_lineage").fetchone()[0])
        self.assertEqual({d[0] for d in donors},{"asset:"+self.source["id"],"asset:"+self.asset["id"]})

    def test_retired_source_invalidates_open_preview_and_preserves_saved_receipt(self):
        from server import fragment_rejections
        from server.db import PromptConflictError

        result = mix.preview(self.db, self.inputs())
        group = result["groupId"]
        saved_plan, open_plan = result["plans"][:2]
        legacy_id = self.pending["id"]
        rows = []
        for plan in (saved_plan, open_plan):
            plan["dimensions"][0]["sourceId"] = legacy_id
            plan["lineageToken"] = fragment_rejections.lineage_token(self.db, group, "unified", plan)
            rows.append({key:plan[key] for key in ("versionId", "title", "prompt", "lineageToken")})
        receipt = self.db.intake_mix(group, [rows[0]], source_kind="unified")
        with self.db._connect() as conn:
            conn.execute("INSERT INTO removed_prompt_sources(source_id) VALUES(?)", (legacy_id,))
        with self.assertRaisesRegex(GenerationError, "已移除"):
            mix.validate_refinement(self.db, {"groupId":group, "plan":open_plan})
        with self.assertRaisesRegex(PromptConflictError, "已移出"):
            self.db.intake_mix(group, [rows[1]], source_kind="unified")
        self.assertEqual(self.db.intake_mix(group, [rows[0]], source_kind="unified"), receipt)

    def test_disabled_donor_cannot_be_saved_from_an_open_preview(self):
        result=mix.preview(self.db,self.inputs())
        plan=result["plans"][0]
        with self.db._connect() as conn:
            disable_fragment(conn,plan["dimensions"][0]["fragmentId"])
        row={k:plan[k] for k in ("versionId","title","prompt","lineageToken")}
        with self.assertRaisesRegex(Exception,"移出"):
            self.db.intake_mix(result["groupId"],[row],source_kind="unified")

    def test_mixed_local_file_and_history_obey_source_rules(self):
        self.db.create_job(mode="text2img",title="可用历史",prompt=self.word("E"),status="completed")
        self.db.create_job(mode="img2img",title="改图历史",prompt=self.word("F"),status="completed")
        history=[r for r in mix.catalog(self.db) if r["kind"]=="history"]
        self.assertEqual([r["title"] for r in history],["可用历史"])
        local={"mode":"text2img","id":"local:test","title":"手选场景","parts":{"scene":"室内窗边"}}
        opts={"records":{history[0]["id"]:history[0]["revision"]},"local":[local],"count":1}
        result=mix.preview(self.db,opts)
        self.assertEqual(len(result["localRecords"]),1)
        self.assertIn(result["aliases"][local["id"]],{d["recordId"] for d in result["plans"][0]["dimensions"]})
        local["requiresReference"]=True
        with self.assertRaisesRegex(GenerationError,"独立"):
            mix.preview(self.db,opts)
