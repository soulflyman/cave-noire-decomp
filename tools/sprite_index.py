"""Shared loader for tools/sprite_index.yaml - the canonical ID -> identification data,
consumed by sprite_atlas.py (image generation), gearboy_live.py (live text navigation),
and the glossary-stats GitHub Action (.github/workflows/glossary-stats.yml). Keeping this
in one small module means all three stay in sync automatically instead of drifting.
"""
from pathlib import Path

import yaml

INDEX_PATH = Path(__file__).resolve().parent / "sprite_index.yaml"


def _to_int(key) -> int:
    return key if isinstance(key, int) else int(str(key), 0)


def load_raw(path: Path = INDEX_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def terrain_names(path: Path = INDEX_PATH) -> dict[int, tuple[str, str]]:
    data = load_raw(path).get("terrain", {})
    return {_to_int(k): (v["name"], v["confidence"]) for k, v in data.items()}


def item_names(path: Path = INDEX_PATH) -> dict[int, tuple[str, str]]:
    data = load_raw(path).get("items", {})
    return {_to_int(k): (v["name"], v["confidence"]) for k, v in data.items()}


def monster_names(path: Path = INDEX_PATH) -> dict[tuple[int, int], tuple[str, str]]:
    """Keyed by (type, class) - see sprite_index.yaml's comment on why both exist."""
    data = load_raw(path).get("monsters", {})
    out = {}
    for key, v in data.items():
        type_s, class_s = str(key).split(",")
        out[(_to_int(type_s), _to_int(class_s))] = (v["name"], v["confidence"])
    return out


def class_names(path: Path = INDEX_PATH) -> dict[int, str]:
    """Species lookup by class alone - class, not type, determines species (see
    wiki Monster-System.md)."""
    data = load_raw(path).get("class_names", {})
    return {_to_int(k): v for k, v in data.items()}
