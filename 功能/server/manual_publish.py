"""Prepare selected assets for a user to publish manually."""
from __future__ import annotations

import json
import io
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from server.generator import GenerationError, call_local_chatgpt, configured_text_policy


def selected_metadata(db, ids):
    if not isinstance(ids, list) or not ids:
        raise GenerationError("请先选择图片")
    if any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
        raise GenerationError("图片编号无效或重复")
    assets = []
    for asset_id in ids:
        asset = db.get_asset(asset_id)
        if not asset:
            raise GenerationError("所选资产不存在", status=404)
        assets.append(asset)
    return assets


def selected_assets(db, ids):
    assets = []
    for asset in selected_metadata(db, ids):
        path = db.resolve_path(asset["imagePath"])
        if not path.is_file():
            raise GenerationError(f"图片文件不存在：{asset['title']}", status=404)
        assets.append((asset, path))
    return assets


def image_name(index, asset, path, total):
    title = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", asset.get("title") or "图片").strip("-_")[:40] or "图片"
    suffix = path.suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        suffix = ".img"
    digits = max(2, len(str(total)))
    return f"{index:0{digits}d}-{title}{suffix}"


def caption_text(caption):
    return f"标题：\n{caption['title']}\n\n正文：\n{caption['body']}\n"


def archive_images(db, ids, caption=None):
    assets = selected_assets(db, ids)
    buffer = io.BytesIO()
    try:
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
            for index, (asset, path) in enumerate(assets, 1):
                archive.write(path, image_name(index, asset, path, len(assets)))
            if caption is not None:
                archive.writestr("文案.txt", caption_text(caption))
    except OSError as exc:
        raise GenerationError("打包图片失败，请检查源文件", status=500) from exc
    return buffer.getvalue()


def export_images(db, ids, downloads: Path | None = None, caption=None):
    assets = selected_assets(db, ids)
    downloads = downloads or (Path.home() / "Downloads")
    if not downloads.is_dir():
        raise GenerationError("找不到下载文件夹", status=500)
    try:
        directory = Path(tempfile.mkdtemp(prefix="手动发布-", dir=downloads))
    except OSError as exc:
        raise GenerationError("无法在下载文件夹创建目录，请检查权限和空间", status=500) from exc
    try:
        names = []
        for index, (asset, path) in enumerate(assets, 1):
            name = image_name(index, asset, path, len(assets))
            shutil.copyfile(path, directory / name)
            names.append(name)
        if caption is not None:
            (directory / "文案.txt").write_text(caption_text(caption), encoding="utf-8")
    except OSError as exc:
        shutil.rmtree(directory)
        raise GenerationError("导出图片失败，请检查下载文件夹的权限和空间", status=500) from exc
    return {"directory": str(directory), "files": names}


def prepare_manual_publish(db, ids, platform):
    # Validate image availability before requesting a draft.
    selected_assets(db, ids)
    caption = draft_caption(db, ids, platform)
    try:
        result = {"kind": "directory", **export_images(db, ids, caption=caption)}
    except GenerationError as exc:
        if exc.status != 500:
            raise
        result = {"kind": "archive", "data": archive_images(db, ids, caption=caption)}
    return {**result, "model": caption.get("model")}


def caption_prompt(platform, titles):
    platform_name = "小红书" if platform == "xiaohongshu" else "抖音"
    return f"根据以下资产标题，为{platform_name}写一条自然的中文图文发布文案。只依据标题，不假装看过图片，不编造画面细节、地点、经历、品牌或价格。标题不超过20字，正文简洁，可在末尾加入少量相关话题。只返回 JSON 对象，字段为 title 和 body，均为字符串。\n资产标题：\n" + "\n".join(f"{i}. {title}" for i, title in enumerate(titles, 1))


def draft_caption(db, ids, platform):
    assets = selected_metadata(db, ids)
    titles = [str(asset.get("title") or "未命名")[:200] for asset in assets]
    return draft_caption_for_titles(titles, platform)


def draft_caption_for_titles(titles, platform):
    if platform not in ("xiaohongshu", "douyin"):
        raise GenerationError("请选择小红书或抖音")
    text_profile, policy = configured_text_policy(None)
    result = call_local_chatgpt({
        "action": "text", "instructions": "",
        "prompt": caption_prompt(platform, titles),
        "references": [], "modelPolicy": policy,
    }, timeout=140)
    raw = result.get("text")
    if not isinstance(raw, str):
        raise GenerationError("未收到有效文案，请重试", status=502)
    start, end = raw.find("{"), raw.rfind("}")
    try:
        parsed = json.loads(raw[start:end + 1]) if start >= 0 and end >= start else None
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict) or not all(isinstance(parsed.get(k), str) and parsed[k].strip() for k in ("title", "body")):
        raise GenerationError("文案格式不完整，请重试", status=502)
    return {"title": parsed["title"].strip(), "body": parsed["body"].strip(), "textProfile": text_profile, "model": result.get("model"), "modelSource": result.get("modelSource")}
