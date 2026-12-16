"""Recognized dimensions of a portrait prompt, including archive headings."""

import re
from collections import defaultdict

from server.image_prompt_cleanup import strip_image_rules


DIMENSIONS = {
    "person": "人物", "body": "身材", "expression": "表情", "pose": "姿态", "outfit": "服装",
    "scene": "场景", "light": "光线", "composition": "构图", "camera": "相机参数", "texture": "画面质感",
}

DEITY_DIMENSIONS = {
    "element": "神祇属性", "avatar": "前景神修", "relic": "法器形制", "ritual": "施法动作",
    "effect": "显效规律", "apparition": "法相虚影", "sky": "空天层次", "shot": "镜头构图",
}
ALL_DIMENSIONS = {**DIMENSIONS, **DEITY_DIMENSIONS}

# The archive includes numbered Markdown sections, plain labels and older subheadings.
ALIASES = {
    "person": "人物 人物外貌以此描述为准 人物外貌 模特外貌 模特 主体 外貌 皮肤 妆容 发型",
    "body": "身材 体型 身形 腹部 腿部比例 肢体结构 背部 肩部与上臂 胸部 腰腹 髋腿",
    "expression": "表情 神态 情绪",
    "pose": "姿态 姿势 动作 手势",
    "outfit": "服装 穿搭 服饰 上衣 下装 上身 下身 面料质感 丝袜质感 饰品 裙子 帽子 项链 短裤 丝袜 束腰 配饰 腿套 袖套 护腿 臂套 包 外搭 内搭 连体衣 手饰 美甲 挎包 胸甲束腰 长裙 手套 外套 腰链 鞋 材质 剪裁 连衣裙 下摆 头巾长袍",
    "scene": "场景 环境 背景 道具 前景 球杆 烛台",
    "light": "光线 光影 灯光 布光",
    "composition": "构图 画面 机位 景别",
    "camera": "相机参数 相机 镜头参数 摄影参数",
    "texture": "画面质感 质感 画风 色彩 旧照片感 抓拍感",
}
HEADINGS = {label: (key,) for key, labels in ALIASES.items() for label in labels.split()}
HEADINGS.update({label: (key,) for key, label in DEITY_DIMENSIONS.items()})
HEADINGS.update(dict.fromkeys(("表情与姿态", "表情与手势", "姿势+表情", "姿势＋表情", "姿势与表情"), ("expression", "pose")))
MARKDOWN = re.compile(r"^#{1,6}\s*")
NUMBER = re.compile(r"^(?:第?[一二三四五六七八九十\d]+维[、.:：)）-]?|[（(][一二三四五六七八九十\d]+[)）]|[一二三四五六七八九十\d]+[.．、)）])\s*")
BRACKET = re.compile(r"^【([^】]{1,30})】\s*[:：]?\s*(.*)$")
BOLD = re.compile(r"^(?:\*\*|__)(.{1,40}?)(?:\*\*|__)\s*[:：]?\s*(.*)$")


def _heading(line):
    """Return a marked heading, normalized label and optional inline content."""
    heading = MARKDOWN.match(line)
    value = line[heading.end():] if heading else re.sub(r"^[-*]\s+", "", line)
    numbered = NUMBER.match(value)
    if numbered:
        value = value[numbered.end():]
    wrapper = BRACKET.match(value) or BOLD.match(value)
    if wrapper:
        label = wrapper[1].rstrip("：:").strip()
        body = wrapper[2]
    else:
        label, *rest = re.split("[:：]", value, maxsplit=1)
        if not (rest or numbered or heading):
            return None
        body = rest[0] if rest else ""
    label = NUMBER.sub("", label.strip()).strip()
    label = re.sub(r"[（(].*?[）)]$", "", label).strip()
    if not label or len(label) > 30:
        return None
    return (bool(heading), bool(heading or numbered or wrapper), label, body.strip())


# Unsectioned prompts contribute only clauses that explicitly mention the relevant subject.
PROSE_CUES = {
    "person": "成年|东亚|发髻|头发|长发|卷发|五官|发型|肤色",
    "body": "身材|身形|身高|骨架|身段|肩宽|腰细|腿长",
    "expression": "眼神|表情|笑意|微笑|嘴唇|凝视|直视|看向",
    "pose": "手握|手抬|握着|回头|倚|侧身|后仰|低头|手.*指尖",
    "outfit": "身穿|披着|下搭|上衣|连衣裙|长裙|皮甲|钢甲|外套|穿着",
    "scene": "背景|远处|街市|室内|室外|湿地|草地|台球厅",
    "light": "逆光|侧光|正面光|直闪|主光|补光|照亮|光从",
    "composition": "构图|机位|入画|取到|画面中央|近景|景别|竖幅|横幅",
    "camera": "焦距|浅景深|对焦|光圈|快门|ISO|毫米",
    "texture": "胶片|颗粒|写实|数码|噪点|色调|饱和|质感",
}


