"""Prompt normalization for asset deduplication."""
import hashlib

ZERO_WIDTH = str.maketrans("", "", "\u180e\u200b\u200c\u200d\u2060\ufeff")

def prompt_hash(prompt: str) -> str:
    normalized = " ".join(prompt.translate(ZERO_WIDTH).split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
