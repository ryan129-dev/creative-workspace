"""Run a writing or vision recipe on the studio draft without modifying source assets."""

from server import generator
from server.generator import GenerationError
from server.manual_publish import caption_text, draft_caption_for_titles
from server.portrait_dimensions import split_portrait_mix_dimensions


def create_studio_text(db, data):
    mode = data.get("inputMode")
    recipe = data.get("recipe", "basic-text")
    draft = data.get("prompt", "")
    refs = data.get("references", [])
    if mode not in ("text-to-text", "image-to-text") or not isinstance(recipe, str):
        raise GenerationError("请选择文生文或图生文功能")
    if not isinstance(draft, str) or not isinstance(refs, list) or len(refs) > 3:
        raise GenerationError("请输入文字正文，参考图最多 3 张")
    if (mode == "image-to-text") != bool(refs):
        raise GenerationError("图生文需要参考图，文生文只接收文字")
    if not draft.strip() and not (refs and recipe == "describe"):
        raise GenerationError("请先输入正文或问题")

    if recipe in ("describe", "basic-text"):
        if recipe == "describe" and len(refs) != 1:
            raise GenerationError("AI 识图需要一张参考图")
        images, _ = generator.resolve_references(db, refs)
        if recipe == "describe":
            result = generator.describe_image(images[0], *generator.configured_text_policy(None), focus=draft)
            return {**result, "parts": split_portrait_mix_dimensions(result["text"], allow_prose=False)}
        return generator.request_plain_text(draft, images, *generator.configured_text_policy(None))

    if recipe in ("polish", "clarify"):
        result = generator.ai_assist_prompt(
            db, action="polish" if recipe == "polish" else "enhance",
            draft=draft, references=refs, module="general",
        )
        text = result["clarifiedPrompt"]
        if recipe == "clarify" and result["question"].strip():
            text += "\n\n待确认：" + result["question"].strip()
        return {**result, "text": text}

    if mode == "text-to-text":
        if recipe == "prompt-drafts":
            result = generator.generate_library_drafts(draft, data.get("count", 1))
            text = "\n\n".join(item["title"] + "\n" + item["prompt"] for item in result["items"])
            if result.get("warnings"):
                text += f"\n\n已生成 {len(result['items'])}/{data['count']} 条。\n" + "\n".join(result["warnings"])
            return {**result, "text": text}
        if recipe in ("manual-caption-xiaohongshu", "manual-caption-douyin"):
            titles = [line.strip() for line in draft.splitlines() if line.strip()]
            result = draft_caption_for_titles(titles, recipe.removeprefix("manual-caption-"))
            return {**result, "text": caption_text(result).strip()}

    raise GenerationError("所选功能与输入类型不匹配")
