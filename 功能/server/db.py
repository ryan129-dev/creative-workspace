"""SQLite persistence and prompt+image bundle storage for Image Studio."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import uuid
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from server import asset_bundles, fragment_store, fragment_rejections, reference_queue
from server.image_prompt_cleanup import TRUEJPEG_SOURCE, clean_image_prompt
from server.prompt_hash import ZERO_WIDTH, prompt_hash
from server.prompt_categories import prompt_categories

PROMPT_COLUMNS = "id, title, prompt, source, source_job_id AS sourceJobId, created_at AS createdAt, updated_at AS updatedAt"
PROMPT_CATEGORY_SNAPSHOT = """(SELECT json_extract(j.params_json, '$.promptCategories') FROM jobs j
    WHERE j.id=prompts.source_job_id AND j.title=prompts.title AND j.prompt_hash=prompts.prompt_hash
    AND json_type(j.params_json, '$.promptCategories')='array')"""
ACTIVE_PROMPT_JOB = """SELECT jobs.id FROM jobs WHERE mode IN ('text2img','img2img')
    AND status IN ('queued','running') AND jobs.retry_root=prompts.retry_root
    AND (json_extract(params_json, '$.libraryPromptId') = prompts.id OR jobs.prompt_hash = prompts.prompt_hash)
    ORDER BY jobs.rowid DESC LIMIT 1"""
PROMPT_SELECT = f"{PROMPT_COLUMNS}, ({ACTIVE_PROMPT_JOB}) AS activeJobId, {PROMPT_CATEGORY_SNAPSHOT} AS categorySnapshot"
IMAGE_MODES = ("text2img", "img2img")
TEXT_TASK_MODES = ("ai_describe", "clarify", "prompt_drafts", "mix_refine", "portrait_create")
TASK_MODES = IMAGE_MODES + TEXT_TASK_MODES
TASK_FILTER = "mode IN (" + ",".join("?" for _ in TASK_MODES) + ")"


DB_LOCK = threading.Lock()
CONTENT_CATEGORIES = ("人像写真", "人物插画", "三视图", "无模特服装", "日常分镜", "其他素材")
UNCATEGORIZED = "待归类"


def _library_categories(title, prompt, source, snapshot):
    if snapshot:
        saved = json.loads(snapshot)
        if isinstance(saved, list) and saved and all(name in CONTENT_CATEGORIES for name in saved):
            return saved
    return prompt_categories(title, prompt, source)


def mix_source_label(source_kind: str) -> str:
    if source_kind == "assets":
        return "收藏混搭"
    if source_kind == "prompts":
        return "十维混搭"
    if source_kind == "unified":
        return "文生图混搭"
    raise ValueError("混搭来源无效")


class PromptConflictError(Exception):
    """The asset prompt changed since the caller read it."""

class OutfitJobConflictError(Exception):
    """An active or just-submitted outfit job already handles the same source and action."""


class AssetDeleteError(OSError):
    """Physical deletion did not finish. The asset and its links are still indexed."""


class BundleIndexError(OSError):
    """A complete asset bundle is awaiting journal replay."""


class BundleSyncError(OSError):
    """SQLite committed the update, but the asset bundle could not be synced."""


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def normalize_tags(tags: list[str] | None, liked: bool | None = None) -> tuple[list[str], int]:
    cleaned: list[str] = []
    seen: set[str] = set()
    has_like_tag = False
    for raw in tags or []:
        tag = str(raw).strip()
        if tag == "模特":
            tag = "三视图"
        if not tag or tag == UNCATEGORIZED:
            continue
        if tag == "喜欢":
            has_like_tag = True
            continue
        if tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
    final_liked = 1 if (liked if liked is not None else has_like_tag) else 0
    return cleaned, final_liked


def detect_image_info(raw: bytes) -> tuple[str, str, int | None, int | None]:
    """Return (ext, mime, width, height) from image header bytes without external libs."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24:
        w = int.from_bytes(raw[16:20], "big")
        h = int.from_bytes(raw[20:24], "big")
        return "png", "image/png", w, h
    if raw.startswith(b"\xff\xd8"):
        w, h = _parse_jpeg_size(raw)
        return "jpg", "image/jpeg", w, h
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" and len(raw) >= 30:
        w, h = _parse_webp_size(raw)
        return "webp", "image/webp", w, h
    if raw[:6] in (b"GIF87a", b"GIF89a") and len(raw) >= 10:
        w = int.from_bytes(raw[6:8], "little")
        h = int.from_bytes(raw[8:10], "little")
        return "gif", "image/gif", w, h
    raise ValueError("不支持的图片格式")


