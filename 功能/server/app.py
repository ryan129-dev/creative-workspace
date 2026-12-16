"""HTTP server & REST API for Image Studio unified workbench."""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from server import unified_mix, text_models
from server.db import (
    CONTENT_CATEGORIES, UNCATEGORIZED, AssetDeleteError, BundleIndexError, BundleSyncError,
    PromptConflictError, StudioDB, utc_now,
)
from server.workspace_lock import own_workspace
from server.generator import (
    DEFAULT_OUTFIT_PROMPT_TITLE,
    GenerationError,
    PROMPT_STYLE_MODULES,
    PromptJobs,
    ai_assist_prompt,
    builtin_image_prompt,
    call_local_chatgpt,
    configured_text_policy,
    create_studio_image,
    derive_auto_title,
    generate_library_drafts,
    generation_rerun_blocker,
    outfit_action_for,
    regenerate_job,
    shutdown_workers,
    submit_draft_job,
    submit_library_prompt,
    submit_generation_job,
    submit_outfit_job,
    submit_asset_upscale,
    submit_style_conversion,
    validate_data_url,
)
from server.importer import import_workspace_assets
from server.import_suggestions import suggest_import_metadata
from server.model_config import default_text_profile, image_model_ids, read_models, text_profiles
from server.manual_publish import archive_images, draft_caption, export_images, prepare_manual_publish
from server.portrait_batch_jobs import portrait_batch_status, submit_portrait_batch
from server.remix_requests import RemixRequests
from server.mix_intake import generate_and_store_mix, require_mix_id, store_mix
from server.prompt_selection import apply_prompt_selection, prompt_revision
from server.prompt_preview import builtin_prompt_items
from server.studio_text import create_studio_text
from server.style_presets import validate_preset


PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = PROJECT_ROOT.parent
WEB_ROOT = PROJECT_ROOT / "web"
DATA_ROOT = PROJECT_ROOT / "data"
ASSETS_ROOT = WORKSPACE_ROOT / "资产"
GENERATED_ASSETS_DIR = ASSETS_ROOT / "工作台生成"
STYLE_PRESETS_PATH = PROJECT_ROOT / "server" / "style-presets.json"
STYLE_ARCHIVES_DIR = Path.home() / ".dsh" / "skills" / "image-prompt" / "references"
STYLE_LOCK = threading.Lock()
LOGGER = logging.getLogger(__name__)
IMAGE_TASK_MODES = ("text2img", "img2img")
TASK_COUNT_KEYS = ("total", "queued", "running", "completed", "partial", "failed", "unknown")


def load_style_presets(*, recipe=None, module=None, optional=False) -> list[dict[str, Any]]:
    """Omit a broken recipe from the directory. Fail a direct request for it."""
    try:
        presets = json.loads(STYLE_PRESETS_PATH.read_text(encoding="utf-8"))["presets"]
        if not isinstance(presets, list):
            raise ValueError("presets must be a list")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        LOGGER.exception("风格预设配置不可用")
        if optional:
            return []
        raise GenerationError("风格预设配置不可用", status=503) from exc

    loaded = {}
    for preset in presets:
        key = preset.get("id") if isinstance(preset, dict) else None
        if recipe is not None and key != recipe:
            continue
        if module is not None and (not isinstance(preset, dict) or preset.get("module") != module):
            continue
        try:
            if not isinstance(key, str) or key in loaded:
                raise ValueError("invalid or duplicate recipe id")
            loaded[key] = validate_preset(preset, STYLE_ARCHIVES_DIR)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOGGER.error("风格预设 %s 不可用，%s", key, exc)
            if recipe is not None or module is not None:
                raise GenerationError("所选预设暂不可用，请检查对应档案", status=503) from exc
    if not loaded and presets and not optional and recipe is None and module is None:
        raise GenerationError("风格预设配置不可用", status=503)
    return list(loaded.values())


def studio_presets(data):
    key = data.get("recipe", "basic-image")
    if not isinstance(key, str):
        raise GenerationError("图像配方无效")
    if key in ("basic-image", "outfit-extract"):
        return []
    return load_style_presets(recipe="three-view" if key == "outfit-try-on" else key)


def studio_archive_preset(module: Any) -> dict[str, Any]:
    if isinstance(module, str):
        for preset in load_style_presets(module=module):
            if preset.get("studioStyle") and preset["module"] == module:
                return preset
    raise GenerationError("不支持的文生图画风")


