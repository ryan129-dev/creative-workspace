"""Read-only source discovery and signed previews for the independent mix workspace."""
import hashlib
import json
import re
import uuid
from functools import lru_cache

from server import deity_mix, fragment_rejections, fragment_store, mix_corpus, text_models
from server.prompt_sources import REFERENCE_INSTRUCTION, make_record
from server.db import CONTENT_CATEGORIES, UNCATEGORIZED
from server.generator import BUILTIN_IMAGE_RULE, GenerationError
from server.image_prompt_cleanup import clean_image_prompt
from server.mix_intake import _plan_title, require_mix_id
from server.mix_polish import CREATIVE_AXES, create_mix_plan, polish_mix_plans
from server.portrait_dimensions import (ALL_DIMENSIONS, DEITY_DIMENSIONS, DIMENSIONS, axis_key, axis_label,
                                        portrait_mix_parts, split_mix_dimensions, split_portrait_mix_dimensions)
from server.portrait_remix import Source, _batch_choices, _batch_options, _pick_candidate
from server.prompt_hash import prompt_hash



def independent(params):
    return not any(params.get(k) for k in (
        "baseAssetId", "requiresReference", "references", "referencesMeta", "sourceAssetId",
        "recreateArchive", "outfitAction", "conversionTags", "referenceImage"))


@lru_cache(maxsize=4096)
def _extract(text):
    parts = split_mix_dimensions(clean_image_prompt(text))
    return {k: (v, fragment_store.fragment_id(k, v)) for k, v in parts.items() if v.strip()}


def _portrait_parts(parse, value, disabled):
    dependencies = {}
    parts = parse(value, dependencies=dependencies, is_disabled=(
        (lambda key, text: fragment_store.fragment_id(key, text) in disabled) if disabled else None))
    fragment_ids = {key: sorted({fragment_store.fragment_id(axis, text) for axis, text in pieces})
                    for key, pieces in dependencies.items()}
    return parts, fragment_ids


@lru_cache(maxsize=4096)
def _portrait_extract(text):
    return _portrait_parts(split_portrait_mix_dimensions, clean_image_prompt(text), set())


def _blocks(conn):
    restrictions = conn.execute("SELECT id,prompt_hash FROM fragment_sources WHERE restricted=1").fetchall()
    paused = {key for key in fragment_rejections.paused_sources(conn)
              if not fragment_store.source_has_success(conn, key[0])}
    return ({r[0] for r in restrictions}, {r[1] for r in restrictions}, paused,
            {r[0] for r in conn.execute("SELECT id FROM fragments WHERE disabled=1")})


def catalog(db, profile=None, *, record_ids=None, dependencies=None):
    if profile not in (None, "dynamic", "portrait"):
        raise GenerationError("未知的混搭来源目录")
    if record_ids is not None and not record_ids:
        return []
    # One bound JSON array per source avoids SQLite's parameter count limit.
    def scope(prefix, column="id"):
        if record_ids is None:
            return "", ()
        selected = [key[len(prefix):] for key in record_ids if isinstance(key, str) and key.startswith(prefix)]
        if not selected:
            return " AND 0", ()
        return f" AND {column} IN (SELECT value FROM json_each(?))", (json.dumps(selected),)

    with db._connect() as conn:
        conn.execute("BEGIN")
        ids, hashes, paused, disabled = _blocks(conn)
        items = []
        def add(key, kind, row, text, **metadata):
            digest = prompt_hash(text)
            origin = metadata.get("origin", key)
            if origin in ids or digest in hashes or (origin, digest) in paused or REFERENCE_INSTRUCTION.search(text):
                return
            if profile == "portrait":
                parts, fragments = _portrait_extract(text)
                if any(disabled.intersection(ids) for ids in fragments.values()):
                    parts, fragments = _portrait_parts(split_portrait_mix_dimensions, clean_image_prompt(text), disabled)
                if dependencies is not None:
                    dependencies[key] = fragments
            else:
                parts = {k: v for k, (v, fid) in _extract(text).items() if fid not in disabled}
            if parts:
                items.append(make_record(key, kind, row["title"], digest, parts, **metadata))

        described_where, described_args = scope("asset:", "asset_id")
        old_descriptions = {row[0] for row in conn.execute(
            "SELECT DISTINCT asset_id FROM jobs WHERE mode='ai_describe' AND status IN ('completed','partial')"
            + described_where, described_args)}
        asset_where, asset_args = scope("asset:")
        for row in conn.execute("""SELECT id,title,prompt,prompt_hash,mode,params_json,tags_json,liked,starred
                FROM assets WHERE has_prompt=1""" + asset_where + " ORDER BY rowid DESC", asset_args):
            params = json.loads(row["params_json"])
            tags = json.loads(row["tags_json"])
            described = bool(row["prompt_hash"]) and params.get("descriptionPromptHash") == row["prompt_hash"]
            if "descriptionPromptHash" not in params and row["id"] in old_descriptions and params.get("textModel"):
                described = row["prompt"].lstrip().startswith("## ")
            if not described and (row["mode"] not in ("text2img","gallery","batch","imported") or "图生图" in tags or not independent(params)):
                continue
            categories = [k for k in CONTENT_CATEGORIES if k in tags] or [UNCATEGORIZED]
            add("asset:" + row["id"], "assets", row, row["prompt"], categories=categories,
                liked=bool(row["liked"]), starred=bool(row["starred"]))
        history_where, history_args = scope("history:")
        for row in conn.execute("""SELECT id,title,asset_id,prompt,params_json FROM jobs
                WHERE mode='text2img' AND status='completed'""" + history_where + " ORDER BY rowid DESC", history_args):
            params = json.loads(row["params_json"])
            if independent(params):
                key = "history:" + row["id"]
                origin = "asset:" + row["asset_id"] if row["asset_id"] else key
                add(key, "history", row, params.get("effectiveImagePrompt") or row["prompt"], origin=origin)
        return items