def split_dimensions(prompt, *, allow_prose=True):
    body = strip_image_rules(prompt)
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    headings = [_heading(line) for line in lines]
    markdown = any(h and h[0] and h[2] in HEADINGS for h in headings)
    blocks = defaultdict(list)
    current = ()
    for line, header in zip(lines, headings):
        if header:
            hash_heading, marked, label, content = header
            # Plain sublabels such as 皮肤： in a Markdown section belong to its parent heading.
            top_level = not markdown or marked or label in ALL_DIMENSIONS.values()
            if hash_heading or label in ("纹身", "点睛之笔") or (top_level and label in HEADINGS):
                current = HEADINGS.get(label, ())
                line = content
        if line:
            for key in current:
                blocks[key].append(line)
    if allow_prose and not blocks:
        clauses = re.split(r"(?<=[。！？；;])|\n", body)
        for key, cue in PROSE_CUES.items():
            blocks[key] = [clause.strip() for clause in clauses if re.search(cue, clause, re.I)]
    return {key: "\n".join(parts) for key, parts in blocks.items() if parts}


# Current recognition output has explicit level-two headings. Preserve their names
# verbatim, even when a legacy portrait alias (e.g. 手势) has a broader meaning.
MIX_HEADING = re.compile(r"^##(?!#)\s+([^：:\n]+?)\s*[:：]\s*(.*)$")
PLAIN_MIX_HEADING = re.compile(r"^([^\W\d_][\w ·、/＋+-]{0,31})(?<!\d)(?:：|:(?!//))\s*(.+)$")
STANDARD_KEYS = {label: key for key, label in ALL_DIMENSIONS.items()}


def axis_label(key):
    return ALL_DIMENSIONS.get(key, key.removeprefix("d/"))


def axis_key(label):
    return STANDARD_KEYS.get(label, "d/" + label)


def split_mix_dimensions(prompt, *, allow_prose=True):
    body = strip_image_rules(prompt)
    lines = body.strip().splitlines()
    if not lines:
        return {}
    pattern = MIX_HEADING
    explicit = bool(pattern.fullmatch(lines[0].strip()))
    if not explicit:
        # Pre-adaptive descriptions also used plain “名称：正文” sections.
        pattern = PLAIN_MIX_HEADING
        headings = [h for line in lines if (h := pattern.fullmatch(line.strip()))]
        plain_labels = {h[1].strip() for h in headings}
        if (not headings or set(DIMENSIONS.values()) <= plain_labels or not pattern.fullmatch(lines[0].strip()) or
                not any(h[1].strip() not in HEADINGS and h[1].strip() not in ("纹身", "点睛之笔") for h in headings) or
                any(line.lstrip().startswith("#") for line in lines)):
            return split_dimensions(body, allow_prose=allow_prose)
    parts = defaultdict(list)
    key = None
    for line in lines:
        heading = pattern.fullmatch(line.strip())
        if heading:
            label, line = heading.groups()
            label = label.strip()
            if not explicit and label in ("纹身", "点睛之笔"):
                key = None
            else:
                key = axis_key(label)
        if key:
            parts[key].append(line)
    return {key: text for key, lines in parts.items() if (text := "\n".join(lines).strip())}