class StudioContext:
    def __init__(self, db: StudioDB, workspace_root: Path = WORKSPACE_ROOT) -> None:
        self.db = db
        self.workspace_root = workspace_root
        self.prompt_jobs = PromptJobs(db)
        self.remix_requests = RemixRequests(db)
        self.model_probe: dict[str, Any] = {"state": "pending", "listed": []}
        self.recent_style_conversions: dict[tuple[str, str], float] = {}

    def probe_models(self) -> None:
        try:
            self.model_probe = call_local_chatgpt({"action": "probe_models"}, timeout=15)
        except GenerationError:
            self.model_probe = {"state": "unavailable", "listed": []}

    def model_status(self, jobs: list[dict[str, Any]]) -> dict[str, Any]:
        config = read_models()
        probe = self.model_probe

        def image_status(policy: dict[str, Any]) -> dict[str, Any]:
            primary = policy["primary"]
            routes = [primary, *policy["fallbacks"]]
            last = next(
                (job["params"] for job in jobs
                 if job["status"] == "completed"
                 and job["params"].get("requestedModel") == primary
                 and job["params"].get("acceptedModel") in routes),
                {},
            )
            return {
                "primary": primary,
                "fallbacks": policy["fallbacks"],
                "current": last.get("model"),
                "modelSource": last.get("modelSource"),
                "modelFallbacks": last.get("modelFallbacks", []),
            }

        draft = config["image"].get("draft")
        detail = config["image"].get("detail")
        legacy = config["image"].get("legacy")
        profiles = text_profiles(config)
        profile = default_text_profile(config)
        text = profiles[profile]
        return {
            "image": image_status(config["image"]),
            "detail": image_status(detail) if detail else None,
            "draft": image_status(draft) if draft else None,
            "legacy": image_status(legacy) if legacy else None,
            "imageOptions": [{"id": model, "label": model} for model in image_model_ids(config)],
            "textProfiles": profiles,
            "defaultTextProfile": profile,
            "text": {
                **text,
                "catalogListed": text["primary"] in probe.get("listed", []),
            },
            "probe": probe,
        }

    def describe_job(self, job: dict[str, Any], sources: dict | None = None, *, include_drafts: bool = False) -> dict[str, Any]:
        params = job.get("params", {})
        result = job.copy()
        if job["mode"] == "prompt_drafts" and not include_drafts:
            result["params"] = {key: value for key, value in params.items() if key != "drafts"}
        if job["mode"] in IMAGE_TASK_MODES:
            reason = generation_rerun_blocker(self.db, job)
            result["rerunnable"] = reason is None
            if reason:
                result["rerunUnavailableReason"] = reason
        else:
            for field in ("textModel", "textModelSource", "textProfile"):
                if field in params:
                    result[field] = params[field]
        if sources is not None:
            source_id = job["assetId"] if job["mode"] == "ai_describe" else params.get("sourceAssetId") or params.get("baseAssetId")
            references = params.get("referencesMeta", [])
            if isinstance(references, list):
                for ref in references:
                    if isinstance(ref, dict) and ref.get("kind") == "asset" and not source_id:
                        source_id = ref.get("assetId")
                    if isinstance(ref, dict) and ref.get("kind") == "upload" and not result.get("sourceAssetTitle"):
                        result["sourceAssetTitle"] = ref.get("name")
            if isinstance(source_id, str) and source_id:
                if source_id not in sources:
                    asset = self.db.get_asset(source_id)
                    sources[source_id] = {key: asset[key] for key in ("id", "title", "imageUrl")} if asset else None
                if sources[source_id]:
                    result["sourceAsset"] = sources[source_id]
        return result

    def describe_batch_jobs(self, batch: dict) -> dict:
        return {"items": [
            {**item, "job": self.describe_job(item["job"])} if item.get("job") else item
            for item in batch["items"]
        ]}

    def task_summary(self) -> dict[str, Any]:
        by_kind = {kind: dict.fromkeys(TASK_COUNT_KEYS, 0) for kind in ("image", "text")}

        for row in self.db.task_status_counts():
            counts = by_kind["image" if row["mode"] in IMAGE_TASK_MODES else "text"]
            counts["total"] += row["total"]
            if row["status"] in counts:
                counts[row["status"]] += row["total"]
        return {
            "counts": {key: by_kind["image"][key] + by_kind["text"][key] for key in TASK_COUNT_KEYS},
            "byKind": by_kind,
        }

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        current = self.prompt_jobs.cancel(job_id)
        if current is not None:
            return current
        job = self.db.get_job(job_id)
        if job is None:
            raise GenerationError("任务不存在", status=404)
        if job["status"] == "cancelled":
            return job
        if job["mode"] not in (*IMAGE_TASK_MODES, "ai_describe", "prompt_drafts") or not self.db.transition_job(job_id, "queued", "cancelled"):
            raise GenerationError("只有排队任务可以取消", status=409)
        result = self.db.get_job(job_id)
        assert result is not None
        return result

    def record_clarification(
        self, draft: str, references: list, text_profile: object, policy: dict | None, started_at: str, *, action: str,
        result: dict[str, Any] | None = None, failure: GenerationError | None = None,
    ) -> dict[str, Any] | None:
        params: dict[str, Any] = {}
        if action == "polish":
            params["promptAction"] = "polish"
        if isinstance(text_profile, str):
            params["textProfile"] = text_profile
        if policy is not None:
            params["requestedModel"] = policy["primary"]
        compact_refs = []
        for ref in references[:3]:
            if not isinstance(ref, dict):
                continue
            if ref.get("kind") == "asset" and isinstance(ref.get("assetId"), str):
                compact_refs.append({"kind": "asset", "assetId": ref["assetId"]})
            elif ref.get("kind") == "upload" and isinstance(ref.get("name"), str):
                compact_refs.append({"kind": "upload", "name": ref["name"]})
        if compact_refs:
            params["referencesMeta"] = compact_refs
        if result:
            params.update({key: result[key] for key in ("textModel", "textModelSource") if result.get(key)})
        if failure:
            attempted_model = failure.details.get("diagnostics", {}).get("attemptedModel")
            if isinstance(attempted_model, str):
                params["attemptedModel"] = attempted_model
        try:
            return self.db.create_job(
                mode="clarify", title=derive_auto_title(draft, "clarify") if draft.strip() else (
                    "AI 润色" if action == "polish" else "AI 澄清"
                ),
                prompt="", params=params, created_at=started_at,
                status="failed" if failure else "completed", error=str(failure) if failure else "",
            )
        except sqlite3.Error:
            LOGGER.exception("无法保存澄清任务记录")
            return None


def _parse_bool_param(val: str | None) -> bool | None:
    if val is None or val == "":
        return None
    if val in ("1", "true", "yes"):
        return True
    if val in ("0", "false", "no"):
        return False
    return None


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", name, flags=re.UNICODE).strip("-_")
    return (cleaned[:50] or "asset")