def _local_record(entry, disabled, axes=DIMENSIONS, *, portrait=False, dependencies=None):
    if not isinstance(entry, dict) or entry.get("mode") != "text2img" or not independent(entry):
        raise GenerationError("本地词库只能使用独立的文生图原词")
    parts = entry.get("parts")
    if not isinstance(parts, dict) or not parts:
        raise GenerationError("本地原词维度无效")
    if portrait:
        if any(not isinstance(k, str) or not k.strip() or any(c in k for c in "\r\n：:") for k in parts):
            raise GenerationError("本地原词维度无效")
        parts = {k: v for k, v in parts.items() if isinstance(v, str) and v.strip()}
    elif axes is None:
        if any(k not in ALL_DIMENSIONS and not (k.startswith("d/") and k[2:].strip() and not any(c in k for c in "\r\n：:")) for k in parts):
            raise GenerationError("本地原词维度无效")
    elif parts.keys() - axes.keys():
        raise GenerationError("本地原词维度无效")
    if any(not isinstance(v, str) or not v.strip() or len(v)>16000 for v in parts.values()):
        raise GenerationError("本地维度正文无效")
    if any(REFERENCE_INSTRUCTION.search(v) for v in parts.values()):
        raise GenerationError("本地原词依赖参考图，不能用于文生图混搭")
    parts = {k: clean_image_prompt(v).removesuffix(BUILTIN_IMAGE_RULE).strip() for k, v in parts.items()}
    # Keep the same identity as older local libraries that used dynamic axis keys.
    digest_parts = {(k if k in ALL_DIMENSIONS or k.startswith("d/") else axis_key(k.strip())): v
                    for k, v in parts.items()} if portrait else parts
    if len(digest_parts) != len(parts):
        digest_parts = parts
    digest = prompt_hash(json.dumps(digest_parts, ensure_ascii=False, sort_keys=True))
    record_id = "local:" + digest
    if portrait:
        parts, fragments = _portrait_parts(portrait_mix_parts, parts, disabled)
        if dependencies is not None:
            dependencies[record_id] = fragments
    else:
        parts = {k:v for k,v in parts.items() if v and fragment_store.fragment_id(k,v) not in disabled}
    return make_record(record_id, "local", str(entry.get("title") or "本地原词")[:200], digest, parts)


