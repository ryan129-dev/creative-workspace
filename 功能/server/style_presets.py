"""Validate each optional image recipe against its own source archive."""
from pathlib import Path


def validate_preset(preset, archives_dir: Path):
    if (not isinstance(preset, dict) or not isinstance(preset.get("id"), str) or not preset["id"].strip()
        or preset.get("kind") not in ("style", "layout")
        or not isinstance(preset.get("studioStyle", False), bool)
        or preset.get("group") not in ("photo", "illustration", "layout")
        or not isinstance(preset.get("prompt"), str) or not preset["prompt"].strip()
        or not all(isinstance(preset.get(key), str) and preset[key].strip() for key in ("label", "module"))
        or not isinstance(preset.get("tags"), list) or not all(isinstance(tag, str) for tag in preset["tags"])
        or (preset["kind"] == "layout" and preset.get("size") not in ("1536x1024", "1024x1536", "1024x1024"))):
        raise ValueError("invalid style preset")
    if preset["id"] == "three-view":
        layout = preset.get("viewLayout")
        if (preset["kind"] != "layout" or not isinstance(layout, str) or not layout.strip()
            or preset["prompt"].count("{viewLayout}") != 1):
            raise ValueError("invalid three-view layout")
        preset["prompt"] = preset["prompt"].replace("{viewLayout}", layout)
    archive = preset.get("archive")
    if not isinstance(archive, str) or Path(archive).name != archive or not archive.endswith(".md"):
        raise ValueError(f"invalid archive filename for {preset['id']}")
    target = (archives_dir / archive).resolve()
    if target.parent != archives_dir.resolve():
        raise ValueError(f"archive is outside references: {archive}")
    archive_text = target.read_text(encoding="utf-8").strip()
    if not archive_text:
        raise ValueError(f"invalid or empty archive for {preset['id']}: {archive}")
    if preset.get("studioStyle"):
        parts = preset["prompt"].splitlines()
        if (preset["kind"] != "style" or len(parts) != 4 or not all(line.strip() for line in parts)
            or not 200 <= len("".join(parts)) <= 250 or parts[0] not in archive_text or parts[3] not in archive_text):
            raise ValueError(f"invalid compressed archive prompt: {archive}")
    return preset