def _parse_jpeg_size(raw: bytes) -> tuple[int | None, int | None]:
    i = 2
    n = len(raw)
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
    while i + 4 <= n:
        if raw[i] != 0xFF:
            i += 1
            continue
        while i < n and raw[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = raw[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > n:
            break
        seg_len = int.from_bytes(raw[i : i + 2], "big")
        if seg_len < 2 or i + seg_len > n:
            break
        if marker in sof_markers and i + 7 <= n:
            h = int.from_bytes(raw[i + 3 : i + 5], "big")
            w = int.from_bytes(raw[i + 5 : i + 7], "big")
            return w, h
        i += seg_len
    return None, None


def _parse_webp_size(raw: bytes) -> tuple[int | None, int | None]:
    chunk = raw[12:16]
    if chunk == b"VP8 " and len(raw) >= 30:
        w = int.from_bytes(raw[26:28], "little") & 0x3FFF
        h = int.from_bytes(raw[28:30], "little") & 0x3FFF
        return w, h
    if chunk == b"VP8L" and len(raw) >= 25:
        bits = int.from_bytes(raw[21:25], "little")
        w = (bits & 0x3FFF) + 1
        h = ((bits >> 14) & 0x3FFF) + 1
        return w, h
    if chunk == b"VP8X" and len(raw) >= 30:
        w = int.from_bytes(raw[24:27], "little") + 1
        h = int.from_bytes(raw[27:30], "little") + 1
        return w, h
    return None, None


class StudioDB:
    def __init__(self, db_path: Path, assets_dir: Path, workspace_root: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.assets_dir = Path(assets_dir)
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def to_stored_path(self, path: Path) -> str:
        resolved = path.resolve()
        if self.workspace_root is not None:
            try:
                return str(resolved.relative_to(self.workspace_root))
            except ValueError:
                pass
        return str(resolved)

    def resolve_path(self, stored: str) -> Path:
        p = Path(stored)
        if not p.is_absolute() and self.workspace_root is not None:
            return (self.workspace_root / p).resolve()
        return p.resolve()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn

    def _init_schema(self) -> None:
        with DB_LOCK, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS assets (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL DEFAULT '',
                    has_prompt INTEGER NOT NULL DEFAULT 0,
                    mode TEXT NOT NULL DEFAULT 'imported',
                    source_group TEXT NOT NULL DEFAULT 'studio',
                    image_path TEXT NOT NULL,
                    prompt_path TEXT NOT NULL DEFAULT '',
                    meta_path TEXT NOT NULL DEFAULT '',
                    sha256 TEXT NOT NULL,
                    mime TEXT NOT NULL DEFAULT 'image/png',
                    width INTEGER,
                    height INTEGER,
                    byte_size INTEGER NOT NULL DEFAULT 0,
                    starred INTEGER NOT NULL DEFAULT 0,
                    liked INTEGER NOT NULL DEFAULT 0,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    params_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_assets_sha256 ON assets(sha256);
                CREATE INDEX IF NOT EXISTS idx_assets_starred ON assets(starred);
                CREATE INDEX IF NOT EXISTS idx_assets_liked ON assets(liked);
                CREATE INDEX IF NOT EXISTS idx_assets_group ON assets(source_group);
                CREATE INDEX IF NOT EXISTS idx_assets_created ON assets(created_at DESC);

                CREATE TABLE IF NOT EXISTS asset_writes (
                    id TEXT PRIMARY KEY NOT NULL,
                    job_id TEXT UNIQUE,
                    image_name TEXT NOT NULL,
                    meta_hash TEXT NOT NULL,
                    prompt_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS asset_deletions (
                    id TEXT PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS prompts (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    prompt_hash TEXT NOT NULL UNIQUE,
                    source TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_prompts_updated ON prompts(updated_at DESC);
                CREATE TABLE IF NOT EXISTS remix_requests (
                    id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload TEXT,
                    result TEXT,
                    error TEXT,
                    error_status INTEGER,
                    updated_at INTEGER NOT NULL
                );
                -- Intake receipts outlive editable or consumed queue entries.
                CREATE TABLE IF NOT EXISTS mix_prompt_versions (
                    version_id TEXT PRIMARY KEY NOT NULL,
                    group_id TEXT NOT NULL,
                    prompt_id TEXT NOT NULL,
                    current_prompt_id TEXT NOT NULL,
                    prompt_hash TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'assets',
                    reused_job_id TEXT,
                    was_created INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_mix_group_prompt
                    ON mix_prompt_versions(group_id, current_prompt_id, prompt_hash);
                CREATE INDEX IF NOT EXISTS idx_mix_prompt
                    ON mix_prompt_versions(prompt_id, prompt_hash);
                CREATE INDEX IF NOT EXISTS idx_mix_current_prompt
                    ON mix_prompt_versions(current_prompt_id, prompt_hash);
                CREATE INDEX IF NOT EXISTS idx_mix_reused_job
                    ON mix_prompt_versions(reused_job_id) WHERE reused_job_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS mix_job_requests (
                    request_id TEXT PRIMARY KEY NOT NULL,
                    prompt_id TEXT NOT NULL,
                    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS prompt_import_history (
                    prompt_hash TEXT PRIMARY KEY NOT NULL
                );

                CREATE TABLE IF NOT EXISTS text_models (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, identity TEXT NOT NULL, extractor TEXT
                );
                CREATE TABLE IF NOT EXISTS text_material_covers (
                    material_id TEXT PRIMARY KEY REFERENCES text_models(id) ON DELETE CASCADE,
                    asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    params_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    asset_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_jobs_portrait_mix
                    ON jobs(json_extract(params_json, '$.portraitMixId'))
                    WHERE json_extract(params_json, '$.portraitMixId') IS NOT NULL;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_portrait_retry
                    ON jobs(json_extract(params_json, '$.sourceJobId'))
                    WHERE json_extract(params_json, '$.portraitMixId') IS NOT NULL;
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            fragment_store.init_schema(conn)
            fragment_rejections.init_schema(conn)
            if "quotes_json" not in {r["name"] for r in conn.execute("PRAGMA table_info(text_models)")}:
                conn.execute("ALTER TABLE text_models ADD COLUMN quotes_json TEXT")
            if "kind" not in {r["name"] for r in conn.execute("PRAGMA table_info(text_models)")}:
                conn.execute("ALTER TABLE text_models ADD COLUMN kind TEXT NOT NULL DEFAULT 'model'")
            from server import text_models
            text_models.init_favorite_sources(conn)
            text_models.normalize_legacy_bodies(conn)
            if "source_kind" not in {r["name"] for r in conn.execute("PRAGMA table_info(mix_prompt_versions)")}:
                conn.execute("ALTER TABLE mix_prompt_versions ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'assets'")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(assets)")}
            if "prompt_hash" not in columns:
                conn.execute("ALTER TABLE assets ADD COLUMN prompt_hash TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_assets_prompt_hash ON assets(prompt_hash)")
            rows = conn.execute("SELECT id, prompt FROM assets WHERE prompt_hash IS NULL").fetchall()
            conn.executemany("UPDATE assets SET prompt_hash = ? WHERE id = ?",
                             [(prompt_hash(row["prompt"]), row["id"]) for row in rows])

            job_columns = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
            if "prompt_hash" not in job_columns:
                self._migrate_prompt_queue(conn)
            if "retry_root" not in job_columns:
                reference_queue.migrate(conn)
            if "prompt_hash" not in job_columns:
                for job in conn.execute("SELECT * FROM jobs WHERE mode IN ('text2img','img2img') AND status='failed'").fetchall():
                    self._sync_prompt_outcome(conn, job)
            fragment_store.migrate(conn)
            self._merge_model_tags(conn)

    def _merge_model_tags(self, conn: sqlite3.Connection) -> None:
        """Merge the former image-model category without changing asset order or prompt files."""
        rows = conn.execute("""SELECT id, image_path, tags_json FROM assets
            WHERE EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value='模特')""").fetchall()
        for row in rows:
            tags, _ = normalize_tags(json.loads(row["tags_json"]))
            folder = self.resolve_path(row["image_path"]).parent
            meta = folder / "meta.json"
            if folder.parent == self.assets_dir.resolve() and folder.name == row["id"] and meta.is_file():
                # Sync the owned sidecar first. A retry after an interrupted DB commit is idempotent.
                try:
                    data = json.loads(meta.read_text(encoding="utf-8"))
                except ValueError:
                    # Leave unreadable metadata intact, as the asset importer does.
                    data = None
                if isinstance(data, dict) and data.get("tags") != tags:
                    data["tags"] = tags
                    atomic_write_bytes(meta, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            conn.execute("UPDATE assets SET tags_json=? WHERE id=?", (json.dumps(tags, ensure_ascii=False), row["id"]))

    def _migrate_prompt_queue(self, conn: sqlite3.Connection) -> None:
        """Backfill failed image work only once, without consuming existing library items."""
        conn.execute("ALTER TABLE prompts ADD COLUMN source_job_id TEXT")
        conn.execute("ALTER TABLE jobs ADD COLUMN prompt_hash TEXT")
        conn.execute("ALTER TABLE jobs ADD COLUMN library_prompt TEXT")
        conn.execute("ALTER TABLE jobs ADD COLUMN prompt_image_saved INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX idx_jobs_prompt_status ON jobs(prompt_hash, status)")
        # Correct stale hashes in older libraries. A temporary key also handles swapped digests.
        items = conn.execute("SELECT id, prompt, prompt_hash FROM prompts ORDER BY created_at, rowid").fetchall()
        seen = set()
        corrected = []
        for item in items:
            digest = prompt_hash(item["prompt"])
            if digest in seen:
                conn.execute("DELETE FROM prompts WHERE id=?", (item["id"],))
            elif digest != item["prompt_hash"]:
                conn.execute("UPDATE prompts SET prompt_hash=? WHERE id=?", ("migrating-" + item["id"], item["id"]))
                corrected.append((digest, item["id"]))
            seen.add(digest)
        conn.executemany("UPDATE prompts SET prompt_hash=? WHERE id=?", corrected)

        jobs = conn.execute("SELECT id, prompt, status FROM jobs WHERE mode IN ('text2img','img2img')").fetchall()
        # Historical completed jobs may no longer have an asset_id after the owner deleted the image.
        conn.executemany("UPDATE jobs SET prompt_hash=?, prompt_image_saved=? WHERE id=?",
                         [(prompt_hash(j["prompt"]), int(j["status"] == "completed"), j["id"]) for j in jobs])

    def _sync_prompt_outcome(self, conn: sqlite3.Connection, job: sqlite3.Row) -> None:
        """Consume or recover exactly once for the most recently submitted terminal attempt."""
        if job["mode"] not in IMAGE_MODES or job["status"] not in ("completed", "failed"):
            return
        if not job["prompt"].translate(ZERO_WIDTH).strip():
            return
        if job["status"] == "completed" and not job["prompt_image_saved"]:
            return
        version = self._mix_version_for_job(conn, job)
        rejected = fragment_rejections.record_outcome(conn, job, version)
        if job["status"] == "completed" and job["asset_id"]:
            fragment_store.sync_liked_asset(conn, job["asset_id"])
        digest, root = job["prompt_hash"], job["retry_root"]
        latest = conn.execute("""
            SELECT id FROM jobs WHERE prompt_hash=? AND retry_root=?
                AND (status='failed' OR (status='completed' AND prompt_image_saved=1))
            ORDER BY julianday(created_at) DESC, rowid DESC LIMIT 1
        """, (digest, root)).fetchone()
        if latest is None or latest["id"] != job["id"]:
            return
        if job["status"] == "completed":
            conn.execute("DELETE FROM prompts WHERE prompt_hash=? AND retry_root=?", (digest, root))
            return
        if rejected:
            fragment_rejections.remove_rejected_pending(conn, job, version)
            return
        if fragment_rejections.request_blocked(conn, job["mode"], job["prompt"], json.loads(job["params_json"])):
            return
        body = job["library_prompt"] or job["prompt"]
        self._insert_prompt(conn, job["title"] or body[:40], body, "生图失败", digest, root)
        # A retry can change its references or execution policy without changing the text.
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")
        conn.execute("""UPDATE prompts SET source_job_id=?, updated_at=?
                        WHERE prompt_hash=? AND retry_root=? AND source_job_id IS NOT ?""",
                     (job["id"], now, digest, root, job["id"]))
        if version:
            # If the owner edited or deleted the original in flight, point its group
            # at the recovered queue entry while preserving the original receipt.
            conn.execute("""UPDATE mix_prompt_versions
                SET current_prompt_id=(SELECT id FROM prompts WHERE prompt_hash=? AND retry_root='')
                WHERE prompt_id=? AND prompt_hash=?""", (digest, version["prompt_id"], digest))

    def _image_saved(self, conn: sqlite3.Connection, mode: str, status: str, asset_id: str | None) -> bool:
        if mode not in IMAGE_MODES or status != "completed" or not asset_id:
            return False
        asset = conn.execute("SELECT image_path FROM assets WHERE id=?", (asset_id,)).fetchone()
        return bool(asset and self.resolve_path(asset["image_path"]).is_file())

    def get_prompt(self, prompt_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(f"SELECT {PROMPT_SELECT} FROM prompts WHERE id=?", (prompt_id,)).fetchone()
        return self._row_to_prompt(row) if row else None

    def get_prompt_by_text(self, prompt: str, *, text_only: bool = False) -> dict[str, Any] | None:
        with self._connect() as conn:
            rows = conn.execute(f"SELECT {PROMPT_SELECT},retry_root FROM prompts WHERE prompt_hash=? ORDER BY retry_root LIMIT 2",
                                (prompt_hash(prompt),)).fetchall()
        if not rows or ((text_only or len(rows) > 1) and rows[0]["retry_root"]):
            return None
        item = dict(rows[0])
        del item["retry_root"]
        return self._row_to_prompt(item)

    @staticmethod
    def _row_to_prompt(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["categories"] = _library_categories(item["title"], item["prompt"], item["source"], item.pop("categorySnapshot", None))
        return item

    def fragment_sources(self):
        with self._connect() as conn:
            conn.execute("BEGIN")
            return [row for row in fragment_store.active_sources(conn)
                    if row["parts"].keys() <= fragment_store.DIMENSIONS.keys()]

    def fragment_stats(self):
        with self._connect() as conn:
            conn.execute("BEGIN")
            return fragment_store.stats(conn)

    def fragment_blocks(self):
        with self._connect() as conn:
            conn.execute("BEGIN")
            assets = {r[0].removeprefix("asset:") for r in conn.execute(
                "SELECT id FROM fragment_sources WHERE kind='asset' AND restricted=1")}
            for source_id, digest in fragment_rejections.paused_sources(conn):
                if not source_id.startswith("asset:"):
                    continue
                asset_id = source_id.removeprefix("asset:")
                current = conn.execute("SELECT prompt_hash FROM assets WHERE id=?", (asset_id,)).fetchone()
                if current and current[0] == digest and not fragment_store.source_has_success(conn, source_id):
                    assets.add(asset_id)
            disabled = {r[0] for r in conn.execute("SELECT id FROM fragments WHERE disabled=1")}
            return assets, disabled

    def mix_source_prompts(self) -> list[dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT id, title, prompt, source FROM prompts WHERE retry_root='' ORDER BY updated_at DESC, rowid DESC")
            return [dict(row) for row in rows]

    def list_prompts(self, query: str = "", limit: int = 50, offset: int = 0,
                     *, mix_group: str | None = None, category: str = "") -> dict[str, Any]:
        query = query.strip()
        filters = []
        params = []
        if query:
            filters.append("(instr(lower(title), lower(?)) > 0 OR instr(lower(prompt), lower(?)) > 0 "
                           "OR instr(lower(source), lower(?)) > 0)")
            params.extend((query, query, query))
        if mix_group is not None:
            filters.append("""EXISTS (SELECT 1 FROM mix_prompt_versions v
                WHERE prompts.retry_root='' AND v.group_id=? AND v.current_prompt_id=prompts.id AND v.prompt_hash=prompts.prompt_hash)""")
            params.append(self._mix_uuid(mix_group))
        if category:
            filters.append(f"matches_category(title, prompt, source, {PROMPT_CATEGORY_SNAPSHOT})")
        where = "WHERE " + " AND ".join(filters) if filters else ""
        with self._connect() as conn:
            if category:
                conn.create_function("matches_category", 4, lambda *args: category in _library_categories(*args),
                                     deterministic=True)
            conn.execute("BEGIN")
            total = conn.execute(f"SELECT COUNT(*) FROM prompts {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT {PROMPT_SELECT} FROM prompts {where} "
                "ORDER BY updated_at DESC, rowid DESC LIMIT ? OFFSET ?", (*params, limit, offset),
            ).fetchall()
        return {"items": [self._row_to_prompt(row) for row in rows], "total": total}

    @staticmethod
    def _mix_uuid(value: Any) -> str:
        try:
            parsed = uuid.UUID(value) if isinstance(value, str) else None
            if parsed is None or parsed.version != 4:
                raise ValueError
            return str(parsed)
        except ValueError as exc:
            raise ValueError("混搭组和版本均须使用 UUID v4") from exc

    def intake_mix(self, group_id: str, items: list[dict[str, str]], *, source_kind: str = "assets") -> dict[str, Any]:
        group_id = self._mix_uuid(group_id)
        label = mix_source_label(source_kind)
        if not isinstance(items, list) or not 1 <= len(items) <= 8:
            raise ValueError("每次可收录 1 至 8 条混搭提示词")
        omitted = []
        receipts = []
        seen = set()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            group = conn.execute("SELECT source_kind FROM mix_prompt_versions WHERE group_id=? LIMIT 1",
                                 (group_id,)).fetchone()
            if group and group["source_kind"] != source_kind:
                raise PromptConflictError("混搭组已用于其他来源")
            for item in items:
                if not isinstance(item, dict) or set(item) - {"lineageToken"} != {"versionId", "title", "prompt"}:
                    raise ValueError("每个混搭版本都需要 versionId、title 和 prompt")
                version_id = self._mix_uuid(item["versionId"])
                if version_id in seen:
                    raise ValueError("混搭版本 ID 重复")
                seen.add(version_id)
                title = self._prompt_text(item["title"], "标题")
                prompt = self._prompt_text(item["prompt"], "提示词")
                content = json.dumps([title, prompt], ensure_ascii=False).encode("utf-8")
                fingerprint = hashlib.sha256(content).hexdigest()
                lineage = fragment_rejections.read_lineage(conn, item.get("lineageToken"), group_id, source_kind, version_id, prompt)
                if source_kind == "unified" and not lineage:
                    raise ValueError("缺少预览来源凭证")
                version = conn.execute("SELECT * FROM mix_prompt_versions WHERE version_id=?", (version_id,)).fetchone()
                if version is not None:
                    if version["group_id"] != group_id or version["content_hash"] != fingerprint:
                        raise PromptConflictError("混搭版本已收录，内容或分组发生冲突")
                    prompt_id, created = version["prompt_id"], bool(version["was_created"])
                else:
                    if source_kind == "unified" and fragment_rejections.unavailable_donors(conn, lineage[1]):
                        raise PromptConflictError("预览中有来源或片段已移出，请重新混搭")
                    blocked_mix = lineage and conn.execute(
                        "SELECT 1 FROM fragment_rejected_requests WHERE combo_key=? LIMIT 1", (lineage[0],)).fetchone()
                    if not blocked_mix and source_kind == "unified" and prompt.startswith("## "):
                        blocked_mix = lineage[0] in fragment_rejections.projected_blocks(conn)
                    if blocked_mix or fragment_rejections.request_blocked(conn, "text2img", prompt, {}):
                        omitted.append(version_id)
                        continue
                    digest = prompt_hash(prompt)
                    row = self._insert_prompt(conn, title.strip(), prompt, label, digest)
                    created = row is not None
                    if row is None:
                        row = conn.execute("SELECT id FROM prompts WHERE prompt_hash=? AND retry_root=''", (digest,)).fetchone()
                    prompt_id = row["id"]
                    active = conn.execute("""SELECT id FROM jobs WHERE prompt_hash=? AND retry_root=''
                        AND mode IN ('text2img','img2img') AND status IN ('queued','running')
                        ORDER BY rowid DESC LIMIT 1""", (digest,)).fetchone()
                    conn.execute("""INSERT INTO mix_prompt_versions
                        (version_id, group_id, prompt_id, current_prompt_id, prompt_hash, content_hash,
                         source_kind, was_created, reused_job_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                 (version_id, group_id, prompt_id, prompt_id, digest, fingerprint, source_kind, created,
                                  active["id"] if active else None))
                fragment_rejections.register_lineage(conn, lineage, version_id)
                receipts.append({"versionId": version_id, "promptId": prompt_id, "created": created})
        added = sum(item["created"] for item in receipts)
        result = {"groupId": group_id, "items": receipts, "added": added, "existing": len(receipts) - added}
        if omitted:
            result["omittedVersionIds"] = omitted
        return result

    def mix_versions(self, ids: list[str]) -> dict[str, dict[str, str]]:
        if not ids:
            return {}
        slots = ",".join("?" for _ in ids)
        with self._connect() as conn:
            rows = conn.execute(f"""SELECT version_id, current_prompt_id, prompt_hash, group_id FROM mix_prompt_versions
                                    WHERE version_id IN ({slots})""", ids).fetchall()
        return {row["version_id"]: {"promptId": row["current_prompt_id"], "promptHash": row["prompt_hash"],
                                    "groupId": row["group_id"]} for row in rows}

    def mix_source_kind(self, version_id: str) -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT source_kind FROM mix_prompt_versions WHERE version_id=?", (version_id,)).fetchone()
        # Cards created before automatic intake only had a request ID.
        return row["source_kind"] if row else "assets"

    def mix_version_for_prompt(self, prompt_id: str, prompt_text: str, *, mix_group: str | None = None) -> str | None:
        params = [prompt_id, prompt_hash(prompt_text)]
        condition = ""
        if mix_group is not None:
            condition = " AND group_id=?"
            params.append(self._mix_uuid(mix_group))
        with self._connect() as conn:
            row = conn.execute(f"""SELECT version_id FROM mix_prompt_versions
                WHERE current_prompt_id=? AND prompt_hash=?{condition} ORDER BY rowid LIMIT 1""", params).fetchone()
        return row["version_id"] if row else None

    @staticmethod
    def _latest_mix_job_rows(conn: sqlite3.Connection, ids: list[str]) -> list[sqlite3.Row]:
        slots = ",".join("?" for _ in ids)
        return conn.execute(f"""
                SELECT v.version_id, jobs.*, jobs.rowid AS submission FROM mix_prompt_versions v JOIN jobs ON jobs.rowid = (
                    SELECT MAX(candidate) FROM (
                        SELECT MAX(j.rowid) AS candidate FROM jobs j
                        WHERE j.mode='text2img' AND j.prompt_hash=v.prompt_hash
                            AND json_extract(j.params_json, '$.libraryPromptId') IN (v.prompt_id, v.current_prompt_id)
                        UNION ALL
                        SELECT MAX(j.rowid) FROM mix_prompt_versions alias JOIN jobs j
                            ON json_extract(j.params_json, '$.portraitMixId')=alias.version_id
                        WHERE alias.current_prompt_id=v.current_prompt_id AND alias.prompt_hash=v.prompt_hash
                            AND j.mode='text2img'
                        UNION ALL
                        SELECT MAX(j.rowid) FROM mix_prompt_versions alias JOIN jobs j ON j.id=alias.reused_job_id
                        WHERE alias.current_prompt_id=v.current_prompt_id AND alias.prompt_hash=v.prompt_hash AND j.mode='text2img'
                    )
                ) WHERE v.version_id IN ({slots})
            """, ids).fetchall()

    def latest_mix_version_jobs(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        if not ids:
            return {}
        with self._connect() as conn:
            rows = self._latest_mix_job_rows(conn, ids)
        return {row["version_id"]: self._row_to_job(row) for row in rows}

    def latest_consumed_mix_job(self, prompt_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            conn.execute("BEGIN")
            if conn.execute("SELECT 1 FROM prompts WHERE id=?", (prompt_id,)).fetchone():
                return None
            versions = conn.execute("""SELECT version_id FROM mix_prompt_versions
                WHERE current_prompt_id=? OR prompt_id=?""", (prompt_id, prompt_id)).fetchall()
            rows = self._latest_mix_job_rows(conn, [v["version_id"] for v in versions]) if versions else []
            row = max(rows, key=lambda r: r["submission"], default=None)
        return self._row_to_job(row) if row and row["status"] == "completed" and row["prompt_image_saved"] else None

    @staticmethod
    def _mix_version_for_job(conn: sqlite3.Connection, job: sqlite3.Row) -> sqlite3.Row | None:
        if job["mode"] == "img2img":
            return None
        params = json.loads(job["params_json"])
        return conn.execute("""SELECT * FROM mix_prompt_versions WHERE reused_job_id=? OR version_id=?
            OR (prompt_hash=? AND (current_prompt_id=? OR prompt_id=?))
            ORDER BY CASE WHEN version_id=? THEN 0 ELSE 1 END, rowid LIMIT 1""",
                            (job["id"], params.get("portraitMixId"), job["prompt_hash"],
                             params.get("libraryPromptId"), params.get("libraryPromptId"), params.get("portraitMixId"))).fetchone()

    def mix_version_for_job(self, job_id: str) -> str | None:
        with self._connect() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id=? AND mode IN ('text2img','img2img')", (job_id,)).fetchone()
            version = self._mix_version_for_job(conn, job) if job else None
        return version["version_id"] if version else None

    def mix_request_job(self, request_id: str, prompt_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("""SELECT r.prompt_id, jobs.* FROM mix_job_requests r JOIN jobs ON jobs.id=r.job_id
                WHERE r.request_id=?""", (request_id,)).fetchone()
        if row and row["prompt_id"] != prompt_id:
            raise PromptConflictError("请求标识已用于其他提示词")
        return self._row_to_job(row) if row else None

    def remember_mix_request(self, request_id: str, prompt_id: str, job_id: str) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""INSERT INTO mix_job_requests(request_id, prompt_id, job_id) VALUES (?, ?, ?)
                ON CONFLICT(request_id) DO NOTHING""", (request_id, prompt_id, job_id))
            saved = conn.execute("SELECT prompt_id, job_id FROM mix_job_requests WHERE request_id=?", (request_id,)).fetchone()
            if saved["prompt_id"] != prompt_id or saved["job_id"] != job_id:
                raise PromptConflictError("请求标识已用于其他生图任务")

    @staticmethod
    def _prompt_text(value: Any, field: str) -> str:
        if not isinstance(value, str) or not value.translate(ZERO_WIDTH).strip():
            raise ValueError(f"{field}必须是非空文本")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"{field}包含无效的 Unicode 字符") from exc
        return value

    @staticmethod
    def _insert_prompt(conn: sqlite3.Connection, title: str, prompt: str, source: str, digest: str, retry_root: str = "") -> sqlite3.Row | None:
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")
        row = conn.execute(
            "INSERT INTO prompts (id, title, prompt, source, prompt_hash, created_at, updated_at, retry_root) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(prompt_hash, retry_root) DO NOTHING "
            f"RETURNING {PROMPT_COLUMNS}, NULL AS activeJobId", (str(uuid.uuid4()), title, prompt, source, digest, now, now, retry_root),
        ).fetchone()
        return row

    def _add_library_prompt(self, conn, title, prompt, source):
        digest = prompt_hash(prompt)
        if TRUEJPEG_SOURCE.search(title) or TRUEJPEG_SOURCE.search(source) or TRUEJPEG_SOURCE.search(prompt):
            # Reimporting a source already queued under its original wording must
            # not replace it, especially while an image job still owns that row.
            existing = conn.execute(f"SELECT {PROMPT_SELECT} FROM prompts WHERE prompt_hash=? AND retry_root=''", (digest,)).fetchone()
            if existing:
                return existing, False
            prompt = clean_image_prompt(prompt)
            digest = prompt_hash(prompt)
        row = self._insert_prompt(conn, title, prompt, source, digest)
        if row is not None:
            return row, True
        return conn.execute(f"SELECT {PROMPT_SELECT} FROM prompts WHERE prompt_hash=? AND retry_root=''", (digest,)).fetchone(), False

    def create_prompt(self, title: str, prompt: str) -> dict[str, Any]:
        title = self._prompt_text(title, "标题").strip()
        prompt = self._prompt_text(prompt, "提示词")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row, created = self._add_library_prompt(conn, title, prompt, "手动")
            item = self._row_to_prompt(row)
            if not created:
                item["deduplicated"] = True
            return item

    def create_prompts(self, items: Any, mode: str) -> dict[str, Any]:
        if mode not in ("manual", "ai"):
            raise ValueError("保存方式必须为 manual 或 ai")
        if not isinstance(items, list) or not 1 <= len(items) <= 100:
            raise ValueError("一次可保存 1 至 100 条提示词")
        source = "AI 生成" if mode == "ai" else "手动"
        saved = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for index, item in enumerate(items, start=1):
                if not isinstance(item, dict) or set(item) != {"title", "prompt"}:
                    raise ValueError(f"第 {index} 条需包含 title 和 prompt 两个字段")
                title = self._prompt_text(item["title"], f"第 {index} 条标题").strip()
                prompt = self._prompt_text(item["prompt"], f"第 {index} 条提示词")
                row, created = self._add_library_prompt(conn, title, prompt, source)
                if created:
                    saved.append(self._row_to_prompt(row))
        return {"items": saved, "skipped": len(items) - len(saved)}

    def save_job_drafts(self, job_id: str, items: Any) -> dict[str, Any]:
        """Save selected drafts and mark their positions in the same transaction."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute("SELECT mode, status, params_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                raise KeyError(job_id)
            if job["mode"] != "prompt_drafts" or job["status"] not in ("completed", "partial"):
                raise PromptConflictError("请选择已生成的提示词草稿")
            params = json.loads(job["params_json"])
            drafts = params.get("drafts")
            if not isinstance(drafts, list) or not drafts:
                raise PromptConflictError("任务没有可保存的草稿")
            if not isinstance(items, list) or not 1 <= len(items) <= len(drafts):
                raise ValueError("请选择此任务中的草稿")
            saved_indexes = set(params.get("savedIndexes", []))
            requested = set()
            saved = []
            for item in items:
                if not isinstance(item, dict) or set(item) != {"index", "title", "prompt"}:
                    raise ValueError("每条草稿需要 index、title 和 prompt")
                index = item["index"]
                if type(index) is not int or not 0 <= index < len(drafts) or index in requested:
                    raise ValueError("草稿序号无效或重复")
                requested.add(index)
                title = self._prompt_text(item["title"], "标题").strip()
                prompt = self._prompt_text(item["prompt"], "提示词")
                if index not in saved_indexes:
                    row = self._insert_prompt(conn, title, prompt, "AI 生成", prompt_hash(prompt))
                    if row is not None:
                        saved.append(self._row_to_prompt(row))
            if requested - saved_indexes:
                saved_indexes.update(requested)
                params["savedIndexes"] = sorted(saved_indexes)
                conn.execute(
                    "UPDATE jobs SET params_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(params, ensure_ascii=False), utc_now(), job_id),
                )
            return {"items": saved, "skipped": len(items) - len(saved), "savedIndexes": sorted(saved_indexes)}

    def update_prompt(self, prompt_id: str, fields: dict[str, Any], *,
                      expected_updated_at: str | None = None) -> dict[str, Any] | None:
        if not fields or fields.keys() - {"title", "prompt"}:
            raise ValueError("可修改的字段为 title 和 prompt")
        title = self._prompt_text(fields["title"], "标题").strip() if "title" in fields else None
        prompt = self._prompt_text(fields["prompt"], "提示词") if "prompt" in fields else None
        digest = prompt_hash(prompt) if prompt is not None else None
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT source_job_id, retry_root, updated_at FROM prompts WHERE id=?",
                               (prompt_id,)).fetchone()
            if old is None:
                return None
            if expected_updated_at is not None and old["updated_at"] != expected_updated_at:
                raise PromptConflictError("此提示词已在其他页面修改，请复制当前草稿，刷新后核对。")
            if digest is not None:
                existing = conn.execute("SELECT id FROM prompts WHERE prompt_hash=? AND id<>? AND retry_root=?",
                                        (digest, prompt_id, old["retry_root"])).fetchone()
                if existing:
                    # Preserve the canonical title and retain a recovered reference if only the edited item has one.
                    if old["source_job_id"]:
                        conn.execute("UPDATE prompts SET source_job_id=?, updated_at=? WHERE id=? AND source_job_id IS NULL",
                                     (old["source_job_id"], now, existing["id"]))
                    fragment_store.forget_source(conn, prompt_id)
                    conn.execute("DELETE FROM prompts WHERE id=?", (prompt_id,))
                    row = conn.execute(f"SELECT {PROMPT_SELECT} FROM prompts WHERE id=?", (existing["id"],)).fetchone()
                    return {**self._row_to_prompt(row), "deduplicated": True}
            conn.execute(
                "UPDATE prompts SET title=COALESCE(?, title), prompt=COALESCE(?, prompt), "
                "prompt_hash=COALESCE(?, prompt_hash), updated_at=? WHERE id=?",
                (title, prompt, digest, now, prompt_id),
            )
            row = conn.execute(f"SELECT {PROMPT_SELECT} FROM prompts WHERE id=?", (prompt_id,)).fetchone()
            return self._row_to_prompt(row)

    def delete_prompt(self, prompt_id: str) -> bool:
        with self._connect() as conn:
            removed = conn.execute("DELETE FROM prompts WHERE id=?", (prompt_id,)).rowcount == 1
            if removed:
                fragment_store.forget_source(conn, prompt_id)
            return removed

    def delete_selected_prompts(self, items: list[dict[str, str]]) -> list[dict[str, str]]:
        results = []
        deleted = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for item in items:
                pid = item["id"]
                row = conn.execute(f"SELECT updated_at, ({ACTIVE_PROMPT_JOB}) AS active FROM prompts WHERE id=?",
                                   (pid,)).fetchone()
                if row is None:
                    result = {"status": "missing"}
                elif row["updated_at"] != item["updatedAt"]:
                    result = {"status": "changed", "error": "提示词已修改，请重新勾选"}
                elif row["active"]:
                    result = {"status": "busy", "error": "正在生图，已保留"}
                else:
                    deleted.append((pid,))
                    result = {"status": "deleted"}
                results.append({"id": pid, **result})
            if deleted:
                conn.executemany("DELETE FROM prompts WHERE id=?", deleted)
                conn.executemany("DELETE FROM fragment_sources WHERE id=? AND restricted=0", deleted)
                fragment_store.prune_unused(conn)
        return results

    def import_prompts(self, entries: Iterable[dict[str, str]]) -> dict[str, int]:
        """Record original hashes with their inserts so reruns respect later user edits and deletions."""
        inserted = 0
        skipped = 0
        with self._connect() as conn:
            for entry in entries:
                title = self._prompt_text(entry.get("title"), "标题").strip()
                prompt = self._prompt_text(entry.get("prompt"), "提示词")
                source = self._prompt_text(entry.get("source"), "来源").strip()
                digest = prompt_hash(prompt)
                recorded = conn.execute(
                    "INSERT INTO prompt_import_history(prompt_hash) VALUES (?) ON CONFLICT(prompt_hash) DO NOTHING",
                    (digest,),
                ).rowcount
                if not recorded:
                    skipped += 1
                    continue
                _, created = self._add_library_prompt(conn, title, prompt, source)
                if created:
                    inserted += 1
                else:
                    skipped += 1
        return {"inserted": inserted, "skipped": skipped}

    @staticmethod
    def _row_to_asset(row: sqlite3.Row) -> dict[str, Any]:
        tags = json.loads(row["tags_json"] or "[]")
        params = json.loads(row["params_json"] or "{}")
        return {
            "id": row["id"],
            "title": row["title"],
            "prompt": row["prompt"],
            "hasPrompt": bool(row["has_prompt"]),
            "mode": row["mode"],
            "sourceGroup": row["source_group"],
            "imagePath": row["image_path"],
            "promptPath": row["prompt_path"],
            "metaPath": row["meta_path"],
            "imageUrl": f"/api/assets/{row['id']}/image",
            "sha256": row["sha256"],
            "mime": row["mime"],
            "width": row["width"],
            "height": row["height"],
            "byteSize": row["byte_size"],
            "starred": bool(row["starred"]),
            "liked": bool(row["liked"]),
            "tags": tags,
            "params": params,
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "mode": row["mode"],
            "title": row["title"],
            "prompt": row["prompt"],
            "params": json.loads(row["params_json"] or "{}"),
            "status": row["status"],
            "error": row["error"],
            "assetId": row["asset_id"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def save_bundle_asset(
        self,
        *,
        asset_id: str | None = None,
        title: str,
        prompt: str,
        image_bytes: bytes,
        mode: str = "text2img",
        source_group: str = "工作台生成",
        params: dict[str, Any] | None = None,
        starred: bool = False,
        liked: bool | None = None,
        tags: list[str] | None = None,
        created_at: str | None = None,
        complete_job_id: str | None = None,
    ) -> dict[str, Any]:
        """Publish a bundle, its optional task result and queue changes together."""
        ext, mime, width, height = detect_image_info(image_bytes)
        aid = asset_id or str(uuid.uuid4())
        sha = hashlib.sha256(image_bytes).hexdigest()
        now = created_at or utc_now()
        clean_tags, liked_int = normalize_tags(tags, liked=liked)
        starred_int = 1 if starred else 0
        params_obj = params or {}
        if complete_job_id:
            params_obj = {**params_obj, "jobId": complete_job_id}

        meta_payload = {
            "id": aid,
            "title": title,
            "mode": mode,
            "sourceGroup": source_group,
            "sha256": sha,
            "mime": mime,
            "width": width,
            "height": height,
            "starred": bool(starred_int),
            "liked": bool(liked_int),
            "tags": clean_tags,
            "params": params_obj,
            "createdAt": now,
            "updatedAt": now,
        }
        name = f"image.{ext}"
        with DB_LOCK, self._connect() as conn:
            asset_bundles.stage(conn, self.assets_dir, meta_payload, name, image_bytes, prompt, atomic_write_bytes)
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    asset_bundles.publish(self, conn, meta_payload, prompt, name, len(image_bytes))
                    if complete_job_id:
                        self._complete_image(conn, complete_job_id, aid, params_obj)
                    row = conn.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone()
                    result = self._row_to_asset(row)
            except Exception as exc:
                # The durable journal survived rollback. Treat this as a pending
                # publication even when a downstream queue update caused the error.
                raise BundleIndexError("图片已保存，资产尚未入库。请扫描工作区或重启工作台恢复，无需重新生成。") from exc
        return result

    def recover_asset_writes(self, *, startup=False) -> tuple[set[str], list[str]]:
        """Only replay journaled writes. A live worker still owns its running task during scans."""
        recovered = set()
        warnings = []
        with DB_LOCK, self._connect() as conn:
            rows = conn.execute("SELECT * FROM asset_writes").fetchall()
            for row in rows:
                try:
                    meta, prompt, size = asset_bundles.read_pending(self.assets_dir, row)
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        job = None
                        if row["job_id"]:
                            job = conn.execute("SELECT * FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
                            if job and job["status"] == "running" and not startup:
                                continue
                            if (not job or job["mode"] not in IMAGE_MODES or job["mode"] != meta["mode"]
                                    or job["status"] not in ("running", "unknown", "failed")
                                    or job["asset_id"] or job["prompt_image_saved"]
                                    or json.loads(job["params_json"]).get("effectiveImagePrompt", job["prompt"]) != prompt):
                                raise ValueError("任务与待恢复的成片不匹配")
                        asset_bundles.publish(self, conn, meta, prompt, row["image_name"], size)
                        if job:
                            self._complete_image(conn, job["id"], row["id"], meta["params"])
                    recovered.add(row["id"])
                except (ValueError, OSError, sqlite3.Error) as exc:
                    warnings.append(f"{row['id']} 暂未恢复（{type(exc).__name__}）")
        return recovered, warnings

    def _complete_image(self, conn, job_id, asset_id, params):
        # The asset stores the back-link and display copies of the reference
        # metadata. The job already holds its ordered retry references.
        job = conn.execute("SELECT params_json FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not job:
            raise ValueError("找不到成片对应的任务")
        # JSON Merge Patch removes keys with null values. A null baseAssetId
        # must survive for jobs backed by an upload rather than a library asset.
        fields = json.loads(job["params_json"])
        fields.update((k, v) for k, v in params.items() if k not in ("references", "jobId"))
        updated = conn.execute(
            "UPDATE jobs SET status='completed', asset_id=?, prompt_image_saved=1, error='', "
            "params_json=?, updated_at=? WHERE id=? "
            "AND mode IN ('text2img','img2img') AND status IN ('running','unknown','failed') "
            "AND (asset_id IS NULL OR asset_id=?)",
            (asset_id, json.dumps(fields, ensure_ascii=False), utc_now(), job_id, asset_id),
        )
        if updated.rowcount != 1:
            raise ValueError("任务状态与成片不匹配")
        completed = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        self._sync_prompt_outcome(conn, completed)

    def upsert_imported_asset(
        self,
        *,
        asset_id: str,
        title: str,
        prompt: str,
        mode: str,
        source_group: str,
        image_path: Path,
        prompt_path: str = "",
        meta_path: str = "",
        sha256: str,
        mime: str,
        width: int | None,
        height: int | None,
        byte_size: int,
        params: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        starred: bool = False,
        liked: bool = False,
        created_at: str,
        native: bool = False,
    ) -> str:
        """Insert or refresh an imported asset without overwriting user stars/likes/edited prompts."""
        clean_tags, liked_int = normalize_tags(tags, liked=liked)
        now = utc_now()
        with DB_LOCK, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # The scanner may have read an image immediately before a concurrent deletion.
            if not image_path.is_file() or conn.execute(
                "SELECT 1 FROM asset_writes WHERE id=? UNION ALL SELECT 1 FROM asset_deletions WHERE id=?",
                (asset_id, asset_id),
            ).fetchone():
                return "skipped"
            existing = conn.execute(
                "SELECT id, has_prompt, image_path FROM assets WHERE id=?", (asset_id,),
            ).fetchone()
            if not native and existing is None:
                existing = conn.execute(
                    "SELECT id, has_prompt, image_path FROM assets WHERE sha256=? ORDER BY rowid LIMIT 1",
                    (sha256,),
                ).fetchone()
                if existing and (self.resolve_path(existing["image_path"]).is_relative_to(self.assets_dir.resolve())
                                 or conn.execute("SELECT 1 FROM asset_deletions WHERE id=?", (existing["id"],)).fetchone()):
                    return "skipped"
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO assets (
                        id, title, prompt, prompt_hash, has_prompt, mode, source_group,
                        image_path, prompt_path, meta_path, sha256, mime,
                        width, height, byte_size, starred, liked,
                        tags_json, params_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        asset_id,
                        title,
                        prompt,
                        prompt_hash(prompt),
                        1 if prompt else 0,
                        mode,
                        source_group,
                        self.to_stored_path(image_path),
                        prompt_path,
                        meta_path,
                        sha256,
                        mime,
                        width,
                        height,
                        byte_size,
                        1 if starred else 0,
                        liked_int,
                        json.dumps(clean_tags, ensure_ascii=False),
                        json.dumps(params or {}, ensure_ascii=False),
                        created_at,
                        now,
                    ),
                )
                return "inserted"

            # A cleared native prompt is an edit too. Its sidecar may still have
            # the previous version if the last sync failed after SQLite committed.
            updates: dict[str, Any] = {}
            if not native and not existing["has_prompt"] and prompt:
                updates["prompt"] = prompt
                updates["prompt_hash"] = prompt_hash(prompt)
                updates["has_prompt"] = 1
            if not self.resolve_path(existing["image_path"]).is_file() and image_path.is_file():
                updates["image_path"] = self.to_stored_path(image_path)
            if updates:
                updates["updated_at"] = now
                clauses = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE assets SET {clauses} WHERE id = ?",
                    [*updates.values(), existing["id"]],
                )
                return "updated"
            return "skipped"

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
        return self._row_to_asset(row) if row else None

    def has_prompt_hash(self, digest: str) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM assets WHERE prompt_hash = ? LIMIT 1", (digest,)).fetchone() is not None

    def list_asset_prompts(self) -> list[str]:
        with self._connect() as conn:
            return [row["prompt"] for row in conn.execute("SELECT prompt FROM assets WHERE has_prompt = 1")]

    def update_asset(
        self,
        asset_id: str,
        *,
        starred: bool | None = None,
        liked: bool | None = None,
        tags: list[str] | None = None,
        add_tag: str = "",
        remove_tag: str = "",
        title: str | None = None,
        prompt: str | None = None,
        expected_prompt: str | None = None,
        params_update: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with DB_LOCK, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
            if row is None:
                return None
            if expected_prompt is not None and row["prompt"] != expected_prompt:
                raise PromptConflictError("当前 Prompt 已有更新，请重新打开预览后再保存。")
            new_title = title.strip() if isinstance(title, str) and title.strip() else row["title"]
            new_prompt = prompt if prompt is not None else row["prompt"]
            new_starred = row["starred"] if starred is None else (1 if starred else 0)
            params_json = row["params_json"]
            if params_update:
                params = json.loads(params_json or "{}")
                params_json = json.dumps({**params, **params_update}, ensure_ascii=False)

            current_tags = json.loads(row["tags_json"] or "[]")
            if add_tag or remove_tag:
                tags = list(current_tags if tags is None else tags)
                if add_tag == "喜欢":
                    liked = True
                elif add_tag and add_tag not in tags:
                    tags.append(add_tag)
                if remove_tag == "喜欢":
                    liked = False
                elif remove_tag:
                    tags = [tag for tag in tags if tag != remove_tag]
            if tags is not None:
                new_tags, derived_liked = normalize_tags(tags, liked=liked if liked is not None else bool(row["liked"]))
                new_liked = derived_liked
            else:
                new_tags = current_tags
                new_liked = row["liked"] if liked is None else (1 if liked else 0)

            now = utc_now()
            conn.execute(
                """
                UPDATE assets
                SET title = ?, prompt = ?, prompt_hash = ?, has_prompt = ?, starred = ?, liked = ?, tags_json = ?, params_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_prompt,
                    prompt_hash(new_prompt),
                    1 if new_prompt else 0,
                    new_starred,
                    new_liked,
                    json.dumps(new_tags, ensure_ascii=False),
                    params_json,
                    now,
                    asset_id,
                ),
            )
            updated = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
            if row["liked"] != new_liked or new_liked and (prompt is not None or title is not None):
                fragment_store.sync_liked_asset(conn, asset_id)
            conn.commit()
            asset = self._row_to_asset(updated)
            try:
                self._sync_bundle_files(asset, sync_prompt=prompt is not None)
            except OSError as exc:
                raise BundleSyncError("已更新资产库，但对应文件同步失败。请检查文件权限后重新保存。") from exc
            return asset

    def sync_asset_bundle(self, asset_id: str) -> dict[str, Any] | None:
        with DB_LOCK:
            asset = self.get_asset(asset_id)
            if asset is None:
                return None
            try:
                self._sync_bundle_files(asset, sync_prompt=True)
            except OSError as exc:
                raise BundleSyncError("资产文件同步失败，请检查文件权限后重试。") from exc
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE jobs SET status = 'completed', error = '', updated_at = ?
                    WHERE status = 'partial' AND id = (
                        SELECT id FROM jobs WHERE mode = 'ai_describe' AND asset_id = ?
                        ORDER BY created_at DESC, rowid DESC LIMIT 1
                    )
                    """, (utc_now(), asset_id),
                )
            return asset

    def _deletion_targets(self, row: sqlite3.Row) -> list[tuple[Path, bool]]:
        """Resolve the full set before deleting anything. Only owned directories are recursive."""
        targets = []
        if "live_job_id" in row.keys() and row["live_job_id"]:
            targets.append((self.db_path.parent / "asset-live" / (row["live_job_id"] + ".mp4"), False))
        image = self.resolve_path(row["image_path"])
        bundle = (self.assets_dir / row["id"]).resolve()
        if image.parent == bundle and bundle.parent == self.assets_dir.resolve() and bundle.name == row["id"]:
            return targets + [(bundle, True)]
        boundary = (self.workspace_root / "资产").resolve() if self.workspace_root else self.assets_dir.resolve()
        if boundary not in image.parents:
            raise PermissionError("图片不在工作区资产目录内")
        targets.append((image, False))
        if row["prompt_path"]:
            prompt = self.resolve_path(row["prompt_path"])
            if boundary in prompt.parents and prompt.suffix.lower() == ".txt" and prompt.stem == image.stem:
                targets.append((prompt, False))
        return targets

    def _remove_asset_files(self, row: sqlite3.Row) -> None:
        for path, recursive in self._deletion_targets(row):
            if not recursive:
                path.unlink(missing_ok=True)
                continue
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                if path.exists():
                    raise

    @staticmethod
    def _finish_asset_deletion(conn, asset_id):
        conn.execute("UPDATE jobs SET asset_id=NULL WHERE asset_id=?", (asset_id,))
        conn.execute("DELETE FROM assets WHERE id=?", (asset_id,))
        fragment_store.forget_source(conn, "asset:" + asset_id)

    def _recover_asset_deletions(self, conn):
        # Startup must never remove files on behalf of a previous attempt.
        rows = conn.execute("SELECT a.* FROM assets a JOIN asset_deletions d ON d.id=a.id").fetchall()
        for row in rows:
            try:
                for path, _ in self._deletion_targets(row):
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        continue
                    break
                else:
                    self._finish_asset_deletion(conn, row["id"])
            except OSError:
                continue  # A missing permission is not evidence of deletion.

    def delete_asset(self, asset_id: str) -> dict[str, Any] | None:
        with DB_LOCK, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
            if row is None:
                return None
            # Keep all references until the filesystem operation succeeds. A retry is
            # safe after a partial rmtree or a crash before the final SQLite commit.
            conn.execute("INSERT OR IGNORE INTO asset_deletions(id) VALUES(?)", (asset_id,))
            conn.commit()
            try:
                self._remove_asset_files(row)
            except OSError as exc:
                raise AssetDeleteError("资产文件未完全删除，已保留资产记录和关联。请检查文件权限后重试删除。") from exc
            conn.execute("BEGIN IMMEDIATE")
            self._finish_asset_deletion(conn, asset_id)
        return self._row_to_asset(row)

    def delete_selected_assets(self, asset_ids: list[str]) -> dict[str, Any]:
        """Delete multiple assets in one pass, returning deleted and missing IDs."""
        deleted_ids: list[str] = []
        missing_ids: list[str] = []
        failed_ids = []
        for aid in dict.fromkeys(str(x).strip() for x in asset_ids if str(x).strip()):
            try:
                res = self.delete_asset(aid)
            except (AssetDeleteError, sqlite3.Error):
                failed_ids.append(aid)
                continue
            if res is None:
                missing_ids.append(aid)
            else:
                deleted_ids.append(aid)
        result = {"deletedCount": len(deleted_ids), "deletedIds": deleted_ids, "missingIds": missing_ids}
        if failed_ids:
            result["failedIds"] = failed_ids
        return result

    def update_selected_assets(
        self,
        asset_ids: list[str],
        *,
        starred: bool | None = None,
        liked: bool | None = None,
        add_tag: str | None = None,
        remove_tag: str | None = None,
    ) -> dict[str, Any]:
        """Update star, like, or tag across selected assets."""
        updated_ids: list[str] = []
        missing_ids: list[str] = []
        clean_add = add_tag.strip() if isinstance(add_tag, str) else ""
        clean_remove = remove_tag.strip() if isinstance(remove_tag, str) else ""

        failed_ids, unsynced_ids = [], []
        for aid in dict.fromkeys(str(x).strip() for x in asset_ids if str(x).strip()):
            try:
                updated = self.update_asset(aid, starred=starred, liked=liked, add_tag=clean_add, remove_tag=clean_remove)
            except BundleSyncError:
                # update_asset commits before synchronizing the files.
                updated_ids.append(aid)
                unsynced_ids.append(aid)
                continue
            except sqlite3.Error:
                failed_ids.append(aid)
                continue
            if updated is None:
                missing_ids.append(aid)
            else:
                updated_ids.append(aid)
        result = {"updatedCount": len(updated_ids), "updatedIds": updated_ids, "missingIds": missing_ids}
        if failed_ids:
            result["failedIds"] = failed_ids
        if unsynced_ids:
            result["unsyncedIds"] = unsynced_ids
        return result

    def _sync_bundle_files(self, asset: dict[str, Any], *, sync_prompt: bool) -> None:
        """If the asset resides inside assets_dir/<id>/, keep prompt.txt and meta.json in sync."""
        bundle_dir = (self.assets_dir / asset["id"]).resolve()
        try:
            image_p = self.resolve_path(asset["imagePath"])
            is_local_bundle = image_p.parent == bundle_dir
        except OSError:
            is_local_bundle = False
        if not is_local_bundle:
            return
        prompt_file = bundle_dir / "prompt.txt"
        meta_file = bundle_dir / "meta.json"
        if sync_prompt:
            atomic_write_bytes(prompt_file, asset["prompt"].encode("utf-8"))
        meta_payload = {
            "id": asset["id"],
            "title": asset["title"],
            "mode": asset["mode"],
            "sourceGroup": asset["sourceGroup"],
            "sha256": asset["sha256"],
            "mime": asset["mime"],
            "width": asset["width"],
            "height": asset["height"],
            "starred": asset["starred"],
            "liked": asset["liked"],
            "tags": asset["tags"],
            "params": asset["params"],
            "createdAt": asset["createdAt"],
            "updatedAt": asset["updatedAt"],
        }
        atomic_write_bytes(
            meta_file,
            (json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )

    def list_assets(
        self,
        *,
        query: str = "",
        starred: bool | None = None,
        liked: bool | None = None,
        tag: str | Iterable[str] = "",
        category: str = "",
        source_group: str = "",
        mode: str = "",
        has_prompt: bool | None = None,
        sort: str = "newest",
        limit: int | None = 200,
        offset: int = 0,
        compact: bool = False,
    ) -> dict[str, Any]:
        where: list[str] = []
        args: list[Any] = []
        if starred is True:
            where.append("starred = 1")
        elif starred is False:
            where.append("starred = 0")
        if liked is True:
            where.append("liked = 1")
        elif liked is False:
            where.append("liked = 0")
        raw_tags = [tag] if isinstance(tag, str) else tag
        required_tags = {name.strip() for name in raw_tags if name.strip()}
        if "喜欢" in required_tags:
            required_tags.remove("喜欢")
            where.append("liked = 1")
        if required_tags:
            # Every requested tag must occur in this asset's tag array.
            where.append(
                "NOT EXISTS (SELECT value FROM json_each(?) "
                "EXCEPT SELECT value FROM json_each(assets.tags_json))"
            )
            args.append(json.dumps(sorted(required_tags), ensure_ascii=False))
        if source_group:
            where.append("source_group = ?")
            args.append(source_group)
        if category == UNCATEGORIZED:
            slots = ", ".join("?" for _ in CONTENT_CATEGORIES)
            where.append(f"NOT EXISTS (SELECT 1 FROM json_each(assets.tags_json) WHERE value IN ({slots}))")
            args.extend(CONTENT_CATEGORIES)
        elif category:
            where.append("EXISTS (SELECT 1 FROM json_each(assets.tags_json) WHERE value = ?)")
            args.append(category)
        if mode:
            where.append("mode = ?")
            args.append(mode)
        if has_prompt is True:
            where.append("has_prompt = 1")
        elif has_prompt is False:
            where.append("has_prompt = 0")

        order_sql = {
            "newest": "created_at DESC, rowid DESC",
            "oldest": "created_at ASC, rowid ASC",
            "starred": "starred DESC, liked DESC, created_at DESC, rowid DESC",
        }.get(sort, "created_at DESC, rowid DESC")

        filters = " WHERE " + " AND ".join(where) if where else ""
        terms = [t.casefold() for t in query.strip().split() if t.strip()]
        columns = "*"
        if compact:
            columns = "id, title, has_prompt"
            if terms:
                columns += ", prompt, source_group, mode, tags_json, liked, starred"
        sorted_assets = f"SELECT {columns} FROM assets{filters} ORDER BY {order_sql}"
        filtered_tag_counts: Counter[str] = Counter()
        total = 0

        def serialize_asset(row):
            if compact:
                return {"id": row["id"], "title": row["title"], "hasPrompt": bool(row["has_prompt"])}
            return self._row_to_asset(row)

        with self._connect() as conn:
            conn.execute("BEGIN")
            if not terms:
                page = conn.execute(f"{sorted_assets} LIMIT ? OFFSET ?", [*args, -1 if limit is None else limit, offset])
                items = [serialize_asset(row) for row in page]
                if where and compact:
                    total = (len(items) if limit is None and not offset
                             else conn.execute(f"SELECT COUNT(*) FROM assets{filters}", args).fetchone()[0])
                elif where:
                    for row in conn.execute(f"SELECT tags_json FROM assets{filters}", args):
                        filtered_tag_counts.update(json.loads(row["tags_json"] or "[]"))
                        total += 1
            else:
                items = []
                for row in conn.execute(sorted_assets, args):
                    tags = json.loads(row["tags_json"] or "[]")
                    haystack = " ".join(
                        [
                            row["title"], row["prompt"], row["source_group"], row["mode"], " ".join(tags),
                            "喜欢" if row["liked"] else "", "标星" if row["starred"] else "",
                        ]
                    ).casefold()
                    if not all(term in haystack for term in terms):
                        continue
                    if not compact:
                        filtered_tag_counts.update(tags)
                    if offset <= total and (limit is None or total < offset + limit):
                        items.append(serialize_asset(row))
                    total += 1
            all_rows = conn.execute("SELECT starred, liked, has_prompt, source_group, tags_json FROM assets").fetchall()

        group_counts: dict[str, int] = {}
        tag_counts: Counter[str] = Counter()
        category_counts = dict.fromkeys((*CONTENT_CATEGORIES, UNCATEGORIZED), 0)
        total_starred = 0
        total_liked = 0
        total_with_prompt = 0
        for r in all_rows:
            total_starred += int(r["starred"])
            total_liked += int(r["liked"])
            total_with_prompt += int(r["has_prompt"])
            g = r["source_group"]
            group_counts[g] = group_counts.get(g, 0) + 1
            tags = json.loads(r["tags_json"] or "[]")
            categories = set(tags).intersection(CONTENT_CATEGORIES)
            for name in categories or (UNCATEGORIZED,):
                category_counts[name] += 1
            if not compact:
                tag_counts.update(tags)

        if not where and not terms:
            filtered_tag_counts = tag_counts
            total = len(all_rows)

        result = {
            "items": items,
            "total": total,
            "stats": {
                "total": len(all_rows),
                "starred": total_starred,
                "liked": total_liked,
                "withPrompt": total_with_prompt,
            },
            "groups": [{"name": k, "count": v} for k, v in sorted(group_counts.items())],
            "categoryCounts": category_counts,
        }
        if not compact:
            result["filteredTagCounts"] = dict(filtered_tag_counts)
            result["tags"] = [{"name": k, "count": v} for k, v in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        return result

    def create_job(
        self,
        *,
        job_id: str | None = None,
        mode: str,
        title: str,
        prompt: str,
        params: dict[str, Any] | None = None,
        status: str = "queued",
        error: str = "",
        asset_id: str | None = None,
        created_at: str | None = None,
        expected_library_revision: str | None = None,
    ) -> dict[str, Any]:
        jid = job_id or str(uuid.uuid4())
        outfit_action = (params or {}).get("outfitAction")
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds") if outfit_action else utc_now()
        with DB_LOCK, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            digest = prompt_hash(prompt) if mode in IMAGE_MODES else None
            root = reference_queue.retry_root(conn, jid, mode, params or {})
            library_body = None
            library_id = (params or {}).get("libraryPromptId")
            if library_id and status == "queued":
                digest = (params or {}).get("libraryPromptHash") or digest
                saved = conn.execute(f"SELECT prompt, prompt_hash, updated_at, retry_root, ({ACTIVE_PROMPT_JOB}) AS active FROM prompts WHERE id=?",
                                     (library_id,)).fetchone()
                if saved is None or saved["prompt_hash"] != digest or (saved["retry_root"] and saved["retry_root"] != root):
                    raise PromptConflictError("提示词已更新或移出，请刷新列表")
                if expected_library_revision is not None and saved["updated_at"] != expected_library_revision:
                    raise PromptConflictError("提示词已修改，请重新勾选")
                library_body = saved["prompt"]
                if saved["active"]:
                    raise PromptConflictError("这条提示词正在生图")
            if outfit_action and status == "queued":
                source = params.get("sourceAssetId")
                if not source and params.get("referencesMeta"):
                    source = params["referencesMeta"][0].get("uploadSha256")
                duplicate = conn.execute(
                    """
                    SELECT 1 FROM jobs
                    WHERE COALESCE(json_extract(params_json, '$.sourceAssetId'),
                                   json_extract(params_json, '$.referencesMeta[0].uploadSha256')) = ?
                      AND json_extract(params_json, '$.outfitAction') = ?
                      AND json_extract(params_json, '$.modelAssetId') IS ?
                      AND (status IN ('queued', 'running') OR (
                          ? AND json_extract(params_json, '$.sourceJobId') IS NULL AND status = 'completed'
                          AND julianday(created_at) >= julianday('now') - 1.0 / 86400
                      ))
                    LIMIT 1
                    """, (source, outfit_action, params.get("modelAssetId"), not params.get("sourceJobId")),
                ).fetchone()
                if duplicate:
                    raise OutfitJobConflictError("此穿搭任务已提交，请勿重复点击")
            if mode == "text2img" and status == "queued" and not library_id:
                params = fragment_rejections.snapshot_pending_original(conn, mode, prompt, params or {})
            conn.execute(
                """
                INSERT INTO jobs (id, mode, title, prompt, params_json, status, error, asset_id, created_at, updated_at,
                                  prompt_hash, prompt_image_saved, library_prompt, retry_root)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (jid, mode, title, prompt, json.dumps(params or {}, ensure_ascii=False), status, error, asset_id,
                 created_at or now, now, digest, self._image_saved(conn, mode, status, asset_id), library_body, root),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
            self._sync_prompt_outcome(conn, row)
        return self._row_to_job(row)

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        error: str | None = None,
        asset_id: str | None = None,
        params: dict[str, Any] | None = None,
        prompt: str | None = None,
    ) -> dict[str, Any] | None:
        with DB_LOCK, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            digest = row["prompt_hash"]
            if prompt is not None and row["mode"] in IMAGE_MODES and row["library_prompt"] is None:
                digest = prompt_hash(prompt)
            saved = row["prompt_image_saved"]
            if (status == "completed" or asset_id is not None) and not saved:
                saved = self._image_saved(conn, row["mode"], status or row["status"], asset_id or row["asset_id"])
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, error = ?, asset_id = ?, params_json = ?, prompt = ?, updated_at = ?,
                    prompt_hash = ?, prompt_image_saved = ?
                WHERE id = ?
                """,
                (
                    status if status is not None else row["status"],
                    error if error is not None else row["error"],
                    asset_id if asset_id is not None else row["asset_id"],
                    json.dumps(params, ensure_ascii=False) if params is not None else row["params_json"],
                    prompt if prompt is not None else row["prompt"],
                    utc_now(),
                    digest, saved,
                    job_id,
                ),
            )
            updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if updated["status"] != row["status"] or saved != row["prompt_image_saved"]:
                self._sync_prompt_outcome(conn, updated)
        return self._row_to_job(updated)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def latest_portrait_jobs(self, card_ids: list[str]) -> dict[str, dict[str, Any]]:
        slots = ",".join("?" for _ in card_ids)
        with self._connect() as conn:
            rows = conn.execute(f"""
                SELECT * FROM jobs WHERE rowid IN (
                    SELECT MAX(rowid) FROM jobs
                    WHERE json_extract(params_json, '$.portraitMixId') IN ({slots})
                    GROUP BY json_extract(params_json, '$.portraitMixId')
                )
            """, card_ids).fetchall()
        jobs = [self._row_to_job(row) for row in rows]
        return {job["params"]["portraitMixId"]: job for job in jobs}

    def transition_job(self, job_id: str, expected: str, status: str) -> bool:
        with DB_LOCK, self._connect() as conn:
            changed = conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                (status, utc_now(), job_id, expected),
            )
            if changed.rowcount and status in ("completed", "failed"):
                job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                if self._image_saved(conn, job["mode"], status, job["asset_id"]):
                    conn.execute("UPDATE jobs SET prompt_image_saved=1 WHERE id=?", (job_id,))
                    job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                self._sync_prompt_outcome(conn, job)
            return changed.rowcount == 1

    def recover_interrupted_jobs(self) -> None:
        self.recover_asset_writes(startup=True)
        with DB_LOCK, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._recover_asset_deletions(conn)
            conn.execute("UPDATE jobs SET status='cancelled', error='AI 实况已停用', updated_at=? "
                         "WHERE mode='ai_live' AND status IN ('queued','running')", (utc_now(),))
            # A crash can occur after the bundle commit, before the worker marks its job completed.
            for output in conn.execute("""
                SELECT a.id, a.image_path, a.params_json, j.id AS job_id
                FROM assets a JOIN jobs j ON j.id=json_extract(a.params_json, '$.jobId') AND j.mode=a.mode
                WHERE j.mode IN ('text2img','img2img') AND j.status IN ('running','unknown')
                  AND json_type(a.params_json, '$.workspacePath') IS NULL
                  AND a.prompt=coalesce(json_extract(j.params_json, '$.effectiveImagePrompt'), j.prompt)
                  AND (j.asset_id IS NULL OR j.asset_id=a.id)
                  AND NOT EXISTS (SELECT 1 FROM asset_deletions WHERE id=a.id)
            """).fetchall():
                if not self.resolve_path(output["image_path"]).is_file():
                    continue
                self._complete_image(conn, output["job_id"], output["id"], json.loads(output["params_json"]))
            # Completed draft chunks survive a restart during a later request.
            conn.execute("""
                UPDATE jobs SET
                    status = CASE WHEN json_array_length(params_json, '$.drafts') = json_extract(params_json, '$.count')
                                  THEN 'completed' ELSE 'partial' END,
                    error = CASE WHEN json_array_length(params_json, '$.drafts') = json_extract(params_json, '$.count')
                                 THEN '' ELSE '工作台已重启，已生成的草稿可查看和保存。' END,
                    updated_at = ?
                WHERE mode='prompt_drafts' AND status='running' AND json_array_length(params_json, '$.drafts') > 0
                """, (utc_now(),))
            conn.execute(
                """
                UPDATE jobs SET status = CASE status WHEN 'queued' THEN 'cancelled' ELSE 'unknown' END,
                    error = CASE
                        WHEN mode = 'prompt_drafts' AND status = 'queued' THEN '工作台已重启，排队中的提示词草稿任务已取消。'
                        WHEN mode = 'prompt_drafts' THEN '工作台已重启，未收到提示词草稿，可重新提交。'
                        WHEN mode = 'ai_describe' AND status = 'queued' THEN '工作台已重启，未开始的识图任务已取消。'
                        WHEN mode = 'ai_describe' THEN '工作台已重启，请核对识图结果。'
                        WHEN status = 'queued' THEN '工作台已重启，未开始的生图任务已取消。'
                        ELSE '工作台已重启，请核对生图结果。'
                    END,
                    updated_at = ?
                WHERE mode IN ('text2img', 'img2img', 'ai_describe', 'prompt_drafts') AND status IN ('queued', 'running')
                """,
                (utc_now(),),
            )

    def active_job_count(self) -> int:
        # A description also has an in-memory worker. Some remix requests have
        # a jobs row, others only a durable request. Count each ID exactly once.
        with self._connect() as conn:
            return conn.execute("""
                SELECT COUNT(*) FROM (
                    SELECT id FROM jobs WHERE status IN ('queued','running','saving')
                    UNION
                    SELECT id FROM remix_requests WHERE status IN ('queued','running','saving')
                )
            """).fetchone()[0]

    def task_status_counts(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                f"""
                SELECT mode, status, COUNT(*) AS total FROM jobs
                WHERE {TASK_FILTER}
                GROUP BY mode, status
                """, TASK_MODES,
            ).fetchall()

    def list_task_jobs(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                WITH candidates AS (
                    SELECT id, status, ROW_NUMBER() OVER (
                        PARTITION BY mode IN ('text2img', 'img2img') ORDER BY created_at DESC, rowid DESC
                    ) AS position
                    FROM jobs
                    WHERE {TASK_FILTER}
                )
                SELECT jobs.* FROM jobs JOIN candidates USING (id)
                WHERE position <= ? OR candidates.status IN ('queued', 'running')
                ORDER BY jobs.created_at DESC, jobs.rowid DESC
                """, (*TASK_MODES, limit),
            ).fetchall()
        return [self._row_to_job(row) for row in rows]

    def task_page(self, *, status: str = 'all', kind: str = 'all', query: str = '',
                  limit: int = 20, offset: int = 0) -> dict[str, Any]:
        statuses = {'active': ('queued', 'running'), 'attention': ('failed', 'partial', 'unknown'),
                    'completed': ('completed',)}
        modes = {'image': IMAGE_MODES, 'text': TEXT_TASK_MODES}.get(kind, TASK_MODES)
        where = ['mode IN (' + ','.join('?' for _ in modes) + ')']
        args: list[Any] = list(modes)
        if status in statuses:
            where.append('status IN (' + ','.join('?' for _ in statuses[status]) + ')')
            args.extend(statuses[status])
        if query:
            escaped = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            where.append("(title LIKE ? ESCAPE '\\' OR id LIKE ? ESCAPE '\\')")
            args.extend([f'%{escaped}%', f'%{escaped}%'])
        filters = ' AND '.join(where)
        with self._connect() as conn:
            conn.execute('BEGIN')
            total = conn.execute(f'SELECT COUNT(*) FROM jobs WHERE {filters}', args).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM jobs WHERE {filters} ORDER BY CASE WHEN status IN ('queued', 'running') THEN 0 ELSE 1 END, created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
        return {'items': [self._row_to_job(row) for row in rows], 'total': total}

    def list_asset_task_jobs(self, asset_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs WHERE mode IN ('img2img', 'text2img') AND status IN ('queued', 'running')
                    AND json_extract(params_json, '$.sourceAssetId') = ?
                    AND (json_extract(params_json, '$.stylePreset') IS NOT NULL
                         OR json_extract(params_json, '$.outfitAction') IS NOT NULL)
                UNION ALL
                SELECT * FROM jobs WHERE id = (
                    SELECT id FROM jobs WHERE mode = 'ai_describe' AND asset_id = ?
                    ORDER BY created_at DESC, rowid DESC LIMIT 1
                )
                ORDER BY created_at DESC
                """, (asset_id, asset_id),
            ).fetchall()
        return [self._row_to_job(row) for row in rows]

    def active_asset_generation_jobs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') "
                "AND (json_extract(params_json, '$.stylePreset') IS NOT NULL "
                "OR json_extract(params_json, '$.outfitAction') IS NOT NULL)"
            ).fetchall()
        return [self._row_to_job(row) for row in rows]

    def find_active_style_job(self, asset_id: str, preset_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE status IN ('queued', 'running') AND json_extract(params_json, '$.sourceAssetId') = ? AND json_extract(params_json, '$.stylePreset') = ? LIMIT 1", (asset_id, preset_id)).fetchone()
        return self._row_to_job(row) if row else None

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE mode != 'ai_live' ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_job(r) for r in rows]
