"""Draw a coherent divine manifestation from editable prompt fragments."""
import itertools
import random

from server.fragment_rejections import combination_key
from server.generator import GenerationError
from server.portrait_dimensions import DEITY_DIMENSIONS


CONNECTED = ("element", "relic", "ritual", "effect")
INDEPENDENT = ("avatar", "sky", "shot")


def choices(sources, count, blocked):
    cores = [key for key, row in sources.items() if all(axis in row.parts for axis in CONNECTED)]
    if not cores:
        raise GenerationError("需要一条同时启用神祇属性、法器形制、施法动作和显效规律的来源")

    def groups(axis, keys):
        by_text = {}
        for key in keys:
            text = sources[key].parts.get(axis)
            if text:
                by_text.setdefault(text, []).append((key, text))
        values = list(by_text.values())
        random.shuffle(values)
        return values

    pools = {axis: groups(axis, sources) for axis in INDEPENDENT}
    for axis, pool in pools.items():
        if not pool:
            raise GenerationError("所选来源缺少「" + DEITY_DIMENSIONS[axis] + "」")
    random.shuffle(cores)
    seen = {combination_key(row.parts) for row in sources.values()
            if row.parts.keys() == DEITY_DIMENSIONS.keys()} | set(blocked)
    results = []
    options = {}
    for key in cores:
        core = sources[key].parts
        compatible = [k for k, row in sources.items() if row.parts.get("element") == core["element"]]
        ghosts = groups("apparition", compatible)
        for bundle in itertools.product(ghosts, *(pools[axis] for axis in INDEPENDENT)):
            chosen = {axis: (key, core[axis]) for axis in CONNECTED}
            for axis, owners in zip(("apparition", *INDEPENDENT), bundle):
                chosen[axis] = random.choice(owners)
            signature = combination_key({axis: text for axis, (_, text) in chosen.items()})
            if signature in seen:
                continue
            seen.add(signature)
            results.append(chosen)
            if len(results) == 1:
                options = {**pools, "apparition": ghosts,
                           **{axis: groups(axis, cores) for axis in CONNECTED}}
            if len(results) == count:
                return results, options
    raise GenerationError("可用来源不足以组成新的匹配方案，请增加同属性虚影或其他人物、空天与镜头来源")
