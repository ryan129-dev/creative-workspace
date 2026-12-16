"""Publish complete native bundles. The SQLite journal identifies exactly what can be replayed."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from server.prompt_hash import prompt_hash


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def stage(conn, root, meta, image_name, image, prompt, write):
    aid = meta["id"]
    if not aid or Path(aid).name != aid or aid.startswith("."):
        raise ValueError("资产编号无效")
    draft = root / (".pending-" + aid)
    if draft.exists() or (root / aid).exists() or conn.execute("SELECT 1 FROM assets WHERE id=?", (aid,)).fetchone():
        raise FileExistsError("资产已存在")
    body = prompt.encode("utf-8")
    info = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    # Commit the expected bytes before the first write. A hard stop after the
    # last file but before the rename must still leave a recoverable record.
    conn.execute("""INSERT INTO asset_writes(id,job_id,image_name,meta_hash,prompt_hash)
                    VALUES(?,?,?,?,?)""", (aid, meta["params"].get("jobId"), image_name, _sha(info), _sha(body)))
    conn.commit()
    created = False
    try:
        draft.mkdir(mode=0o700)
        created = True
        write(draft / image_name, image)
        write(draft / "prompt.txt", body)
        write(draft / "meta.json", info)
    except Exception:
        if created:
            shutil.rmtree(draft, ignore_errors=True)
        conn.execute("DELETE FROM asset_writes WHERE id=?", (aid,))
        conn.commit()
        raise


def read_pending(root, row):
    aid, name = row["id"], row["image_name"]
    if not aid or aid.startswith(".") or Path(aid).name != aid or Path(name).name != name:
        raise ValueError("资产记录无效")
    folder = root / aid
    if not folder.exists():
        folder = root / (".pending-" + aid)
    if folder.is_symlink() or any((folder / item).is_symlink() for item in (name, "meta.json", "prompt.txt")):
        raise ValueError("资产文件路径异常")
    info = (folder / "meta.json").read_bytes()
    body = (folder / "prompt.txt").read_bytes()
    if _sha(info) != row["meta_hash"] or _sha(body) != row["prompt_hash"]:
        raise ValueError("资产元数据或提示词校验失败")
    meta = json.loads(info)
    image = (folder / name).read_bytes()
    if meta["id"] != aid or meta["params"].get("jobId") != row["job_id"] or _sha(image) != meta["sha256"]:
        raise ValueError("成片或任务编号校验失败")
    return meta, body.decode("utf-8"), len(image)


def publish(db, conn, meta, prompt, name, size):
    """Caller owns the transaction. Either side of rename can be replayed after a crash."""
    aid = meta["id"]
    directory = db.assets_dir / aid
    draft = db.assets_dir / (".pending-" + aid)
    if draft.exists():
        if directory.exists():
            raise FileExistsError("资产目录已被占用")
        draft.rename(directory)
    conn.execute("""
        INSERT INTO assets (
            id, title, prompt, prompt_hash, has_prompt, mode, source_group,
            image_path, prompt_path, meta_path, sha256, mime, width, height, byte_size,
            starred, liked, tags_json, params_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        aid, meta["title"], prompt, prompt_hash(prompt), int(bool(prompt)), meta["mode"], meta["sourceGroup"],
        db.to_stored_path(directory / name), db.to_stored_path(directory / "prompt.txt"),
        db.to_stored_path(directory / "meta.json"), meta["sha256"], meta["mime"], meta["width"], meta["height"],
        size, meta["starred"], meta["liked"], json.dumps(meta["tags"], ensure_ascii=False),
        json.dumps(meta["params"], ensure_ascii=False), meta["createdAt"], meta["updatedAt"],
    ))
    conn.execute("DELETE FROM asset_writes WHERE id=?", (aid,))
