"""Prepare the image model's prompt without source markings or tattoo directions."""

import re


IMAGE_CLEAN_RULE = "人物皮肤无纹身，画面无水印、来源站名或来源网址。"
LEGACY_IMAGE_RULE = "生成画面时去除人物身上的纹身，并清除任何位置的“True JPEG”字样（含大小写和连写变体）。"

# The TrueJPEG archive uses an optional extra labelled paragraph in addition
# to the ten photography dimensions. The URL and its lettering share that paragraph.
_INLINE_SECTION = re.compile(
    r"(?<=[。；;，])[ \t]*(?=(?:人物|身材|表情|姿势|姿态|穿搭|服装|配饰|道具|背景|场景|构图|"
    r"机位|光线|相机参数|画面质感|纹身|水印)\s*[:：])")
_TATTOO = r"(?:纹身|紋身|文身|刺青)(?!师|師|店|工作室)|\btattoos?\b(?![ -]+(?:artist|studio|parlou?r|shop)\b)"
_BRAND = r"(?<![A-Za-z])true(?:[^\S\r\n]|[_\-‐‑‒–—―−\u200b\ufeff])*jpeg(?![A-Za-z])"
TRUEJPEG_SOURCE = re.compile(_BRAND, re.I)
_BODY_SITE = (r"(?:[左右双]?(?:前臂|上臂|手臂|臂|手腕|手背|腕|锁骨|肩胛骨|肩膀|肩部|肩|脚踝|小腿|大腿)|"
              r"背部|后背|身上|皮肤|肌肤)(?:的)?(?:内侧|外侧|上方|下方|处|上)?")
_SKIN_INK = rf"(?P<skin_ink>{_BODY_SITE}(?:纹有|纹着|纹了|纹上|紋有|紋著|刺有|刺上))"
_GARMENT = re.compile(r"(?:衬衫|衬衣|夹克|外套|衣服|上衣|毛衣|皮衣|衣袖|袖子|袖口|面料)(?:的)?$")
_MARK = re.compile(rf"{_TATTOO}|{_SKIN_INK}|{_BRAND}|水印|浮水印|\bwater[ -]?marks?\b", re.I)
_MARK_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s*|[-*]\s+)?(?:\d+[.、)]\s*)?(?:\*\*|【|\[)?"
    r"(?:人物|身体|文字|画面|图片|图像)?(?:纹身|紋身|文身|刺青|水印|浮水印|tattoos?|watermarks?)"
    r"(?:设计|描述|细节)?(?:\*\*|】|\])?\s*(?:[:：]\s*(?:\*\*)?|$)", re.I)
_HEADING = re.compile(r"^(\s*(?:#{1,6}\s*)?(?:\*\*)?[\w /·-]{1,26}(?:\*\*)?[:：](?!//)\s*)")
# Removing a marker adjective should keep the garment or subject it qualifies.
_ADJECTIVE = re.compile(
    rf"(?<!没)(?<!不)(?:带有|带着|有|带)(?:[\u4e00-\u9fff]{{0,10}}?)(?:纹身|紋身|文身|刺青)的|"
    rf"(?:印有|写有|带有|标有)[“\"‘']?(?:{_BRAND})[”\"’']?(?:字样|标志|标识|文字|\s*logo)?的|"
    r"(?:印有|标有|附有|加有|带有)(?:[\w-]{0,8})水印的|"
    r"\btattooed\s+(?=[a-z])", re.I)
# Boundaries are retained to keep neighbouring photographic directions readable.
# A period inside a URL, abbreviation or lens specification is not a boundary.
_SEPARATOR = re.compile(
    r"([，,；;。！？!?]+\s*|、|\.(?=\s|$)\s*|"
    r"\s+(?:and|with|but|wearing|holding|beside|outside|standing|sitting|in front of|in (?:a|an|the))\s+|"
    r"并且|并在|同时|以及|旁边是|并|且|(?<=\S)(?=穿着|身穿|手持|身戴|站在|坐在))", re.I)
