"""Match original fragments by medium and support previously queued writing requests."""
import hmac
import json
import random
import re
from functools import lru_cache

from server import fragment_rejections
from server.generator import GenerationError
from server.portrait_dimensions import DIMENSIONS
from server.prompt_categories import DRAWING, OTHER, PHOTO, VIEWS, STORY, CLOTHES, prompt_categories
from server.prompt_hash import ZERO_WIDTH


PASSAGE_LENGTH = 22
COPY_THRESHOLD = .82
LENGTHS = {"outfit": 290, "pose": 160, "expression": 90, "scene": 160, "composition": 190}
STYLE_KEYS = ("texture", "light", "camera")
# Look at descriptions of the rendering, not the colours or prints on the clothes.
RENDERING = {
    "赛璐璐": r"赛璐璐|cel.shad", "厚涂": r"厚涂", "水彩": r"水彩", "油画": r"油画",
    "CCD": r"ccd|卡片机|便携数码|消费级数码", "胶片": r"胶片|底片|film grain",
    "直闪": r"直闪|硬闪|正面闪光|机顶闪|近轴闪光", "自然光": r"自然光|天光|日光|窗光|阳光",
    "棚拍": r"棚拍|棚灯|柔光箱", "黑白": r"黑白摄影|黑白照片|单色影像",
}
NEGATIVE = re.compile(r"(?:而非|并非|不是|不使用|不用|没有|避免|禁止|不要|不带|非(?=插画|摄影)|\bnot\s)[^。，,；;\n]*")
PAINT = {"水彩", "油画", "赛璐璐", "厚涂"}
FILM = {"CCD", "胶片"}
LIGHT = {"自然光", "直闪", "棚拍"}


def normalize(text):
    return re.sub(r"[\W_]+", "", text.translate(ZERO_WIDTH)).casefold()


def _grams(text, n=2):
    return {text[i:i+n] for i in range(len(text) - n + 1)}


def _overlap(a, b):
    return 2 * len(a & b) / (len(a) + len(b)) if a and b else 0


def similar(a, b):
    """Ignore punctuation and reject near copies of longer passages."""
    a, b = normalize(a), normalize(b)
    return a == b or (min(len(a), len(b)) >= PASSAGE_LENGTH
                      and _overlap(_grams(a, 3), _grams(b, 3)) >= COPY_THRESHOLD)


def repeated_pose(a, b):
    """Catch the same arrangement of limbs in otherwise rewritten descriptions."""
    a, b = normalize(a), normalize(b)
    return (len(_grams(a, 3) & _grams(b, 3)) >= 10
            and _overlap(_grams(a), _grams(b)) >= .30)


def reused_passage(changes, originals, library):
    """Compare substantial new passages locally. Short, common phrases are allowed."""
    for key, value in changes.items():
        if value == originals[key]:
            continue
        text = normalize(value)
        if len(text) < PASSAGE_LENGTH:
            continue
        grams = _grams(text, 3)
        for candidate in {row["parts"][key] for row in library if key in row["parts"]}:
            other = normalize(candidate)
            if text == other or (len(other) >= PASSAGE_LENGTH
                                 and _overlap(grams, _grams(other, 3)) >= COPY_THRESHOLD):
                return DIMENSIONS[key]
    return None


@lru_cache(maxsize=3072)
def _infer_medium(title, body):
    return prompt_categories(title, body)[0]


def _style(row):
    parts = row["parts"]
    medium = next((c for c in row.get("categories", []) if c in (PHOTO, DRAWING, VIEWS, STORY, CLOTHES)), None)
    if not medium:
        body = "\n".join(f"## {DIMENSIONS[key]}：{text}" for key, text in parts.items() if key in DIMENSIONS)
        medium = _infer_medium(row["title"], body)
    text = NEGATIVE.sub("", "\n".join(parts.get(k, "") for k in STYLE_KEYS)).casefold()
    traits = {name for name, pattern in RENDERING.items() if re.search(pattern, text)}
    if medium == OTHER:
        if re.search(r"插画|手绘|赛璐璐|厚涂|油画|水彩|二次元|漫画|动漫", text):
            medium = DRAWING
        elif traits or re.search(r"摄影|照片|写真|相机|写实抓拍", text):
            medium = PHOTO
    if medium == PHOTO:
        traits -= PAINT
    return medium, traits, text


def _compatible(style, other):
    medium, traits, _ = style
    category, features, _ = other
    return category == medium and not any(
        traits & group and features & group and not traits & features & group
        for group in (PAINT, FILM, LIGHT))


def matching_pools(pools, records, owners):
    """Keep user choices exact. Prefer one medium for automatic picks from a mixed library."""
    if not any(k in pools for k in STYLE_KEYS):
        return pools
    priority = [k for k in STYLE_KEYS if k in pools]
    style_row = next((r for r in records.values() if r["kind"] == "text-style"), None)
    first = next((k for k in priority if k in owners), next(iter(owners), priority[0]))
    pair = random.choice(random.choice(pools[first]))
    fixed = _style(style_row) if style_row else None
    use_fixed = fixed and fixed[0] != OTHER
    style = fixed if use_fixed else _style(records[pair[0]])
    if style[0] == OTHER:
        return pools
    styles = {key: _style(row) for key, row in records.items()}
    compatible = {key for key, other in styles.items() if _compatible(style, other)}
    same_medium = {key for key, other in styles.items() if style[0] == other[0]}

    def restrict(groups, allowed):
        return [subset for group in groups if (subset := [pair for pair in group if pair[0] in allowed])]

    choices = {k: restrict(groups, compatible) or restrict(groups, same_medium) or groups
               for k, groups in pools.items()}
    # A natural-light + flash source can match either one separately. Do not replace
    # the actual anchor with another draw after screening the other dimensions.
    if not use_fixed:
        choices[first] = [[pair]]
    return choices


def _excerpt(text, size):
    if len(text) <= size:
        return text
    return re.sub(r"[^。，；、\n]*$", "", text[:size]) or text[:size]


def verify(conn, group, plan):
    if "corpus" not in plan:  # Tabs opened before the change can still submit the original preview.
        return
    selection = plan["corpus"]
    if isinstance(selection, dict):
        data = dict(selection)
        signature = data.pop("signature", None)
        expected = fragment_rejections.corpus_signature(conn, group, plan["versionId"], data)
        if isinstance(signature, str) and hmac.compare_digest(signature.encode(), expected.encode()):
            return
    raise GenerationError("创作语料与预览不匹配，请重新混搭", status=409)


def load(db, selection, library):
    """Skip optional examples that have changed or left the eligible pool while queued."""
    refs = selection.get("refs", [])
    ids = {r["id"] for r in refs if "parts" not in r}
    rows = {r["id"]: r for r in library if r["id"] in ids}
    corpus = []
    with db._connect() as conn:
        for ref in refs:
            key = ref["id"]
            if "parts" in ref:
                donor = [key, key.removeprefix("local:"), "", "", "", "", ref["fragments"]]
                if not fragment_rejections.unavailable_donors(conn, [donor]):
                    corpus.append(ref["parts"])
            elif key in rows and rows[key]["revision"] == ref["revision"]:
                corpus.append({k: _excerpt(rows[key]["parts"][k], LENGTHS[k]) for k in ref["keys"]})
        recent = conn.execute("""SELECT r.result FROM remix_requests r JOIN jobs j ON j.id=r.id
            WHERE r.status='completed' AND j.mode='mix_refine' AND json_type(r.result,'$.creativeAxes')='array'
            ORDER BY r.rowid DESC LIMIT 12""").fetchall()
    return corpus, [json.loads(row[0]) for row in recent]
