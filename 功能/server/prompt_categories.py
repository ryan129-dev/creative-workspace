"""Infer visual content categories from the image a prompt asks to produce."""

import re

from server.image_prompt_cleanup import strip_image_rules
from server.portrait_dimensions import _portrait_axes, _portrait_sections


PHOTO, DRAWING, VIEWS = "人像写真", "人物插画", "三视图"
CLOTHES, STORY, OTHER = "无模特服装", "日常分镜", "其他素材"
_VIEWS = re.compile(r"三视图|正[面、，/和与\s]*侧[面、，/和与\s]*背|(?:正面|正身).{0,32}侧(?:面|身).{0,32}背面|"
                    r"\b(?:turnaround|three[- ]view|3[- ]view)\b|\bfront\b.{0,24}\bside\b.{0,24}\b(?:rear|back)\b")
_STORY = re.compile(r"日常分镜|(?:多格|连续|叙事|漫画|[四五六九]格).{0,8}分镜|[四五六九]格漫画|"
                    r"漫画拼页|多个生活片段|五个生活片段|五格随动作|各格沿用同一角色|\bstoryboard\b|\bcomic strip\b|\bsequential (?:panels|art)\b")
_FLAT = re.compile(r"无模特服装|服装提取|服装平铺|平铺穿搭|服饰平铺|衣物分别铺开|\bghost mannequin\b")
_DISPLAY = re.compile(r"平铺|衣架|挂拍|人台|展示板|独立展示|无人穿着|无模特|\b(?:flat[- ]?lay|hanger|unworn|mannequin)\b")
_GARMENT = re.compile(r"服装|服饰|衣物|衣服|穿搭|套装|上衣|衬衫|外套|裙|裤|鞋履|\b(?:clothes|clothing|garments?|outfits?|dresses|dress|jackets?|shirts?|jeans|shoes)\b")
_PERSON = re.compile(r"女性|男性|男子|女子|少女|少年|女生|男生|女孩|男孩|女人|男人|姐妹|情侣|老人|儿童|"
                     r"人像|真人|模特|同一人物|人物(?:数量|角色|插画|照片|半身照|全身照|特写)|"
                     r"年轻人|女主|男主|主角|骑士|女神|舞者|"
                     r"\b(?:woman|women|man|men|girls?|boys?|person|people|human|characters?|couple|dancer|"
                     r"knight|princess|lady|actress|selfie|(?:female|male|fashion|runway) model|model (?:wearing|posing))\b")
_ART = re.compile(r"人物插画|插画|手绘|赛璐璐|厚涂|漫画|二次元|水彩|油画|国漫|动漫|卡通|线稿|"
                  r"\b(?:illustrat(?:ion|ed)|anime|manga|cartoon|watercolou?r|oil painting|hand[- ]drawn|cel[- ]shad\w*)\b")
_ART_DECOR = re.compile(r"(?:水彩|动漫|漫画|卡通|手绘)(?:的)?(?:印花|背景布|木牌|瓷砖|图案|海报)|"
                        r"插画风格(?:刺青|纹身)|(?:framed |background )(?:anime illustration|oil painting)|"
                        r"(?:watercolou?r|anime|cartoon) (?:print|pattern|poster|mural)\b")
_PORTRAIT = re.compile(r"人像写真|人像摄影|真人(?:摄影|照片|写真)|自拍|写真|肖像摄影|"
                       r"\b(?:portrait(?:ure)?|headshot)\b(?![- ](?:orientation|aspect|format|frame|layout|canvas|ratio))")
_NONHUMAN = re.compile(r"静物|产品(?:图|摄影)|建筑|餐具|古堡|茶杯|杯子|花瓶|台灯|家具|雪山|瀑布|风景|风光|山水画|抽象(?:图|海报)|"
                       r"地狱犬|犬科|狮形兽|巨龙|动物插画|人形雕塑|非人神像|人形骨架|一匹.{0,16}马|一只.{0,9}(?:猫|狗|犬|鸟|狼|狮)|一朵.{0,6}花|"
                       r"\b(?:landscape|still life|architecture|teapot|vase|cat|dog|dragon|wolf|flowers?|product photo)\b")
_ABSENT_PERSON = re.compile(r"无人(?:物|穿着|出镜|像)?|没有(?:人物|真人)|无人物|无模特|不含人物|画面中没有人|"
                            r"\b(?:no|without) (?:(?:any|a) )?(?:people|person|human|model)s?\b")
