"""Shared "is this ID/state actually new" bookkeeping, extracted from the original
tools/autowalker.py so both the dumb random walker and tools/autowalker_smart.py can reuse
it without duplicating logic. Pure bookkeeping + PyBoy state/screenshot dumping - no
movement policy, no decision-making, lives in the callers instead.

Every discovery gets a PyBoy savestate + a screenshot PNG + a JSON-sidecar log line, and is
recorded in <out_dir>/seen.json so re-running a bot (even days later, even a different RNG
path) only reports genuinely new finds. Callers choose their own out_dir, so the dumb walker
and the smart bot never share or race on the same files.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from known_ids import (  # noqa: E402
    KNOWN_C100_STATES,
    C125_STATES,
    known_item_types,
    known_monster_types,
    known_terrain_ids,
)
from tile_grid import read_viewport_grid  # noqa: E402

SEEN_FILE_NAME = "seen.json"
LOG_FILE_NAME = "discoveries.jsonl"
LIVE_FRAME_NAME = "live.png"

INVENTORY_BASE = 0xC140
INVENTORY_SLOTS = 8

QUEST_TYPE_ADDR = 0xC101
QUEST_LEVEL_ADDR = 0xC102
STATE_C100_ADDR = 0xC100
STATE_C125_ADDR = 0xC125

MONSTER_ARRAY_BASE = 0xC5C0
MONSTER_SLOT_SIZE = 0x10
MONSTER_SLOT_COUNT = 0x24

BONUS_FEATURE_BASE = 0xC271
BONUS_FEATURE_COUNT = 0xC271  # $c271 itself is the "how many rooms qualified" count

KNOWN_C125_STATES = set(C125_STATES.keys())


def write_live_frame(pyboy, out_dir: Path) -> None:
    """Atomically overwrites out_dir/live.png with the current screen. tools/triage.py
    polls this file (via its existing /img/<source>/<filename> route - no new serving code
    needed) to show a near-live view of the emulator without a real video stream - the
    simplest thing that lets a human see the bot is actually moving, not a smooth feed."""
    tmp_path = out_dir / f".{LIVE_FRAME_NAME}.tmp"
    try:
        pyboy.screen.image.save(tmp_path, format="PNG")  # PIL can't infer format from .tmp
        os.replace(tmp_path, out_dir / LIVE_FRAME_NAME)
    except Exception as exc:  # pragma: no cover - never worth crashing a bot run over this
        print(f"  (live frame write failed: {exc})")


def load_seen(out_dir: Path) -> dict:
    path = out_dir / SEEN_FILE_NAME
    if path.is_file():
        with open(path) as f:
            data = json.load(f)
    else:
        data = {}
    for key in ("terrain_ids", "item_types", "c100_states", "c125_states"):
        data[key] = set(data.get(key, []))
    # monster_types is keyed by (type, class) tuples, not plain ints - see known_ids.py's
    # note on why class, not type, determines species. A pre-existing seen.json written by
    # the old type-only scheme has plain ints here; those can't be mapped back to a
    # (type, class) pair, so they're dropped rather than guessed at - worst case a handful of
    # monster sightings get re-flagged once, which is the safe direction to be wrong in.
    raw_monster_types = data.get("monster_types", [])
    data["monster_types"] = {tuple(x) for x in raw_monster_types if isinstance(x, (list, tuple))}
    data["quest_combos"] = {tuple(x) for x in data.get("quest_combos", [])}
    data["bonus_feature_seen"] = data.get("bonus_feature_seen", False)
    return data


def save_seen(out_dir: Path, seen: dict) -> None:
    serializable = {
        "terrain_ids": sorted(seen["terrain_ids"]),
        "item_types": sorted(seen["item_types"]),
        "monster_types": sorted(seen["monster_types"]),
        "c100_states": sorted(seen["c100_states"]),
        "c125_states": sorted(seen["c125_states"]),
        "quest_combos": sorted(seen["quest_combos"]),
        "bonus_feature_seen": seen["bonus_feature_seen"],
    }
    with open(out_dir / SEEN_FILE_NAME, "w") as f:
        json.dump(serializable, f, indent=2)


def log_discovery(out_dir: Path, tick: int, category: str, detail: dict, state_path: Path) -> None:
    entry = {"tick": tick, "category": category, "state_file": state_path.name, **detail}
    with open(out_dir / LOG_FILE_NAME, "a") as f:
        f.write(json.dumps(entry) + "\n")
    print(f"[{tick:>8}] NEW {category}: {detail} -> {state_path.name}")


def dump_state(pyboy, out_dir: Path, category: str, tag: str, counter: list) -> Path:
    """Saves a savestate + a screenshot PNG side by side; returns the savestate path (the
    JSONL log only names the .state file, the .png sits right next to it under the same
    stem)."""
    counter[0] += 1
    stem = f"{category}_{tag}_{counter[0]:04d}"
    state_path = out_dir / f"{stem}.state"
    with open(state_path, "wb") as f:
        pyboy.save_state(f)
    try:
        pyboy.screen.image.save(out_dir / f"{stem}.png")
    except Exception as exc:  # pragma: no cover - screenshot is a nice-to-have, never fatal
        print(f"  (screenshot save failed for {stem}: {exc})")
    return state_path


def check_discoveries(pyboy, seen: dict, out_dir: Path, tick: int, counter: list) -> None:
    memory = pyboy.memory

    room, player_row, player_col, _, _, grid = read_viewport_grid(memory)
    terrain_ids = known_terrain_ids()
    item_types = known_item_types()
    monster_types = known_monster_types()

    for r, row in enumerate(grid):
        for c, cell in enumerate(row):
            if cell.is_item:
                item_type = cell.item_type
                if item_type not in item_types and item_type not in seen["item_types"]:
                    seen["item_types"].add(item_type)
                    path = dump_state(pyboy, out_dir, "item_type", f"{item_type:02x}", counter)
                    log_discovery(
                        out_dir, tick, "item_type", {"item_type": hex(item_type), "room": room, "row": r, "col": c}, path
                    )
            else:
                raw = cell.raw
                if raw not in terrain_ids and raw not in seen["terrain_ids"]:
                    seen["terrain_ids"].add(raw)
                    path = dump_state(pyboy, out_dir, "terrain_id", f"{raw:02x}", counter)
                    log_discovery(
                        out_dir, tick, "terrain_id", {"raw": hex(raw), "room": room, "row": r, "col": c}, path
                    )

    for i in range(INVENTORY_SLOTS):
        item_type = memory[INVENTORY_BASE + i]
        if item_type and item_type not in item_types and item_type not in seen["item_types"]:
            seen["item_types"].add(item_type)
            path = dump_state(pyboy, out_dir, "item_type", f"{item_type:02x}_inv", counter)
            log_discovery(out_dir, tick, "item_type", {"item_type": hex(item_type), "source": "inventory"}, path)

    quest_type = memory[QUEST_TYPE_ADDR]
    quest_level = memory[QUEST_LEVEL_ADDR]
    combo = (quest_type, quest_level)
    if combo not in seen["quest_combos"]:
        seen["quest_combos"].add(combo)
        interesting = quest_type in (3, 4)
        if interesting:
            path = dump_state(pyboy, out_dir, "quest_combo", f"q{quest_type}_l{quest_level}", counter)
            log_discovery(
                out_dir, tick, "quest_combo", {"quest_type": quest_type, "quest_level": quest_level}, path
            )

    for slot in range(MONSTER_SLOT_COUNT):
        base = MONSTER_ARRAY_BASE + slot * MONSTER_SLOT_SIZE
        cls = memory[base]
        if cls == 0:
            continue
        mtype = memory[base + 1]
        key = (mtype, cls)
        if key not in monster_types and key not in seen["monster_types"]:
            seen["monster_types"].add(key)
            path = dump_state(pyboy, out_dir, "monster_type", f"{mtype:02x}_cls{cls}", counter)
            log_discovery(
                out_dir,
                tick,
                "monster_type",
                {"monster_type": hex(mtype), "class": cls, "row": memory[base + 2], "col": memory[base + 3]},
                path,
            )

    c100 = memory[STATE_C100_ADDR]
    if c100 not in KNOWN_C100_STATES and c100 not in seen["c100_states"]:
        seen["c100_states"].add(c100)
        path = dump_state(pyboy, out_dir, "c100_state", str(c100), counter)
        log_discovery(out_dir, tick, "c100_state", {"c100": c100}, path)

    c125 = memory[STATE_C125_ADDR]
    if c125 not in KNOWN_C125_STATES and c125 not in seen["c125_states"]:
        seen["c125_states"].add(c125)
        path = dump_state(pyboy, out_dir, "c125_state", str(c125), counter)
        log_discovery(out_dir, tick, "c125_state", {"c125": c125}, path)

    if not seen["bonus_feature_seen"] and memory[BONUS_FEATURE_COUNT] not in (0, 0xFF):
        seen["bonus_feature_seen"] = True
        path = dump_state(pyboy, out_dir, "bonus_feature", "c271", counter)
        detail = {
            "c271": memory[BONUS_FEATURE_COUNT],
            "c272_c27a": [memory[BONUS_FEATURE_BASE + i] for i in range(1, 10)],
        }
        log_discovery(out_dir, tick, "bonus_feature", detail, path)
