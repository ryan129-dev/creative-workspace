"""Record each new remix once and return its queue receipt with the generated text."""

import logging
import re
import sqlite3
import uuid

from server.fragment_rejections import lineage_token
from server.db import PromptConflictError, mix_source_label
from server.generator import BUILTIN_IMAGE_RULE, GenerationError
from server.mix_polish import polish_mix_plans
from server.portrait_remix import DIMENSIONS, create_portrait_batch, create_portrait_remix
from server.prompt_hash import prompt_hash


LOGGER = logging.getLogger(__name__)


def require_mix_id(value):
    try:
        parsed = uuid.UUID(value) if isinstance(value, str) else None
        if parsed is None or parsed.version != 4:
            raise ValueError
        return str(parsed)
    except ValueError as exc:
        raise GenerationError("混搭组编号无效") from exc


def _plan_title(plan, source_label):
    headings = []
    fields = {part["key"]: part["text"] for part in plan["dimensions"]}
    for key in ("scene", "composition"):
        value = re.split(r"[。，、；;：:\n]", fields.get(key, ""), maxsplit=1)[0].strip()
        if value:
            headings.append(value[:18])
    return source_label + " · " + (" · ".join(headings) or plan["summary"][:38])


def store_mix(db, group_id, items, *, source_kind="assets"):
    try:
        return db.intake_mix(group_id, items, source_kind=source_kind)
    except PromptConflictError as exc:
        raise GenerationError(str(exc), status=409) from exc
    except ValueError as exc:
        raise GenerationError(str(exc)) from exc
    except (sqlite3.Error, OSError) as exc:
        LOGGER.exception("混搭方案自动收录失败")
        raise GenerationError("Prompt 管理暂时无法写入，重试收录即可保存这次结果。", status=503) from exc


def _prior_hash(plan):
    # Older callers may send only the ten dimensions when asking for a replacement.
    if isinstance(plan.get("prompt"), str) and plan["prompt"]:
        return prompt_hash(plan["prompt"])
    fields = {part["key"]: part["text"] for part in plan["dimensions"]}
    body = "\n\n".join(f"{label}：{fields[key]}" for key, label in DIMENSIONS.items())
    return prompt_hash(body + "\n\n" + BUILTIN_IMAGE_RULE)


def generate_and_store_mix(db, data, *, batch, checkpoint=None):
    """A receipt failure leaves the complete model result available for a write-only retry."""
    group_id = require_mix_id(data["mixGroupId"]) if "mixGroupId" in data else str(uuid.uuid4())
    options = {k: v for k, v in data.items() if k != "mixGroupId"}
    source_kind = options.get("sourceKind", "assets")
    try:
        source_label = mix_source_label(source_kind)
    except ValueError as exc:
        raise GenerationError(str(exc)) from exc
    if batch:
        result = create_portrait_batch(db, options)
        drafts = result["items"]
    else:
        drafts = [create_portrait_remix(db, options)]

    polished, notices = polish_mix_plans(drafts, options)
    seen = {_prior_hash(plan) for plan in options.get("exclude", [])} if batch else set()
    if options.get("previous"):
        seen.add(_prior_hash(options["previous"]))
    plans = []
    for plan in polished:
        digest = prompt_hash(plan["prompt"])
        if digest not in seen:
            plans.append(plan)
            seen.add(digest)
    duplicates = len(polished) - len(plans)
    if duplicates:
        notices = [*notices, f"有 {duplicates} 个方案与其他方案正文相同。"]
    if not plans:
        raise GenerationError(" ".join(notices) or "本次没有可收录的新方案。", status=409)
    if batch:
        result["items"] = plans
        if notices:
            prior_notice = result.get("notice")
            notes = (["混搭阶段：" + prior_notice] if prior_notice else []) + notices
            result["notice"] = f"本次最终保留 {len(plans)} 个方案。" + " ".join(notes)
    else:
        result = plans[0]
    for plan in plans:
        plan["versionId"] = str(uuid.uuid4())
        plan["title"] = _plan_title(plan, source_label)
        token = lineage_token(db, group_id, source_kind, plan)
        if token:
            plan["lineageToken"] = token
    result["mixGroupId"] = group_id
    if checkpoint:
        checkpoint(result)
    return finish_mix_intake(db, result, source_kind, batch)


def finish_mix_intake(db, result, source_kind, batch):
    """The persisted version IDs make replay after a service restart write-only."""
    plans = result["items"] if batch else [result]
    entries = [{key: plan[key] for key in ("versionId", "title", "prompt", "lineageToken") if key in plan}
               for plan in plans]
    try:
        receipt = store_mix(db, result["mixGroupId"], entries, source_kind=source_kind)
    except GenerationError as exc:
        if exc.status != 503:
            raise
        result["intakeError"] = str(exc)
    else:
        receipt_ids = {row["versionId"]: row["promptId"] for row in receipt["items"]}
        if omitted := receipt.get("omittedVersionIds"):
            if not receipt_ids:
                raise GenerationError("本批结果均已有明确审核拒绝记录，已停止收录。", status=409)
            plans = [plan for plan in plans if plan["versionId"] in receipt_ids]
            result["items"] = plans
            result["notice"] = (result.get("notice", "") + f" 已跳过 {len(omitted)} 条有审核拒绝记录的方案。").strip()
        for plan in plans:
            plan["promptId"] = receipt_ids[plan["versionId"]]
        result["intake"] = receipt
    return result
