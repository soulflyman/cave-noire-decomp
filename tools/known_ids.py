"""Single source of truth for "known" terrain/item/monster IDs and dispatcher substates,
derived live from tools/sprite_index.yaml (via sprite_index.py) instead of the hand-duplicated
constants that used to live separately in tile_grid.py, autowalker.py, and gearboy_live.py.

Those three copies had drifted apart - see the project history for specifics (0x18 missing
from tile_grid's terrain set, monster "known" set keyed by type instead of class, C125 state
sets disagreeing on 2/5/12/14 vs 3/4/9/19/21). Deriving everything from sprite_index.yaml at
import time means there is exactly one place to edit when a new ID gets identified.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sprite_index  # noqa: E402

# Class 22 is a documented non-monster: the fog-of-war "glowing eyes" placeholder for a
# hidden monster, not a real species (see sprite_index.yaml's class_names comment). It must
# never be treated as a "known monster" sighting.
FAKE_MONSTER_CLASS = 22


def _is_open(confidence: str) -> bool:
    """Some sprite_index.yaml entries exist as a placeholder for an ID that's genuinely
    still unidentified (e.g. terrain 0x1f/0x23/0x25, confidence "Open"/"Unidentified") -
    having a YAML entry at all is not the same as being identified. Matches
    generate_glossary_stats.py's classify() so the two never disagree on what counts as
    open."""
    c = confidence.lower()
    return c.startswith("open") or c == "unidentified"


def known_terrain_ids() -> set[int]:
    return {k for k, (_, confidence) in sprite_index.terrain_names().items() if not _is_open(confidence)}


def known_item_types() -> set[int]:
    return {k for k, (_, confidence) in sprite_index.item_names().items() if not _is_open(confidence)}


def known_monster_types() -> set[tuple[int, int]]:
    """Keyed by (type, class) - species is determined by class, not type (see
    wiki/Monster-System.md), so a known/unknown check must use both."""
    return {
        k
        for k, (_, confidence) in sprite_index.monster_names().items()
        if k[1] != FAKE_MONSTER_CLASS and not _is_open(confidence)
    }


# Dispatcher substate ($c125) names - merged from the two previously-independent, drifted
# copies in autowalker.py's KNOWN_C125_STATES and gearboy_live.py's C125_NAMES. States that
# had no documented meaning anywhere (3, 4, 9, 19, 21 in the old autowalker.py set) are
# deliberately dropped here, not carried forward - if they recur, they should be flagged as
# discoveries again, not silently treated as "understood."
C125_STATES = {
    0: "transient/idle (clears on next button press)",
    1: "idle",
    2: "item-use popup (use/toss/cancel)",
    5: "item-pickup confirmation popup",
    6: "combat/pickup target select (adjacent, direction+A)",
    7: "wall bump (clears on A/B, not direction)",
    8: "Fire's free-moving targeting cursor",
    10: "Kagi (key) found a Fairy Cage to unlock - waiting for A (confirm) or B (cancel), ignores direction",
    11: "item $0e's free-moving aim cursor - directions move it, A checks a 2x2 area for a target, B cancels",
    12: "execute attack/pickup",
    14: "camp stats screen / animated stat-commit lock - clears on A when reached via a floor-pickup stat item ($06/$0b/$12); clearing condition in the camp-menu context not independently re-verified",
    23: "secret-passage reveal countdown",
}

# $c100 main dispatcher states understood well enough not to flag as discoveries. Unlike
# C125_STATES this isn't documented per-value anywhere outside this range check, so it stays
# a plain range rather than a name dict - see bank_000.asm's $0af8 state table.
KNOWN_C100_STATES = set(range(0, 13))
