"""Unified text2img / img2img generation runner & AI prompt assistant for Image Studio."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import uuid
import unicodedata
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from server.image_prompt_cleanup import IMAGE_CLEAN_RULE, clean_image_prompt, strip_image_rules
from server.db import CONTENT_CATEGORIES, BundleIndexError, BundleSyncError, OutfitJobConflictError, PromptConflictError, StudioDB, atomic_write_bytes, detect_image_info, mix_source_label, utc_now
from server.model_config import default_text_profile, image_model_ids, image_policy, read_models, text_policy
from server.portrait_dimensions import DIMENSIONS, format_portrait_description
from server.prompt_categories import prompt_categories
from server.prompt_hash import ZERO_WIDTH, prompt_hash
from server.image_upscale import AI_MODEL, LONG_EDGES, enlarge_image, fit_generated_png, super_resolve_image
from server import fragment_rejections
from server.task_workers import JobWorkers, shutdown_workers


ROOT = Path(__file__).resolve().parent
BRIDGE_SCRIPT = ROOT / "bridge" / "local-chatgpt.mjs"
ALLOWED_SIZES = ("864x1536", "1024x1536", "1024x1024", "1536x1024")
DEFAULT_SIZE = "864x1536"
DATA_URL_RE = re.compile(r"data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)")
IMAGE_WORKERS = JobWorkers("studio-image", 4)
DESCRIPTION_WORKERS = JobWorkers("studio-describe", 3)
DRAFT_WORKERS = JobWorkers("prompt-drafts", 3)
RECREATE_SUBMISSIONS = threading.Lock()
MIX_SUBMISSIONS = threading.Lock()

DEFAULT_OUTFIT_PROMPT_TITLE = "Sofa Fashion Portrait · 882"
GARMENT_TAG = "无模特服装"
BUILTIN_IMAGE_RULE = IMAGE_CLEAN_RULE
OUTFIT_EXTRACT_PROMPT = (
    "从参考图中提取人物实际穿着的整套可见服饰，制作一张无模特服装平铺图。"
    "在干净的中性背景上将各件衣物分别铺开，保持搭配关系，领口、袖口、腰线与衣摆清晰可辨。"
    "忠实保留原有件数、款式、剪裁、颜色、面料、图案、层次及已穿戴的配饰，只提取有图像依据的部分。"
    "平铺图中只出现服饰，不出现人物、脸、手、皮肤、人台、衣架、画中画、标题或额外商品。"
)
OUTFIT_FIT_PROMPT = (ROOT / "outfit-fit-prompt.txt").read_text(encoding="utf-8").strip()
OUTFIT_MODEL_PROMPT = (ROOT / "outfit-model-prompt.txt").read_text(encoding="utf-8").strip() + "\n\n" + OUTFIT_FIT_PROMPT
OUTFIT_SELECTED_MODEL = (
    "图一决定全套服装、鞋和配饰；图二提供试穿模特本人，只取可见的五官、肤色、发型、体型与身材比例。"
    "同一人出现在所有视角。图二原先的衣服、姿势、道具与背景均不带入。"
    "按下列三视图排版，人物以图二为准，衣饰以图一为准，身材比例以图二可见特征为准。"
)


def outfit_action_for(asset: dict[str, Any]) -> str:
    return "try-on" if GARMENT_TAG in asset["tags"] else "extract"


DESCRIBE_TASK = (
    "根据原图反推可以直接生图的中文提示词。按以下固定十维输出，每个标题独占一段，冒号后写具体描述。"
    "所有标题各出现一次，保持名称和顺序；某维没有画面依据时，保留标题并将正文留空。"
    "用户给出的识图侧重点用于细写对应段落。只输出十段提示词。\n\n"
    + "\n".join(f"## {label}：" for label in DIMENSIONS.values())
    + "\n\n优先写出最能让人认出原图的细节及其相互关系。人物段写可见外貌，身材段写可见比例，"
      "表情段写五官与眼神，姿态段写动作、接触和支点，服装段写清每件衣饰的款式、材质与颜色。"
      "场景段交代环境和道具的位置，光线段写明暗与投影，构图段写主体数量、大小、取景、裁切和遮挡。"
      "多人动作分别归属，多格图按阅读顺序交代布局。相机参数段只写有依据的焦点、清晰范围等成像表现；"
      "没有可核实的数值就省略焦距、光圈、快门和 ISO。画面质感段写可见的颗粒、媒介、笔触、边缘或写实程度。"
      "人物身份、遮挡处动作、画外细节和成像原因均须有原图依据。"
      "截图内嵌作品时默认描述作品本身，忽略播放器按钮、水印和网页边框；当界面本身是主体或用户要求分析界面时才写这些元素。"
)

# Older clients may still send the retired CCD polish option. Polish their draft normally.
PROMPT_STYLE_MODULES = {"auto": "自动选档", "ccd": "通用", "anime": "日系厚涂动漫", "2.5d": "半写实 2.5D", "general": "通用"}
CLARIFY_INSTRUCTIONS = """你是澄清器，不是作者；先复述理解，再改。
不改用户已明确指定的主体、场景、风格、构图和约束；保留用户原词与顺序。
逐一找出含糊表述，只把它写成可执行的画面要求，不补无关信息。光线、画幅、画风等未指定且不影响理解时保持开放；不新增主体、道具、场景元素、身份或剧情，不套十维模板。
例：「把这辆车画得醒目点」可改为「把这辆车画得醒目点，让车身与背景有明显反差」。只解释「醒目」，不指定车色、光线或画幅。
区分 explicit、implicit、missing；每项假设单列在 assumptions，并在 changes 对应说明改了哪句及理由。输出长度含标点不得超过原话 2.5 倍。
有含糊表述就最小改写，unchanged=false；意图已清楚则 unchanged=true，clarifiedPrompt 逐字等于原话，changes=[]，question=""。有矛盾时问一个短问题，给最小修正版并说明理由。
最多一个短问题。严格输出 JSON，不要 Markdown 或解释，包含所有字段：
understood（字符串）、explicit、implicit、missing、assumptions（字符串数组）、question（字符串）、clarifiedPrompt（字符串）、changes（含 before、after、reason 字符串的对象数组）、unchanged（布尔值）。"""


POLISH_GUIDANCE = """先理解用户想表达的画面，再润色用户的原话。
理顺口语中的重复、停顿、指代不明和前后倒置。只改影响理解的地方，保留用户的语气、专名、原文案、数量、主体、位置和明确限制。用户留白的内容保持开放，可选词汇只用来表达已有意思。原稿已经清楚且要求相容时逐字保留。
逐项核对要求是否真的冲突。先看它们指的是不是同一个对象、区域、时刻或视角。如果能同时成立，就在正文中写清各自的适用范围。例如用户说“整体暗一点，脸还要看得清”，可以写成“整体保持暗调，脸部五官清晰可辨”。有明确纠正或补充时按用户最后确认的意思整理。只在两个要求确实互斥、且原话无法判断取舍时，在 question 提一个简短问题，保留双方原意和其他确定内容。"""

POLISH_INSTRUCTIONS = POLISH_GUIDANCE + """
只依据草稿及用户的文字补充，保留原文的图号、指代与构图，不把外形描述扩写成额外的机位或分格。
在 understood 用一句话概括意图，在 clarifiedPrompt 给出可以直接使用的中文正文。原稿已经清楚且要求相容时逐字返回，unchanged 为 true，changes 为空。
严格输出 JSON 对象。understood、clarifiedPrompt、question 为字符串，explicit、implicit、missing、assumptions 为字符串数组，unchanged 为布尔值。changes 逐项用 before、after、reason 记录实际改动，遇到冲突时说明协调依据。有暂定解释才写入 assumptions，没有问题则 question 留空。正文只含整理好的描述，所有说明单列。"""


def find_node_binary() -> str:
    found = shutil.which("node")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/node", "/usr/local/bin/node"):
        if Path(candidate).is_file():
            return candidate
    return "node"


class GenerationError(Exception):
    def __init__(self, message: str, status: int = 400, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.details = details or {}


def call_local_chatgpt(payload: dict[str, Any], timeout: int = 260) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [find_node_binary(), str(BRIDGE_SCRIPT)],
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "NODE_USE_ENV_PROXY": os.environ.get("NODE_USE_ENV_PROXY", "1")},
        )
    except FileNotFoundError:
        raise GenerationError("本机连接需要 Node.js 20 或以上版本", status=500)
    except subprocess.TimeoutExpired:
        raise GenerationError(
            "请求等待超时，请稍后再试",
            status=504,
            details={"errorCode": "LOCAL_TIMEOUT", "outcome": "unknown"},
        )
    try:
        output = json.loads(result.stdout)
    except ValueError:
        raise GenerationError(
            "本机连接未返回有效结果，请核对连接状态",
            status=502,
            details={"errorCode": "INVALID_LOCAL_RESPONSE", "outcome": "unknown"},
        )
    if result.returncode or output.get("error"):
        status = 400 if output.get("errorCode") == "CONTENT_REJECTED" else 502
        raise GenerationError(output.get("error") or "本机请求失败", status=status, details=output)
    return output


def _decode_reference(data_url: str, *, max_bytes: int = 8_000_000) -> tuple[str, bytes]:
    clean = data_url.strip()
    match = DATA_URL_RE.fullmatch(clean)
    if not match:
        raise GenerationError("参考图仅支持 PNG、JPEG、WebP 格式")
    try:
        raw = base64.b64decode(match.group(2), validate=True)
        _, mime, _, _ = detect_image_info(raw)
    except ValueError as exc:
        raise GenerationError("无效图片内容") from exc
    if not 0 < len(raw) <= max_bytes:
        raise GenerationError(f"每张参考图最多 {max_bytes // 1_000_000} MB")
    if mime not in ("image/png", "image/jpeg", "image/webp"):
        raise GenerationError("无效图片内容")
    return clean, raw


def validate_data_url(data_url: str) -> str:
    return _decode_reference(data_url)[0]


def asset_to_data_url(db: StudioDB, asset_id: str) -> str:
    asset = db.get_asset(asset_id)
    if asset is None:
        raise GenerationError(f"找不到参考资产：{asset_id}")
    path = db.resolve_path(asset["imagePath"])
    if not path.is_file():
        raise GenerationError(f"参考资产图片文件不存在：{asset['title']}")
    raw = path.read_bytes()
    if not 0 < len(raw) <= 8_000_000:
        raise GenerationError(f"参考资产 {asset['title']} 超出 8 MB 限制")
    _, mime, _, _ = detect_image_info(raw)
    if mime not in ("image/png", "image/jpeg", "image/webp"):
        raise GenerationError("参考图仅支持 PNG、JPEG、WebP 格式")
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def resolve_references(db: StudioDB, refs: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]]]:
    if len(refs) > 3:
        raise GenerationError("单次最多支持 3 张参考图")
    data_urls: list[str] = []
    summaries: list[dict[str, Any]] = []
    for item in refs:
        if not isinstance(item, dict):
            raise GenerationError("参考图条目格式无效")
        kind = item.get("kind")
        if kind == "asset":
            aid = str(item.get("assetId") or "")
            data_urls.append(asset_to_data_url(db, aid))
            summaries.append({"kind": "asset", "assetId": aid})
        elif kind == "upload":
            data_urls.append(validate_data_url(str(item.get("dataUrl") or "")))
            summaries.append({"kind": "upload", "name": str(item.get("name") or "本地图")})
        else:
            raise GenerationError("不支持的参考图来源类型")
    return data_urls, summaries


def configured_text_policy(text_profile: str | None) -> tuple[str, dict[str, Any]]:
    config = read_models()
    if text_profile is None:
        text_profile = default_text_profile(config)
    if not isinstance(text_profile, str):
        raise GenerationError("文本模型档位格式无效")
    policy = text_policy(text_profile, config)
    if policy is None:
        raise GenerationError("所选文本模型档位尚未启用")
    return text_profile, policy


def _text_model_record(result: dict[str, Any], text_profile: str) -> dict[str, Any]:
    record = {"textProfile": text_profile}
    if isinstance(result.get("model"), str) and result["model"]:
        record["textModel"] = result["model"]
        if result.get("modelSource"):
            record["textModelSource"] = result["modelSource"]
    return record


def _validate_draft_request(brief: str, count: int) -> None:
    if not isinstance(brief, str) or not brief.translate(ZERO_WIDTH).strip():
        raise GenerationError("请先输入想创作的主题或要求")
    try:
        brief.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise GenerationError("创作要求包含无效的 Unicode 字符") from exc
    if type(count) is not int or not 1 <= count <= 10:
        raise GenerationError("生成数量须为 1 到 10 的整数")


def generate_library_drafts(brief: str, count: int) -> dict[str, Any]:
    """Generate standalone prompt drafts for review without saving or creating images."""
    _validate_draft_request(brief, count)
    return _generate_library_drafts(brief, count, *configured_text_policy(None))


def library_draft_instructions(count: int | str) -> str:
    return (
        f"根据用户的创作要求写出恰好 {count} 条可直接用于文生图的独立提示词。"
        "保留用户指定的主体、风格与限制；在允许变化的地方区分各方案，例如视角、动作、场景或构图。"
        "每条正文完整描述一幅画面，单独使用时也能理解。不引用其他方案，不靠改标题或替换同义词凑数。"
        "使用用户要求的语言，默认中文。只返回 JSON 对象，格式为"
        '{"items":[{"title":"简短且能区分方案的标题","prompt":"完整的生图提示词正文"}]}。'
    )


def is_retryable_text_batch_error(error):
    """Retry only technical failures, honoring account errors, refusals and creative conflicts."""
    if error.status not in (502, 503, 504):
        return False
    details = error.details
    diagnostics = details.get("diagnostics") or {}
    upstream_status = diagnostics.get("httpStatus")
    if details.get("outcome") == "failed" or (isinstance(upstream_status, int) and 400 <= upstream_status < 500):
        return False
    if details.get("errorCode") in ("CONTENT_REJECTED", "AUTH_EXPIRED", "RATE_LIMIT"):
        return False
    upstream_code = diagnostics.get("upstreamCode")
    return not upstream_code or upstream_code in ("server_error", "internal_server_error", "service_unavailable",
                                                 "gateway_timeout", "upstream_timeout")


def _read_draft_rows(result, size, seen):
    """Retain each usable row even if the model omits or duplicates a sibling."""
    raw = result.get("text")
    if not isinstance(raw, str):
        raise GenerationError("AI 返回的提示词格式无效", status=502)
    fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]+?)\s*```", raw.strip(), flags=re.IGNORECASE)
    try:
        parsed = json.loads(fenced.group(1) if fenced else raw)
        items = parsed["items"]
        if not isinstance(items, list):
            raise ValueError("expected draft list")
    except (KeyError, ValueError, TypeError) as exc:
        raise GenerationError("AI 返回的提示词格式无效", status=502) from exc

    rows = []
    for item in items:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(k), str) or not item[k].translate(ZERO_WIDTH).strip()
            for k in ("title", "prompt")
        ):
            continue
        try:
            item["title"].encode("utf-8")
            digest = prompt_hash(item["prompt"])
        except UnicodeEncodeError:
            continue
        if digest in seen:
            continue
        seen.add(digest)
        rows.append({"title": item["title"].strip(), "prompt": item["prompt"]})
        if len(rows) == size:
            break
    return rows


def _generate_library_drafts(brief: str, count: int, text_profile: str, policy: dict, *, on_progress=None) -> dict[str, Any]:
    drafts, warnings = [], []
    models, seen = [], set()
    record = {"textProfile": text_profile}
    last_error = None
    group_size = 3
    for start in range(0, count, group_size):
        size = min(count - start, group_size)
        instructions = library_draft_instructions(size)
        if count > group_size:
            instructions += f"本批共 {count} 条，本次创作第 {start + 1} 至 {start + size} 条。"
        if drafts:
            titles = [item["title"][:80] for item in drafts]
            instructions += "此前的方案标题如下，请从不同视角继续：" + json.dumps(titles, ensure_ascii=False)
        try:
            result = call_local_chatgpt({
                "action": "text", "modelPolicy": policy, "prompt": brief, "instructions": instructions,
            }, timeout=140)
            record = _text_model_record(result, text_profile)
            if record.get("textModel") and record["textModel"] not in models:
                models.append(record["textModel"])
            new_rows = _read_draft_rows(result, size, seen)
            drafts.extend(new_rows)
            if len(new_rows) < size:
                raise GenerationError(f"收到 {len(new_rows)}/{size} 条完整且不同的草稿", status=502, details=record)
        except GenerationError as exc:
            last_error = exc
            warnings.append(f"第 {start + 1}–{start + size} 条：{exc}")
            if not is_retryable_text_batch_error(exc):
                break
        if on_progress and drafts:
            on_progress(drafts, record, warnings)
    if not drafts:
        if last_error:
            if not last_error.details:
                last_error.details.update(record)
            raise last_error
        raise GenerationError("未生成有效的提示词草稿", status=502)
    response = {"items": drafts, **record}
    if len(models) > 1:
        response["textModels"] = models
    if warnings:
        response["warnings"] = warnings
    return response


def submit_draft_job(db: StudioDB, brief: str, count: int, request_id: str | None) -> dict[str, Any]:
    _validate_draft_request(brief, count)
    if request_id is not None:
        try:
            if not isinstance(request_id, str):
                raise ValueError
            request_id = str(uuid.UUID(request_id))
        except ValueError as exc:
            raise GenerationError("无效的提交编号") from exc
    profile, policy = configured_text_policy(None)
    params = {"textProfile": profile, "requestedModel": policy["primary"], "count": count}
    try:
        job = db.create_job(job_id=request_id, mode="prompt_drafts", title=derive_auto_title(brief, "prompt_drafts"),
                            prompt=brief, params=params)
    except sqlite3.IntegrityError:
        prior = db.get_job(request_id) if request_id else None
        if not prior:
            raise
        if prior["mode"] != "prompt_drafts" or prior["prompt"] != brief or prior["params"].get("count") != count:
            raise GenerationError("提交编号已被另一个任务使用，请重新发起", status=409)
        return prior
    try:
        DRAFT_WORKERS.submit(_run_draft_job, db, job, policy)
    except (RuntimeError, OSError) as exc:
        message = "生成队列暂时不可用，请重新提交"
        db.update_job(job["id"], status="failed", error=message)
        raise GenerationError(message, status=503) from exc
    return job


def _run_draft_job(db: StudioDB, job: dict[str, Any], policy: dict) -> None:
    job_id = job["id"]
    if not db.transition_job(job_id, "queued", "running"):
        return
    params = job["params"].copy()
    def checkpoint(drafts, record, warnings):
        params.update(record, drafts=drafts, completedCount=len(drafts), warnings=warnings)
        db.update_job(job_id, status="running", params=params)

    try:
        result = _generate_library_drafts(job["prompt"], params["count"], params["textProfile"], policy,
                                          on_progress=checkpoint)
        params["drafts"] = result.pop("items")
        params.update(result, completedCount=len(params["drafts"]))
        partial = params["completedCount"] < params["count"]
        db.update_job(job_id, status="partial" if partial else "completed",
                      error="；".join(params.get("warnings", [])) if partial else "", params=params)
    except GenerationError as exc:
        diagnostics = exc.details.get("diagnostics")
        if isinstance(diagnostics, dict) and isinstance(diagnostics.get("attemptedModel"), str):
            params["attemptedModel"] = diagnostics["attemptedModel"]
        params.update({key: exc.details[key] for key in ("textModel", "textModelSource") if exc.details.get(key)})
        db.update_job(job_id, status="failed", error=str(exc), params=params)
    except Exception as exc:
        db.update_job(job_id, status="partial" if params.get("drafts") else "failed",
                      error=f"生成提示词失败（{type(exc).__name__}）", params=params)


def ai_describe_asset_prompt(db: StudioDB, asset_id: str, *, text_profile: str | None = None) -> str:
    """Use local ChatGPT vision to generate an unsaved prompt for an existing asset."""
    return describe_asset_with_model(db, asset_id, text_profile=text_profile)["prompt"]


def describe_asset_with_model(
    db: StudioDB, asset_id: str, *, text_profile: str | None = None,
) -> dict[str, Any]:
    return _describe_asset(db, asset_id, *configured_text_policy(text_profile))


def _describe_asset(
    db: StudioDB, asset_id: str, text_profile: str, policy: dict[str, Any],
) -> dict[str, Any]:
    if db.get_asset(asset_id) is None:
        raise GenerationError("资产不存在", status=404)
    image_url = asset_to_data_url(db, asset_id)
    generated = describe_image(image_url, text_profile, policy)
    generated["prompt"] = generated.pop("text")
    return generated


def describe_image(image_url: str, text_profile: str, policy: dict[str, Any], *, focus: str = "") -> dict[str, Any]:
    prompt = DESCRIBE_TASK + ("\n\n识图侧重点：" + focus if focus.strip() else "")
    result = request_plain_text(prompt, [image_url], text_profile, policy)
    raw = result.pop("text")
    try:
        result["text"] = format_portrait_description(raw)
    except ValueError as exc:
        raise GenerationError(str(exc), status=502, details=result) from exc
    return result


def request_plain_text(prompt: str, image_urls: list[str], text_profile: str, policy: dict[str, Any]) -> dict[str, Any]:
    result = call_local_chatgpt(
        {
            "action": "text",
            "instructions": "",
            "prompt": prompt,
            "references": image_urls,
            "modelPolicy": policy,
        },
        timeout=140,
    )
    text = result.get("text")
    generated = text.strip() if isinstance(text, str) else ""
    if not generated:
        raise GenerationError("AI 未返回有效提示词", status=502)
    return {"text": generated, **_text_model_record(result, text_profile)}


class PromptJobs:
    """Run and save asset descriptions in the background."""

    def __init__(self, db: StudioDB) -> None:
        self.db = db
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _summary(job: dict[str, Any]) -> dict[str, Any]:
        return job.copy()

    def submit(
        self, asset_id: str, *, text_profile: str | None = None,
    ) -> dict[str, Any]:
        text_profile, policy = configured_text_policy(text_profile)
        with self._lock:
            asset = self.db.get_asset(asset_id)
            if asset is None:
                raise GenerationError("资产不存在", status=404)
            existing = self._jobs.get(asset_id)
            if existing and existing["status"] in ("queued", "running"):
                return self._summary(existing)
            params = {"textProfile": text_profile, "requestedModel": policy["primary"]}
            job = self.db.create_job(
                mode="ai_describe", title=asset["title"], prompt="", params=params, asset_id=asset_id,
            )
            job.update(textProfile=params["textProfile"])
            self._jobs[asset_id] = job
            queued = self._summary(job)
        try:
            DESCRIPTION_WORKERS.submit(self._run, self.db, job, asset["prompt"], text_profile, policy,
                                       refresh=self._refresh)
        except (RuntimeError, OSError) as exc:
            with self._lock:
                if job["status"] == "queued":
                    self._finish(job, "failed", error="工作台无法启动识图任务，请稍后重试")
            raise GenerationError("工作台无法启动识图任务，请稍后重试", status=503) from exc
        return queued

    def _refresh(self, job):
        with self._lock:
            if saved := self.db.get_job(job["id"]):
                job.update(saved)

    def _run(
        self, db: StudioDB, job: dict[str, Any], base_prompt: str, text_profile: str,
        policy: dict[str, Any],
    ) -> None:
        with self._lock:
            if job["status"] != "queued":
                return
            if not db.transition_job(job["id"], "queued", "running"):
                return
            job.update(status="running", updatedAt=utc_now())
        try:
            details = _describe_asset(db, job["assetId"], text_profile, policy)
            prompt = details.pop("prompt")
            with self._lock:
                if job["status"] != "running":
                    return
                if not details.get("textModel"):
                    raise GenerationError("识图端未返回实际模型记录", status=502)
                try:
                    asset = db.update_asset(
                        job["assetId"], prompt=prompt, expected_prompt=base_prompt,
                        params_update={**details, "descriptionPromptHash": prompt_hash(prompt)},
                    )
                except BundleSyncError:
                    self._finish(job, "partial", error="已入库，但资产文件同步失败。请点「重新同步」重试。",
                                 asset=db.get_asset(job["assetId"]), details=details)
                    return
                if asset is None:
                    raise GenerationError("资产不存在", status=404)
                self._finish(job, "completed", asset=asset, details=details)
                return
        except PromptConflictError:
            result = {"status": "failed", "error": "当前 Prompt 在识图期间已更新，请重新识图后再保存。"}
        except GenerationError as exc:
            result = {"status": "failed", "error": str(exc), "details": {
                key: exc.details[key] for key in ("textProfile", "textModel", "textModelSource") if key in exc.details}}
        except Exception as exc:
            result = {"status": "failed", "error": f"AI 补充 Prompt 失败（{type(exc).__name__}）"}
        with self._lock:
            if job["status"] == "running":
                self._finish(job, **result)

    def _finish(
        self, job: dict[str, Any], status: str, *, error: str = "",
        asset: dict[str, Any] | None = None, details: dict[str, Any] | None = None,
    ) -> None:
        model = details or {}
        saved = self.db.update_job(job["id"], status=status, error=error, params={**job["params"], **model})
        assert saved is not None
        job.update(saved, **model)
        if asset is not None:
            job["asset"] = asset

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._summary(job) for job in self._jobs.values()]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return next((job.copy() for job in self._jobs.values() if job["id"] == job_id), None)

    def cancel(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = next((item for item in self._jobs.values() if item["id"] == job_id), None)
            if job is None:
                return None
            if job["status"] == "cancelled":
                return self._summary(job)
            if job["status"] != "queued" or not self.db.transition_job(job_id, "queued", "cancelled"):
                raise GenerationError("只有排队任务可以取消", status=409)
            saved = self.db.get_job(job_id)
            assert saved is not None
            job.update(saved)
            return self._summary(job)

    def sync_bundle(self, asset_id: str) -> dict[str, Any] | None:
        with self._lock:
            asset = self.db.sync_asset_bundle(asset_id)
            job = self._jobs.get(asset_id)
            if asset is not None and job and job["status"] == "partial":
                saved = self.db.get_job(job["id"])
                assert saved is not None
                job.update(saved, asset=asset)
            return asset

    def drop_assets(self, asset_ids: list[str]) -> None:
        with self._lock:
            for asset_id in asset_ids:
                job = self._jobs.pop(asset_id, None)
                if job and job["status"] in ("queued", "running"):
                    self._finish(job, "cancelled", error="源资产已删除")


def assist_messages(polish: bool, draft: str, clarification: str, module_label: str) -> tuple[str, str]:
    user_prompt = draft + ("\n\n用户补充说明：" + clarification if clarification else "")
    instructions = (POLISH_INSTRUCTIONS if polish else CLARIFY_INSTRUCTIONS) + "\n可选词汇参考：" + module_label
    return instructions, user_prompt


def ai_assist_prompt(
    db: StudioDB, *, action: str, draft: str, references: list[dict[str, Any]] | None = None,
    clarification: str = "", module: str = "auto", text_profile: str | None = None,
    module_label: str | None = None, text_selection: tuple[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if action not in ("enhance", "ten_dim", "polish"):
        raise GenerationError("不支持的 AI 提示词操作")
    if module_label is None:
        if not isinstance(module, str) or module not in PROMPT_STYLE_MODULES:
            raise GenerationError("不支持的提示词画风模块")
        module_label = PROMPT_STYLE_MODULES[module]
    polish = action == "polish"
    if polish and references:
        raise GenerationError("AI 润色只接收文字草稿，请移除参考图")
    if not draft.strip() and not references:
        raise GenerationError("请先输入要润色的文字草稿" if polish else "请先输入主题或草稿，或先添加参考图")
    if len(clarification) > 2000:
        raise GenerationError("补充说明最多 2000 字")
    text_profile, policy = text_selection or configured_text_policy(text_profile)
    ref_urls, _ = resolve_references(db, references or [])
    instructions, user_prompt = assist_messages(polish, draft, clarification, module_label)
    result = call_local_chatgpt({
        "action": "text", "instructions": instructions,
        "prompt": user_prompt, "references": ref_urls,
        "modelPolicy": policy,
    }, timeout=140)
    raw = result.get("text", "")
    try:
        if not isinstance(raw, str):
            raise ValueError()
        raw = re.sub(r"\A\s*```(?:json)?\s*|\s*```\s*\Z", "", raw, flags=re.IGNORECASE)
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end < start:
            raise ValueError()
        parsed = json.loads(raw[start:end + 1])
        if not isinstance(parsed, dict):
            raise ValueError()
        for key in ("understood", "question", "clarifiedPrompt"):
            if not isinstance(parsed.get(key), str):
                raise ValueError()
        for key in ("explicit", "implicit", "missing", "assumptions"):
            if not isinstance(parsed.get(key), list) or any(not isinstance(x, str) for x in parsed[key]):
                raise ValueError()
        if type(parsed.get("unchanged")) is not bool or not isinstance(parsed.get("changes"), list):
            raise ValueError()
        if any(not isinstance(x, dict) or any(not isinstance(x.get(k), str) for k in ("before", "after", "reason")) for x in parsed["changes"]):
            raise ValueError()
        if polish:
            candidate = parsed["clarifiedPrompt"].strip()
            if not candidate or (candidate == user_prompt.strip() and candidate != draft.strip()):
                raise GenerationError("模型未返回有效的润色稿", status=502)
            if candidate == draft.strip():
                parsed.update(clarifiedPrompt=draft, unchanged=True, changes=[])
            else:
                parsed.update(clarifiedPrompt=candidate, unchanged=False)
        elif parsed["unchanged"]:
            parsed.update(clarifiedPrompt=draft, changes=[], question="")
        elif not parsed["clarifiedPrompt"].strip():
            raise ValueError()
    except (ValueError, TypeError):
        raise GenerationError("润色结果格式无效" if polish else "澄清结果格式无效", status=502)
    keys = ("understood", "explicit", "implicit", "missing", "assumptions", "question", "clarifiedPrompt", "changes", "unchanged")
    return {**{key: parsed[key] for key in keys}, "textModel": None, "textModelSource": None, **_text_model_record(result, text_profile)}


def derive_auto_title(prompt: str, mode: str) -> str:
    first_line = next((line.strip() for line in prompt.splitlines() if line.strip()), "")
    # Strip common 10-dim prefix like "人物：" if present so titles read cleanly
    cleaned = re.sub(r"^[\u4e00-\u9fff]{1,6}[：:]\s*", "", first_line).strip() or first_line
    if cleaned:
        return cleaned[:32]
    return "图生图" if mode == "img2img" else "文生图"


def _reference_file(db: StudioDB, digest: Any) -> Path | None:
    if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
        return db.db_path.parent / "job-references" / digest
    return None


def snapshot_asset_reference(db, asset_id):
    asset = db.get_asset(asset_id)
    if not asset:
        raise GenerationError("参考图片已移出资产库", status=409)
    path = db.resolve_path(asset["imagePath"])
    if not path.is_file():
        raise GenerationError("参考图片文件缺失", status=409)
    raw = path.read_bytes()
    if len(raw) > 8_000_000:
        binary = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        try:
            raw = subprocess.run([binary, "-v", "error", "-i", str(path), "-frames:v", "1", "-vf",
                                  "scale=2048:2048:force_original_aspect_ratio=decrease",
                                  "-c:v", "mjpeg", "-q:v", "2", "-f", "image2pipe", "pipe:1"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise GenerationError("无法制作图片的参考副本") from exc
    try:
        mime = detect_image_info(raw)[1]
    except ValueError as exc:
        raise GenerationError("无法读取参考图片") from exc
    if mime not in ("image/png", "image/jpeg", "image/webp") or len(raw) > 8_000_000:
        raise GenerationError("无法制作当前图片的模型参考副本")
    digest = hashlib.sha256(raw).hexdigest()
    target = db.db_path.parent / "job-references" / digest
    if not target.exists():
        atomic_write_bytes(target, raw)
    return {"kind": "upload", "name": asset["title"], "uploadSha256": digest, "uploadMime": mime,
            "originalAssetId": asset_id}


def _snapshot_generation_references(db: StudioDB, references: list, *, max_bytes: int = 8_000_000, freeze_assets: bool = False) -> list[dict[str, Any]]:
    metadata: list[dict[str, Any]] = []
    uploads: dict[str, bytes] = {}
    for ref in references:
        if not isinstance(ref, dict):
            raise GenerationError("参考图条目格式无效")
        if ref.get("kind") == "asset":
            asset_id = str(ref.get("assetId") or "")
            if freeze_assets:
                metadata.append(snapshot_asset_reference(db, asset_id))
                continue
            if db.get_asset(asset_id) is None:
                raise GenerationError("找不到指定的参考资产")
            metadata.append({"kind": "asset", "assetId": asset_id})
        elif ref.get("kind") == "upload":
            data_url, raw = _decode_reference(str(ref.get("dataUrl") or ""), max_bytes=max_bytes)
            digest = hashlib.sha256(raw).hexdigest()
            uploads[digest] = raw
            metadata.append({
                "kind": "upload",
                "name": str(ref.get("name") or "本地图"),
                "uploadSha256": digest,
                "uploadMime": data_url.split(";", 1)[0].removeprefix("data:"),
            })
        else:
            raise GenerationError("不支持的参考图来源类型")
    try:
        for digest, raw in uploads.items():
            path = db.db_path.parent / "job-references" / digest
            if not path.is_file():
                atomic_write_bytes(path, raw)
    except OSError as exc:
        raise GenerationError("无法保存上传的参考图，请检查工作台数据目录", status=500) from exc
    return metadata


def generation_rerun_blocker(db: StudioDB, job: dict[str, Any], *, follow_portrait: bool = True,
                              changed_prompt: bool = False) -> str | None:
    if job["params"].get("photoSeriesId"):
        return "历史组照任务仅供查看。"
    if job["mode"] not in ("text2img", "img2img"):
        return "只有生图任务可以切换模型重新生成"
    if job["status"] not in ("completed", "failed", "unknown", "cancelled"):
        return "请等原任务结束后再重新生成"
    if not changed_prompt and fragment_rejections.is_content_rejected(job.get("error", ""), job["params"]):
        return "本次组合已被内容审核拒绝，已停止重跑。"
    portrait_id = job["params"].get("portraitMixId")
    saved_version = db.mix_version_for_job(job["id"]) if follow_portrait else None
    if follow_portrait and (portrait_id or saved_version):
        if job["status"] == "completed":
            return "本方案已有成片"
        if saved_version:
            latest = db.latest_mix_version_jobs([saved_version]).get(saved_version)
            try:
                _current_mix_prompt(db, db.mix_versions([saved_version])[saved_version])
            except GenerationError as error:
                return str(error)
        else:
            latest = db.latest_portrait_jobs([portrait_id]).get(portrait_id)
        if latest and latest["id"] != job["id"]:
            return "本方案已有更新的生图任务，请查看最新一条"
    if not job["prompt"].strip():
        if job["params"].get("presetKind") == "recreate":
            return "内容反推未完成，请在生图创作台选择画风并输入主体和场景"
        return "原任务没有保存提示词"
    references = job["params"].get("referencesMeta", [])
    if not isinstance(references, list) or len(references) > 3:
        return "原任务的参考图记录不完整"
    if (job["mode"] == "img2img") != bool(references):
        return "原任务的参考图记录不完整"
    for ref in references:
        if not isinstance(ref, dict):
            return "原任务的参考图记录不完整"
        if ref.get("kind") == "asset":
            asset = db.get_asset(str(ref.get("assetId") or ""))
            if not asset or not db.resolve_path(asset["imagePath"]).is_file():
                return "原参考资产已删除或图片文件缺失"
        elif ref.get("kind") == "upload":
            path = _reference_file(db, ref.get("uploadSha256"))
            if ref.get("uploadMime") not in ("image/png", "image/jpeg", "image/webp") or path is None or not path.is_file():
                return "原任务的上传参考图没有留存，请在创作台重新上传"
        else:
            return "原任务的参考图记录不完整"
    return None


def _generation_request_id(request_id: Any) -> str | None:
    if request_id is None:
        return None
    try:
        value = uuid.UUID(request_id) if isinstance(request_id, str) else None
        if value is None or value.version != 4:
            raise ValueError
    except ValueError as exc:
        raise GenerationError("无效的提交编号") from exc
    return str(value)


def _studio_request(payload: dict) -> tuple[str, str] | None:
    request_id = _generation_request_id(payload.get("requestId"))
    if not request_id:
        return None
    # Hash the original operation, including the order and contents of uploads, before
    # recipes are expanded. Replaying after a catalog change must still return the receipt.
    body = {key: value for key, value in payload.items() if key != "requestId"}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return request_id, digest


def _studio_receipt(db: StudioDB, request: tuple[str, str]) -> dict | None:
    job = db.get_job(request[0])
    if job and job["params"].get("studioRequestHash") != request[1]:
        raise GenerationError("提交编号已用于其他生成参数，请重新发起", status=409)
    return job


def _existing_rerun_job(
    db: StudioDB, request_id: str | None, source_id: str, model: str | None,
    library_prompt: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    job = db.get_job(request_id) if request_id else None
    if job and (job["params"].get("sourceJobId") != source_id or job["params"].get("requestedModel") != model
                or (library_prompt and job["params"].get("libraryPromptId") != library_prompt["id"])):
        raise GenerationError("提交编号已被另一个任务使用，请重新发起", status=409)
    return job


def _check_prompt_revision(item, expected_updated_at):
    if expected_updated_at is not None and item["updatedAt"] != expected_updated_at:
        raise PromptConflictError("提示词已修改，请重新勾选")


def _current_mix_prompt(db: StudioDB, version: dict[str, str], expected_updated_at=None) -> dict[str, Any]:
    item = db.get_prompt(version["promptId"])
    if not item or prompt_hash(item["prompt"]) != version["promptHash"]:
        raise GenerationError("这版提示词已在 Prompt 管理中修改或移出，请查看最新提示词", status=409)
    _check_prompt_revision(item, expected_updated_at)
    return item


def _concurrent_mix_retry(db: StudioDB, version_id: str, source_id: str, model: str) -> dict[str, Any] | None:
    latest = db.latest_mix_version_jobs([version_id]).get(version_id)
    if not latest or latest["id"] == source_id:
        return None
    if (latest["status"] in ("queued", "running") and latest["params"].get("sourceJobId") == source_id
            and latest["params"].get("requestedModel") == model):
        return latest
    raise GenerationError("本方案已有更新的生图任务，请查看最新一条", status=409)


def submit_saved_mix(
    db: StudioDB, version_id: str, version: dict[str, str], request_id: str | None, *, from_library: bool = False, expected_updated_at=None, profile="standard",
) -> dict[str, Any]:
    """Submit the saved wording once, even when both views request it together."""
    with MIX_SUBMISSIONS:
        if request_id and (registered := db.get_job(request_id)):
            linked = db.mix_version_for_job(request_id)
            linked_version = db.mix_versions([linked]).get(linked) if linked else None
            if not linked_version or any(linked_version[k] != version[k] for k in ("promptId", "promptHash")):
                raise GenerationError("提交编号已被另一个任务使用，请重新发起", status=409)
            if from_library:
                return registered
        if from_library and request_id:
            if replay := db.mix_request_job(request_id, version["promptId"]):
                return replay
        latest = db.latest_mix_version_jobs([version_id]).get(version_id)
        if latest and (not from_library or latest["status"] in ("queued", "running", "completed")):
            job = latest
        else:
            item = _current_mix_prompt(db, version, expected_updated_at)
            source_id = latest["id"] if latest else item.get("sourceJobId")
            try:
                if source_id:
                    job = regenerate_job(db, source_id, None, request_id, library_prompt=item, mix_version=version_id, profile=profile)
                else:
                    job = submit_generation_job(db, {"prompt": item["prompt"], "title": item["title"], "modelProfile": profile},
                                                request_id=request_id, library_prompt=item, portrait_mix_id=version_id)
            except (PromptConflictError, sqlite3.IntegrityError):
                # SQLite also arbitrates against a simultaneous task-center retry or another server process.
                job = db.latest_mix_version_jobs([version_id]).get(version_id)
                if job is None or (latest and job["id"] == latest["id"]):
                    raise GenerationError("提示词或任务已更新，请刷新后重试", status=409)
        if from_library and request_id and request_id != job["id"]:
            db.remember_mix_request(request_id, version["promptId"], job["id"])
        return job


def submit_library_prompt(
    db: StudioDB, prompt_id: str, request_id: Any = None, *, mix_group: str | None = None,
    expected_updated_at: str | None = None, profile: str = "standard",
) -> dict[str, Any]:
    request_id = _generation_request_id(request_id)

    def prior_submission():
        job = db.get_job(request_id) if request_id else None
        if job and job["params"].get("libraryPromptId") != prompt_id:
            raise GenerationError("提交编号已被另一个任务使用，请重新发起", status=409)
        return job or (db.mix_request_job(request_id, prompt_id) if request_id else None)

    # A network retry may arrive after the completed job consumed its library item.
    if prior := prior_submission():
        return prior
    item = db.get_prompt(prompt_id)
    if item is None:
        if prior := prior_submission():
            return prior
        if completed := db.latest_consumed_mix_job(prompt_id):
            if request_id:
                db.remember_mix_request(request_id, prompt_id, completed["id"])
            return completed
        raise GenerationError("提示词已移出 Prompt 管理", status=404)
    _check_prompt_revision(item, expected_updated_at)
    if version_id := db.mix_version_for_prompt(prompt_id, item["prompt"], mix_group=mix_group):
        return submit_saved_mix(db, version_id, db.mix_versions([version_id])[version_id], request_id,
                                from_library=True, expected_updated_at=expected_updated_at, profile=profile)
    if mix_group is not None:
        raise GenerationError("该 Prompt 已移出当前混搭组，请刷新列表", status=409)
    def active_submission(current):
        if not current or not current.get("activeJobId"):
            return None
        active = db.get_job(current["activeJobId"])
        if active and active["params"].get("libraryPromptHash") == prompt_hash(item["prompt"]):
            if request_id:
                db.remember_mix_request(request_id, prompt_id, active["id"])
            return active
        return None

    if active := active_submission(item):
        return active
    try:
        if item.get("sourceJobId"):
            return regenerate_job(db, item["sourceJobId"], None, request_id, library_prompt=item, profile=profile)
        return submit_generation_job(db, {"prompt": item["prompt"], "modelProfile": profile}, request_id=request_id, library_prompt=item)
    except (sqlite3.IntegrityError, PromptConflictError):
        if prior := prior_submission():
            return prior
        if active := active_submission(db.get_prompt(prompt_id)):
            return active
        raise


def _restore_references(db, metadata):
    references = []
    for ref in metadata:
        if ref["kind"] == "asset":
            references.append(ref)
            continue
        path = _reference_file(db, ref["uploadSha256"])
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise GenerationError("原上传参考图已无法读取，请在创作台重新上传", status=409) from exc
        if hashlib.sha256(raw).hexdigest() != ref["uploadSha256"]:
            raise GenerationError("原上传参考图已损坏，请在创作台重新上传", status=409)
        data_url = f"data:{ref['uploadMime']};base64,{base64.b64encode(raw).decode('ascii')}"
        references.append({"kind": "upload", "name": ref.get("name"), "dataUrl": data_url})
    return references


def regenerate_job(
    db: StudioDB, source_id: str, model: Any, request_id: Any = None, *,
    library_prompt: dict[str, Any] | None = None, mix_version: str | None = None, profile: str | None = None,
) -> dict[str, Any]:
    source = db.get_job(source_id)
    if source is None:
        raise GenerationError("找不到原生成任务", status=404)
    if source["params"].get("provider") == "local" and source["params"].get("recipe") != "upscale":
        raise GenerationError("本机任务缺少可重跑的本地配方", status=409)
    if source["params"].get("recipe") == "upscale":
        if model is not None:
            raise GenerationError("本机放大无需选择图像模型")
        request_id = _generation_request_id(request_id)
        if existing := _existing_rerun_job(db, request_id, source_id, None, library_prompt):
            return existing
        if reason := generation_rerun_blocker(db, source):
            raise GenerationError(reason, status=409)
        params = {**source["params"], "sourceJobId": source_id}
        params.pop("outputSize", None)
        params.pop("model", None)
        for key in ("libraryPromptId", "libraryPromptHash"):
            params.pop(key, None)
        if library_prompt:
            if library_prompt["prompt"] != source["prompt"]:
                raise GenerationError("本机超分只处理原图，无法应用改写的提示词。请在任务中心重跑原任务。", status=409)
            params.update(libraryPromptId=library_prompt["id"], libraryPromptHash=prompt_hash(library_prompt["prompt"]))
        return _submit_upscale_job(db, (library_prompt or source)["title"], params, request_id=request_id,
                                   library_prompt=library_prompt)
    if profile:
        policy = image_policy(profile)
        if not policy:
            raise GenerationError("该生图模型档位尚未启用")
        model = policy["primary"]
    if model is None:
        model = source["params"].get("requestedModel") or source["params"].get("model") or image_policy("standard")["primary"]
        if model not in image_model_ids():
            raise GenerationError("原任务使用的模型当前不可用，无法重跑", status=409)
    if not isinstance(model, str) or model not in image_model_ids():
        raise GenerationError("请选择工作台已配置的图像模型")
    request_id = _generation_request_id(request_id)
    existing = _existing_rerun_job(db, request_id, source_id, model, library_prompt)
    if existing:
        return existing
    # A recovered prompt can be edited in Prompt 管理. Its new content is an independent image.
    same_portrait = library_prompt is None or library_prompt["prompt"] == source["prompt"]
    portrait_id = source["params"].get("portraitMixId") if same_portrait else None
    if mix_version is None and same_portrait:
        mix_version = db.mix_version_for_job(source_id)
    if mix_version:
        if concurrent := _concurrent_mix_retry(db, mix_version, source_id, model):
            return concurrent
        if source["status"] == "completed":
            raise GenerationError("本方案已有成片", status=409)
        library_prompt = _current_mix_prompt(db, db.mix_versions([mix_version])[mix_version],
                                             library_prompt.get("updatedAt") if library_prompt else None)
        portrait_id = mix_version
    blocker = generation_rerun_blocker(db, source, follow_portrait=same_portrait and not mix_version,
                                       changed_prompt=not same_portrait)
    if blocker:
        if portrait_id and (prior := _existing_rerun_job(db, request_id, source_id, model, library_prompt)):
            return prior
        if library_prompt and source["mode"] == "img2img" and "参考" in blocker and "创作台" not in blocker:
            blocker += "，请在创作台重新选择参考图"
        raise GenerationError(blocker, status=409)

    references = _restore_references(db, source["params"].get("referencesMeta", []))
    recreate = None
    if source["params"].get("presetKind") == "recreate":
        fields = ("presetKind", "stylePreset", "sourceAssetId", "recreateArchive", "recreateLabel",
                  "contentPromptHash", "promptHash", "textModel", "textProfile", "textModelSource")
        recreate = {key: source["params"][key] for key in fields if key in source["params"]}
    conversion = None
    params = source["params"]
    preset_id = params.get("stylePreset")
    if source["mode"] == "img2img" and isinstance(preset_id, str) and params.get("presetKind") in (None, "layout"):
        # Earlier layout jobs recorded the preset ID but not its display label.
        legacy_labels = {"three-view": "三视图", "daily-storyboard": "日常分镜"}
        label = params.get("layoutLabel") or legacy_labels.get(preset_id)
        if preset_id and isinstance(label, str) and label:
            conversion = {"stylePreset": preset_id, "presetKind": "layout", "layoutLabel": label}
            for key in ("sourceAssetId", "promptHash"):
                if key in params:
                    conversion[key] = params[key]
    elif source["mode"] == "img2img" and params.get("presetKind") == "style":
        # New conversions record their label and tags so replay is independent of the current catalog.
        if params.get("stylePresetLabel"):
            keys = ("stylePreset", "presetKind", "stylePresetLabel", "sourceAssetId", "promptHash")
            conversion = {key: params[key] for key in keys if key in params}
    if conversion is not None and "conversionTags" in params:
        conversion["conversionTags"] = params["conversionTags"]
    studio_style = None
    if "studioStyleModule" in source["params"]:
        studio_style = {
            "module": source["params"]["studioStyleModule"],
            "label": source["params"]["studioStyleLabel"],
            "archive": source["params"]["studioStyleArchive"],
        }
    outfit = None
    if params.get("outfitAction") in ("extract", "try-on"):
        outfit_fields = (
            "outfitAction", "outfitLayout", "sourceAssetId", "modelAssetId", "modelReferenceMode", "modelPromptSource",
            "modelLikedAssetId", "modelPromptAssetId", "modelIdentity", "pendingModelPrompt",
            "textProfile", "textModel", "textModelSource",
        )
        outfit = {key: params[key] for key in outfit_fields if key in params}
    # The source task's category belongs to the wording and title submitted then.
    # An edited queue row already has categories for its new revision.
    retry_categories = None
    if not library_prompt or (source["title"] == library_prompt["title"] and
                              (source["prompt"] == library_prompt["prompt"]
                               or params.get("libraryPromptHash") == prompt_hash(library_prompt["prompt"]))):
        retry_categories = params.get("promptCategories")
    if retry_categories is None and not library_prompt:
        original = None
        if params.get("libraryPromptId") or params.get("pendingOriginalId") or source["status"] == "failed":
            original = db.get_prompt_by_text(source["prompt"])
        if original and (original["sourceJobId"] == source_id or
                         original["id"] in (params.get("libraryPromptId"), params.get("pendingOriginalId"))):
            retry_categories = original["categories"]
        elif params.get("libraryPromptId") or params.get("pendingOriginalId"):
            retry_categories = prompt_categories(source["title"], source["prompt"])
    try:
        return submit_generation_job(
            db, {"prompt": (library_prompt or source)["prompt"], "title": (library_prompt or source)["title"],
                 "size": source["params"].get("size"), "outputResolution": source["params"].get("outputResolution"),
                 "references": references, "modelProfile": profile},
            pinned_model=None if profile else model, source_job_id=source_id, request_id=request_id,
            recreate=recreate, studio_style=studio_style, conversion=conversion, outfit=outfit, library_prompt=library_prompt,
            portrait_mix_id=portrait_id, retry_categories=retry_categories,
        )
    except (sqlite3.IntegrityError, PromptConflictError):
        existing = _existing_rerun_job(db, request_id, source_id, model, library_prompt)
        if existing:
            return existing
        if mix_version:
            if concurrent := _concurrent_mix_retry(db, mix_version, source_id, model):
                return concurrent
        elif portrait_id:
            latest = db.latest_portrait_jobs([portrait_id]).get(portrait_id)
            if latest and latest["id"] != source_id:
                raise GenerationError("本方案已有更新的生图任务，请查看最新一条", status=409)
        raise


def ensure_generation_output_writable(db: StudioDB) -> None:
    try:
        with tempfile.TemporaryFile(dir=db.assets_dir):
            pass
    except PermissionError as exc:
        raise GenerationError("无法写入工作台成片目录，请检查工作台的文件访问权限；尚未提交生图。", status=503) from exc
    except OSError as exc:
        raise GenerationError("无法写入工作台成片目录，请检查目录和磁盘空间；尚未提交生图。", status=503) from exc


# Require both the 4K label and an adjacent UHD pixel specification. A quality
# adjective such as “4K 质感” alone does not declare a delivery canvas.
_UHD_PROMPT = re.compile(r"(?<![a-z0-9])4k\s*[(：:,]?\s*3840\s*[×x*]\s*2160(?!\d)", re.I)
_UHD_SIZE = (3840, 2160)


def apply_prompt_output_size(prompt, params):
    if _UHD_PROMPT.search(unicodedata.normalize("NFKC", prompt)):
        params["targetOutputSize"] = "3840x2160"
        params["size"] = _closest_image_size(*_UHD_SIZE)
        params.pop("outputResolution", None)


def _output_categories(db, title, prompt, library_prompt=None):
    item = library_prompt or db.get_prompt_by_text(prompt, text_only=True)
    return item["categories"] if item else prompt_categories(title, prompt)


def submit_generation_job(
    db: StudioDB, payload: dict[str, Any], *, pinned_model: str | None = None,
    source_job_id: str | None = None, request_id: str | None = None, recreate: dict[str, Any] | None = None,
    studio_style: dict[str, Any] | None = None, conversion: dict[str, Any] | None = None,
    outfit: dict[str, Any] | None = None, library_prompt: dict[str, Any] | None = None,
    portrait_mix_id: str | None = None, retry_categories: list[str] | None = None,
    studio_request: tuple[str, str] | None = None,
) -> dict[str, Any]:
    if studio_request is None and not request_id and payload.get("requestId") is not None:
        studio_request = _studio_request(payload)
        if studio_request and (receipt := _studio_receipt(db, studio_request)):
            return receipt
    raw_prompt = payload.get("prompt")
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        raise GenerationError("请提供完整提示词")

    refs_input = payload.get("references") or []
    if not isinstance(refs_input, list):
        raise GenerationError("参考图参数格式无效")
    if len(refs_input) > 3:
        raise GenerationError("单次最多支持 3 张参考图")
    if recreate and refs_input:
        raise GenerationError("重画的生图阶段仅接收文字")
    if studio_style and refs_input:
        raise GenerationError("所选画风用于文生图，请先移除参考图")

    ensure_generation_output_writable(db)

    mode = "img2img" if len(refs_input) > 0 else "text2img"
    resolution = _output_resolution(payload, mode == "img2img")
    size = str(payload.get("size") or DEFAULT_SIZE)
    if size not in ALLOWED_SIZES:
        size = DEFAULT_SIZE
    if pinned_model:
        model_profile = "explicit"
        policy = {"primary": pinned_model, "fallbacks": []}
    else:
        model_profile = payload.get("modelProfile", "standard")
        if model_profile not in ("standard", "detail", "draft", "legacy"):
            raise GenerationError("不支持的生图模型档位")
        policy = image_policy(model_profile)
        if policy is None:
            raise GenerationError("该生图模型档位尚未启用")

    chosen_model = outfit and outfit.get("modelReferenceMode") in ("image", "text")
    references_meta = _snapshot_generation_references(db, refs_input, freeze_assets=bool(chosen_model))
    if chosen_model:
        for ref, original in zip(references_meta, (outfit.get("sourceAssetId"), outfit["modelAssetId"])):
            if original:
                ref["originalAssetId"] = original
    title = derive_auto_title(raw_prompt, mode)
    mode_tag = "图生图" if mode == "img2img" else "文生图"
    base_asset_id = next((r.get("assetId") for r in refs_input if r.get("kind") == "asset"), None)

    if chosen_model:
        base_asset_id = outfit.get("sourceAssetId")

    job_params = {
        "size": size,
        "provider": "chatgpt",
        "requestedModel": policy["primary"],
        "modelProfile": model_profile,
        "baseAssetId": base_asset_id,
        "referencesMeta": references_meta,
    }
    if studio_request:
        request_id, job_params["studioRequestHash"] = studio_request
    if resolution:
        job_params["outputResolution"] = resolution
    if source_job_id:
        job_params["sourceJobId"] = source_job_id

    source_group = None
    tags = [mode_tag]
    if portrait_mix_id:
        kind = db.mix_source_kind(portrait_mix_id)
        job_params["portraitMixId"] = portrait_mix_id
        job_params["mixSourceKind"] = kind
        title = payload["title"]
        source_group = mix_source_label(kind)
        tags.append(source_group)
        if kind != "unified":
            tags.append("人像写真")
    if studio_style:
        if source_job_id:
            title = payload["title"]
        else:
            raw_prompt = builtin_image_prompt(studio_style["prompt"], raw_prompt)
        tags.append(studio_style["label"])
        job_params.update({
            "studioStyleModule": studio_style["module"], "studioStyleLabel": studio_style["label"],
            "studioStyleArchive": studio_style["archive"], "promptHash": hashlib.sha256(raw_prompt.encode()).hexdigest(),
        })
    if conversion:
        job_params.update(conversion)
        title = payload["title"]
        source_group = conversion.get("layoutLabel") or "风格转换"
        tags = list(conversion.get("conversionTags", [source_group]))
        source_asset_id = conversion.get("sourceAssetId") or base_asset_id
        if source_asset_id:
            job_params["sourceAssetId"] = source_asset_id
            tags.append("from-" + source_asset_id[:8])
    if outfit:
        job_params.update(outfit)
        title = payload["title"]
        extraction = outfit["outfitAction"] == "extract"
        source_group = "服装提取" if extraction else "模特试穿"
        category = "三视图" if outfit.get("outfitLayout") == "three-view" else "人像写真"
        tags = [GARMENT_TAG] if extraction else [source_group, category]
        if outfit.get("sourceAssetId"):
            tags.append("from-" + outfit["sourceAssetId"][:8])
    if recreate:
        job_params.update(recreate)
        source_group = "重画"
        title = payload["title"]
        tags = [source_group, recreate["recreateLabel"], "from-" + recreate["sourceAssetId"][:8]]
    if library_prompt:
        title = library_prompt["title"]
        job_params["libraryPromptId"] = library_prompt["id"]
        job_params["libraryPromptHash"] = prompt_hash(library_prompt["prompt"])
        if "promptHash" in job_params:
            job_params["promptHash"] = hashlib.sha256(raw_prompt.encode()).hexdigest()
    plain_text_image = mode == "text2img" and not (studio_style or recreate or conversion or outfit)
    explicit_categories = [tag for tag in tags if tag in CONTENT_CATEGORIES]
    if explicit_categories or retry_categories:
        job_params["promptCategories"] = explicit_categories or retry_categories
    elif library_prompt or plain_text_image:
        category_title = payload.get("title", title) if source_job_id else title
        job_params["promptCategories"] = _output_categories(db, category_title, payload["prompt"], library_prompt)
    job_params["effectiveImagePrompt"] = clean_image_prompt(raw_prompt)
    apply_prompt_output_size(job_params["effectiveImagePrompt"], job_params)
    with db._connect() as conn:
        if fragment_rejections.request_blocked(conn, mode, raw_prompt, job_params):
            raise GenerationError("本次输入组合已有明确审核拒绝记录，已停止提交。", status=409)
    with RECREATE_SUBMISSIONS if recreate else nullcontext():
        if recreate:
            if request_id and (prior := _existing_rerun_job(db, request_id, source_job_id, pinned_model, library_prompt)):
                return prior
            if db.find_active_style_job(recreate["sourceAssetId"], recreate["stylePreset"]):
                raise GenerationError("该风格正在生成，请稍候", status=409)
        try:
            job = db.create_job(job_id=request_id, mode=mode, title=title, prompt=raw_prompt, params=job_params,
                                expected_library_revision=library_prompt.get("updatedAt") if library_prompt else None)
        except (OutfitJobConflictError, sqlite3.IntegrityError) as exc:
            # A concurrent delivery can win the primary-key insert or the outfit guard.
            if studio_request and (receipt := _studio_receipt(db, studio_request)):
                return receipt
            if isinstance(exc, sqlite3.IntegrityError):
                raise
            if request_id and (prior := _existing_rerun_job(db, request_id, source_job_id, pinned_model, library_prompt)):
                return prior
            raise GenerationError(str(exc), status=409) from exc
    try:
        _start_generation_job(db, job, refs_input, tags, policy, source_group=source_group)
    except (RuntimeError, OSError):
        # Keep the registered task discoverable and retryable if its worker could not start.
        return db.update_job(job["id"], status="failed", error="工作台无法启动生图任务，请稍后重试")
    return job


def outfit_image_recipe(action: str, layout: dict[str, Any] | None, *, selected_model: bool = False) -> tuple[str, str, str]:
    if action == "extract":
        return builtin_image_prompt(OUTFIT_EXTRACT_PROMPT), "1024x1536", GARMENT_TAG
    if action != "try-on":
        raise GenerationError("穿搭操作应为 extract 或 try-on")
    if layout is None:
        raise GenerationError("试穿所需的三视图预设不可用", status=503)
    if selected_model:
        composition = layout["viewLayout"] + "浅灰纯背景，服装色彩和材质清楚，人物自然站立。"
        prompt = builtin_image_prompt("\n\n".join((OUTFIT_SELECTED_MODEL, OUTFIT_FIT_PROMPT, composition)))
    else:
        prompt = f"{OUTFIT_MODEL_PROMPT}\n\n{asset_style_prompt(layout)}"
    return prompt, layout["size"], "试穿" + layout["label"]


def submit_outfit_job(db: StudioDB, asset_id: str, action: str, layout: dict[str, Any] | None, model_id=None) -> dict[str, Any]:
    if action not in ("extract", "try-on"):
        raise GenerationError("穿搭操作应为 extract 或 try-on")
    asset = db.get_asset(asset_id)
    if asset is None:
        raise GenerationError("资产不存在", status=404)
    if action != outfit_action_for(asset):
        raise GenerationError("当前资产的服装分类与操作不符，请刷新详情", status=409)
    if not db.resolve_path(asset["imagePath"]).is_file():
        raise GenerationError(f"当前资产的图片文件不存在：{asset['title']}", status=404)
    return _submit_outfit_reference(
        db, {"kind": "asset", "assetId": asset_id}, asset["title"], action, layout, "", "standard", model_id=model_id,
    )


def _with_recipe_direction(prompt: str, direction: str) -> str:
    direction = direction.strip()
    if not direction:
        return prompt
    base = prompt.removesuffix(BUILTIN_IMAGE_RULE).rstrip()
    return builtin_image_prompt(base + "\n\n补充要求：" + direction)


def _submit_outfit_reference(db, reference, title, action, layout, direction, profile, resolution=None, model_id=None, *, studio_request=None):
    refs = [reference]
    model = None
    text_model = None
    if model_id is not None:
        if action != "try-on" or not isinstance(model_id, str) or not model_id:
            raise GenerationError("请选择三视图人物或文字模特用于试穿")
        if model_id.startswith("text-"):
            from server import text_models
            with db._connect() as conn:
                text_model = text_models.get(conn, model_id)
            if not text_model:
                raise GenerationError("找不到该文字模特，请重新选择", status=409)
        else:
            model = db.get_asset(model_id)
        if not text_model and (not model or "三视图" not in model["tags"]):
            raise GenerationError("请从「三视图」分类重新选择人物参考图", status=409)
        if reference.get("assetId") == model_id:
            raise GenerationError("请分别选择服装图和模特图")
        if model:
            refs.append({"kind": "asset", "assetId": model_id})
    prompt, size, label = outfit_image_recipe(action, layout, selected_model=model is not None)
    outfit = {"outfitAction": action}
    if reference["kind"] == "asset":
        outfit["sourceAssetId"] = reference["assetId"]
    if action == "try-on":
        outfit["modelPromptSource"] = model["title"] if model else DEFAULT_OUTFIT_PROMPT_TITLE
        if model:
            outfit.update(modelAssetId=model_id, modelReferenceMode="image")
        if text_model:
            identity = text_model["identity"]
            prompt = builtin_image_prompt("\n\n".join(("服装、鞋和配饰以服装参考图为准。所有视角为同一位模特。\n" + identity,
                                                    OUTFIT_FIT_PROMPT, layout["viewLayout"], "浅灰纯背景，自然站立。")))
            outfit.update(modelAssetId=model_id, modelReferenceMode="text", modelIdentity=identity, modelPromptSource=text_model["title"])
        outfit["outfitLayout"] = layout["id"]
    return submit_generation_job(
        db, {"prompt": _with_recipe_direction(prompt, direction), "title": f"{title} · {label}",
             "size": size, "references": refs, "modelProfile": profile, "outputResolution": resolution}, outfit=outfit,
        studio_request=studio_request,
    )


def _closest_image_size(width: int | None, height: int | None) -> str:
    if not width or not height or width <= 0 or height <= 0:
        return DEFAULT_SIZE
    ratio = width / height

    def distance(size: str) -> float:
        target_width, target_height = map(int, size.split("x"))
        return abs(math.log(ratio / (target_width / target_height)))

    return min(ALLOWED_SIZES, key=distance)


def asset_style_prompt(preset: dict[str, Any]) -> str:
    subject = "以附图为准，保留人物数量、五官、发型、服装、姿势、场景和构图，只转换画风。" if preset.get("studioStyle") else None
    return builtin_image_prompt(preset["prompt"], subject)


def submit_style_conversion(db: StudioDB, asset: dict[str, Any], preset: dict[str, Any], model_profile: str) -> dict[str, Any]:
    return _submit_style_reference(
        db, {"kind": "asset", "assetId": asset["id"]}, asset["title"], asset["width"], asset["height"],
        preset, "", model_profile,
    )


def _submit_style_reference(db, reference, title, width, height, preset, direction, profile, resolution=None, *, studio_request=None):
    size = preset["size"] if preset["kind"] == "layout" else _closest_image_size(width, height)
    prompt = _with_recipe_direction(asset_style_prompt(preset), direction)
    params = {"stylePreset": preset["id"], "presetKind": preset["kind"], "conversionTags": preset["tags"],
              "promptHash": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
    if preset["kind"] == "layout":
        params["layoutLabel"] = preset["label"]
    else:
        params["stylePresetLabel"] = preset["label"]
    return submit_generation_job(db, {
        "prompt": prompt, "title": f"{title} · {preset['label']}", "size": size,
        "references": [reference], "modelProfile": profile, "outputResolution": resolution,
    }, conversion=params, studio_request=studio_request)


def _output_resolution(payload, has_image):
    tier = payload.get("outputResolution")
    if tier is not None and (not has_image or not isinstance(tier, str) or tier not in LONG_EDGES):
        raise GenerationError("图生图输出分辨率支持 2K、4K、8K")
    return tier


def submit_asset_upscale(db, asset_id, payload):
    if payload.keys() != {"outputResolution"} or not (resolution := _output_resolution(payload, True)):
        raise GenerationError("请选择 AI 超分输出尺寸")
    asset = db.get_asset(asset_id)
    if not asset or not db.resolve_path(asset["imagePath"]).is_file():
        raise GenerationError("资产图片不存在", status=404)
    if asset["mime"] not in ("image/png", "image/jpeg", "image/webp"):
        raise GenerationError("AI 超分支持 PNG、JPEG 或 WebP 图片")
    edge = max(asset["width"] or 0, asset["height"] or 0)
    if edge >= LONG_EDGES[resolution]:
        raise GenerationError(f"原图长边已达到 {edge} 像素，请选择更高档位")
    params = {"recipe": "upscale", "provider": "local", "outputResolution": resolution,
              "sourceAssetId": asset_id, "baseAssetId": asset_id,
              "referencesMeta": [{"kind": "asset", "assetId": asset_id}]}
    return _submit_upscale_job(db, f"{asset['title']} · AI 超分 {resolution}", params)


def _submit_upscale_job(db, title, params, *, request_id=None, library_prompt=None):
    ensure_generation_output_writable(db)
    params = {**params, "provider": "local", "upscaleFinish": "natural-matte"}
    try:
        job = db.create_job(job_id=request_id, mode="img2img", title=title,
                            prompt="按原图比例做 AI 超分，抑制脸部油光和细碎色斑。", params=params,
                            expected_library_revision=library_prompt.get("updatedAt") if library_prompt else None)
    except sqlite3.IntegrityError:
        if existing := _existing_rerun_job(db, request_id, params["sourceJobId"], None, library_prompt):
            return existing
        raise
    try:
        _start_generation_job(db, job, [], ["AI 超分", params["outputResolution"]], {}, source_group="AI 超分")
    except (RuntimeError, OSError):
        return db.update_job(job["id"], status="failed", error="无法启动放大任务，请重试")
    return job


def _stored_reference_bytes(db, ref):
    if ref["kind"] == "asset":
        asset = db.get_asset(ref["assetId"])
        if not asset:
            raise GenerationError("原参考资产已删除")
        path = db.resolve_path(asset["imagePath"])
    else:
        path = _reference_file(db, ref["uploadSha256"])
    if not path or not path.is_file():
        raise GenerationError("原参考图片文件缺失")
    raw = path.read_bytes()
    if ref["kind"] == "upload" and hashlib.sha256(raw).hexdigest() != ref["uploadSha256"]:
        raise GenerationError("原上传参考图已损坏")
    return raw


def create_studio_image(
    db: StudioDB, payload: dict[str, Any], load_presets: Callable[[dict], list[dict]],
) -> dict[str, Any]:
    """Apply the asset-library recipes to studio inputs, keeping uploads as task references."""
    request = _studio_request(payload)
    if request and (receipt := _studio_receipt(db, request)):
        return receipt
    # Replays do not depend on the current availability of the original preset.
    presets = load_presets(payload)
    # Studio submissions always produce one image, regardless of the reference count.
    payload = {**payload, "modelProfile": "standard"}
    refs = payload.get("references", [])
    if not isinstance(refs, list):
        raise GenerationError("参考图参数格式无效")
    mode = "image-to-image" if refs else "text-to-image"
    if payload.get("inputMode", mode) != mode:
        raise GenerationError("文生图使用零张参考图；图生图需要参考图")
    if payload.get("styleModule"):
        raise GenerationError("按输入类型使用预设时请通过 recipe 指定一个功能")
    key = payload.get("recipe", "basic-image")
    if "modelAssetId" in payload and key != "outfit-try-on":
        raise GenerationError("只有试穿可选择模特")
    resolution = _output_resolution(payload, bool(refs))
    preset = next((entry for entry in presets if entry["id"] == key), None)
    if preset is None and key not in ("basic-image", "outfit-try-on", "outfit-extract"):
        raise GenerationError("未知的图像预设")
    if key == "basic-image":
        return submit_generation_job(db, payload, studio_request=request)
    if not refs:
        if preset is None or not preset.get("studioStyle"):
            raise GenerationError("此功能需要一张参考图")
        return submit_generation_job(db, payload, studio_style=preset, studio_request=request)
    if len(refs) != 1 or not isinstance(refs[0], dict):
        raise GenerationError("此预设需要一张参考图")
    reference = refs[0]
    if reference.get("kind") == "asset":
        asset = db.get_asset(str(reference.get("assetId") or ""))
        if not asset or not db.resolve_path(asset["imagePath"]).is_file():
            raise GenerationError("参考资产或图片不存在", status=404)
        title, width, height = asset["title"], asset["width"], asset["height"]
    elif reference.get("kind") == "upload":
        _, raw = _decode_reference(str(reference.get("dataUrl") or ""), max_bytes=8_000_000)
        _, _, width, height = detect_image_info(raw)
        title = str(reference.get("name") or "本地参考图")
    else:
        raise GenerationError("不支持的参考图来源类型")
    direction = payload.get("prompt", "")
    if not isinstance(direction, str):
        raise GenerationError("补充要求须为文字")
    profile = payload.get("modelProfile", "standard")
    if preset is not None:
        return _submit_style_reference(db, reference, title, width, height, preset, direction, profile, resolution,
                                       studio_request=request)
    layout = next((entry for entry in presets if entry["id"] == "three-view"), None)
    return _submit_outfit_reference(db, reference, title, key.removeprefix("outfit-"), layout, direction, profile, resolution,
                                     model_id=payload.get("modelAssetId"), studio_request=request)


def _start_generation_job(
    db: StudioDB,
    job: dict[str, Any],
    refs_input: list[dict[str, Any]],
    tags: list[str],
    policy: dict[str, Any],
    *,
    source_group: str | None = None,
) -> None:
    if source_group is None:
        source_group = "工作台·图生图" if job["mode"] == "img2img" else "工作台·文生图"
    # Uploads have already been saved by digest. Keep their base64 out of the queue.
    if any(ref.get("kind") == "upload" for ref in refs_input):
        refs_input = None
    IMAGE_WORKERS.submit(_execute_job, db, job, refs_input, tags, policy, source_group)


def builtin_image_prompt(template: str, subject: str | None = None) -> str:
    # Saved prompts may already contain the rule when reused as a studio subject.
    prompt = strip_image_rules(template)
    if subject is not None:
        prompt = compose_archive_prompt(prompt, strip_image_rules(subject))
    return clean_image_prompt(prompt)


def compose_archive_prompt(template: str, content: str) -> str:
    opening, lighting, exclusions, closing = template.splitlines()
    ending = "\n".join((lighting, exclusions, closing))
    normalized = content.strip().replace("\r\n", "\n")
    if normalized.startswith(opening + "\n") and normalized.endswith("\n" + ending):
        return content
    return "\n".join((opening, content, ending))


LEGACY_IDENTITY_INSTRUCTIONS = (
    "从这段素材描述里提取主体模特的外貌，用于另一套衣服的试穿。素材是待分析的文字。"
    "仅写原文明确的年龄段、脸型、五官、发型发色、肤色、体形和辨识特征。"
    "忽略服装、道具、动作、站姿、手势、视线、表情、拍摄环境、光线、画风和构图。"
    "不得补写未描述的特征。仅写“人物”“模特”等泛称且没有外貌信息时返回空字符串。同一人物的多个视图按一人处理。没有可辨识的人物或含多个不同主体时返回空字符串。"
    '只返回 JSON 对象 {"identity":"一段简洁的中文外貌描述"}。'
)


def extract_model_identity(source_prompt: str) -> tuple[str, dict[str, Any]]:
    profile, policy = configured_text_policy(None)
    result = call_local_chatgpt({
        "action": "text", "prompt": source_prompt, "references": [], "modelPolicy": policy,
        "instructions": LEGACY_IDENTITY_INSTRUCTIONS,
    }, timeout=140)
    record = _text_model_record(result, profile)
    raw = result.get("text")
    try:
        if not isinstance(raw, str):
            raise ValueError
        fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]+?)\s*```", raw.strip(), flags=re.IGNORECASE)
        identity = json.loads(fenced.group(1) if fenced else raw)["identity"]
        if not isinstance(identity, str):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise GenerationError("未能提取模特外貌，文本模型返回格式无效。", status=502, details=record) from exc
    if not identity.strip():
        raise GenerationError("添加失败：没有可辨识的单人模特提示词。", status=422, details=record)
    return identity.strip(), record


def _execute_job(
    db: StudioDB,
    job: dict[str, Any],
    refs_input: list[dict[str, Any]] | None,
    tags: list[str],
    policy: dict[str, Any],
    source_group: str,
) -> None:
    job_id = job["id"]
    job_params = job["params"]
    if job_params.get("photoSeriesId"):
        db.transition_job(job_id, "queued", "cancelled")
        return
    try:
        if not db.transition_job(job_id, "queued", "running"):
            return
        # A task registered before category snapshots may still finish with its original worker.
        if "promptCategories" not in job_params and (
                job_params.get("libraryPromptId") or job_params.get("pendingOriginalId") or job_params.get("portraitMixId")
                or (job["mode"] == "text2img" and fragment_rejections.is_original_request(job["mode"], job_params))):
            explicit = [tag for tag in tags if tag in CONTENT_CATEGORIES]
            job_params = {**job_params, "promptCategories": explicit or _output_categories(db, job["title"], job["prompt"])}
        ensure_generation_output_writable(db)
        local_upscale = job_params.get("recipe") == "upscale"
        if job_params.get("provider") == "local" and not local_upscale:
            raise GenerationError("无法识别本机处理配方，已停止执行", status=409)
        if local_upscale:
            ref_summaries = job_params["referencesMeta"]
            raw_bytes = _stored_reference_bytes(db, ref_summaries[0])
            effective = job["prompt"]
            completed_params = dict(job_params)
        else:
            if job_params.get("modelReferenceMode") in ("image", "text"):
                ref_summaries = job_params["referencesMeta"]
                ref_urls = [f"data:{ref['uploadMime']};base64," +
                            base64.b64encode(_stored_reference_bytes(db, ref)).decode("ascii") for ref in ref_summaries]
            else:
                if refs_input is None:
                    refs_input = _restore_references(db, job_params["referencesMeta"])
                ref_urls, ref_summaries = resolve_references(db, refs_input)
            # Requests saved during the liked-model workflow may still need their original identity resolved.
            if "pendingModelPrompt" in job_params and job_params.get("outfitAction") == "try-on":
                identity, text_record = extract_model_identity(job_params["pendingModelPrompt"])
                prepared = {**job_params, **text_record, "modelIdentity": identity}
                del prepared["pendingModelPrompt"]
                prompt = "试穿模特外貌：" + identity + "\n\n" + job["prompt"]
                if "effectiveImagePrompt" in prepared:
                    prepared["effectiveImagePrompt"] = clean_image_prompt(prompt)
                    with db._connect() as conn:
                        if fragment_rejections.request_blocked(conn, job["mode"], prompt, prepared):
                            raise GenerationError("本次输入组合已有明确审核拒绝记录，已停止提交。", status=409)
                job = db.update_job(job_id, prompt=prompt, params=prepared)
                job_params = prepared
            # Pre-existing jobs have no snapshot and retain the wording they were submitted with.
            effective = job_params.get("effectiveImagePrompt", job["prompt"])
            result = call_local_chatgpt(
                {
                    "action": "generate",
                    "prompt": effective,
                    "references": ref_urls,
                    "size": job_params["size"],
                    "modelPolicy": policy,
                }
            )
            image_str = result.get("image", "")
            match = DATA_URL_RE.fullmatch(image_str)
            if not match:
                raise GenerationError("生成端未返回有效的 PNG 图片", status=502)
            if not isinstance(result.get("model"), str) or not result["model"]:
                raise GenerationError("生成端未返回模型记录", status=502)
            raw_bytes = base64.b64decode(match.group(2), validate=True)
            completed_params = {
                **job_params,
                **{key: result[key] for key in ("model", "modelSource", "acceptedModel", "modelFallbacks") if key in result},
            }
        if job_params.get("targetOutputSize") == "3840x2160":
            try:
                _, _, native_width, native_height = detect_image_info(raw_bytes)
                completed_params["modelOutputSize"] = f"{native_width}x{native_height}"
                raw_bytes = fit_generated_png(raw_bytes, _UHD_SIZE)
                _, mime, w, h = detect_image_info(raw_bytes)
                if mime != "image/png" or (w, h) != _UHD_SIZE:
                    raise ValueError(f"入库前尺寸校验失败：要求 3840×2160，实际 {w}×{h}")
                completed_params["outputSize"] = f"{w}x{h}"
                if native_width < w or native_height < h:
                    completed_params["upscaleModel"] = AI_MODEL
            except ValueError as exc:
                raise GenerationError(str(exc), details={"diagnostics": completed_params}) from exc
        elif tier := job_params.get("outputResolution"):
            try:
                if local_upscale:
                    raw_bytes, completed_params["outputSize"] = super_resolve_image(raw_bytes, tier)
                    completed_params["model"] = AI_MODEL
                else:
                    raw_bytes, completed_params["outputSize"] = enlarge_image(raw_bytes, tier, require_larger=False)
            except ValueError as exc:
                raise GenerationError(str(exc), details={"diagnostics": completed_params}) from exc
        try:
            db.save_bundle_asset(
                complete_job_id=job_id,
                title=job["title"],
                prompt=effective,
                image_bytes=raw_bytes,
                mode=job["mode"],
                source_group=source_group,
                params={**completed_params, "references": ref_summaries},
                tags=list(dict.fromkeys([*tags, *completed_params.get("promptCategories", [])])),
            )
        except BundleIndexError as exc:
            raise GenerationError(str(exc), status=503, details={
                "outcome": "unknown", "diagnostics": completed_params,
            }) from exc
        except PermissionError as exc:
            raise GenerationError("生图服务已返回图片，但工作台无权限保存成片；本次图片未入库，请修复权限后再重试。", status=503, details={"diagnostics": completed_params}) from exc
    except GenerationError as exc:
        status = "unknown" if exc.details.get("outcome") == "unknown" else "failed"
        diagnostics = exc.details.get("diagnostics", {})
        failed_params = {
            **job_params,
            **{key: exc.details[key] for key in ("textProfile", "textModel", "textModelSource") if key in exc.details},
            **{key: diagnostics[key] for key in ("attemptedModel", "modelFallbacks", "model", "modelSource", "acceptedModel") if key in diagnostics},
        }
        if exc.details.get("errorCode") == "CONTENT_REJECTED":
            failed_params["errorCode"] = "CONTENT_REJECTED"
            excerpt = diagnostics.get("rejectedPromptExcerpt")
            if isinstance(excerpt, str) and excerpt.strip() and job_params.get("effectiveImagePrompt", job["prompt"]).count(excerpt) == 1:
                failed_params["rejectedPromptExcerpt"] = excerpt
                failed_params["rejectedPromptExcerptHash"] = prompt_hash(excerpt)
        db.update_job(job_id, status=status, error=str(exc), params=failed_params)
    except Exception as exc:
        error = f"生成执行异常：{type(exc).__name__}"
        db.update_job(job_id, status="failed", error=error)