_NEG_SECTION = re.compile(r"(?:negative(?: prompt)?|负向(?:提示词|约束)?|负面(?:提示词|约束)?|反向提示词)\s*(?:[:：】]|$)", re.I)
_SECTION = re.compile(r"^\s*(?:#{1,6}\s+|【|(?:人物|身材|表情|姿态|服装|场景|光线|构图|画面质感|相机参数|positive prompt)\s*[:：])", re.I)
_NEGATION = re.compile(r"(?:不要|避免|禁止|不出现|不包含|不得|排除|而非|而不是|不是|不呈|不画|非(?=插画|真人|摄影|写真)|别画|\b(?:avoid|exclude|without|not|no)\s+)[^,，。;；.\n]*")
_INPUT = re.compile(r"(?:图[一二三123]|输入图|参考图|原图|源图)\s*[:：]?\s*(?:中)?的?(?:人物)?(?:角色)?(?:三视图|服装平铺图)|"
                    r"(?:角色)?(?:三视图|服装平铺图)(?:仅|只)?(?:作为|用作|用来|供|作|为)(?:人物|服装|造型)?参考|"
                    r"\b(?:use|using|from) (?:the |a )?(?:reference |character )?(?:turnaround|flat lay)(?: sheet)?(?: as (?:a |the )?reference)?\b")


def _visual_text(prompt):
    lines = []
    negative = False
    for line in strip_image_rules(prompt or "").casefold().splitlines():
        match = _NEG_SECTION.search(line)
        if match:
            lines.append(line[:match.start()])
            negative = True
        elif not negative or _SECTION.match(line):
            negative = False
            lines.append(line)
    return _INPUT.sub("", "\n".join(lines))


def _infer(raw):
    absent = _ABSENT_PERSON.search(raw)
    positive = _NEGATION.sub("", raw)
    text = _ABSENT_PERSON.sub("", positive)
    if not text.strip():
        return [OTHER] if absent else None
    if re.search(r"拍成一张(?:独立的)?真人(?:摄影照片|写真)", text):
        return [PHOTO]
    if _VIEWS.search(text):
        return [VIEWS]
    has_sequence = (re.search(r"(?:[二三四五六七八九十多两]|\d+)个(?:生活|叙事)(?:瞬间|片段|场景)", text)
                    and re.search(r"漫画|分格|两格|多格|分镜", text))
    if _STORY.search(text) or has_sequence:
        return [STORY]
    flat_display = _GARMENT.search(text) and (_DISPLAY.search(positive) or absent) and (absent or not _PERSON.search(text))
    if _FLAT.search(positive) or flat_display:
        return [CLOTHES]
    present = set()
    medium = []
    for key, body in _portrait_sections(text):
        axes = _portrait_axes(key) if key and body else ()
        present.update(axes)
        # Watercolor prints on a dress or a painting on a studio wall do not
        # determine the medium of a photograph.
        if not axes or "person" in axes or "texture" in axes:
            medium.append(body)
    drawn = _ART.search(_ART_DECOR.sub("", "\n".join(medium)))
    has_person = _PERSON.search(text) or ("person" in present and ("body" in present or not _NONHUMAN.search(text)))
    if has_person:
        if drawn:
            if (_PORTRAIT.search(text) and re.search(r"左右对照|左右对比|分别展示|一半.{0,18}另一半|side.by.side|split.screen", text)
                    and re.search(r"真人(?:摄影|照片|写真)|photograph(?:ic)? portrait|portrait photo", text)):
                return [PHOTO, DRAWING]
            return [DRAWING]
        return [PHOTO]
    if absent or _NONHUMAN.search(text):
        return [OTHER]
    if _PORTRAIT.search(text):
        return [DRAWING if _ART.search(text) else PHOTO]
    if drawn:
        return [OTHER]
    return None


def prompt_categories(title, prompt, source=""):
    """Return content labels, preferring the requested image over title and source hints."""
    inferred = _infer(_visual_text(prompt)) or _infer(_visual_text(title))
    if inferred:
        return inferred
    # These sources describe an output workflow. Generic importers and model
    # names do not imply a genre.
    source = (source or "").strip()
    if source in (PHOTO, DRAWING, VIEWS, CLOTHES, STORY, OTHER):
        return [source]
    return [{"服装提取": CLOTHES, "三视图（对齐对照版）": VIEWS}.get(source, OTHER)]
