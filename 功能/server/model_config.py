"""Shared model configuration for the workbench and its Node bridge."""
import json
import os
from pathlib import Path


def read_models() -> dict:
    path = Path(os.environ.get("STUDIO_MODELS_FILE") or Path(__file__).with_name("models.json"))
    return json.loads(path.read_text(encoding="utf-8"))


def image_profile_for_outputs(count: int) -> str:
    return "draft" if count > 1 else "standard"


def image_policy(profile: str) -> dict | None:
    config = read_models()["image"]
    selected = config if profile == "standard" else config.get(profile)
    if selected is None:
        return None
    return {key: selected[key] for key in ("primary", "fallbacks")}


def image_model_ids(config: dict | None = None) -> list[str]:
    image = (config if config is not None else read_models())["image"]
    policies = [policy for policy in (image, image.get("detail"), image.get("draft"), image.get("legacy")) if policy]
    return list(dict.fromkeys(
        [policy["primary"] for policy in policies]
        + [model for policy in policies for model in policy["fallbacks"]]
    ))


def text_profiles(config: dict | None = None) -> dict:
    config = config if config is not None else read_models()
    if "textProfiles" in config:
        return config["textProfiles"]
    return {"sol": config["text"]}


def default_text_profile(config: dict) -> str:
    # Configurations predating profiles expose their single text policy as Sol.
    return config.get("defaultTextProfile", "sol") if "textProfiles" in config else "sol"


def text_policy(profile: str | None = None, config: dict | None = None) -> dict | None:
    if profile is not None and not isinstance(profile, str):
        return None
    config = config if config is not None else read_models()
    selected = text_profiles(config).get(default_text_profile(config) if profile is None else profile)
    if selected is None:
        return None
    return {key: selected[key] for key in ("primary", "fallbacks")}
