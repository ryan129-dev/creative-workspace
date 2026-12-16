"""Attach examples whose completed job used the current built-in recipe."""

import json
import sqlite3
from contextlib import closing

from server.image_prompt_cleanup import strip_image_rules
from server.generator import ALLOWED_SIZES, BUILTIN_IMAGE_RULE, _closest_image_size


def _matches_prompt(prompt, template, recipe):
    if recipe["kind"] != "studio":
        return prompt == template
    marker = recipe.get("subject", "[你的主体与场景]")
    prefix, found, suffix = template.partition(marker)
    return (bool(found) and len(prompt) > len(prefix) + len(suffix)
            and prompt.startswith(prefix) and prompt.endswith(suffix))


def attach_examples(db, items):
    matches = {}
    for item in items:
        for variant in item.get("variants", []):
            recipe = variant.pop("_exampleMatch", None)
            if recipe:
                matches[recipe["kind"], recipe["key"]] = (recipe, variant)
    if not matches:
        return

    # The task snapshot survives user edits to an asset's displayed prompt.
    query = """
        SELECT job.mode, job.prompt, job.params_json, result.id, result.title,
               result.image_path, source.id AS source_id, source.image_path AS source_path,
               source.width AS source_width, source.height AS source_height
          FROM jobs AS job
          JOIN assets AS result ON result.id = job.asset_id
          LEFT JOIN assets AS source
            ON source.id = json_extract(job.params_json, '$.referencesMeta[0].assetId')
         WHERE job.status = 'completed' AND job.mode IN ('img2img', 'text2img')
           AND (json_extract(job.params_json, '$.stylePreset') IS NOT NULL
             OR json_extract(job.params_json, '$.studioStyleModule') IS NOT NULL
             OR json_extract(job.params_json, '$.outfitAction') IS NOT NULL)
         ORDER BY job.created_at DESC, job.rowid DESC
    """
    with closing(sqlite3.connect(db.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute(query):
            params = json.loads(row["params_json"])
            refs = params.get("referencesMeta")
            if row["mode"] == "text2img":
                if refs != []:
                    continue
                key = ("studio", params.get("studioStyleModule"))
            else:
                if not (isinstance(refs, list) and len(refs) == 1 and isinstance(refs[0], dict)
                        and refs[0].get("kind") == "asset" and row["source_id"]):
                    continue
                key = (("outfit", params["outfitAction"]) if params.get("outfitAction")
                       else ("style", params.get("stylePreset")))
            if key == ("style", "three-view-aligned"):
                key = ("style", "three-view")
            if key not in matches:
                continue
            recipe, variant = matches[key]
            size = params.get("size")
            expected_size = recipe.get("size")
            if not expected_size and recipe["kind"] == "style":
                expected_size = _closest_image_size(row["source_width"], row["source_height"])
            if size not in ALLOWED_SIZES or (expected_size and size != expected_size):
                continue
            template = recipe["prompt"]
            actual = params.get("effectiveImagePrompt", row["prompt"])
            exact = _matches_prompt(actual, template, recipe)
            if not exact:
                if "example" in variant or not template.endswith(BUILTIN_IMAGE_RULE):
                    continue
                if not _matches_prompt(strip_image_rules(actual), strip_image_rules(template), recipe):
                    continue
            if not row["image_path"] or not db.resolve_path(row["image_path"]).is_file():
                continue
            example = {"title": row["title"], "imageUrl": f"/api/assets/{row['id']}/image"}
            if row["mode"] == "img2img":
                if not row["source_path"] or not db.resolve_path(row["source_path"]).is_file():
                    continue
                example["sourceImageUrl"] = f"/api/assets/{row['source_id']}/image"
            if exact:
                del matches[key]
            else:
                example["note"] = "这张样图使用同一配方，生成时采用旧版画面清理规则。"
            variant["example"] = example
            if not matches:
                break
