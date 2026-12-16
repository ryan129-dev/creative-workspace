"""Unified workspace asset scanner & prompt+image importer for the clean 资产/ layout."""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

from server.db import StudioDB, detect_image_info


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
UUID_NAMESPACE = uuid.UUID("8f5f1e2c-41a6-4b02-9d63-7e4312d45a11")


def _file_sha256(path: Path) -> tuple[str, bytes]:
    raw = path.read_bytes()
    return hashlib.sha256(raw).hexdigest(), raw


def _mtime_iso(path: Path) -> str:
    ts = path.stat().st_mtime
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat(timespec="seconds")


def _deterministic_id(key: str) -> str:
    return str(uuid.uuid5(UUID_NAMESPACE, key))


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _parse_numbered_prompts_txt(path: Path) -> dict[str, str]:
    """Parse numbered blocks (`1. ...`, `2. ...`) from prompts.txt into index keys (`01`, `02`, ...)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    lines = text.splitlines()
    blocks: dict[str, list[str]] = {}
    current_idx: str | None = None
    for line in lines:
        m = re.match(r"^\s*(\d+)\.\s*(.+)$", line)
        if m:
            current_idx = m.group(1).zfill(2)
            blocks[current_idx] = [m.group(2)]
        elif current_idx is not None:
            if line.strip() or blocks[current_idx]:
                blocks[current_idx].append(line)
    return {idx: "\n".join(parts).strip() for idx, parts in blocks.items() if "\n".join(parts).strip()}


def _extract_folder_prompts(folder: Path) -> dict[str, dict[str, Any]]:
    """Map image filename -> {title, prompt, tags, extra} from JSON or txt files in folder."""
    mapping: dict[str, dict[str, Any]] = {}
    image_files = sorted(
        p.name for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS
    )
    if not image_files:
        return mapping

    manifest = _load_json(folder / "manifest.json")
    if isinstance(manifest, list):
        for entry in manifest:
            if isinstance(entry, dict) and isinstance(entry.get("file"), str):
                slot = mapping.setdefault(entry["file"], {})
                sources = entry.get("sources") or ([entry["source"]] if entry["source"] else [])
                if sources:
                    slot["sources"] = sources

    for fname in ("production-prompts.json", "prompts.json", "prompts-sweet.json", "batch-prompts.json"):
        jpath = folder / fname
        if not jpath.is_file():
            continue
        data = _load_json(jpath)
        if data is None:
            continue

        if isinstance(data, dict) and isinstance(data.get("images"), list):
            for item in data["images"]:
                if not isinstance(item, dict):
                    continue
                target = item.get("file")
                if not target or target not in image_files:
                    iid = str(item.get("id", ""))
                    target = next((f for f in image_files if f.startswith(f"{iid}.") or f.startswith(f"{iid}-")), None)
                if target:
                    slot = mapping.setdefault(target, {})
                    if not slot.get("prompt") and isinstance(item.get("prompt"), str):
                        slot["prompt"] = item["prompt"]
                    if not slot.get("title") and isinstance(item.get("name"), str):
                        slot["title"] = item["name"]
                    if item.get("source"):
                        slot["upstreamSource"] = item["source"]

        elif isinstance(data, dict) and isinstance(data.get("prompts"), list):
            prompts = [p for p in data["prompts"] if isinstance(p, str)]
            for prompt in prompts:
                target = None
                if ("cover portrait" in prompt or "封面" in prompt) and "01-cover.png" in image_files:
                    target = "01-cover.png"
                elif "SAVEABLE SUMMARY" in prompt and "08-summary.png" in image_files:
                    target = "08-summary.png"
                else:
                    m = re.search(r"LOOK\s+(\d+)", prompt, re.IGNORECASE)
                    if m:
                        num = m.group(1).zfill(2)
                        target = next((f for f in image_files if f"look-{num}" in f.lower()), None)
                if target:
                    slot = mapping.setdefault(target, {})
                    if not slot.get("prompt"):
                        slot["prompt"] = prompt

        elif isinstance(data, dict) and isinstance(data.get("prompt"), str):
            target = None
            if len(image_files) == 1:
                target = image_files[0]
            elif "burgundy" in data["prompt"].lower() or "斜肩" in data["prompt"]:
                target = next((f for f in image_files if "莓红斜肩" in f), None)
            if target:
                slot = mapping.setdefault(target, {})
                if not slot.get("prompt"):
                    slot["prompt"] = data["prompt"]
                if data.get("skill"):
                    slot["skill"] = data["skill"]

        elif isinstance(data, list) and all(isinstance(x, dict) for x in data):
            for item in data:
                iid = str(item.get("id", "")).strip()
                name = str(item.get("name", "")).strip()
                target = None
                if iid:
                    target = next((f for f in image_files if f.startswith(f"{iid}-") or f.startswith(f"{iid}.")), None)
                if not target and name:
                    target = next((f for f in image_files if name in f), None)
                if target:
                    slot = mapping.setdefault(target, {})
                    if not slot.get("prompt") and isinstance(item.get("prompt"), str):
                        slot["prompt"] = item["prompt"]
                    if not slot.get("title") and name:
                        slot["title"] = f"{iid} {name}".strip() if iid else name
                    if item.get("source"):
                        slot["upstreamSource"] = item["source"]

        elif isinstance(data, list) and all(isinstance(x, str) for x in data):
            if len(data) == len(image_files):
                for img, prompt in zip(image_files, data):
                    slot = mapping.setdefault(img, {})
                    if not slot.get("prompt"):
                        slot["prompt"] = prompt
            elif len(data) == 1 and "02-look-01.png" in image_files:
                slot = mapping.setdefault("02-look-01.png", {})
                if not slot.get("prompt"):
                    slot["prompt"] = data[0]

    # Single prompt.txt or numbered prompts.txt fallback
    single_txt = folder / "prompt.txt"
    if single_txt.is_file() and len(image_files) == 1:
        slot = mapping.setdefault(image_files[0], {})
        if not slot.get("prompt"):
            try:
                slot["prompt"] = single_txt.read_text(encoding="utf-8")
            except OSError:
                pass

    multi_txt = folder / "prompts.txt"
    if multi_txt.is_file():
        numbered = _parse_numbered_prompts_txt(multi_txt)
        for img in image_files:
            m = re.match(r"^(\d+)[-_.]", img)
            if m:
                idx = m.group(1).zfill(2)
                if idx in numbered:
                    slot = mapping.setdefault(img, {})
                    if not slot.get("prompt"):
                        slot["prompt"] = numbered[idx]

    return mapping


def _parse_yijian_filename(stem: str) -> tuple[str, list[str]]:
    m = re.match(r"^\d{8}-\d{6}-(.+)-[a-f0-9]{12}$", stem)
    if m:
        body = m.group(1)
        parts = body.split("-")
        category = parts[0] if parts else "穿搭"
        return body.replace("-", " · "), [category, "衣见"]
    return stem, ["衣见"]


def import_workspace_assets(db: StudioDB, workspace_root: Path) -> dict[str, Any]:
    """Scan the unified 资产/ tree and upsert every image (+ prompt when available) into SQLite."""
    stats = {"inserted": 0, "updated": 0, "skipped": 0, "errors": 0, "warnings": []}
    recovered, warnings = db.recover_asset_writes()
    stats["inserted"] += len(recovered)
    stats["warnings"].extend(warnings)
    stats["errors"] += len(warnings)
    assets_root = workspace_root / "资产"
    if not assets_root.is_dir():
        return stats

    def index_image(
        img_path: Path,
        *,
        asset_id: str | None = None,
        title: str,
        prompt: str,
        prompt_path: str = "",
        meta_path: str = "",
        mode: str,
        source_group: str,
        tags: list[str],
        params: dict[str, Any] | None = None,
        starred: bool = False,
        liked: bool = False,
        created_at: str | None = None,
    ) -> None:
        try:
            sha, raw = _file_sha256(img_path)
            _, mime, w, h = detect_image_info(raw)
            rel = db.to_stored_path(img_path)
            res = db.upsert_imported_asset(
                asset_id=asset_id or _deterministic_id(rel),
                title=title,
                prompt=prompt,
                mode=mode,
                source_group=source_group,
                image_path=img_path,
                prompt_path=prompt_path,
                meta_path=meta_path,
                sha256=sha,
                mime=mime,
                width=w,
                height=h,
                byte_size=len(raw),
                params={**(params or {}), "workspacePath": rel},
                tags=tags,
                starred=starred,
                liked=liked,
                created_at=created_at or _mtime_iso(img_path),
                native=asset_id is not None,
            )
            stats[res] += 1
        except Exception as exc:
            stats["errors"] += 1
            stats["warnings"].append(f"{img_path.name}: {exc}")

    # 1. 资产/工作台生成/ (native studio prompt+image bundles)
    gen_dir = assets_root / "工作台生成"
    if gen_dir.is_dir():
        for entry_dir in sorted(gen_dir.iterdir()):
            if entry_dir.name.startswith(".pending-") or entry_dir.name in recovered or not entry_dir.is_dir():
                continue
            try:
                img_file = next(
                    (p for p in entry_dir.iterdir() if p.is_file() and p.stem == "image" and p.suffix.lower() in IMAGE_EXTS),
                    None,
                )
                if img_file is None:
                    continue
                prompt_file = entry_dir / "prompt.txt"
                meta_file = entry_dir / "meta.json"
                prompt_text = prompt_file.read_bytes().decode("utf-8") if prompt_file.is_file() else ""
                meta = _load_json(meta_file) if meta_file.is_file() else {}
            except (OSError, UnicodeError) as exc:
                stats["errors"] += 1
                stats["warnings"].append(f"{entry_dir.name}: {exc}")
                continue
            if not isinstance(meta, dict):
                meta = {}
            if meta.get("id") and meta["id"] != entry_dir.name:
                stats["errors"] += 1
                stats["warnings"].append(f"{entry_dir.name}: 资产编号与目录不一致，已跳过")
                continue
            index_image(
                img_file,
                asset_id=meta.get("id") or entry_dir.name,
                title=meta.get("title") or entry_dir.name,
                prompt=prompt_text,
                prompt_path=db.to_stored_path(prompt_file) if prompt_file.is_file() else "",
                meta_path=db.to_stored_path(meta_file) if meta_file.is_file() else "",
                mode=meta.get("mode") or "text2img",
                source_group=meta.get("sourceGroup") or "工作台生成",
                tags=meta.get("tags") if isinstance(meta.get("tags"), list) else [],
                params=meta.get("params") if isinstance(meta.get("params"), dict) else {},
                starred=bool(meta.get("starred", False)),
                liked=bool(meta.get("liked", False)),
                created_at=meta.get("createdAt") or _mtime_iso(img_file),
            )

    # 2. 资产/提示词图库/精选图文/ (catalog.json + <id>.txt + <id>.png)
    curated_dir = assets_root / "提示词图库" / "精选图文"
    if curated_dir.is_dir():
        catalog = _load_json(curated_dir / "catalog.json")
        if isinstance(catalog, list):
            for row in catalog:
                if not isinstance(row, dict) or not row.get("id"):
                    continue
                eid = str(row["id"])
                img_rel = Path(str(row.get("image", ""))).name
                img_file = curated_dir / img_rel if img_rel else curated_dir / f"{eid}.png"
                if not img_file.is_file():
                    img_file = next((curated_dir / f"{eid}{ext}" for ext in (".png", ".jpg", ".webp") if (curated_dir / f"{eid}{ext}").is_file()), img_file)
                if not img_file.is_file():
                    continue
                txt_file = curated_dir / f"{eid}.txt"
                prompt_text = txt_file.read_text(encoding="utf-8") if txt_file.is_file() else str(row.get("prompt") or "")
                index_image(
                    img_file,
                    title=str(row.get("title") or eid),
                    prompt=prompt_text,
                    prompt_path=db.to_stored_path(txt_file) if txt_file.is_file() else "",
                    mode="gallery",
                    source_group="提示词图库·精选图文",
                    tags=[str(t) for t in (row.get("tags") or []) if str(t).strip()],
                    params={
                        "galleryId": eid,
                        "date": row.get("date"),
                        "alt": row.get("alt"),
                        "noteUrl": row.get("noteUrl"),
                    },
                    created_at=f"{row['date']}T00:00:00+00:00" if row.get("date") else None,
                )

    # 3. 资产/提示词图库/创作批次/ (batches/*/batch.json + <candidate_id>.png)
    batches_dir = assets_root / "提示词图库" / "创作批次"
    if batches_dir.is_dir():
        for batch_dir in sorted(batches_dir.iterdir()):
            if not batch_dir.is_dir():
                continue
            bdata = _load_json(batch_dir / "batch.json")
            candidates_by_id: dict[str, dict[str, Any]] = {}
            theme = batch_dir.name
            if isinstance(bdata, dict):
                theme = str(bdata.get("theme") or theme)
                for cand in bdata.get("candidates") or []:
                    if isinstance(cand, dict) and cand.get("id"):
                        candidates_by_id[str(cand["id"])] = cand
            for img_file in sorted(batch_dir.iterdir()):
                if not img_file.is_file() or img_file.suffix.lower() not in IMAGE_EXTS:
                    continue
                cid = img_file.stem.split("-import-")[0]
                cand = candidates_by_id.get(cid, {})
                prompt_text = str(cand.get("prompt") or "")
                title = str(cand.get("title") or f"{theme} · {img_file.stem[:8]}")
                tags = [str(t) for t in (cand.get("tags") or []) if str(t).strip()]
                review = cand.get("review")
                if review == "approved" and "已收录" not in tags:
                    tags.append("已收录")
                index_image(
                    img_file,
                    title=title,
                    prompt=prompt_text,
                    mode="batch",
                    source_group="提示词图库·创作批次",
                    tags=tags,
                    params={
                        "batchId": batch_dir.name,
                        "candidateId": cid,
                        "theme": theme,
                        "review": review,
                        "feedback": cand.get("feedback"),
                    },
                    created_at=bdata.get("createdAt") if isinstance(bdata, dict) else None,
                )

    # 4. 资产/提示词图库/实验产物/
    exp_dir = assets_root / "提示词图库" / "实验产物"
    if exp_dir.is_dir():
        for img_file in sorted(exp_dir.rglob("*")):
            if img_file.is_file() and img_file.suffix.lower() in IMAGE_EXTS:
                index_image(
                    img_file,
                    title=f"{img_file.parent.name} · {img_file.stem}",
                    prompt="",
                    mode="imported",
                    source_group="提示词图库·实验产物",
                    tags=["提示词实验"],
                )

    # 5. 资产/妆容与人像/{成片导出, 工作流样张} (folder-level prompt matching)
    for sub_rel, group_label in (
        ("妆容与人像/成片导出", "妆容人像·成片导出"),
        ("妆容与人像/工作流样张", "妆容人像·工作流样张"),
    ):
        base = assets_root / sub_rel
        if not base.is_dir():
            continue
        folder_cache: dict[Path, dict[str, dict[str, Any]]] = {}
        for img_file in sorted(base.rglob("*")):
            if not img_file.is_file() or img_file.suffix.lower() not in IMAGE_EXTS:
                continue
            parent = img_file.parent
            if parent not in folder_cache:
                folder_cache[parent] = _extract_folder_prompts(parent)
            meta = folder_cache[parent].get(img_file.name, {})
            if not meta and parent.parent != base:
                if parent.parent not in folder_cache:
                    folder_cache[parent.parent] = _extract_folder_prompts(parent.parent)
                meta = folder_cache[parent.parent].get(img_file.name, {})
            folder_tag = parent.name
            tags = [folder_tag]
            if "makeup" in folder_tag or "妆" in img_file.name:
                tags.append("妆容")
            if any(k in folder_tag for k in ("ootd", "flatlay", "stockings", "dress", "womenswear", "menswear")):
                tags.append("穿搭")
            index_image(
                img_file,
                title=meta.get("title") or f"{folder_tag} · {img_file.stem}",
                prompt=meta.get("prompt", ""),
                mode="imported",
                source_group=group_label,
                tags=tags,
                params={"folder": folder_tag, **{k: v for k, v in meta.items() if k not in ("prompt", "title")}},
            )

    # 6. 资产/妆容与人像/底图与参考/
    ref_base = assets_root / "妆容与人像" / "底图与参考"
    if ref_base.is_dir():
        for img_file in sorted(ref_base.rglob("*")):
            if img_file.is_file() and img_file.suffix.lower() in IMAGE_EXTS:
                index_image(
                    img_file,
                    title=img_file.stem,
                    prompt="",
                    mode="imported",
                    source_group="妆容人像·底图与样张",
                    tags=["妆容", img_file.parent.name],
                )

    # 7. 资产/衣见与穿搭/*
    ootd_dir = assets_root / "衣见与穿搭" / "夏日OOTD"
    if ootd_dir.is_dir():
        post = _load_json(ootd_dir / "post.json") or {}
        post_title = post.get("title", "夏日OOTD")
        post_body = post.get("body", "")
        for item in sorted(ootd_dir.iterdir()):
            if item.is_file() and item.suffix.lower() in IMAGE_EXTS:
                index_image(
                    item,
                    title=f"{post_title} · {item.stem}",
                    prompt="",
                    mode="imported",
                    source_group="衣见·夏日OOTD",
                    tags=["衣见", "夏日OOTD"],
                    params={"postTitle": post_title, "postBody": post_body} if post_body else {},
                )

    for sub_rel, group_label in (
        ("衣见与穿搭/历史成片", "衣见·历史成片"),
        ("衣见与穿搭/新成片", "衣见·新成片"),
    ):
        dpath = assets_root / sub_rel
        if dpath.is_dir():
            for item in sorted(dpath.rglob("*")):
                if item.is_file() and item.suffix.lower() in IMAGE_EXTS:
                    title, tags = _parse_yijian_filename(item.stem)
                    index_image(
                        item,
                        title=title,
                        prompt="",
                        mode="imported",
                        source_group=group_label,
                        tags=tags,
                    )

    lookbook_dir = assets_root / "衣见与穿搭" / "穿搭图册"
    if lookbook_dir.is_dir():
        for item in sorted(lookbook_dir.rglob("*")):
            if item.is_file() and item.suffix.lower() in IMAGE_EXTS:
                index_image(
                    item,
                    title=f"穿搭图册 · {item.stem}",
                    prompt="",
                    mode="imported",
                    source_group="衣见·穿搭图册",
                    tags=["穿搭图册"],
                )

    # 8. 资产/参考与展示/*
    for sub_rel, group_label, tag in (
        ("参考与展示/Blog资源", "参考·Blog资源", "Blog资源"),
        ("参考与展示/小工具展示", "参考·小工具展示", "小工具展示"),
        ("参考与展示/TrueJPEG参考", "参考·TrueJPEG", "TrueJPEG"),
    ):
        dpath = assets_root / sub_rel
        if dpath.is_dir():
            for item in sorted(dpath.rglob("*")):
                if item.is_file() and item.suffix.lower() in IMAGE_EXTS:
                    index_image(
                        item,
                        title=f"{item.parent.name} · {item.stem}",
                        prompt="",
                        mode="imported",
                        source_group=group_label,
                        tags=[tag],
                    )

    return stats
