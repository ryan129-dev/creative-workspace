"""Submit selected text-to-image cards and resolve their latest attempt."""

import sqlite3

from server import generator
from server.generator import GenerationError
from server.model_config import image_profile_for_outputs
from server.prompt_hash import prompt_hash


def _card_ids(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 8:
        raise GenerationError("每次请选择 1 至 8 个混搭方案")
    ids = [generator._generation_request_id(value) for value in values]
    if None in ids or len(set(ids)) != len(ids):
        raise GenerationError("每个混搭方案都需要独立的提交编号")
    return ids


def portrait_batch_status(db, ids):
    ids = _card_ids(ids)
    versions = db.mix_versions(ids)
    latest = db.latest_portrait_jobs([card_id for card_id in ids if card_id not in versions])
    latest.update(db.latest_mix_version_jobs(list(versions)))
    return {"items": [
        {"requestId": card_id, "job": latest.get(card_id)} if card_id in versions or card_id in latest else
        {"requestId": card_id, "error": "尚未找到该方案的生图任务"}
        for card_id in ids
    ]}


def _existing_card(db, card_id, title, prompt):
    original = db.get_job(card_id)
    if original is None:
        return None
    if (original["params"].get("portraitMixId") != card_id or original["title"] != title
            or original["prompt"] != prompt):
        raise GenerationError("该提交编号已用于另一个方案", status=409)
    return db.latest_portrait_jobs([card_id])[card_id]


def submit_portrait_batch(db, data):
    items = data.get("items") if isinstance(data, dict) and set(data) == {"items"} else None
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise GenerationError("请提供勾选的混搭方案")
    ids = _card_ids([item.get("requestId") for item in items])
    versions = db.mix_versions(ids)
    profile = image_profile_for_outputs(len(items))
    rows = []
    seen = set()
    for item, card_id in zip(items, ids):
        row = {"requestId": card_id}
        try:
            if set(item) != {"requestId", "title", "prompt"}:
                raise GenerationError("混搭方案需要提交编号、标题和完整提示词")
            title = db._prompt_text(item["title"], "标题").strip()
            prompt = db._prompt_text(item["prompt"], "提示词")
            digest = prompt_hash(prompt)
            if digest in seen:
                raise GenerationError("本次已选择相同提示词的方案")
            if card_id in versions:
                version = versions[card_id]
                if digest != version["promptHash"]:
                    raise GenerationError("该提交编号已用于另一个方案", status=409)
                job = generator.submit_saved_mix(db, card_id, version, card_id, profile=profile)
            elif (job := _existing_card(db, card_id, title, prompt)) is None:
                try:
                    job = generator.submit_generation_job(
                        db, {"prompt": prompt, "title": title, "modelProfile": profile}, request_id=card_id, portrait_mix_id=card_id,
                    )
                except sqlite3.IntegrityError:
                    # Concurrent delivery of a card uses the job's primary key as the reservation.
                    job = _existing_card(db, card_id, title, prompt)
                    if job is None:
                        raise
            seen.add(digest)
            row["job"] = job
        except (GenerationError, ValueError) as exc:
            row["error"] = str(exc)
        except sqlite3.Error:
            row["error"] = "工作台暂时无法登记生图任务，请用原方案重试"
        rows.append(row)
    return {"items": rows}