def local_catalog(db, data):
    if data.get("profile") != "portrait" or not isinstance(data.get("items"), list):
        raise GenerationError("请选择人像文生图词库")
    items = []
    with db._connect() as conn:
        _, hashes, _, disabled = _blocks(conn)
        for row in data["items"]:
            try:
                record = _local_record(row, disabled, portrait=True)
            except GenerationError:
                continue
            key = row.get("id")
            if (record["parts"] and record["sourceHash"] not in hashes
                    and isinstance(key, str) and key.startswith("local:")):
                items.append({"id": key, "mode": "text2img", "title": record["title"], "parts": record["parts"]})
    return {"items": items}


def dynamic_choices(sources, axes, owners, count, blocked, *, portrait_records=None, exclude_outfit=None):
    options = _batch_options(sources, {}, set(), axes)
    pools = dict(options)
    for axis, key in owners.items():
        source = sources.get(key)
        if not source or axis not in source.parts:
            raise GenerationError("指定的维度来源已变化，请重新选择", status=409)
        pools[axis] = [[(key, source.parts[axis])]]
    if exclude_outfit:
        # Keep the full, deduplicated roster in options for the next swap and the source inspector.
        def garment(group):
            return sources[group[0][0]].fragment_ids["outfit"]

        if not any(garment(group) == exclude_outfit for group in options["outfit"]):
            raise GenerationError("当前服装的来源已变化，请刷新来源", status=409)
        pools["outfit"] = [group for group in pools["outfit"] if garment(group) != exclude_outfit]
        if not pools["outfit"]:
            raise GenerationError("没有其他服装原词，请增加来源", status=409)
    seen = set(blocked)
    choices = []
    for _ in range(count):
        candidates = mix_corpus.matching_pools(pools, portrait_records, owners) if portrait_records else pools
        chosen = _pick_candidate(candidates, seen) if not exclude_outfit and len(axes) > 1 and len(sources) > 1 else None
        if not chosen:
            # A single fragment or an explicitly chosen single donor is also a valid selection.
            chosen = _pick_candidate(candidates, seen, require_multiple=False)
        if not chosen and candidates is not pools:
            chosen = _pick_candidate(pools, seen, require_multiple=False)
        if not chosen:
            break
        seen.add(fragment_rejections.combination_key({k: v for k, (_, v) in chosen.items()}))
        choices.append(chosen)
    if not choices:
        if exclude_outfit:
            raise GenerationError("当前组合没有其他可用服装，请增加来源", status=409)
        raise GenerationError("这些片段没有可用组合，请调整所选维度或来源", status=409)
    return choices, options


def _fixed_axes(dims):
    return {d["key"] for d in dims if d["sourceId"].startswith(("text-", "scene-", "pose-", "style-"))}


def _creative_axes(dims):
    available = {d["key"] for d in dims} - _fixed_axes(dims)
    return [key for key in CREATIVE_AXES if key in available]


