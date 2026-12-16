"""Recover historical prompts without a recorded image. Run offline with --apply to import."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

PROJECT = Path(__file__).resolve().parents[1]
if __package__ in ("", None):
    sys.path.insert(0, str(PROJECT))

from server.db import StudioDB
from server.workspace_lock import WorkspaceBusyError, own_workspace
from server.prompt_hash import prompt_hash


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class Inventory:
    def __init__(self):
        self.candidates: dict[str, dict[str, str]] = {}
        self.generated: set[str] = set()
        self.unresolved: set[str] = set()

    def add_candidate(self, title, prompt, source):
        if isinstance(prompt, str) and prompt.strip():
            title = (title or "").strip() or prompt.strip().splitlines()[0][:80]
            self.candidates.setdefault(prompt_hash(prompt), dict(title=title, prompt=prompt, source=source))

    def mark_generated(self, prompt):
        if isinstance(prompt, str) and prompt.strip():
            self.generated.add(prompt_hash(prompt))

    def pending(self):
        return [entry for digest, entry in self.candidates.items()
                if digest not in self.generated and digest not in self.unresolved]


def inspect_database(path: Path, inventory: Inventory, *, snapshot: bool):
    uri = path.resolve().as_uri() + "?mode=ro"
    wal = Path(str(path) + "-wal")
    if snapshot and (not wal.exists() or wal.stat().st_size == 0):
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("BEGIN")
        for (prompt,) in conn.execute("SELECT prompt FROM assets"):
            inventory.mark_generated(prompt)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "prompt_versions" in tables:
            for (prompt,) in conn.execute("SELECT prompt FROM prompt_versions"):
                inventory.mark_generated(prompt)
        # A standalone text entry cannot preserve the source pictures or the local
        # execution policy of an image-to-image job. Its task receipt owns retries.
        jobs = conn.execute(
            "SELECT title, prompt, status, asset_id, mode FROM jobs "
            "WHERE mode IN ('text2img','img2img') AND prompt <> '' ORDER BY created_at, id"
        )
        for title, prompt, status, asset_id, mode in jobs:
            if status == "completed" or asset_id:
                inventory.mark_generated(prompt)
            elif mode == "img2img":
                continue
            elif status in ("cancelled", "canceled"):
                inventory.add_candidate(title, prompt, "工作台任务 · 排队取消")
            elif status == "failed":
                inventory.add_candidate(title, prompt, "工作台任务 · 生成失败")
            elif not snapshot and status in ("queued", "running", "unknown"):
                inventory.unresolved.add(prompt_hash(prompt))


def inspect_gallery(gallery: Path, inventory: Inventory):
    library = gallery / "纯提示词" / "prompt-library.json"
    if library.is_file():
        for entry in read_json(library):
            inventory.add_candidate(entry.get("title"), entry["prompt"], "旧图库 · 纯提示词")

    for manifest in sorted((gallery / "创作批次").glob("*/batch.json")):
        images = {path.stem.split("-import-")[0] for path in manifest.parent.iterdir()
                  if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}}
        for entry in read_json(manifest)["candidates"]:
            status = entry.get("imageStatus")
            if entry.get("image") or entry.get("galleryId") or status == "ready" or entry["id"] in images:
                inventory.mark_generated(entry.get("prompt"))
                image = entry.get("image")
                if isinstance(image, dict):
                    inventory.mark_generated(image.get("revisedPrompt"))
            elif status in ("draft", "pending", "cancelled", "canceled", "failed"):
                reason = {"draft": "未提交", "pending": "待生成", "cancelled": "已取消",
                          "canceled": "已取消", "failed": "生成失败"}[status]
                inventory.add_candidate(entry.get("title"), entry.get("prompt"), f"旧图库创作批次 · {reason}")
            elif entry.get("prompt"):
                inventory.unresolved.add(prompt_hash(entry["prompt"]))

    curated = gallery / "精选图文"
    if (curated / "catalog.json").is_file():
        for entry in read_json(curated / "catalog.json"):
            if entry.get("image"):
                inventory.mark_generated(entry.get("prompt"))
    for sidecar in sorted(curated.glob("*.txt")):
        if sidecar.with_suffix(".png").is_file():
            inventory.mark_generated(sidecar.read_text(encoding="utf-8"))


def inspect_experiments(gallery: Path, inventory: Inventory):
    folder = gallery / "实验产物/artifacts/ccd-reference-comparison-20261124"
    for receipt_path in sorted(folder.glob("*-result.json")):
        receipt = read_json(receipt_path)
        raw = (folder / Path(receipt["promptName"]).name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != receipt["promptSha256"]:
            raise ValueError(f"历史回执与提示词文件不匹配：{receipt_path}")
        prompt = raw.decode("utf-8")
        if receipt["status"] == "ready" or receipt.get("imageSha256"):
            inventory.mark_generated(prompt)
        elif receipt["status"] == "failed":
            inventory.add_candidate(Path(receipt["promptName"]).stem, prompt, "旧图库对照实验 · 生成失败")


def inspect_archive(data: Path, inventory: Inventory):
    original_path = data / "prompt-batches/truejpeg-497.json"
    originals = {}
    if original_path.is_file():
        originals = {prompt_hash(entry["prompt"]): entry for entry in read_json(original_path)["items"]
                     if entry.get("prompt", "").strip()}
    mentioned: set[str] = set()
    for path in sorted((data / "archive").glob("batches-*.json")):
        for row in read_json(path)["batch_items"]:
            prompt = row.get("prompt")
            if not prompt or not prompt.strip():
                continue
            digest = prompt_hash(prompt)
            mentioned.add(digest)
            status, error = row["status"], row.get("error") or ""
            if status == "done" or row.get("asset_id") or error == "已有相同提示词的资产":
                inventory.mark_generated(prompt)
                continue
            if status == "failed":
                reason = "生成失败"
            elif status == "skipped" and error == "来源提示词命中明确成人内容词":
                reason = "筛选跳过"
            elif status in ("cancelled", "canceled"):
                reason = "已取消"
            elif status in ("pending", "queued") and not row.get("job_id") and row.get("attempts") == 0:
                reason = "未提交"
            else:
                inventory.unresolved.add(digest)
                continue
            original = originals.get(digest)
            source = "TrueJPEG 原词" if original else "历史出图归档"
            text = original["prompt"] if original else prompt
            inventory.add_candidate(row.get("title"), text, f"{source} · {reason}")

    # This file was the workbench's actual local generation list, unlike the reference corpora.
    for digest, original in originals.items():
        if digest not in mentioned:
            inventory.add_candidate(original.get("title"), original["prompt"], "TrueJPEG 原词 · 未提交")


def collect(project: Path):
    data = project / "data"
    gallery = project.parent / "资产/提示词图库"
    inventory = Inventory()
    inspect_gallery(gallery, inventory)
    inspect_archive(data, inventory)
    inspect_experiments(gallery, inventory)
    inspect_database(data / "studio.db", inventory, snapshot=False)
    for backup in sorted((data / "backups").glob("*/studio.db")):
        inspect_database(backup, inventory, snapshot=True)
    return inventory.pending()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="写入工作台提示词库（默认只核对）")
    args = parser.parse_args()
    try:
        with own_workspace(PROJECT / "data") if args.apply else nullcontext():
            entries = collect(PROJECT)
            result = {"eligible": len(entries), "bySource": dict(sorted(Counter(e["source"] for e in entries).items()))}
            if args.apply:
                db = StudioDB(PROJECT / "data/studio.db", PROJECT.parent / "资产/工作台生成", workspace_root=PROJECT.parent)
                result.update(db.import_prompts(entries))
    except WorkspaceBusyError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