_NEGATIVE = re.compile(
    r"(?:无|不含|没有|不带有?|不加|不要|避免|去除|去掉|移除|清除|不绘制|不显示|不出现)"
    r"(?:任何|添加|保留|可见的?|明显的?|额外的?|人物身上的?|画面中的?|文字[、或和])*\s*$|"
    r"\b(?:no|without|remove|omit|avoid|exclude|free of|do not add)\s+(?:any\s+)?$", re.I)
_ACTION = re.compile(r"\b(?:has|showing|shows|features|bears|displaying|displays)\b|露出|展示|叠加|带着|带有|"
                     rf"{_BODY_SITE}(?:印有|绘有|刻有|刻着|有|带有|写有)", re.I)
_PUNCT = frozenset("，,；;。！？!?.")


def _clean_line(line):
    text = _ADJECTIVE.sub("", line)
    if not _MARK.search(text):
        return text
    heading = _HEADING.match(text)
    body = text[heading.end():] if heading else text
    parts = _SEPARATOR.split(body)
    kept = []
    for i in range(0, len(parts), 2):
        clause = parts[i]
        marks = [m for m in _MARK.finditer(clause)
                 if not (m["skin_ink"] and _GARMENT.search(clause[:m.start()]))]
        # "无文字、水印或界面" shares its negative across the enumeration.
        negative_list_item = (i >= 2 and parts[i - 1] == "、"
                              and re.search(r"(?:无|没有|不含|避免)[^、，。；]{0,16}$", parts[i - 2]))
        if marks and not negative_list_item and not all(_NEGATIVE.search(clause[:m.start()]) for m in marks):
            # A subject may directly precede a description of its marked skin.
            first = marks[0]
            prefix = clause[:first.start()]
            if first["skin_ink"]:
                clause = prefix.removesuffix("在").removesuffix("的").rstrip()
            else:
                actions = list(_ACTION.finditer(prefix))
                clause = prefix[:actions[-1].start()].rstrip() if actions else ""
        if clause.strip():
            kept.append((i, clause))

    if not kept:
        return ""
    if len(kept) == sum(bool(p.strip()) for p in parts[::2]) and all(parts[i] == s for i, s in kept):
        return text
    result = kept[0][1].lstrip() if kept[0][0] else kept[0][1]
    for (prev, _), (pos, clause) in zip(kept, kept[1:]):
        sep = parts[pos - 1]
        if not any(chunk.strip() for chunk in parts[prev + 2:pos:2]):
            sep = "".join(parts[prev + 1:pos])
        elif not sep.strip():
            sep = "，"
        result += sep + clause
    end = re.search(r"[。.!?！？]\s*$", body)
    if end and result and result[-1] not in _PUNCT:
        result += end.group()
    return (heading[1] if heading else "") + result


def strip_image_rules(text: str) -> str:
    """Remove only repeated workbench suffixes, including old directly appended ones."""
    body = text.rstrip()
    while body.endswith((IMAGE_CLEAN_RULE, LEGACY_IMAGE_RULE)):
        body = body.removesuffix(IMAGE_CLEAN_RULE).removesuffix(LEGACY_IMAGE_RULE).rstrip()
    return body


def clean_image_prompt(text: str) -> str:
    """Return a stable model-facing prompt, leaving unrelated directions intact."""
    body = strip_image_rules(text).replace(LEGACY_IMAGE_RULE, "").replace(IMAGE_CLEAN_RULE, "").rstrip()
    if not _MARK.search(body) and not _ADJECTIVE.search(body):
        return body + "\n\n" + IMAGE_CLEAN_RULE if body else IMAGE_CLEAN_RULE

    lines = []
    in_mark_section = False
    for line in _INLINE_SECTION.sub("\n", body).splitlines():
        if _MARK_HEADING.match(line):
            in_mark_section = True
            continue
        if not line.strip() or _HEADING.match(line) or line.lstrip().startswith("#"):
            in_mark_section = False
        if in_mark_section:
            continue
        clean = _clean_line(line)
        if clean.strip() or not line.strip():
            lines.append(clean)
    clean = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return clean + "\n\n" + IMAGE_CLEAN_RULE if clean else IMAGE_CLEAN_RULE
