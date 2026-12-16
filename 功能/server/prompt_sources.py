"""Shared source records for independent image-prompt mixing."""
import json
import re

from server.prompt_hash import prompt_hash


REFERENCE_INSTRUCTION = re.compile(r"(?:按照|参考|保留|使用|根据|沿用|保持)(?:上传的|输入的|所给的|提供的)?(?:参考图|原图|底图|输入图)(?:中|的|人物|主体|构图)|(?:the|this) (?:input|reference) image", re.I)


def make_record(key, kind, title, digest, parts, **metadata):
    # The revision covers eligibility, attribution and all visible filter fields.
    raw = json.dumps([key, title, digest, parts, metadata], ensure_ascii=False, sort_keys=True)
    revision = prompt_hash(raw)
    return {"id": key, "kind": kind, "title": title, "sourceHash": digest,
            "revision": revision, "parts": parts, **metadata}