# The independent portrait mixer projects historical headings onto the current
# ten axes. Other consumers still use the original headings and fragment IDs.
_PORTRAIT_ALIASES = {
    "person": "肤色 肤质 肌肤 脸部 面部 五官 眼妆 睫毛 长发 人物设定 人物造型 皮肤细节 妆容与保留皮肤",
    "body": "固定身材 腿部 腰身 腿 腰部与侧面 背部线条 颈部线条",
    "expression": "眼神 面部表情",
    "pose": "坐姿 站姿 手部动作 姿态与手部",
    "outfit": "衣着 衣装 裙装 短裙 胸背带 腰包 裤子 紧身裤 牛仔裤 衬衫 背带短裤 背带裙 围裙 头饰 耳饰 颈饰 眼镜 头纱 胸花 袖口 袖子 领口 手甲 项圈 泳衣 背心 首饰 婚纱 抹胸 披肩 袜子 鞋履 面罩 兜帽 束身衣 束腰带 胸前薄纱 羽毛领 十字架吊坠 一体式服装 配饰质感",
    "scene": "相关道具 手持道具 道具细节 枪械外观 手枪 烟嘴 行李箱 手机 绳子 建筑 空间层次",
    "light": "用光 光源 照明",
    "composition": "拍摄角度 取景 视角 透视 画幅 画幅比例",
    "camera": "焦距 全画幅等效焦距 光圈 快门 快门速度 ISO 白平衡 闪光模式 对焦 对焦位置",
    "texture": "整体风格 风格 成像风格 线稿 完成质感 色彩设计",
}
_PORTRAIT_HEADINGS = {
    label: keys for label, keys in HEADINGS.items() if all(key in DIMENSIONS for key in keys)
}
_PORTRAIT_HEADINGS.update({label: (key,) for key, labels in _PORTRAIT_ALIASES.items() for label in labels.split()})
_PLAIN_LABEL = re.compile(r"[^\W\d_][\w ·、/＋+&｜-]{0,29}(?<!\d)")
_DESCRIPTIVE_PREFIX = re.compile(
    r"是|为|出现|呈现|采用|保持|保留|位于|只有|包括|例如|如下|身穿|穿着|人物穿|骑士穿|"
    r"戴着|坐在|站在|躺在|握着|看起来|拍于|定格在|^拟用|^整体呈|"
    r"^[一二两三四五六七八九十数几]整?[件套条把位名只张座种扇]|^(?:夜晚|深夜|傍晚|黎明|清晨)的?.+"
)
_WHOLE_AXIS_LABELS = set(DIMENSIONS.values()) | set(
    "人物外貌以此描述为准 人物外貌 模特外貌 模特 主体 外貌 体型 身形 固定身材 神态 情绪 "
    "姿势 动作 穿搭 服饰 衣着 环境 背景 光影 灯光 布光 用光 画面 摄影参数 镜头参数 "
    "相机 质感 画风 成像风格 整体风格 风格 表情与姿态 表情与手势 姿势+表情 姿势＋表情 姿势与表情".split()
)


def _portrait_axes(key):
    if key in DIMENSIONS:
        return (key,)
    label = key.removeprefix("d/")
    if label in _PORTRAIT_HEADINGS:
        return _PORTRAIT_HEADINGS[label]
    # Composite subheadings such as 肤色与妆容 may describe a single axis.
    # Do not assign a mixed or unknown topic to a dimension by substring.
    words = re.split(r"[与和、/＋+]", label)
    axes = {_PORTRAIT_HEADINGS.get(word) for word in words}
    if len(axes) == 1:
        return axes.pop() or ()
    return ()


def _portrait_heading(line):
    header = _heading(line.strip())
    if header:
        _, marked, label, content = header
        key = axis_key(label)
        # A colon after a sentence (e.g. “人物为丰满自然沙漏型身材：…”) is
        # punctuation inside the body. A short nominal label can start a section.
        if marked or (_PLAIN_LABEL.fullmatch(label) and not content.startswith("//")
                      and (_portrait_axes(key) or not _DESCRIPTIVE_PREFIX.search(label))):
            return key, content
    return None


def _portrait_sections(text, initial_key=None):
    key = initial_key
    lines = []
    for index, line in enumerate(text.strip().splitlines()):
        header = _portrait_heading(line)
        if index == 0 and initial_key and header:
            # A structured record's first line is the value of its supplied key,
            # just as if it followed that key's colon in a saved prompt.
            parent = axis_key(axis_label(initial_key))
            if parent in DIMENSIONS and parent not in _portrait_axes(header[0]):
                header = None
        if header:
            yield key, "\n".join(lines).strip()
            key, content = header
            # A saved plan can start e.g. “服装：上衣：白色” on a single line.
            if key in DIMENSIONS and (nested := _portrait_heading(content)) and key in _portrait_axes(nested[0]):
                key, content = nested
            lines = [content] if content else []
            continue
        lines.append(line)
    yield key, "\n".join(lines).strip()