def _fixed_revision(dims):
    """Exact non-outfit text and provenance, independent of this roll's group/version IDs."""
    fixed = [d for d in dims if d["key"] != "outfit"]
    return hashlib.sha256(json.dumps(fixed, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def preview(db, data):
    profile = data.get("profile", "portrait")
    dynamic = profile == "dynamic"
    if not dynamic and profile not in ("portrait", "deity"):
        raise GenerationError("未知的混搭维度方案")
    portrait_subset = profile == "portrait" and "axes" in data
    selectable = dynamic or portrait_subset
    keys = data.get("axes")
    if selectable and (not isinstance(keys, list) or not keys or any(not isinstance(k, str) for k in keys)
                       or len(keys) != len(set(keys)) or (portrait_subset and set(keys) - DIMENSIONS.keys())):
        raise GenerationError("请选择来源中实际存在的维度")
    axes = DEITY_DIMENSIONS if profile == "deity" else DIMENSIONS
    count = data.get("count", 1)
    exclude_outfit = data.get("excludeOutfit")
    if "excludeOutfit" in data and (not portrait_subset or "outfit" not in keys or count != 1
                                     or not isinstance(exclude_outfit, str) or len(exclude_outfit) != 64):
        raise GenerationError("请在当前人像混搭中选择一套服装再更换")
    requested = data.get("records")
    if type(count) != int or count not in (1,4,8) or not isinstance(requested, dict):
        raise GenerationError("混搭来源或方案数无效")
    dependencies = {}
    current = {r["id"]: r for r in catalog(db, "portrait" if portrait_subset else None,
                                          record_ids=requested, dependencies=dependencies)}
    if set(current) != requested.keys() or any(r["revision"] != requested[k] for k,r in current.items()):
        raise GenerationError("数据源已变化，请刷新来源后重试", status=409)
    if not dynamic and any(row["parts"].keys() - axes.keys() for row in current.values()):
        raise GenerationError("所选来源包含其他题材的维度，请重新选择")
    local = data.get("local", [])
    if not isinstance(local, list):
        raise GenerationError("本地词库格式无效")
    aliases = {}
    with db._connect() as conn:
        _, hashes, _, disabled = _blocks(conn)
        for raw in local:
            r = _local_record(raw, disabled, None if dynamic else axes,
                              portrait=portrait_subset, dependencies=dependencies)
            if r["sourceHash"] in hashes or not r["parts"]:
                raise GenerationError("所选本地原词没有可用片段")
            key = raw.get("id")
            if not isinstance(key,str) or not key.startswith("local:") or key in aliases:
                raise GenerationError("本地原词编号无效")
            aliases[key] = r["id"]
            current[r["id"]] = r
    pinned = {}
    pinned_axes = set()
    selected = {}
    with db._connect() as conn:
        for kind, field in (("model","textModelId"), ("scene","textSceneId"), ("pose","textPoseId"), ("style","textStyleId")):
            key = data.get(field)
            if key is None:
                continue
            if profile == "deity":
                raise GenerationError("固定人像素材仅适用于人像维度")
            if not isinstance(key,str) or not (item := text_models.get(conn, key, kind)):
                raise GenerationError("选用的文字素材不存在，请重新选择", status=409)
            parts = text_models.mix_parts(item)
            selected[kind] = (item, parts)
        # A dedicated model, pose or scene wins over a layout's secondary directions.
        # A selected style owns lighting when both it and a scene describe illumination.
        preferred = {"body":"model", "pose":"pose", "scene":"scene", "light":"style"}
        for kind, (item, available) in selected.items():
            key = item["id"]
            parts = {}
            for axis, text in available.items():
                if portrait_subset and axis not in keys:
                    continue
                owner = preferred.get(axis)
                if owner and owner != kind and owner in selected and axis in selected[owner][1]:
                    continue
                parts[axis] = text
            if not parts:
                continue
            if any(fragment_store.fragment_id(k,v) in disabled for k,v in parts.items()):
                raise GenerationError("所选文字片段不可用", status=409)
            row = make_record(key, "text-"+kind, item["title"], prompt_hash(item["identity"]), parts)
            pinned[kind] = row
            current[key] = row
            pinned_axes.update(parts)
    pinned_ids = [r["id"] for r in pinned.values()]
    owners = {}
    if selectable:
        available = {k for row in current.values() for k in row["parts"]}
        if set(keys) - available:
            if exclude_outfit:
                raise GenerationError("混搭来源已变化，请刷新来源后重试", status=409)
            raise GenerationError("请选择来源中实际存在的维度")
        axes = ({k: label for k, label in DIMENSIONS.items() if k in keys}
                if portrait_subset else {k: axis_label(k) for k in keys})
        wanted = data.get("owners", {})
        if not isinstance(wanted, dict) or wanted.keys() - axes.keys() or any(not isinstance(v,str) for v in wanted.values()):
            raise GenerationError("指定的维度来源无效")
        owners = {k: aliases.get(v,v) for k,v in wanted.items() if not (portrait_subset and k in pinned_axes)}
        if exclude_outfit and axes.keys() - pinned_axes - owners.keys() - {"outfit"}:
            raise GenerationError("换服装时请保留其余维度的来源")
    sources = {}
    signatures = set()
    origins = set()
    for key in [*requested,*aliases.values(), *pinned_ids]:
        row = current[key]
        parts = row["parts"]
        if pinned_axes and key not in pinned_ids:
            parts = {k:v for k,v in parts.items() if k not in pinned_axes}
            if not parts:
                continue
        if selectable:
            parts = {k:v for k,v in parts.items() if k in axes}
            if not parts:
                continue
        ids = {k:fragment_store.fragment_id(k,v) for k,v in parts.items()}
        signature = tuple(sorted(ids.items()))
        origin = row.get("origin", key)
        if selectable or (signature not in signatures and origin not in origins):
            origins.add(origin)
            sources[key] = Source(row["title"],parts,ids,row["sourceHash"])
            signatures.add(signature)
    if not selectable and len(sources)<2:
        raise GenerationError("至少需要两条不同的文生图原词")
    blocked = fragment_rejections.blocked_combinations(db, portrait=portrait_subset)
    if selectable:
        choices, options = dynamic_choices(sources, axes, owners, count, blocked,
                                           portrait_records=current if portrait_subset else None,
                                           exclude_outfit=exclude_outfit)
    elif profile == "deity":
        choices, options = deity_mix.choices(sources, count, blocked)
    else:
        options = _batch_options(sources, {}, set())
        if any(len(s.parts) == len(DIMENSIONS) for s in sources.values()) and all(len(g) == 1 for g in options.values()):
            raise GenerationError("这些来源没有不同的维度原词，请增加来源")
        choices, _ = _batch_choices(sources, {}, set(), [], count, blocked)
    group = str(uuid.uuid4())
    plans = []
    for chosen in choices:
        dims = []
        for k,label in axes.items():
            key,text = chosen[k]
            source = sources[key]
            dims.append({"key":k,"label":label,"sourceId":current[key].get("origin",key),"recordId":key,
                         "sourceHash":source.source_hash,"sourceTitle":source.title,
                         "fragmentId":source.fragment_ids[k],"sourceText":text,"text":text})
            related = [fid for fid in dependencies.get(key, {}).get(k, []) if fid != source.fragment_ids[k]]
            if related:
                dims[-1]["originalFragmentIds"] = related
        plan = {"versionId":str(uuid.uuid4()),"dimensions":dims,"summary":""}
        if portrait_subset and "outfit" in axes:
            plan["fixedRevision"] = _fixed_revision(dims)
            # Legacy unpinned swaps already specify versioned records and owners.
            if exclude_outfit and (selected or "fixedRevision" in data) and data.get("fixedRevision") != plan["fixedRevision"]:
                raise GenerationError("服装以外的来源或原词已变化，请刷新来源后重试", status=409)
        plan["prompt"] = "\n\n".join(("## " if selectable else "")+d["label"]+"："+d["text"] for d in dims)+"\n\n"+BUILTIN_IMAGE_RULE
        plan["title"] = ("神祇混搭 · " + chosen["element"][1] + " · " + chosen["relic"][1].split("。")[0][:20]
                         if profile == "deity" else _plan_title(plan,"文生图混搭"))
        if selectable:
            plan["title"] = "文生图混搭 · " + " × ".join(d["label"] for d in dims[:3])
        if exclude_outfit:
            garment = re.split(r"[，,。；;\n]", chosen["outfit"][1], maxsplit=1)[0].strip()
            name = garment[:22] + "…" if len(garment) > 22 else garment
            plan["title"] = "文生图混搭 · " + (name or "服装原词")
        plan["lineageToken"] = fragment_rejections.lineage_token(db,group,"unified",plan)
        plans.append(plan)
    return {"groupId":group,"plans":plans,"modelRecord":pinned.get("model"),"pinnedRecords":pinned,"localRecords":[r for r in current.values() if r["kind"]=="local"],
            "aliases":aliases,"choices":{k:[[key for key,_ in owners] for owners in groups]
                                        for k,groups in options.items()}}


def validate_refinement(db, data):
    group = require_mix_id(data.get("groupId"))
    plan = data.get("plan")
    if not isinstance(plan,dict) or not isinstance(plan.get("prompt"),str):
        raise GenerationError("请选择有效的预览方案")
    with db._connect() as conn:
        try:
            lineage = fragment_rejections.read_lineage(conn,plan.get("lineageToken"),group,"unified",
                                                       plan.get("versionId"),plan["prompt"])
        except ValueError as exc:
            raise GenerationError(str(exc)) from exc
        if lineage and fragment_rejections.unavailable_donors(conn, lineage[1]):
            raise GenerationError("预览中的来源或片段已移除，请重新选图混搭", status=409)
        mix_corpus.verify(conn, group, plan)
    dims = plan.get("dimensions")
    if not lineage or not isinstance(dims,list) or not all(isinstance(d,dict) for d in dims):
        raise GenerationError("预览来源记录不完整")
    keys = [dim.get("key") for dim in dims]
    if len(dims) != len(lineage[1]) or (not plan["prompt"].startswith("## ") and keys not in (list(DIMENSIONS), list(DEITY_DIMENSIONS))):
        raise GenerationError("预览来源记录不完整")
    for dim, donor in zip(dims,lineage[1]):
        if (not isinstance(dim,dict) or not isinstance(dim.get("text"),str) or not isinstance(dim.get("sourceText"),str)
                or [dim.get(k) for k in ("sourceId","sourceHash","key","fragmentId")]!=donor[:4]
                or dim.get("originalFragmentIds", []) != (donor[6] if len(donor) > 6 else [])
                or prompt_hash(dim["text"])!=donor[5] or prompt_hash(dim["sourceText"])!=donor[4]):
            raise GenerationError("预览原词已变动，请重新混搭")
    # Recompute from the signed selection, never trust a client's list of editable axes.
    portrait = set(keys) <= DIMENSIONS.keys()
    targets = _creative_axes(dims) if portrait else []
    if portrait and not targets:
        raise GenerationError("请勾选至少一项未固定的服装、姿态、表情、场景或构图，或直接加入待拍", status=409)
    return group, {**plan, "creativeAxes": targets}


def refine(db, data):
    group, plan = validate_refinement(db, data)
    axes = {d["key"]: axis_label(d["key"]) for d in plan["dimensions"]}
    dims = [{**d, "label": axes[d["key"]]} for d in plan["dimensions"]]
    plan = {**plan, "dimensions": dims, "summary": ""}
    if plan["creativeAxes"]:
        selection = plan.pop("corpus", {})
        library = catalog(db, "portrait")
        examples, recent = mix_corpus.load(db, selection, library)
        result = create_mix_plan(plan, examples, recent, selection.get("style", ""), library=library)
        result["exampleCount"] = len(examples)
        result["title"] = _plan_title(result, "文生图混搭")
    elif plan["prompt"].startswith("## "):
        title = "文生图混搭 · " + " × ".join(d["label"] for d in dims[:3])
        reviewed, _ = polish_mix_plans([{**plan, "title": title}],
                                       {"keep": _fixed_axes(dims), "dynamic": True}, axes=axes)
        result = reviewed[0]
    else:
        title = "神祇混搭 · " + dims[0]["text"] + " · " + dims[2]["text"].split("。")[0][:20]
        reviewed, _ = polish_mix_plans([{**plan, "title": title}], {"keep": [*deity_mix.CONNECTED, "apparition"]},
                                       axes=DEITY_DIMENSIONS)
        result = reviewed[0]
    result["versionId"] = str(uuid.uuid4())
    result["lineageToken"] = fragment_rejections.lineage_token(db,group,"unified",result)
    return result


def saved_groups(db, group_id=None):
    """Resolve legacy and unified receipts against the current queue and submitted jobs."""
    with db._connect() as conn:
        conn.execute("BEGIN")
        if group_id is None:
            rows = conn.execute("""SELECT group_id, source_kind, COUNT(*) AS total
                FROM mix_prompt_versions GROUP BY group_id ORDER BY MIN(rowid)""").fetchall()
            return {"groups": [dict(row, number=i) for i, row in reversed(list(enumerate(rows, 1)))]}
        rows = conn.execute("""SELECT v.version_id, p.id AS current_prompt_id, p.title, p.prompt
            FROM mix_prompt_versions v LEFT JOIN prompts p
              ON p.id=v.current_prompt_id AND p.prompt_hash=v.prompt_hash AND p.retry_root=''
            WHERE v.group_id=? ORDER BY v.rowid""", (require_mix_id(group_id),)).fetchall()
        if not rows:
            raise GenerationError("未找到已收录的方案组", status=404)
        ids = [row["version_id"] for row in rows]
        jobs = {row["version_id"]: row for row in db._latest_mix_job_rows(conn, ids)}
        items = []
        for row in rows:
            job = jobs.get(row["version_id"])
            items.append({
                "versionId": row["version_id"],
                "currentPromptId": row["current_prompt_id"],
                "title": row["title"] or (job["title"] if job else "已移出的方案"),
                "prompt": row["prompt"] or (job["prompt"] if job else ""),
                "status": job["status"] if job else ("pending" if row["prompt"] else "removed"),
                "assetId": job["asset_id"] if job else None,
            })
        return {"items": items}