def make_handler(ctx: StudioContext):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            else:
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _read_json(self, max_bytes: int = 34_000_000) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise GenerationError("无效的请求长度", status=400)
            if not 0 < length <= max_bytes:
                raise GenerationError("请求体大小超出限制", status=400)
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise GenerationError("请求体必须是有效的 JSON", status=400)
            if not isinstance(data, dict):
                raise GenerationError("请求体必须是 JSON 对象", status=400)
            return data

        def _check_local_origin(self) -> bool:
            port = self.server.server_port
            host = self.headers.get("Host")
            origin = self.headers.get("Origin")
            allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
            if host not in allowed_hosts:
                return False
            if origin is not None and origin not in allowed_origins:
                return False
            return True

        def _save_prompt(self, prompt_id: str | None = None) -> None:
            try:
                fields = self._read_json(max_bytes=2_000_000)
                if prompt_id is None:
                    if set(fields) != {"title", "prompt"}:
                        raise ValueError("请提供 title 和 prompt 两个字段")
                    item = ctx.db.create_prompt(fields["title"], fields["prompt"])
                    return self._send_json(200 if item.get("deduplicated") else 201, item)
                revision = prompt_revision(fields)
                del fields["updatedAt"]
                item = ctx.db.update_prompt(prompt_id, fields, expected_updated_at=revision)
                if item is None:
                    return self._send_json(404, {"error": "提示词不存在"})
                return self._send_json(200, item)
            except GenerationError as exc:
                return self._send_json(exc.status, {"error": str(exc)})
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            except PromptConflictError as exc:
                return self._send_json(409, {"error": str(exc)})

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/series":
                return self._send_bytes(302, b"", "text/plain", {"Location": "/#assets", "Cache-Control": "no-store"})

            static_map = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/index.html": ("index.html", "text/html; charset=utf-8"),
                "/styles.css": ("styles.css", "text/css; charset=utf-8"),
                "/text-models.css": ("text-models.css", "text/css; charset=utf-8"),
                "/text-models.js": ("text-models.js", "text/javascript; charset=utf-8"),
                "/create": ("create.html", "text/html; charset=utf-8"),
                "/create.css": ("create.css", "text/css; charset=utf-8"),
                "/create.js": ("create.js", "text/javascript; charset=utf-8"),
                "/mix": ("mix.html", "text/html; charset=utf-8"),
                "/mix.css": ("mix.css", "text/css; charset=utf-8"),
                "/mix.js": ("mix.js", "text/javascript; charset=utf-8"),
                "/spell-board.js": ("spell-board.js", "text/javascript; charset=utf-8"),
                "/manual-publish.js": ("manual-publish.js", "text/javascript; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            }
            if path in static_map:
                fname, ctype = static_map[path]
                target = WEB_ROOT / fname
                if not target.is_file():
                    return self._send_json(404, {"error": "前端资源缺失"})
                return self._send_bytes(200, target.read_bytes(), ctype)

            if path == "/api/text-models":
                if not self._check_local_origin():
                    return self._send_json(403, {"error": "仅允许本机页面请求"})
                with ctx.db._connect() as conn:
                    kind = qs.get("kind", ["model"])[0]
                    if kind not in text_models.AXES:
                        return self._send_json(400, {"error":"未知的文字素材分类"})
                    return self._send_json(200, {"items":text_models.list_items(conn, kind),
                                                "dimensions":[text_models.DIMENSIONS[k] for k in text_models.AXES[kind]]})

            create_request = re.fullmatch(r"/api/create/requests/([A-Za-z0-9-]+)", path)
            if path in ("/api/create/sources", "/api/create/latest", "/api/create/requests") or create_request:
                if not self._check_local_origin():
                    return self._send_json(403, {"error": "仅允许本机页面请求"})
                try:
                    if path == "/api/create/sources":
                        return self._send_json(410, {"error": "人像创作已停用，请前往混搭。"})
                    if path == "/api/create/requests":
                        return self._send_json(200, ctx.remix_requests.creation_batches(qs.get("id", [None])[0]))
                    request_id = create_request[1] if create_request else None
                    return self._send_json(200, ctx.remix_requests.creation_status(request_id))
                except GenerationError as exc:
                    return self._send_json(exc.status, {"error": str(exc)})
                except sqlite3.Error:
                    return self._send_json(503, {"error": "创作数据暂时无法读取，请重试"})

            if path in ("/api/mix/catalog", "/api/mix/groups"):
                if not self._check_local_origin():
                    return self._send_json(403, {"error": "仅允许本机页面请求"})
                try:
                    if path == "/api/mix/groups":
                        result = unified_mix.saved_groups(ctx.db, qs.get("id", [None])[0])
                    else:
                        profile = qs.get("profile", [None])[0]
                        result = {"items": unified_mix.catalog(ctx.db, profile),
                                  "categories": [*CONTENT_CATEGORIES, UNCATEGORIZED]}
                        if profile == "portrait":
                            result["dimensions"] = unified_mix.DIMENSIONS
                        else:
                            result["deityDimensions"] = unified_mix.DEITY_DIMENSIONS
                except GenerationError as exc:
                    return self._send_json(exc.status, {"error": str(exc)})
                except sqlite3.Error:
                    return self._send_json(503, {"error": "数据源暂时无法读取，请重试"})
                return self._send_json(200, result)

            if path == "/api/prompts":
                if not self._check_local_origin():
                    return self._send_json(403, {"error": "仅允许本机页面请求"})
                try:
                    limit = int(qs.get("limit", ["50"])[0])
                    offset = int(qs.get("offset", ["0"])[0])
                    if not 1 <= limit <= 1000 or not 0 <= offset <= 2**63 - 1:
                        raise ValueError
                except ValueError:
                    return self._send_json(400, {"error": "提示词分页参数无效"})
                try:
                    query = qs.get("q", [""])[0]
                    group = require_mix_id(qs["mixGroup"][0]) if "mixGroup" in qs else None
                    category = qs.get("category", [""])[0]
                    if category and category not in CONTENT_CATEGORIES:
                        raise GenerationError("待拍提示词分类无效")
                    prompts = ctx.db.list_prompts(query, limit, offset, mix_group=group, category=category)
                except GenerationError as exc:
                    return self._send_json(exc.status, {"error": str(exc)})
                except sqlite3.Error:
                    LOGGER.exception("读取 Prompt 列表失败")
                    return self._send_json(503, {"error": "Prompt 列表暂时无法读取，请重试"})
                return self._send_json(200, prompts)

            if path == "/api/builtin-prompts":
                if not self._check_local_origin():
                    return self._send_json(403, {"error": "仅允许本机页面请求"})
                try:
                    return self._send_json(200, {"items": builtin_prompt_items(ctx.db, load_style_presets(optional=True))})
                except GenerationError as exc:
                    return self._send_json(exc.status, {"error": str(exc)})
                except sqlite3.Error:
                    LOGGER.exception("读取提示词示例失败")
                    return self._send_json(503, {"error": "提示词示例暂时无法读取，请重试"})

            if path == "/api/style-presets":
                try:
                    presets = load_style_presets()
                    public_presets = [{k: v for k, v in p.items() if k != "size"} for p in presets]
                    for preset in public_presets:
                        preset["prompt"] = builtin_image_prompt(preset["prompt"])
                    return self._send_json(200, {"presets": public_presets})
                except GenerationError as exc:
                    return self._send_json(exc.status, {"error": str(exc)})

            if path == "/api/health":
                summary = ctx.db.list_assets(limit=1)
                jobs = ctx.db.list_jobs(30)
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "stats": summary["stats"],
                        "jobsActive": ctx.db.active_job_count(),
                        "models": ctx.model_status(jobs),
                    },
                )

            if path in ("/api/assets", "/api/mix/asset-filter"):
                compact = path == "/api/mix/asset-filter"
                if compact and not self._check_local_origin():
                    return self._send_json(403, {"error": "仅允许本机页面请求"})
                q = qs.get("q", [""])[0]
                starred = _parse_bool_param(qs.get("starred", [None])[0])
                liked = _parse_bool_param(qs.get("liked", [None])[0])
                has_prompt = _parse_bool_param(qs.get("has_prompt", [None])[0])
                tags = qs.get("tag", [])
                category = qs.get("category", [""])[0].strip()
                if category and category not in (*CONTENT_CATEGORIES, UNCATEGORIZED):
                    return self._send_json(400, {"error": "未知的资产分类"})
                source_group = qs.get("source_group", [""])[0]
                mode = qs.get("mode", [""])[0]
                sort = qs.get("sort", ["newest"])[0]
                default_limit = None if compact else 300
                try:
                    limit = max(1, min(1000, int(qs["limit"][0]))) if "limit" in qs else default_limit
                    offset = max(0, int(qs.get("offset", ["0"])[0]))
                except ValueError:
                    limit, offset = default_limit, 0
                result = ctx.db.list_assets(
                    query=q,
                    starred=starred,
                    liked=liked,
                    tag=tags,
                    category=category,
                    source_group=source_group,
                    mode=mode,
                    has_prompt=has_prompt,
                    sort=sort,
                    limit=limit,
                    offset=offset,
                    compact=compact,
                )
                return self._send_json(200, result)

            m_asset = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)", path)
            if m_asset:
                asset = ctx.db.get_asset(m_asset.group(1))
                if asset is None:
                    return self._send_json(404, {"error": "资产不存在"})
                asset["outfitAction"] = outfit_action_for(asset)
                if asset["outfitAction"] == "try-on":
                    asset["tryOnModelTitle"] = DEFAULT_OUTFIT_PROMPT_TITLE
                base_id = asset.get("params", {}).get("baseAssetId")
                if base_id:
                    asset["baseAsset"] = ctx.db.get_asset(base_id)
                return self._send_json(200, asset)

            m_img = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)/image", path)
            if m_img:
                asset = ctx.db.get_asset(m_img.group(1))
                if asset is None:
                    return self._send_json(404, {"error": "资产不存在"})
                img_file = ctx.db.resolve_path(asset["imagePath"])
                if not img_file.is_file():
                    return self._send_json(404, {"error": "图片文件不存在"})
                return self._send_bytes(
                    200,
                    img_file.read_bytes(),
                    asset["mime"] or "image/png",
                    extra_headers={"Cache-Control": "private, max-age=3600"},
                )

            m_bundle = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)/bundle", path)
            if m_bundle:
                asset = ctx.db.get_asset(m_bundle.group(1))
                if asset is None:
                    return self._send_json(404, {"error": "资产不存在"})
                img_file = ctx.db.resolve_path(asset["imagePath"])
                if not img_file.is_file():
                    return self._send_json(404, {"error": "图片文件不存在"})
                buf = io.BytesIO()
                ext = img_file.suffix.lstrip(".") or "png"
                with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr(f"image.{ext}", img_file.read_bytes())
                    zf.writestr("prompt.txt", asset["prompt"].encode("utf-8"))
                    zf.writestr(
                        "meta.json",
                        json.dumps(
                            {
                                "id": asset["id"],
                                "title": asset["title"],
                                "mode": asset["mode"],
                                "sourceGroup": asset["sourceGroup"],
                                "starred": asset["starred"],
                                "liked": asset["liked"],
                                "tags": asset["tags"],
                                "params": asset["params"],
                                "createdAt": asset["createdAt"],
                            },
                            ensure_ascii=False,
                            indent=2,
                        ).encode("utf-8"),
                    )
                fname = f"{_safe_filename(asset['title'])}-{asset['id'][:8]}.zip"
                encoded_fname = urllib.parse.quote(fname)
                return self._send_bytes(
                    200,
                    buf.getvalue(),
                    "application/zip",
                    extra_headers={
                        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_fname}",
                        "Cache-Control": "no-store",
                    },
                )

            if path == "/api/tasks/summary":
                return self._send_json(200, ctx.task_summary())

            mix_request = re.fullmatch(r"/api/portrait-remix/requests/([A-Za-z0-9-]+)", path)
            if mix_request:
                try:
                    return self._send_json(200, ctx.remix_requests.status(mix_request.group(1)))
                except GenerationError as exc:
                    return self._send_json(exc.status, {"error": str(exc)})

            if path == "/api/portrait-remix/jobs":
                if not self._check_local_origin():
                    return self._send_json(403, {"error": "仅允许本机页面请求"})
                try:
                    raw_ids = qs.get("ids", [])
                    if len(raw_ids) != 1:
                        raise GenerationError("请提供本组的方案编号")
                    batch = portrait_batch_status(ctx.db, raw_ids[0].split(","))
                    return self._send_json(200, ctx.describe_batch_jobs(batch))
                except GenerationError as exc:
                    return self._send_json(exc.status, {"error": str(exc)})

            if path == "/api/jobs":
                asset_id = qs.get("assetId", [None])[0]
                task_scope = qs.get("scope", [None])[0] == "tasks"
                if asset_id:
                    items = ctx.db.list_asset_task_jobs(asset_id)
                elif task_scope:
                    items = ctx.db.list_task_jobs()
                else:
                    jobs = {job["id"]: job for job in ctx.db.list_jobs(60) + ctx.db.active_asset_generation_jobs() + ctx.prompt_jobs.list_jobs()}
                    recent = sorted(jobs.values(), key=lambda job: job["createdAt"], reverse=True)
                    items = recent[:60] + [job for job in recent[60:] if job["status"] in ("queued", "running")]
                sources = {} if asset_id or task_scope else None
                return self._send_json(200, {"items": [ctx.describe_job(job, sources) for job in items]})

            if path == "/api/tasks":
                try:
                    status = qs.get('status', ['all'])[0]
                    kind = qs.get('kind', ['all'])[0]
                    if status not in ('all', 'active', 'attention', 'completed') or kind not in ('all', 'image', 'text'):
                        raise ValueError('invalid filter')
                    limit = min(max(int(qs.get('limit', ['20'])[0]), 1), 100)
                    offset = max(int(qs.get('offset', ['0'])[0]), 0)
                    query = qs.get('q', [''])[0].strip()[:200]
                    page = ctx.db.task_page(status=status, kind=kind, query=query, limit=limit, offset=offset)
                except ValueError:
                    return self._send_json(400, {'error': '任务筛选参数无效'})
                sources = {}
                page['items'] = [ctx.describe_job(job, sources) for job in page['items']]
                return self._send_json(200, page)

            m_job = re.fullmatch(r"/api/jobs/([A-Za-z0-9-]+)", path)
            if m_job:
                job_id = m_job.group(1)
                job = ctx.prompt_jobs.get_job(job_id) or ctx.db.get_job(job_id)
                if job is None:
                    return self._send_json(404, {"error": "任务不存在"})
                return self._send_json(200, ctx.describe_job(job, include_drafts=True))

            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            if not self._check_local_origin():
                return self._send_json(403, {"error": "仅允许本机页面请求"})
            path = urllib.parse.urlsplit(self.path).path

            try:
                if path == "/api/text-models/unstar":
                    return self._send_json(200, text_models.unstar(ctx.db, self._read_json(max_bytes=500000)))
                if path == "/api/text-models/cover":
                    return self._send_json(200, text_models.set_cover(ctx.db, self._read_json(max_bytes=4096)))
                if path == "/api/text-models/status":
                    return self._send_json(200, text_models.status(ctx.db, self._read_json(max_bytes=500000)))
                if path == "/api/text-models/compose":
                    data = self._read_json(max_bytes=500000)
                    if not isinstance(data.get("prompt"),str) or not isinstance(data.get("id"),str):
                        raise GenerationError("请选择文字模特并提供 Prompt")
                    kind = text_models.kind_of(data.get("kind", "model"))
                    with ctx.db._connect() as conn:
                        model = text_models.get(conn, data["id"], kind)
                    if not model:
                        raise GenerationError("文字素材不存在", status=404)
                    return self._send_json(200, {"prompt": text_models.compose(data["prompt"], model["identity"], kind, model["quotes_json"])})
                if path in ("/api/text-models/update", "/api/text-models/remove"):
                    data = self._read_json(max_bytes=1000000)
                    return self._send_json(200, text_models.manage(ctx.db, data, remove=path.endswith("/remove")))
                if path == "/api/text-models":
                    return self._send_json(200, text_models.save(ctx.db, self._read_json(max_bytes=500000)))
                # Old tabs must not submit new writing jobs after the switch to verbatim mixing.
                if path == "/api/create/requests":
                    return self._send_json(410, {"error": "人像创作已停用，请刷新混搭页，选用原词或换服装。"})
                if path in ("/api/mix/refine/requests", "/api/mix/refine"):
                    data = self._read_json(max_bytes=2_000_000)
                    plan = data.get("plan")
                    dims = plan.get("dimensions") if isinstance(plan, dict) else None
                    # Only the other, non-portrait profiles still support coordinated review.
                    if not isinstance(dims, list) or not any(
                        isinstance(d, dict) and isinstance(d.get("key"), str) and d["key"] not in unified_mix.DIMENSIONS
                        for d in dims
                    ):
                        return self._send_json(410, {"error": "混搭创作已停用，请刷新混搭页，选用原词或换服装。"})
                    if path.endswith("/requests"):
                        return self._send_json(202, ctx.remix_requests.submit_refinement(data))
                    return self._send_json(200, unified_mix.refine(ctx.db, data))
                if path == "/api/mix/local-catalog":
                    return self._send_json(200, unified_mix.local_catalog(ctx.db, self._read_json()))
                if path == "/api/mix/preview":
                    return self._send_json(200, unified_mix.preview(ctx.db, self._read_json()))

                if path == "/api/studio/text":
                    return self._send_json(200, create_studio_text(ctx.db, self._read_json()))

                if path == "/api/portrait-remix/requests":
                    job = ctx.remix_requests.submit(self._read_json(max_bytes=3_100_000))
                    return self._send_json(202, job)

                if path == "/api/portrait-remix":
                    return self._send_json(200, generate_and_store_mix(ctx.db, self._read_json(max_bytes=500_000), batch=False))

                if path == "/api/portrait-remix/batch":
                    return self._send_json(200, generate_and_store_mix(ctx.db, self._read_json(max_bytes=3_000_000), batch=True))

                if path == "/api/portrait-remix/intake":
                    data = self._read_json(max_bytes=3_000_000)
                    if not {"groupId", "items"} <= data.keys() or data.keys() - {"groupId", "items", "sourceKind"}:
                        raise GenerationError("请提供混搭组编号和需要收录的版本")
                    receipt = store_mix(ctx.db, require_mix_id(data["groupId"]), data["items"],
                                        source_kind=data.get("sourceKind", "assets"))
                    return self._send_json(200, receipt)

                if path == "/api/portrait-remix/generate":
                    batch = submit_portrait_batch(ctx.db, self._read_json(max_bytes=2_000_000))
                    return self._send_json(202, ctx.describe_batch_jobs(batch))

                if path == "/api/manual-publish/prepare":
                    data = self._read_json()
                    if data.get("seriesId") is not None:
                        return self._send_json(404, {"error": "Not found"})
                    result = prepare_manual_publish(ctx.db, data.get("assetIds"), data.get("platform"))
                    LOGGER.warning("手动发布文案生成模型: %s", result.get("model") or "未返回")
                    if result["kind"] == "archive":
                        return self._send_bytes(200, result["data"], "application/zip", {"Content-Disposition": "attachment; filename=manual-publish.zip", "Cache-Control": "no-store"})
                    return self._send_json(200, result)
                if path == "/api/manual-publish/export":
                    return self._send_json(200, export_images(ctx.db, self._read_json().get("assetIds")))
                if path == "/api/manual-publish/archive":
                    archive = archive_images(ctx.db, self._read_json().get("assetIds"))
                    return self._send_bytes(200, archive, "application/zip", {"Content-Disposition": "attachment; filename=images.zip", "Cache-Control": "no-store"})
                if path == "/api/manual-publish/caption":
                    data = self._read_json()
                    return self._send_json(200, draft_caption(ctx.db, data.get("assetIds"), data.get("platform")))
                reveal = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)/reveal", path)
                if reveal:
                    asset = ctx.db.get_asset(reveal.group(1))
                    if asset is None:
                        return self._send_json(404, {"error": "资产不存在"})
                    image = ctx.db.resolve_path(asset["imagePath"])
                    if not image.is_file():
                        return self._send_json(404, {"error": "图片文件已移动或删除"})
                    if sys.platform != "darwin":
                        return self._send_json(501, {"error": "在访达中显示需要 macOS 工作台"})
                    try:
                        subprocess.run(["/usr/bin/open", "-R", str(image)], check=True, timeout=10,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except (OSError, subprocess.SubprocessError):
                        return self._send_json(503, {"error": "访达未能显示这张图片，请稍后重试"})
                    return self._send_json(200, {"revealed": True})

                if path == "/api/auth/connect":
                    result = call_local_chatgpt({"action": "connect"})
                    return self._send_json(200, result)

                if path == "/api/assets/import":
                    result = import_workspace_assets(ctx.db, ctx.workspace_root)
                    return self._send_json(200, result)

                m_generate_prompt = re.fullmatch(r"/api/prompts/([A-Za-z0-9-]+)/generate", path)
                if m_generate_prompt:
                    data = self._read_json(max_bytes=4_096)
                    if data.keys() - {"requestId", "mixGroup", "updatedAt"}:
                        raise GenerationError("快速生图只接受待拍版本、提交编号和可选的混搭组编号")
                    group = require_mix_id(data["mixGroup"]) if "mixGroup" in data else None
                    job = submit_library_prompt(ctx.db, m_generate_prompt.group(1), data.get("requestId"),
                                               mix_group=group, expected_updated_at=prompt_revision(data))
                    return self._send_json(202, ctx.describe_job(job))

                if path == "/api/prompts/selection":
                    try:
                        result = apply_prompt_selection(ctx.db, self._read_json(max_bytes=128_000))
                    except sqlite3.Error:
                        LOGGER.exception("处理所选提示词失败")
                        raise GenerationError("暂时无法更新提示词，请重试", status=503)
                    return self._send_json(200, ctx.describe_batch_jobs(result))

                if path == "/api/prompts/batch":
                    data = self._read_json(max_bytes=2_000_000)
                    if set(data) != {"items", "mode"}:
                        raise GenerationError("请提供 items 和 mode 两个字段")
                    try:
                        result = ctx.db.create_prompts(data["items"], data["mode"])
                    except ValueError as exc:
                        raise GenerationError(str(exc)) from exc
                    return self._send_json(201 if result["items"] else 200, result)

                if path == "/api/prompts/draft":
                    data = self._read_json(max_bytes=2_000_000)
                    if set(data) != {"brief", "count"}:
                        raise GenerationError("请提供 brief 和 count 两个字段")
                    return self._send_json(200, generate_library_drafts(data["brief"], data["count"]))

                if path == "/api/prompts/draft-jobs":
                    data = self._read_json(max_bytes=2_000_000)
                    if set(data) - {"brief", "count", "requestId"}:
                        raise GenerationError("提示词生成任务只接受创作要求、条数和提交编号")
                    job = submit_draft_job(ctx.db, data.get("brief"), data.get("count"), data.get("requestId"))
                    return self._send_json(202, ctx.describe_job(job))

                if path == "/api/prompts":
                    return self._save_prompt()

                if path == "/api/assets/selection":
                    data = self._read_json(max_bytes=2_000_000)
                    action = str(data.get("action") or "")
                    asset_ids = data.get("assetIds")
                    if not isinstance(asset_ids, list) or not asset_ids:
                        raise GenerationError("请先选择要处理的资产")
                    if len(asset_ids) > 1000:
                        raise GenerationError("单次批量处理最多支持 1000 项资产")
                    if action == "delete":
                        result = ctx.db.delete_selected_assets(asset_ids)
                        ctx.prompt_jobs.drop_assets(result["deletedIds"])
                        return self._send_json(200, result)
                    if action == "star":
                        return self._send_json(200, ctx.db.update_selected_assets(asset_ids, starred=True))
                    if action == "unstar":
                        return self._send_json(200, ctx.db.update_selected_assets(asset_ids, starred=False))
                    if action == "like":
                        return self._send_json(200, ctx.db.update_selected_assets(asset_ids, liked=True))
                    if action == "unlike":
                        return self._send_json(200, ctx.db.update_selected_assets(asset_ids, liked=False))
                    if action == "add_tag":
                        tag = str(data.get("tag") or "").strip()
                        if not tag:
                            raise GenerationError("请填写要添加的标签")
                        if tag == UNCATEGORIZED:
                            raise GenerationError("「待归类」根据资产的内容分类自动计算")
                        return self._send_json(200, ctx.db.update_selected_assets(asset_ids, add_tag=tag))
                    if action == "remove_tag":
                        tag = str(data.get("tag") or "").strip()
                        if not tag:
                            raise GenerationError("请填写要移除的标签")
                        return self._send_json(200, ctx.db.update_selected_assets(asset_ids, remove_tag=tag))
                    raise GenerationError("不支持的批量操作类型")

                if path == "/api/assets/import-suggestions":
                    data = self._read_json(max_bytes=11_000_000)
                    return self._send_json(200, suggest_import_metadata(data.get("dataUrl")))

                if path == "/api/assets/upload":
                    data = self._read_json()
                    data_url = validate_data_url(str(data.get("dataUrl") or ""))
                    b64 = data_url.split(",", 1)[1]
                    raw_bytes = base64.b64decode(b64, validate=True)
                    prompt = str(data.get("prompt") or "")
                    title = str(data.get("title") or "").strip() or "手动导入资产"
                    tags = data.get("tags") if isinstance(data.get("tags"), list) else []
                    try:
                        asset = ctx.db.save_bundle_asset(
                            title=title,
                            prompt=prompt,
                            image_bytes=raw_bytes,
                            mode="imported",
                            source_group="手动上传",
                            tags=[str(t).strip() for t in tags if str(t).strip()],
                            starred=bool(data.get("starred", False)),
                            liked=bool(data.get("liked", False)),
                        )
                    except BundleIndexError:
                        raise
                    except (sqlite3.Error, OSError) as exc:
                        LOGGER.exception("手动上传写入失败")
                        raise GenerationError("上传未完成，请检查磁盘空间及写入权限后再试。", status=503) from exc
                    return self._send_json(200, asset)

                m_sync_bundle = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)/sync-bundle", path)
                if m_sync_bundle:
                    asset = ctx.prompt_jobs.sync_bundle(m_sync_bundle.group(1))
                    if asset is None:
                        raise GenerationError("资产不存在", status=404)
                    return self._send_json(200, asset)

                m_ai_prompt = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)/(?:ai-describe|ai-prompt)", path)
                if m_ai_prompt:
                    asset_id = m_ai_prompt.group(1)
                    data = self._read_json(max_bytes=2_000_000) if self.headers.get("Content-Length", "0") != "0" else {}
                    if data.get("async") is not True or data.get("autoSave") is not True or any(k in data for k in ("dry_run", "confirm", "discard", "jobId")):
                        raise GenerationError("识图只支持异步直存")
                    if set(data) - {"async", "autoSave", "textProfile"}:
                        raise GenerationError("识图参数无效")
                    text_profile = data.get("textProfile")
                    if text_profile is not None and not isinstance(text_profile, str):
                        raise GenerationError("文本模型档位格式无效")
                    return self._send_json(202, ctx.prompt_jobs.submit(asset_id, text_profile=text_profile))

                if path == "/api/prompt/assist":
                    data = self._read_json()
                    clarification = data.get("clarification", "")
                    if not isinstance(clarification, str):
                        raise GenerationError("补充说明格式无效")
                    if data.get("action") == "polish":
                        if not isinstance(data.get("prompt", ""), str):
                            raise GenerationError("请输入要润色的文字草稿")
                        if not isinstance(data.get("references", []), list):
                            raise GenerationError("AI 润色只接收文字草稿")
                    draft = str(data.get("prompt") or "")
                    references = data.get("references") if isinstance(data.get("references"), list) else []
                    text_profile = data.get("textProfile")
                    action = str(data.get("action") or "")
                    policy = None
                    started_at = utc_now()
                    try:
                        text_profile, policy = configured_text_policy(text_profile)
                        module = data.get("module", "auto")
                        label = PROMPT_STYLE_MODULES.get(module) if isinstance(module, str) else None
                        if label is None:
                            label = studio_archive_preset(module)["label"]
                        result = ai_assist_prompt(
                            ctx.db, action=action, draft=draft, references=references,
                            clarification=clarification, module_label=label, text_selection=(text_profile, policy),
                        )
                    except GenerationError as exc:
                        ctx.record_clarification(draft, references, text_profile, policy, started_at, action=action, failure=exc)
                        raise
                    task = ctx.record_clarification(draft, references, text_profile, policy, started_at, action=action, result=result)
                    if task is not None:
                        result = {**result, "taskId": task["id"]}
                    return self._send_json(200, result)

                m_upscale = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)/ai-upscale", path)
                if m_upscale:
                    job = submit_asset_upscale(ctx.db, m_upscale.group(1), self._read_json(max_bytes=4096))
                    return self._send_json(202, ctx.describe_job(job))

                m_outfit = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)/outfit", path)
                if m_outfit:
                    payload = self._read_json(max_bytes=4_096)
                    if "action" not in payload or payload.keys() - {"action", "modelAssetId"}:
                        raise GenerationError("请提供穿搭操作 action")
                    layout = None
                    if payload["action"] == "try-on":
                        layout = next(iter(load_style_presets(recipe="three-view")), None)
                    job = submit_outfit_job(ctx.db, m_outfit.group(1), payload["action"], layout, payload.get("modelAssetId"))
                    return self._send_json(202, ctx.describe_job(job))

                m_style = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)/style-convert", path)
                if m_style:
                    payload = self._read_json()
                    asset = ctx.db.get_asset(m_style.group(1))
                    if asset is None:
                        raise GenerationError("资产不存在", status=404)
                    preset_id = payload.get("presetId")
                    preset = next(iter(load_style_presets(recipe=preset_id)), None) if isinstance(preset_id, str) else None
                    if preset is None:
                        raise GenerationError("风格预设不存在")
                    profile = payload.get("modelProfile", "standard")
                    if not isinstance(profile, str) or profile not in ("standard", "draft", "legacy"):
                        raise GenerationError("不支持的生图模型档位")
                    with STYLE_LOCK:
                        if ctx.db.find_active_style_job(asset["id"], preset_id):
                            raise GenerationError("该风格正在生成，请稍候", status=409)
                        if preset.get("studioStyle"):
                            now = time.monotonic()
                            ctx.recent_style_conversions = {key: until for key, until in ctx.recent_style_conversions.items() if until > now}
                            if (asset["id"], preset_id) in ctx.recent_style_conversions:
                                raise GenerationError("已提交风格转换，请勿重复点击", status=409)
                        job = submit_style_conversion(ctx.db, asset, preset, profile)
                        if preset.get("studioStyle"):
                            ctx.recent_style_conversions[(asset["id"], preset_id)] = time.monotonic() + 1
                    return self._send_json(202, {"jobId": job["id"], "assetId": asset["id"], "presetId": preset_id})

                m_regenerate = re.fullmatch(r"/api/jobs/([A-Za-z0-9-]+)/regenerate", path)
                if m_regenerate:
                    data = self._read_json(max_bytes=4_096)
                    if "outputCount" in data and (type(data["outputCount"]) is not int or data["outputCount"] != 1):
                        raise GenerationError("单张重跑只生成一张成片")
                    job = regenerate_job(ctx.db, m_regenerate.group(1), data.get("model"), data.get("requestId"),
                                         profile="standard" if "outputCount" in data else None)
                    return self._send_json(202, ctx.describe_job(job))

                m_save_drafts = re.fullmatch(r"/api/jobs/([A-Za-z0-9-]+)/save-drafts", path)
                if m_save_drafts:
                    data = self._read_json(max_bytes=2_000_000)
                    if set(data) != {"items"}:
                        raise GenerationError("请提供要入库的提示词")
                    try:
                        result = ctx.db.save_job_drafts(m_save_drafts.group(1), data["items"])
                    except KeyError as exc:
                        raise GenerationError("任务不存在", status=404) from exc
                    except ValueError as exc:
                        raise GenerationError(str(exc)) from exc
                    return self._send_json(201 if result["items"] else 200, result)

                m_cancel = re.fullmatch(r"/api/jobs/([A-Za-z0-9-]+)/cancel", path)
                if m_cancel:
                    return self._send_json(200, ctx.describe_job(ctx.cancel_job(m_cancel.group(1))))

                if path == "/api/jobs":
                    data = self._read_json()
                    if "recipe" in data or "inputMode" in data:
                        return self._send_json(202, create_studio_image(ctx.db, data, studio_presets))
                    module = data.get("styleModule")
                    studio_style = None if module in (None, "") else studio_archive_preset(module)
                    job = submit_generation_job(ctx.db, data, studio_style=studio_style)
                    return self._send_json(202, job)

                self._send_json(404, {"error": "Not found"})
            except GenerationError as exc:
                self._send_json(exc.status, {"error": str(exc), **exc.details})
            except PromptConflictError as exc:
                self._send_json(409, {"error": str(exc)})
            except BundleIndexError as exc:
                self._send_json(503, {"error": str(exc)})
            except BundleSyncError as exc:
                self._send_json(500, {"error": str(exc)})

        def do_PATCH(self) -> None:
            if not self._check_local_origin():
                return self._send_json(403, {"error": "仅允许本机页面请求"})
            path = urllib.parse.urlsplit(self.path).path
            m_prompt = re.fullmatch(r"/api/prompts/([A-Za-z0-9-]+)", path)
            if m_prompt:
                return self._save_prompt(m_prompt.group(1))
            m_asset = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)", path)
            if not m_asset:
                return self._send_json(404, {"error": "Not found"})
            try:
                data = self._read_json(max_bytes=2_000_000)
                expected_prompt = data.get("expectedPrompt")
                if expected_prompt is not None and not isinstance(expected_prompt, str):
                    raise GenerationError("原 Prompt 格式无效")
                updated = ctx.db.update_asset(
                    m_asset.group(1),
                    starred=data.get("starred") if "starred" in data else None,
                    liked=data.get("liked") if "liked" in data else None,
                    tags=data.get("tags") if isinstance(data.get("tags"), list) else None,
                    title=data.get("title") if isinstance(data.get("title"), str) else None,
                    prompt=data.get("prompt") if isinstance(data.get("prompt"), str) else None,
                    expected_prompt=expected_prompt,
                )
                if updated is None:
                    return self._send_json(404, {"error": "资产不存在"})
                return self._send_json(200, updated)
            except GenerationError as exc:
                return self._send_json(exc.status, {"error": str(exc)})
            except PromptConflictError as exc:
                return self._send_json(409, {"error": str(exc)})
            except BundleSyncError as exc:
                return self._send_json(500, {"error": str(exc)})

        def do_DELETE(self) -> None:
            if not self._check_local_origin():
                return self._send_json(403, {"error": "仅允许本机页面请求"})
            path = urllib.parse.urlsplit(self.path).path
            m_prompt = re.fullmatch(r"/api/prompts/([A-Za-z0-9-]+)", path)
            if m_prompt:
                prompt_id = m_prompt.group(1)
                try:
                    data = self._read_json(max_bytes=4096)
                    if set(data) != {"updatedAt"}:
                        raise GenerationError("删除提示词需要提供当前版本")
                    result, = ctx.db.delete_selected_prompts([{"id": prompt_id, "updatedAt": prompt_revision(data)}])
                except GenerationError as exc:
                    return self._send_json(exc.status, {"error": str(exc)})
                except sqlite3.Error:
                    return self._send_json(503, {"error": "删除未完成，请刷新后重试"})
                if result["status"] == "missing":
                    return self._send_json(404, {"error": "提示词不存在"})
                if result["status"] != "deleted":
                    return self._send_json(409, {"error": result["error"]})
                return self._send_json(200, {"deleted": True, "id": prompt_id})
            m_asset = re.fullmatch(r"/api/assets/([A-Za-z0-9-]+)", path)
            if not m_asset:
                return self._send_json(404, {"error": "Not found"})
            try:
                deleted = ctx.db.delete_asset(m_asset.group(1))
            except AssetDeleteError as exc:
                return self._send_json(500, {"error": str(exc)})
            except sqlite3.Error:
                LOGGER.exception("删除资产失败")
                return self._send_json(500, {"error": "资产删除未完成，请刷新后重试"})
            if deleted is None:
                return self._send_json(404, {"error": "资产不存在"})
            ctx.prompt_jobs.drop_assets([deleted["id"]])
            return self._send_json(200, {"deleted": True, "id": deleted["id"]})

    return Handler


