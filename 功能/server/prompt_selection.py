"""Apply one Prompt manager action to the exact rows and revisions the user selected."""

import re
import sqlite3

from server import generator
from server.db import PromptConflictError
from server.generator import GenerationError
from server.model_config import image_profile_for_outputs
from server.mix_intake import require_mix_id


def prompt_revision(data):
    revision = data.get("updatedAt")
    if not isinstance(revision, str) or not 1 <= len(revision) <= 64:
        raise GenerationError("缺少待拍版本，请刷新页面后重试")
    return revision


def apply_prompt_selection(db, data):
    action = data.get("action")
    if action not in ("generate", "delete") or data.keys() - ({"action", "items", "mixGroup", "outputCount"} if action == "generate" else {"action", "items", "mixGroup"}):
        raise GenerationError("请选择批量生图或批量删除")
    if "mixGroup" in data and action != "generate":
        raise GenerationError("批量删除仅接受明确勾选的提示词")
    group = require_mix_id(data["mixGroup"]) if "mixGroup" in data else None
    items = data.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise GenerationError("每次请选择 1 至 100 条提示词")

    keys = {"id", "updatedAt", "requestId"} if action == "generate" else {"id", "updatedAt"}
    ids, request_ids = set(), set()
    for item in items:
        if not isinstance(item, dict) or item.keys() != keys:
            raise GenerationError("请提交选中提示词的编号、版本及生图所需的提交编号")
        pid = item["id"]
        if not isinstance(pid, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", pid) or pid in ids:
            raise GenerationError("提示词编号无效或重复")
        ids.add(pid)
        prompt_revision(item)
        if action == "generate":
            rid = generator._generation_request_id(item["requestId"])
            if not rid or rid in request_ids:
                raise GenerationError("每条提示词都需要独立的提交编号")
            item["requestId"] = rid
            request_ids.add(rid)

    if action == "delete":
        return {"items": db.delete_selected_prompts(items)}
    count = data.get("outputCount", len(items))
    if type(count) is not int or count < len(items):
        raise GenerationError("成片数量不能少于本批勾选项")
    profile = image_profile_for_outputs(count)
    return {"items": [_generate_selected(db, item, group, profile) for item in items]}


def _generate_selected(db, item, group, profile):
    pid, rid = item["id"], item["requestId"]
    try:
        replay = db.get_job(rid)
        job = generator.submit_library_prompt(db, pid, rid, mix_group=group, expected_updated_at=item["updatedAt"], profile=profile)
        status = "existing" if replay or job["id"] != rid else "submitted"
        return {"id": pid, "status": status, "job": job}
    except (GenerationError, PromptConflictError) as exc:
        try:
            current = db.get_prompt(pid)
        except sqlite3.Error:
            return {"id": pid, "status": "error", "error": str(exc)}
        if current is None:
            status = "missing"
        elif current["updatedAt"] != item["updatedAt"]:
            status = "changed"
        elif current["activeJobId"]:
            status = "busy"
        else:
            status = "error"
        return {"id": pid, "status": status, "error": str(exc)}
    except sqlite3.Error:
        return {"id": pid, "status": "error", "error": "暂时无法登记生图，请重试"}
