"""Read-only descriptions of the workbench controls and their effective prompts."""

from server.generator import DEFAULT_OUTFIT_PROMPT_TITLE, DEFAULT_SIZE, asset_style_prompt, builtin_image_prompt, outfit_image_recipe
from server.prompt_preview_text import text_entries
from server.preview_examples import attach_examples


STYLE_EFFECTS = {
    "warm-brown-cel": "上眼睑和发束交叠处落线较重，受光侧脸颊留断线。用亮面、半影和深影三阶塑形，刘海、下颌与衣褶投下硬边阴影。",
}
SUBJECT = "[你的主体与场景]"
GROUP_ORDER = ("文生文", "文生图", "图生图", "图生文")


def image_variant(label, inputs, process, output, prompt, kind, key, *, size=None, diagram=None, recipe=None):
    if kind != "studio":
        process += " 创作台可在配方正文后追加本次的补充要求。"
    match = {"kind": kind, "key": key, "prompt": prompt}
    if size:
        match["size"] = size
    if kind == "studio":
        match["subject"] = SUBJECT
    variant = {
        "label": label, "input": inputs, "process": process, "output": output,
        "parts": [{"label": "送给图像模型的提示词", "text": prompt}],
        "_exampleMatch": match,
        "apply": {"mode": "text-to-image" if kind == "studio" else "image-to-image",
                  "recipe": recipe or key},
    }
    if diagram:
        variant["diagram"] = diagram
    return variant


def outfit_entries(layout):
    flat_lay, flat_lay_size, _ = outfit_image_recipe("extract", None)
    extract = {
        "id": "outfit-extract", "title": "提取穿搭", "group": "图生图",
        "summary": "从人物身上提取图里能辨认的衣物、鞋和配饰，让图像模型重新画成一套平铺服装。",
        "variants": [image_variant(
            "人像 → 服装平铺", "一张人物穿搭图，可从资产库选择或在创作台上传。",
            "提示词指定保留可见件数、款式、纹样、衣长和层次。将单品铺在中性背景上，移除人物、人台及衣架。",
            f"一张竖版服装平铺图，请求 {flat_lay_size}，归入「无模特服装」。", flat_lay, "outfit", "extract", size=flat_lay_size, recipe="outfit-extract")],
    }
    if layout is None:
        return [extract]
    try_on, try_on_size, _ = outfit_image_recipe("try-on", layout)
    selected_try_on, _, _ = outfit_image_recipe("try-on", layout, selected_model=True)
    return [
        {
            "id": "outfit-try-on", "title": "穿上这套衣服", "group": "图生图",
            "summary": "衣服图提供款式，人物可选默认人物、资产库中的三视图或文字模特。成片包含一个近景和三个全身视图。",
            "variants": [image_variant(
                "默认人物", "一张无模特服装图，可从资产库选择或在创作台上传。默认人物由「" + DEFAULT_OUTFIT_PROMPT_TITLE + "」的人物词指定。",
                "服装图提供衣饰，默认人物词提供外貌。按三视图布局将近景放在左侧，右侧正、侧、背全身共用地线，头顶、腰线与衣摆对齐。",
                f"一张方形试穿设定图，请求 {try_on_size}，归入「三视图」。", try_on, "outfit", "try-on", size=try_on_size, diagram="three-view", recipe="outfit-try-on"),
                image_variant("三视图人物", "一张服装图，以及从资产库「三视图」分类选取的一张人物图。",
                              "图一确定服装、鞋和配饰，图二确定长相、发型、肤色和身形。构图引用当前三视图布局。",
                              f"一张方形试穿设定图，请求 {try_on_size}，归入「三视图」。",
                              selected_try_on, "outfit", "try-on-selected", size=try_on_size,
                              diagram="three-view", recipe="outfit-try-on")],
        },
        extract,
    ]


def preset_entries(preset):
    key, title = preset["id"], preset["label"]
    if preset["kind"] == "layout":
        if key == "three-view":
            effect = "原图同时提供人物与衣服。左侧贴底的胸上近景保留双肩，右侧正、侧、背三个全身共用地线，头顶同高、头部等大，腰线和衣摆对齐。"
            process = "复用原图人物的五官、发型与衣饰，按共享布局生成近景与三面全身。浅灰背景和头脚留白便于比较轮廓，只有头像时服装细节由模型补全。"
        else:
            effect = process = preset.get("note") or "按布局提示词重新安排原图主体。"
        variant = image_variant("参考图 → 布局图", "一张参考图，可在资产详情应用，也可在创作台选图或上传。", process,
                                f"一张{title}，请求 {preset['size']}，归入「{preset['tags'][0]}」。",
                                asset_style_prompt(preset), "style", key, size=preset["size"],
                                diagram="three-view" if key == "three-view" else None)
        return [{"id": key, "title": title, "group": "图生图", "summary": effect, "variants": [variant]}]

    summary = STYLE_EFFECTS.get(key) or preset["prompt"].splitlines()[0]
    edit = image_variant(
        "参考图换画风", "一张参考图，可在资产详情应用，也可在创作台从资产库选图或本地上传。",
        ("在画风第一段后插入保留原图主体、姿势、场景与构图的指令，接上光影、材质和应避免的效果。"
         if preset.get("studioStyle") else "将参考图与下方画风提示词一起交给图像模型，保留主体与构图，按配方重绘光影与材质。"),
        "一张保留参考图主体与构图的风格转换成片。", asset_style_prompt(preset), "style", key)
    entries = [{"id": key, "title": title, "group": "图生图", "summary": summary, "variants": [edit]}]
    if preset.get("studioStyle"):
        generate = image_variant(
            "按文字主题绘制", "主体、场景或创作要求，参考图为零。",
            f"把正文插入画风的第一段之后，后面接光影、材质与排除项。下方 {SUBJECT} 代表你的原文。",
            f"按该画风生成一张新图。默认请求 {DEFAULT_SIZE.replace('x', '×')}。",
            builtin_image_prompt(preset["prompt"], SUBJECT), "studio", preset["module"], recipe=key)
        entries.append({"id": key + "-text-to-image", "title": title, "group": "文生图",
                        "summary": summary, "variants": [generate]})
    return entries


def builtin_prompt_items(db, presets):
    layout = next((p for p in presets if p["id"] == "three-view"), None)
    items = text_entries() + outfit_entries(layout)
    for preset in presets:
        items.extend(preset_entries(preset))
    items.sort(key=lambda item: GROUP_ORDER.index(item["group"]))
    attach_examples(db, items)
    return items