def _merge_portrait_sections(sections, historical, is_disabled, dependencies):
    # Associate old fragments with their own headings. Equal descriptions on
    # unrelated axes (e.g. two “暖色” values) have independent identities.
    legacy = defaultdict(list)
    if is_disabled or dependencies is not None:
        for key, original in historical:
            for subkey, content in _portrait_sections(original, key):
                if content:
                    legacy[axis_key(axis_label(subkey))].append((" ".join(content.split()), (key, original)))
    groups = defaultdict(list)
    for raw_key, body in sections:
        if not raw_key or not body:
            continue
        label = axis_label(raw_key)
        source_key = axis_key(label)
        description = body if label in _WHOLE_AXIS_LABELS else label + "：" + body
        normalized = " ".join(body.split())
        for axis in _portrait_axes(raw_key):
            origins = {(raw_key, body), (axis, body), (axis, description), (source_key, body)}
            for key in {source_key, axis}:
                origins.update(ref for old, ref in legacy[key] if normalized in old)
            groups[axis].append((description, body, origins))
    result = {}
    for axis in DIMENSIONS:
        rows = groups.get(axis, [])
        if not rows:
            continue
        whole = {(axis, "\n".join(row[i] for row in rows)) for i in (0, 1)}
        if is_disabled and any(is_disabled(*ref) for ref in whole):
            continue
        live = [row for row in rows if not is_disabled or not any(is_disabled(*ref) for ref in row[2])]
        if not live:
            continue
        merged = "\n".join(description for description, _, _ in live)
        final = {(axis, merged), (axis, "\n".join(body for _, body, _ in live))}
        if is_disabled and any(is_disabled(*ref) for ref in final):
            continue
        result[axis] = merged
        if dependencies is not None:
            dependencies[axis] = whole.union(final, *(refs for _, _, refs in live))
    return result


def portrait_mix_parts(parts, *, is_disabled=None, dependencies=None):
    """Project structured local records, retaining the identities of merged fragments."""
    sections = [section for key, value in parts.items() for section in _portrait_sections(value, key)]
    return _merge_portrait_sections(sections, parts.items(), is_disabled, dependencies)


def split_portrait_mix_dimensions(prompt, *, allow_prose=True, is_disabled=None, dependencies=None):
    """Extract only fixed portrait axes, keeping unknown section bodies out of the pool."""
    body = strip_image_rules(prompt)
    sections = list(_portrait_sections(body))
    if not any(key for key, _ in sections):
        if not allow_prose:
            return {}
        return portrait_mix_parts(split_dimensions(body), is_disabled=is_disabled, dependencies=dependencies)
    if allow_prose and sections[0][0] is None and sections[0][1]:
        sections = [*split_dimensions(sections[0][1]).items(), *sections[1:]]
    historical = split_mix_dimensions(body, allow_prose=False) if is_disabled or dependencies is not None else {}
    return _merge_portrait_sections(sections, historical.items(), is_disabled, dependencies)


_FENCE_LINE = re.compile(r"^[ \t]*(?:`{3,}|~{3,})[\w+-]*[ \t]*$", re.MULTILINE)
_EMPTY_OBSERVATION = re.compile(
    r"(?:[-—–./…?？]+|无|暂无|留空|不详|未知|不明|不确定|不适用|不可见|不清楚|"
    r"n/?a|none|null|unknown|not applicable|"
    r"(?:该项|此项|该维度)?(?:留空|不适用)|"
    r"(?:(?:在|从|根据)?(?:原图|画面|图像|图片|图)(?:中|上)?)?"
    r"(?:未(?:见|显示|提及|提供|说明|呈现|观察到|涉及)|"
    r"(?:无法|不能|难以|不足以)(?:(?:从|根据)(?:原图|画面|图像|图片|图)中?)?"
    r"(?:可靠|准确|明确)?(?:辨识|辨认|分辨|判断|判定|推断|确定|确认)|"
    r"(?:没有|暂无|无|缺少|缺乏)(?:足够|可见|可靠|准确|具体|相关|明确|有效|更多)*(?:信息|证据|内容|细节|线索))"
    r")", re.IGNORECASE,
)


def format_portrait_description(text: str) -> str:
    """Format newly recognized observations in the ten canonical slots for storage."""
    if not isinstance(text, str):
        raise ValueError("识图结果缺少有效的十维描述")
    blocks = _FENCE_LINE.split(text.lstrip("\ufeff").replace("\r\n", "\n"))
    # Treat a fenced response as a separate document so trailing commentary
    # cannot become its final dimension. Fences around a body alone are cosmetic.
    if len(blocks) > 1 and not any(
            key and _portrait_axes(key) for block in blocks[1::2] for key, _ in _portrait_sections(block)):
        blocks = ["\n".join(blocks)]
    sections = []
    for block in blocks:
        for key, value in _portrait_sections(strip_image_rules(block)):
            if not key:
                continue
            lines = []
            for line in value.splitlines():
                probe = re.sub(r"^[-+•]\s+", "", line.strip()).strip(" \t\r.。，、；;:：!！*_`（）()[]【】")
                if line.strip() and (not probe or _EMPTY_OBSERVATION.fullmatch(probe)):
                    continue
                lines.append(line)
            sections.append((key, "\n".join(lines).strip()))
    parts = _merge_portrait_sections(sections, (), None, None)
    if not parts:
        raise ValueError("识图结果缺少有效的十维描述")
    return "\n\n".join(f"## {label}：{parts.get(key, '')}" for key, label in DIMENSIONS.items())