class StudioServer(ThreadingHTTPServer):
    def __init__(self, address, data_root):
        self._resources = ExitStack()
        try:
            self._resources.enter_context(own_workspace(data_root))
            # Bind before any migrations or recovery. Install the handler after DB setup.
            super().__init__(address, BaseHTTPRequestHandler)
        except BaseException:
            self._resources.close()
            raise

    def server_close(self):
        try:
            super().server_close()
        finally:
            self._resources.close()


def create_server(
    host: str = "127.0.0.1",
    port: int = 8780,
    data_root: Path = DATA_ROOT,
    workspace_root: Path = WORKSPACE_ROOT,
    assets_dir: Path | None = None,
) -> tuple[ThreadingHTTPServer, StudioContext]:
    target_assets_dir = assets_dir if assets_dir is not None else (workspace_root / "资产" / "工作台生成")
    httpd = StudioServer((host, port), data_root)
    try:
        db = StudioDB(data_root / "studio.db", target_assets_dir, workspace_root=workspace_root)
        ctx = StudioContext(db=db, workspace_root=workspace_root)
        httpd._resources.callback(ctx.remix_requests.shutdown)
        httpd._resources.callback(shutdown_workers, db)
        httpd.RequestHandlerClass = make_handler(ctx)
        db.recover_interrupted_jobs()
        ctx.remix_requests.resume()
        threading.Thread(target=ctx.probe_models, daemon=True, name="model-catalog-probe").start()
        return httpd, ctx
    except BaseException:
        httpd.server_close()
        raise
