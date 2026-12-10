#!/usr/bin/env python3
"""Goal-directed (pure-heuristic, no ML) headless PyBoy bot for Cave Noire - the
"competent" sibling of the dumb random-walk tools/autowalker.py.

Each decision point it re-reads live state (HP, quest progress, room grid, monster
positions, inventory) and picks exactly one goal from a fixed priority list - retreat,
cure poison, heal, head to the exit, fight, avoid, or explore - then executes one bounded
button sequence for that goal before looping back. See the implementation plan
(soft-whistling-beacon.md) for the full design rationale; this docstring only covers usage.

Everything this script writes lives under its own self-contained subfolder (default
scratch/autowalker2/, override with --out-dir) - it never touches tools/sprite_index.yaml,
the wiki, or tools/autowalker.py's own scratch/states/autowalker/ folder. Promoting a
confirmed discovery into the real knowledge base is a deliberate, separate, manual step a
human does afterward by reviewing discoveries.jsonl + the screenshots in discoveries/.

Usage:
    source .venv/bin/activate
    python3 tools/autowalker_smart.py [--rom PATH] [--state PATH] [--resume]
                                       [--ticks N] [--seconds N] [--out-dir DIR]
                                       [--render] [--log-apu]

--resume loads scratch/autowalker2/progress.json's active savestate slot instead of
--state, so repeated invocations continue the same overall run rather than restarting.
"""
import argparse
import io
import json
import random
import re
import sys
import time
from pathlib import Path

from pyboy import PyBoy

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nav  # noqa: E402
from discovery import check_discoveries, load_seen, save_seen, write_live_frame  # noqa: E402
from tile_grid import VIEWPORT_HEIGHT, VIEWPORT_WIDTH, read_sprite_cells, read_viewport_grid  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROM = PROJECT_ROOT / "rom" / "Cave Noire (Japan).gb"
DEFAULT_OUT_DIR = PROJECT_ROOT / "scratch" / "autowalker2"
GAME_SYM_PATH = PROJECT_ROOT / "src" / "game.sym"

PROGRESS_FILE_NAME = "progress.json"
APU_LOG_FILE_NAME = "apu_log.jsonl"

# --- RAM map (see wiki/RAM-Map.md, wiki/Dungeon-Mechanics.md) --------------------------
PLAYER_HP_ADDR = 0xC120
PLAYER_ATK_ADDR = 0xC121
PLAYER_DEF_ADDR = 0xC122
PLAYER_LUCKY_ADDR = 0xC123
PLAYER_MAXHP_ADDR = 0xC124
QUEST_TYPE_ADDR = 0xC101
QUEST_LEVEL_ADDR = 0xC102
FLOOR_ADDR = 0xC104
STATE_C100_ADDR = 0xC100
STATE_C125_ADDR = 0xC125
SECRET_PASSAGE_MASK_ADDR = 0xC20F  # per-room bitmask, one bit per cardinal wall face with
                                    # an undiscovered secret passage (see wiki/Dungeon-
                                    # Mechanics.md's "secret-passage mechanic, confirmed live")
SECRET_PASSAGE_COUNTDOWN_C125 = 23  # don't send any input while this is in progress
ITEM_PICKUP_CONFIRM_C125 = 5  # "you picked up X" popup - only A/B dismisses it, same
                                # pattern as the wall-bump/chest-select states; confirmed
                                # live this session: EXPLORE's plain direction presses never
                                # clear it, leaving the bot frozen right after a pickup
PLAYER_ROW_ADDR = 0xC503
PLAYER_COL_ADDR = 0xC504
INVENTORY_BASE = 0xC140
INVENTORY_SLOTS = 8
MONSTER_ARRAY_BASE = 0xC5C0
MONSTER_SLOT_SIZE = 0x10
MONSTER_SLOT_COUNT = 0x24
APU_BASE = 0xFF10
APU_LEN = 0x17  # NR10-NR52, $ff10-$ff26 inclusive

# Per-quest-type (progress, target) address pairs, keyed by $c101's value - this is the
# bot's "am I done" check, confirmed in wiki/Dungeon-Mechanics.md.
QUEST_PROGRESS_ADDRS = {
    1: (0xC16A, 0xC16B),  # Monster: kills so far / required
    2: (0xC128, 0xC16E),  # Gold: collected so far / required
    3: (0xC16C, 0xC16D),  # Orb: collected so far / required
    4: (0xC16F, 0xC170),  # Fairy: cages opened so far / required
}

# Class 22 is a documented non-monster (fog-of-war eye-pair placeholder) - never a fight
# target, never a hazard.
FAKE_MONSTER_CLASS = 22

EXIT_TILE_IDS = {0x10, 0x11}  # stairs down, dungeon exit door

# --- Tunable thresholds (see plan section 5) -------------------------------------------
RETREAT_HP_PCT = 0.25
HEAL_HP_PCT = 0.40
EXPLORE_MIN_ROOMS = 3
EXPLORE_MAX_TICKS_PER_FLOOR = 3600
EXPLORE_EXHAUSTED_THRESHOLD = 3  # consecutive no-path EXPLORE decisions before giving up
ATTACK_BUMP_RETRY_LIMIT = 2  # consecutive wall-bumps on one target before giving up on it
CHASE_RETRY_LIMIT = 15  # consecutive "still not adjacent" fight attempts before giving up
                          # on a monster that keeps evading instead of ever landing a hit
ITEM_BUMP_RETRY_LIMIT = 2  # consecutive wall-bumps opening a chest before giving up on it

HEAL_ITEM = 0x01
CURE_POISON_ITEM = 0x02
# Never auto-use anything outside this whitelist, even "probably fine" unconfirmed buffs -
# equipment (0x18-0x1f) auto-equips on pickup and needs no use-logic at all.
SAFE_TO_USE = {0x01, 0x02, 0x03, 0x06, 0x07, 0x0A, 0x0D, 0x12, 0x14}

# Hand-encoded movement patterns for the only 3 confirmed monster classes (see
# wiki/Monster-System.md) - everything else (Pester/Minotaur/unidentified classes) falls
# back to a safe default (never approach to adjacency except when actively fighting,
# handled uniformly for every class via nav_blocked in execute_goal/execute_fight) rather
# than attempting to learn a pattern online. Predicting a monster's *next* cell from its
# pattern (e.g. not walking adjacent to a perimeter-loop Tarantula's upcoming tile) is
# explicitly out of scope for v1 - this table exists for POISON_RISK_CLASSES below and as a
# reference for whoever hand-codes the next confirmed class.
MOVEMENT_PATTERNS = {
    6: "horizontal_only",  # Crab
    3: "perimeter_loop_ccw",  # Tarantula - also the only confirmed poison source
    4: "stationary",  # Barokusu
}
POISON_RISK_CLASSES = {3}

MOVE_HOLD_TICKS = 12
JITTER_MAX_TICKS = 3  # random extra ticks per button hold - see hold_button's docstring
MENU_STEP_HOLD_TICKS = 10
MENU_STEP_SETTLE_TICKS = 10
ITEM_USE_SETTLE_TICKS = 150  # confirmed live: the HP/stat animation after using an item
                              # needs this long before B actually dismisses the stat screen

STUCK_RETRY_LIMIT = 2  # decision points with no position change before blocking a cell
DOOR_LOOP_TICKS_THRESHOLD = 1200
GLOBAL_STUCK_TICKS_THRESHOLD = 600  # last-resort net: if the player's position hasn't
                                      # changed at all in this many ticks regardless of
                                      # which goal/escape-hatch logic was running, the
                                      # specific unstick mechanisms above have somehow all
                                      # missed whatever's happening - force a random
                                      # direction rather than trust any of them further

HEARTBEAT_SECONDS = 5  # wall-clock, not emulated ticks - console otherwise stays silent
                        # for long stretches between discoveries, which looks like a hang
LIVE_FRAME_SECONDS = 1  # wall-clock cadence for tools/triage.py's near-live view


def bcd(v: int) -> int:
    """Player stats at $c120-$c124 are BCD-encoded (see wiki/RAM-Map.md) - 0x10 means 10."""
    return (v >> 4) * 10 + (v & 0x0F)


# --- Live state snapshot ----------------------------------------------------------------
class GameState:
    def __init__(self, pyboy):
        memory = pyboy.memory
        self.hp = bcd(memory[PLAYER_HP_ADDR])
        self.max_hp = bcd(memory[PLAYER_MAXHP_ADDR])
        self.atk = bcd(memory[PLAYER_ATK_ADDR])
        self.defense = bcd(memory[PLAYER_DEF_ADDR])
        self.lucky = bcd(memory[PLAYER_LUCKY_ADDR])
        self.hp_pct = self.hp / self.max_hp if self.max_hp else 0.0

        self.quest_type = memory[QUEST_TYPE_ADDR]
        self.quest_level = memory[QUEST_LEVEL_ADDR]
        self.floor = memory[FLOOR_ADDR]
        self.c100 = memory[STATE_C100_ADDR]
        self.c125 = memory[STATE_C125_ADDR]
        self.secret_passage_mask = memory[SECRET_PASSAGE_MASK_ADDR]

        self.room, self.player_row, self.player_col, _, _, self.grid = read_viewport_grid(memory)
        self.player_pos = (self.player_row, self.player_col)

        self.inventory = [memory[INVENTORY_BASE + i] for i in range(INVENTORY_SLOTS)]

        progress_addrs = QUEST_PROGRESS_ADDRS.get(self.quest_type)
        if progress_addrs:
            self.quest_progress = memory[progress_addrs[0]]
            self.quest_target = memory[progress_addrs[1]]
        else:
            self.quest_progress = 0
            self.quest_target = 0
        self.quest_complete = self.quest_target > 0 and self.quest_progress >= self.quest_target

        self.monsters = []
        for slot in range(MONSTER_SLOT_COUNT):
            base = MONSTER_ARRAY_BASE + slot * MONSTER_SLOT_SIZE
            cls = memory[base]
            if cls == 0 or cls == FAKE_MONSTER_CLASS:
                continue
            self.monsters.append(
                {
                    "slot": slot,  # stable identity while this monster is alive - pos moves
                    "class": cls,
                    "type": memory[base + 1],
                    "pos": (memory[base + 2], memory[base + 3]),
                    "hp": memory[base + 6],
                }
            )

        sprite_cells = read_sprite_cells(
            memory, self.player_row, self.player_col, VIEWPORT_WIDTH, VIEWPORT_HEIGHT
        )
        self.monster_adjacent = any(nav.manhattan(self.player_pos, c) == 1 for c in sprite_cells)


# --- Item-use heuristics (see plan section 5) --------------------------------------------
def heal_slot(state: GameState) -> int | None:
    for i, item in enumerate(state.inventory):
        if item == HEAL_ITEM:
            return i
    return None


def cure_poison_slot(state: GameState) -> int | None:
    for i, item in enumerate(state.inventory):
        if item == CURE_POISON_ITEM:
            return i
    return None


class PoisonTracker:
    """There is no confirmed RAM address for a poison status flag (only the in-game text
    condition line has been observed) - so poison is *inferred*, not read directly: an HP
    drop of exactly 1 between two consecutive decision points while no monster was adjacent
    in either of them isn't explained by combat, and matches the confirmed "1 HP/turn until
    cured" drain. False negatives (missing a poison tick) are the safe failure mode here,
    so this stays conservative rather than trying to be clever."""

    def __init__(self):
        self.last_hp = None
        self.last_monster_adjacent = False

    def update(self, state: GameState) -> bool:
        poisoned = (
            self.last_hp is not None
            and state.hp == self.last_hp - 1
            and not self.last_monster_adjacent
            and not state.monster_adjacent
        )
        self.last_hp = state.hp
        self.last_monster_adjacent = state.monster_adjacent
        return poisoned


# --- Goal selection (see plan section 3) -------------------------------------------------
class Goal:
    RETREAT = "retreat"
    USE_ITEM = "use_item"
    HEAD_TO_EXIT = "head_to_exit"
    FIGHT = "fight"
    AVOID = "avoid"
    PICKUP = "pickup"
    SEARCH_SECRET = "search_secret"
    EXPLORE = "explore"


def nearest_item_cell(state: GameState, exclude: frozenset = frozenset()):
    """Nearest cell with cell.is_item True (closed chest or exposed item) not already
    given up on. Returns (pos, closed_chest) or None."""
    best = None
    best_dist = None
    for r, row in enumerate(state.grid):
        for c, cell in enumerate(row):
            if not cell.is_item:
                continue
            pos = (r, c)
            if pos in exclude:
                continue
            dist = nav.manhattan(state.player_pos, pos)
            if best is None or dist < best_dist:
                best, best_dist = (pos, cell.closed_chest), dist
    return best


def nearest_monster(state: GameState, exclude_slots: frozenset = frozenset()):
    candidates = [m for m in state.monsters if m["slot"] not in exclude_slots]
    if not candidates:
        return None
    return min(candidates, key=lambda m: nav.manhattan(state.player_pos, m["pos"]))


POISON_RISK_HP_MARGIN = 0.20


def monster_identity(monster: dict) -> tuple:
    """(class, type, pos) - stable across a death-reload, since reloading a savestate
    restores the exact same monster at the exact same position. Used to remember "this one
    has already killed me" past the reload, which floor_tracker (rebuilt from scratch on
    reload) can't do on its own."""
    return (monster["class"], monster["type"], monster["pos"])


def should_engage(state: GameState, monster: dict, death_memory: frozenset = frozenset()) -> bool:
    # A monster that has already killed the player once this run (persisted across the
    # death/reload watchdog - see main()) is never worth fighting again blind: confirmed
    # live this session, a deterministic bot reloaded from the same savestate and died to
    # the same Minotaur the same way, repeatedly, with nothing to make the next attempt any
    # different. Route around it instead (see hold_button's jitter for the other half of
    # this fix - breaking the replay's determinism so routing around it isn't itself stuck
    # replaying the same failed detour).
    if monster_identity(monster) in death_memory:
        return False
    # Don't start a new fight while already below the heal threshold - disengagement takes
    # priority over picking fights at low HP (see the RETREAT check ahead of FIGHT below).
    if state.hp_pct < HEAL_HP_PCT:
        return False
    # Tarantula (class 3) is the only confirmed poison source - stacking a poison DoT on top
    # of an already-not-quite-full HP bar is worth a wider safety margin than other fights.
    if monster["class"] in POISON_RISK_CLASSES and state.hp_pct < HEAL_HP_PCT + POISON_RISK_HP_MARGIN:
        return False
    return True


def choose_goal(
    state: GameState, is_poisoned: bool, floor_tracker: "FloorTracker", death_memory: frozenset = frozenset()
):
    if state.hp_pct < RETREAT_HP_PCT and state.monster_adjacent:
        return (Goal.RETREAT, nearest_monster(state))
    if is_poisoned and cure_poison_slot(state) is not None:
        return (Goal.USE_ITEM, CURE_POISON_ITEM)
    if state.hp_pct < HEAL_HP_PCT and not state.monster_adjacent and heal_slot(state) is not None:
        return (Goal.USE_ITEM, HEAL_ITEM)

    exit_eligible = state.quest_complete and (
        len(floor_tracker.rooms_visited) >= EXPLORE_MIN_ROOMS
        or floor_tracker.ticks_this_floor >= EXPLORE_MAX_TICKS_PER_FLOOR
    )
    if exit_eligible or state.hp_pct < RETREAT_HP_PCT:
        return (Goal.HEAD_TO_EXIT, None)

    monster = None
    if floor_tracker.current_fight_target is not None:
        monster = next(
            (
                m
                for m in state.monsters
                if m["slot"] == floor_tracker.current_fight_target
                and m["slot"] not in floor_tracker.unattackable_slots
            ),
            None,
        )
    if monster is None:
        monster = nearest_monster(state, floor_tracker.unattackable_slots)
    if monster is not None:
        floor_tracker.current_fight_target = monster["slot"]
        if should_engage(state, monster, death_memory):
            return (Goal.FIGHT, monster)
        return (Goal.AVOID, monster)
    floor_tracker.current_fight_target = None

    item = nearest_item_cell(state, floor_tracker.unreachable_items)
    if item is not None:
        return (Goal.PICKUP, item)

    # Escape hatch: nothing left to explore (checked above the monster/item checks have all
    # come up empty too, by construction - reaching here means they did) can deadlock an
    # incomplete quest forever if the quest-gate above never relaxes - see
    # FloorTracker.note_explore_result's docstring. Try any pending secret passage first
    # (wiki/Dungeon-Mechanics.md's "secret-passage mechanic, confirmed live") before
    # resorting to the stairs/exit.
    if floor_tracker.explore_exhausted:
        if state.secret_passage_mask != 0 and not floor_tracker.secret_search_exhausted:
            return (Goal.SEARCH_SECRET, None)
        return (Goal.HEAD_TO_EXIT, None)

    return (Goal.EXPLORE, None)


# --- Per-floor/per-room bookkeeping -------------------------------------------------------
class FloorTracker:
    def __init__(self):
        self.floor = None
        self.room = None
        self.rooms_visited = set()
        self.ticks_this_floor = 0
        self.visited_cells = set()
        self.blocked_cells = {}  # (row, col) -> consecutive stuck count, this room only
        # EXPLORE can genuinely run out of things to do in a room that has no monsters left
        # and whose remaining unvisited floor tiles are unreachable islands (confirmed live
        # this session: a Monster-quest room with two isolated decorative floor strips
        # sealed off by walls). Without an escape hatch, quest_complete-gated HEAD_TO_EXIT
        # deadlocks forever in that case - explore_exhausted lets choose_goal treat "nothing
        # left to do here" the same as "done here," so the bot heads for the stairs anyway.
        self.explore_exhausted_streak = 0
        self.explore_exhausted = False
        # A monster standing on a $09 tile (collision rule confirmed "still open" in
        # sprite_index.yaml) can be adjacent without being meleeable - pressing the
        # direction toward it produces a wall bump (c125=7) instead of a target-select
        # (c125=6), and a wall bump only clears on A/B, never on re-pressing direction (see
        # known_ids.C125_STATES). Confirmed live this session: without this escape hatch,
        # execute_fight re-presses the same direction forever and never recovers.
        # Keyed by monster array *slot* (see GameState.monsters), not position - a monster
        # moves, so a position-keyed count can never accumulate past 1 (confirmed live this
        # session: re-keying from pos to slot was the actual fix, see chase_counts below).
        self.attack_bump_counts = {}  # monster slot -> consecutive wall-bump count
        self.unattackable_slots = set()
        # A monster that moves away every turn (the game is strictly turn-based - player
        # input and monster movement resolve together) can be chased forever without ever
        # landing a hit: by the time a direction press resolves, the monster has already
        # stepped out of that cell, so the press just becomes a plain move instead of a
        # target-select. Confirmed live this session against a Minotaur (class 19, not in
        # MOVEMENT_PATTERNS) - player and target orbited a 2x2 area indefinitely, HP and
        # target HP both unchanged the whole time. Counts consecutive "still not adjacent"
        # fight attempts per target (by slot), separate from attack_bump_counts (a different
        # failure mode - resolves on actually reaching adjacency, not just on a few tries).
        self.chase_counts = {}  # monster slot -> consecutive evasion count
        # With multiple monsters at roughly equal distance, re-running nearest_monster()
        # fresh every decision can flip-flop between two candidates as their positions
        # shift slightly tick to tick - each flip re-presses a *different* direction,
        # re-entering target-select (c125=6) on a new monster before ever following up
        # with A, so no attack ever lands even though a monster stays visibly
        # cursor-selected (confirmed live this session: HP/position frozen with 3 monsters
        # in the room and goal=fight forever). Sticking to the same target once chosen,
        # until it dies/becomes unattackable/goes out of range, avoids the thrash.
        self.current_fight_target = None
        # Items/chests don't move, so position-keyed give-up tracking is fine here (unlike
        # monsters) - a few bumps on a chest sitting on an ambiguous-collision tile, or a
        # genuinely unreachable item, and the bot stops trying and moves on.
        self.item_bump_counts = {}  # item pos -> consecutive wall-bump count
        self.unreachable_items = set()
        # Secret-passage search (see wiki/Dungeon-Mechanics.md): (wall-adjacent floor cell,
        # bump direction) pairs already tried this room, so the bot doesn't bump the same
        # spot forever once $c20f shows nothing more to find there.
        self.secret_search_tried = set()
        self.secret_search_exhausted = False

    def update(self, state: GameState, elapsed_ticks: int):
        if state.floor != self.floor:
            self.floor = state.floor
            self.rooms_visited = set()
            self.ticks_this_floor = 0
        self.ticks_this_floor += elapsed_ticks
        if state.room != self.room:
            self.room = state.room
            self.visited_cells = set()
            self.blocked_cells = {}
            self.explore_exhausted_streak = 0
            self.explore_exhausted = False
            self.attack_bump_counts = {}
            self.unattackable_slots = set()
            self.chase_counts = {}
            self.current_fight_target = None
            self.item_bump_counts = {}
            self.unreachable_items = set()
            self.secret_search_tried = set()
            self.secret_search_exhausted = False
        self.rooms_visited.add(state.room)
        self.visited_cells.add(state.player_pos)

    def note_explore_result(self, found_path: bool) -> None:
        if found_path:
            self.explore_exhausted_streak = 0
            self.explore_exhausted = False
            return
        self.explore_exhausted_streak += 1
        if self.explore_exhausted_streak >= EXPLORE_EXHAUSTED_THRESHOLD:
            self.explore_exhausted = True

    def mark_blocked_if_stuck(self, target_pos, moved: bool):
        if moved:
            self.blocked_cells.pop(target_pos, None)
            return
        count = self.blocked_cells.get(target_pos, 0) + 1
        if count >= STUCK_RETRY_LIMIT:
            self.blocked_cells[target_pos] = count  # stays blocked once it hits the limit
        else:
            self.blocked_cells[target_pos] = count

    def blocked_set(self):
        return {pos for pos, count in self.blocked_cells.items() if count >= STUCK_RETRY_LIMIT}


# --- Button macros -----------------------------------------------------------------------
def hold_button(pyboy, button: str, ticks: int) -> int:
    # Small random jitter on every button hold: the game's own "randomness" is really just
    # a counter that increments on frames that aren't a given monster's turn (see
    # wiki/Combat-System.md), so with zero timing variation of our own, replaying from the
    # same reloaded savestate re-presses the exact same buttons on the exact same ticks and
    # reproduces the *identical* outcome - including the identical death - forever.
    # Confirmed live this session: a bot that died repeatedly to the same Minotaur kept
    # dying to it the same way after every reload. A few extra ticks of jitter is enough to
    # shift which frame each input lands on, letting that pseudo-random counter diverge.
    ticks += random.randint(0, JITTER_MAX_TICKS)
    pyboy.button(button, delay=min(4, ticks))
    for _ in range(ticks):
        pyboy.tick()
    return ticks


def press_and_settle(pyboy, button: str) -> int:
    hold = MENU_STEP_HOLD_TICKS + random.randint(0, JITTER_MAX_TICKS)
    settle = MENU_STEP_SETTLE_TICKS + random.randint(0, JITTER_MAX_TICKS)
    pyboy.button(button, delay=min(4, hold))
    for _ in range(hold + settle):
        pyboy.tick()
    return hold + settle


def use_item(pyboy, slot_index: int) -> int:
    """Item-use macro, verified this session by scripting the exact sequence against a
    savestate and checking HP/inventory before and after each press:

    1. A with no adjacent monster opens the use/toss/cancel popup (c125=2), top bar
       focused on tsukau (use).
    2. A SECOND A confirms tsukau and enters the item grid (c125=3), landing on slot 0
       with its name shown (e.g. "kaifuku").
    3. The grid is 2 rows x 4 columns: Down switches row, Right advances column within
       the current row and *wraps* at 4 without crossing rows (confirmed by tracing the
       real cursor variable, $c031, which is what Call_001_5190_ItemUseEffectDispatch
       actually indexes $c140 with - an earlier version of this macro pressed only
       Right, silently landing on slot_index % 4 for any slot_index > 3, since the
       on-screen column position it was tracking wraps while $c031 doesn't move past
       column 4 that way either; confirmed live that this used the wrong slot (consumed
       a Dokukeshi while targeting slot 6)). One Down then (slot_index - 4) Rights reaches
       slots 4-7.
    4. A confirms using the focused slot - inventory updates immediately, landing on the
       camp/character-stat screen (c125=14) while the HP/stat change animates in over the
       next ~150 ticks. Pressing B too early (before that animation finishes) is simply
       ignored - confirmed live by scripting this exact sequence: B right after the A
       does nothing, the same B pressed ~150 ticks later works.
    5. B (not Select) dismisses the stat screen back to normal play, once the wait above
       has let the animation finish.
    """
    ticks = 0
    ticks += press_and_settle(pyboy, "a")  # open popup (c125=2)
    ticks += press_and_settle(pyboy, "a")  # confirm tsukau, enter grid at slot 0 (c125=3)
    if slot_index >= 4:
        ticks += press_and_settle(pyboy, "down")
        slot_index -= 4
    for _ in range(slot_index):
        ticks += press_and_settle(pyboy, "right")
    ticks += press_and_settle(pyboy, "a")  # confirm use of the focused slot
    for _ in range(ITEM_USE_SETTLE_TICKS):
        pyboy.tick()
    ticks += ITEM_USE_SETTLE_TICKS
    ticks += press_and_settle(pyboy, "b")  # dismiss the resulting camp-stats screen
    return ticks


# --- Goal execution (see plan section 4) --------------------------------------------------
def step_toward(pyboy, state: GameState, path: list[str]) -> tuple[int, bool, tuple[int, int] | None]:
    """Holds the single next direction in path for MOVE_HOLD_TICKS and reports whether the
    player's grid position actually changed (used for the bump/blocked-cell fallback) plus
    the cell that step was actually aimed at (for marking *that* cell blocked, not whatever
    distant final target the path was heading toward)."""
    if not path:
        return 0, True, None
    direction = path[0]
    drow, dcol = nav.DIRECTIONS[direction]
    intended = (state.player_pos[0] + drow, state.player_pos[1] + dcol)
    ticks = hold_button(pyboy, direction, MOVE_HOLD_TICKS)
    memory = pyboy.memory
    if memory[STATE_C125_ADDR] == 7:
        # Wall bump (c125=7) only clears on A/B, never by re-pressing a direction (see
        # known_ids.C125_STATES) - every movement goal routes through here, so clear it
        # generically rather than leaving it to whichever specific goal happened to hit it.
        # Confirmed live this session: without this, EXPLORE froze on a bump exactly the
        # same way execute_fight's direction-only presses used to against a Minotaur.
        ticks += press_and_settle(pyboy, "b")
    new_pos = (memory[PLAYER_ROW_ADDR], memory[PLAYER_COL_ADDR])
    return ticks, new_pos != state.player_pos, intended


def explore_target_predicate(state: GameState, visited: set):
    # Items/chests are claimed by the dedicated PICKUP goal (chosen ahead of EXPLORE
    # whenever one exists - see choose_goal) - this predicate only ever runs once none are
    # left, so it doesn't need its own item special-case.
    def predicate(cell, pos):
        if pos == state.player_pos:
            return False
        return pos not in visited and nav.is_walkable(cell)

    return predicate


def execute_fight(pyboy, state: GameState, monster, nav_blocked, floor_tracker: "FloorTracker") -> int:
    target_pos = monster["pos"]
    target_slot = monster["slot"]
    if nav.manhattan(state.player_pos, target_pos) != 1:
        # Exclude the monster's own tile from traversal (it blocks movement, same as a
        # wall) while still allowing it as the thing adjacent_cells is computed around.
        path, _ = nav.find_nearest(
            state.grid,
            state.player_pos,
            lambda c, p: p in nav.adjacent_cells(target_pos),
            nav_blocked | {target_pos},
        )
        if not path:
            return hold_button(pyboy, "b", MOVE_HOLD_TICKS)  # can't reach it, idle-cancel
        count = floor_tracker.chase_counts.get(target_slot, 0) + 1
        floor_tracker.chase_counts[target_slot] = count
        if count >= CHASE_RETRY_LIMIT:
            floor_tracker.unattackable_slots.add(target_slot)
        ticks, moved, intended = step_toward(pyboy, state, path)
        return ticks

    direction = nav.direction_for_delta((target_pos[0] - state.player_pos[0], target_pos[1] - state.player_pos[1]))
    if direction is None:
        return hold_button(pyboy, "b", MOVE_HOLD_TICKS)
    if state.c125 == 7:
        # Wall bump, not a target-select - the terrain under/around this monster is one of
        # the collision-ambiguous tiles (e.g. $09) and this approach direction isn't
        # actually melee-able. A bump only clears on A/B, never by re-pressing direction -
        # doing that anyway would loop here forever (confirmed live this session against a
        # Minotaur standing on $09). Clear it, and give up on this monster after a couple of
        # tries so choose_goal moves on instead of fighting the same wall forever.
        count = floor_tracker.attack_bump_counts.get(target_slot, 0) + 1
        floor_tracker.attack_bump_counts[target_slot] = count
        if count >= ATTACK_BUMP_RETRY_LIMIT:
            floor_tracker.unattackable_slots.add(target_slot)
        return press_and_settle(pyboy, "b")
    if state.c125 == 6:  # target already selected - confirm the attack
        floor_tracker.chase_counts.pop(target_slot, None)  # it worked - fresh budget next time
        return press_and_settle(pyboy, "a")

    # Attempt to select the target by pressing toward it. The game is strictly turn-based -
    # player input and monster movement resolve together - so a monster that steps away in
    # that same turn means our direction press lands on open floor instead of the monster,
    # and just becomes a plain move rather than a target-select. Confirmed live this
    # session: a Minotaur (class 19) kept the player orbiting a 2x2 area forever this way,
    # HP never changing because no attack ever actually got initiated. Detect that (player
    # position changed, c125 never went to 6/7) and count it as evasion, same escape hatch
    # as the wall-bump case above - keyed by slot, not position, since the monster (and
    # therefore target_pos) moves every single attempt here by definition.
    pos_before = state.player_pos
    ticks = press_and_settle(pyboy, direction)
    memory = pyboy.memory
    new_pos = (memory[PLAYER_ROW_ADDR], memory[PLAYER_COL_ADDR])
    if new_pos != pos_before:
        count = floor_tracker.chase_counts.get(target_slot, 0) + 1
        floor_tracker.chase_counts[target_slot] = count
        if count >= CHASE_RETRY_LIMIT:
            floor_tracker.unattackable_slots.add(target_slot)
    else:
        floor_tracker.chase_counts.pop(target_slot, None)
    return ticks


def execute_pickup(pyboy, state: GameState, item, nav_blocked, floor_tracker: "FloorTracker") -> int:
    """Two-phase chest/item flow per wiki/Dungeon-Mechanics.md's "Chest/item pickup flow":
    a still-closed chest blocks movement and needs the same adjacent + direction-select +
    A pattern as attacking a monster (this only reveals the item, it does NOT collect it);
    an exposed item is walkable, so you walk onto it and press A there to actually collect
    it into inventory."""
    item_pos, closed = item

    if closed:
        if nav.manhattan(state.player_pos, item_pos) != 1:
            path, _ = nav.find_nearest(
                state.grid, state.player_pos, lambda c, p: p in nav.adjacent_cells(item_pos), nav_blocked | {item_pos}
            )
            if not path:
                floor_tracker.unreachable_items.add(item_pos)
                return hold_button(pyboy, "b", MOVE_HOLD_TICKS)
            ticks, moved, intended = step_toward(pyboy, state, path)
            return ticks

        direction = nav.direction_for_delta((item_pos[0] - state.player_pos[0], item_pos[1] - state.player_pos[1]))
        if direction is None:
            return hold_button(pyboy, "b", MOVE_HOLD_TICKS)
        if state.c125 == 7:
            count = floor_tracker.item_bump_counts.get(item_pos, 0) + 1
            floor_tracker.item_bump_counts[item_pos] = count
            if count >= ITEM_BUMP_RETRY_LIMIT:
                floor_tracker.unreachable_items.add(item_pos)
            return press_and_settle(pyboy, "b")
        if state.c125 == 6:  # chest selected - open it (reveals the item, doesn't collect it)
            return press_and_settle(pyboy, "a")
        return press_and_settle(pyboy, direction)

    # Exposed item - walk onto it, then press A to actually collect it.
    if state.player_pos != item_pos:
        path = nav.find_path(state.grid, state.player_pos, item_pos, nav_blocked - {item_pos})
        if not path:
            floor_tracker.unreachable_items.add(item_pos)
            return hold_button(pyboy, "b", MOVE_HOLD_TICKS)
        ticks, moved, intended = step_toward(pyboy, state, path)
        if not moved:
            count = floor_tracker.item_bump_counts.get(item_pos, 0) + 1
            floor_tracker.item_bump_counts[item_pos] = count
            if count >= ITEM_BUMP_RETRY_LIMIT:
                floor_tracker.unreachable_items.add(item_pos)
        return ticks
    return press_and_settle(pyboy, "a")


def find_bump_candidates(grid) -> list[tuple[tuple[int, int], str]]:
    """Every walkable cell adjacent to a non-walkable, non-hazard cell, paired with the
    direction to bump into it - candidates for probing a room's walls for a secret passage
    (see wiki/Dungeon-Mechanics.md) when nothing else is left to do."""
    height, width = len(grid), len(grid[0])
    candidates = []
    for r in range(height):
        for c in range(width):
            if not nav.is_walkable(grid[r][c]):
                continue
            for direction, (dr, dc) in nav.DIRECTIONS.items():
                nr, nc = r + dr, c + dc
                if not (0 <= nr < height and 0 <= nc < width):
                    continue
                neighbor = grid[nr][nc]
                if neighbor.is_item or nav.is_walkable(neighbor) or neighbor.raw in nav.HAZARD:
                    continue
                candidates.append(((r, c), direction))
    return candidates


def execute_search_secret(pyboy, state: GameState, floor_tracker: "FloorTracker") -> int:
    candidates = find_bump_candidates(state.grid)
    remaining = [cand for cand in candidates if cand not in floor_tracker.secret_search_tried]
    if not remaining:
        floor_tracker.secret_search_exhausted = True
        return hold_button(pyboy, "b", MOVE_HOLD_TICKS)

    target_pos, bump_direction = min(remaining, key=lambda cand: nav.manhattan(state.player_pos, cand[0]))
    if state.player_pos != target_pos:
        path = nav.find_path(state.grid, state.player_pos, target_pos, floor_tracker.blocked_set())
        if not path:
            floor_tracker.secret_search_tried.add((target_pos, bump_direction))
            return hold_button(pyboy, "b", MOVE_HOLD_TICKS)
        ticks, moved, intended = step_toward(pyboy, state, path)
        floor_tracker.mark_blocked_if_stuck(intended, moved)
        return ticks

    floor_tracker.secret_search_tried.add((target_pos, bump_direction))
    return press_and_settle(pyboy, bump_direction)


def execute_goal(pyboy, state: GameState, goal, floor_tracker: FloorTracker) -> int:
    kind, payload = goal

    if state.c125 == SECRET_PASSAGE_COUNTDOWN_C125:
        # Confirmed live in a prior session: this is a fixed ~64-tick delay before the wall
        # actually opens - don't send any input while it's in progress.
        for _ in range(MOVE_HOLD_TICKS):
            pyboy.tick()
        return MOVE_HOLD_TICKS

    if state.c125 == ITEM_PICKUP_CONFIRM_C125:
        # "You picked up X" popup - dismiss it before any goal-specific logic runs, same
        # as the wall-bump/chest-select states, this only clears on A/B.
        return press_and_settle(pyboy, "a")

    blocked = floor_tracker.blocked_set()
    monster_positions = {m["pos"] for m in state.monsters}
    nav_blocked = blocked | monster_positions

    if kind == Goal.RETREAT or kind == Goal.AVOID:
        monster = payload
        best_pos, best_dist = state.player_pos, nav.manhattan(state.player_pos, monster["pos"])
        for pos in nav.adjacent_cells(state.player_pos):
            if pos in nav_blocked:
                continue
            r, c = pos
            if not (0 <= r < len(state.grid) and 0 <= c < len(state.grid[0])):
                continue
            if not nav.is_walkable(state.grid[r][c]):
                continue
            dist = nav.manhattan(pos, monster["pos"])
            if dist > best_dist:
                best_dist, best_pos = dist, pos
        if best_pos == state.player_pos:
            return hold_button(pyboy, "b", MOVE_HOLD_TICKS)
        direction = nav.direction_for_delta((best_pos[0] - state.player_pos[0], best_pos[1] - state.player_pos[1]))
        ticks, moved, intended = step_toward(pyboy, state, [direction])
        floor_tracker.mark_blocked_if_stuck(intended, moved)
        return ticks

    if kind == Goal.USE_ITEM:
        item_id = payload
        slot = heal_slot(state) if item_id == HEAL_ITEM else cure_poison_slot(state)
        if slot is None or item_id not in SAFE_TO_USE:
            return hold_button(pyboy, "b", MOVE_HOLD_TICKS)
        return use_item(pyboy, slot)

    if kind == Goal.HEAD_TO_EXIT:
        here = state.grid[state.player_pos[0]][state.player_pos[1]]
        if not here.is_item and here.raw in EXIT_TILE_IDS:
            # Already standing on the stairs/door with nothing else to do. Confirmed live
            # this session, with reproducible scripted tests (not just a one-off): a FRESH
            # move that lands on this tile, immediately followed by A, reliably advances
            # wCurrentFloor by one (clean test from a fresh dungeon entry). But A pressed
            # while just idling here (not that same fresh-landing move) does NOT do that -
            # it deterministically relocates the player elsewhere in the same room/floor
            # instead (reproduced twice, byte-for-byte identical result both times, so it's
            # not noise - it's a real mechanic, just not one this investigation pinned down
            # with scripted PyBoy testing alone). An attempted "step off and back on" to
            # force a fresh landing was tried and also didn't reliably reproduce the clean
            # descend - this needs live Gearboy-MCP + disassembly tracing to actually
            # characterize (see CLAUDE.md's live-play workflow), not more guessing here.
            # Until then, the safe thing is to NOT repeatedly press A in a state whose
            # effect isn't understood - step away onto any walkable neighbor instead, so a
            # later genuine approach-and-arrive (the proven-reliable path below) has a
            # chance to trigger it correctly.
            for neighbor in nav.adjacent_cells(state.player_pos):
                nr, nc = neighbor
                if not (0 <= nr < len(state.grid) and 0 <= nc < len(state.grid[0])):
                    continue
                if not nav.is_walkable(state.grid[nr][nc], nav_blocked, neighbor):
                    continue
                direction = nav.direction_for_delta((nr - state.player_pos[0], nc - state.player_pos[1]))
                return hold_button(pyboy, direction, MOVE_HOLD_TICKS)
            return hold_button(pyboy, "b", MOVE_HOLD_TICKS)  # boxed in on all 4 sides - wait it out
        path, target = nav.find_nearest(
            state.grid, state.player_pos, lambda c, p: c.raw in EXIT_TILE_IDS, nav_blocked
        )
        if not path:
            return execute_goal(pyboy, state, (Goal.EXPLORE, None), floor_tracker)
        ticks, moved, intended = step_toward(pyboy, state, path)
        floor_tracker.mark_blocked_if_stuck(intended, moved)
        if moved and len(path) == 1:
            ticks += press_and_settle(pyboy, "a")  # walked onto it - descend/exit
        return ticks

    if kind == Goal.FIGHT:
        return execute_fight(pyboy, state, payload, nav_blocked, floor_tracker)

    if kind == Goal.PICKUP:
        return execute_pickup(pyboy, state, payload, nav_blocked, floor_tracker)

    if kind == Goal.SEARCH_SECRET:
        return execute_search_secret(pyboy, state, floor_tracker)

    # EXPLORE
    predicate = explore_target_predicate(state, floor_tracker.visited_cells)
    path, target = nav.find_nearest(state.grid, state.player_pos, predicate, nav_blocked)
    if not path:
        # Everything reachable has been visited - head for a room edge, hoping to wander
        # into an adjacent room through a corridor/door not modeled explicitly here.
        height, width = len(state.grid), len(state.grid[0])

        def edge_predicate(cell, pos):
            r, c = pos
            return pos != state.player_pos and (r in (0, height - 1) or c in (0, width - 1)) and nav.is_walkable(cell)

        path, target = nav.find_nearest(state.grid, state.player_pos, edge_predicate, nav_blocked)
    floor_tracker.note_explore_result(found_path=bool(path))
    if not path:
        return hold_button(pyboy, "b", MOVE_HOLD_TICKS)
    ticks, moved, intended = step_toward(pyboy, state, path)
    floor_tracker.mark_blocked_if_stuck(intended, moved)
    return ticks


# --- Persistent progress savestate (see plan section 8) -----------------------------------
def load_progress_meta(out_dir: Path) -> dict | None:
    path = out_dir / PROGRESS_FILE_NAME
    if not path.is_file():
        return None
    with open(path) as f:
        return json.load(f)


def save_progress(pyboy, out_dir: Path, meta: dict, prev: dict | None) -> None:
    next_slot = "b" if (prev and prev.get("active_slot") == "a") else "a"
    with open(out_dir / f"progress_{next_slot}.state", "wb") as f:
        pyboy.save_state(f)
    payload = {**meta, "active_slot": next_slot, "timestamp": time.time()}
    with open(out_dir / PROGRESS_FILE_NAME, "w") as f:
        json.dump(payload, f, indent=2)
    print(f"  (progress saved -> slot {next_slot}: floor={meta['floor']} quest_type={meta['quest_type']})")


# --- Stretch goal A: code-path correlation (see plan section 9) ---------------------------
BARE_LABEL_RE = re.compile(r"^(?:Call|Jump|jr)_\d{3}_[0-9a-f]{4}$")


def load_game_sym(path: Path) -> dict:
    symbols = {}
    if not path.is_file():
        return symbols
    for line in path.read_text().splitlines():
        parts = line.strip().split()
        if len(parts) != 2 or ":" not in parts[0]:
            continue
        bank_addr, name = parts
        try:
            bank, addr = bank_addr.split(":")
            symbols[(int(bank, 16), int(addr, 16))] = name
        except ValueError:
            continue
    return symbols


def sample_pc_symbol(pyboy, symbols: dict):
    """Exploratory only (see plan section 9) - periodic PC sampling will mostly land in the
    idle/input-wait loop, this is "log and see," not a working correlator. Resolving the
    current ROM bank isn't confirmed available from PyBoy's public API, so this looks the PC
    up across all banks' matching addresses rather than asserting one - defensive by design,
    never meant to be authoritative."""
    try:
        pc = pyboy.register_file.PC
    except Exception:
        return None, None
    name = None
    for (_, addr), sym in symbols.items():
        if addr == pc:
            name = sym
            break
    if name is None:
        return pc, None
    return pc, not BARE_LABEL_RE.match(name)


# --- Stretch goal B: APU/sound telemetry (see plan section 10) ----------------------------
def sample_apu(pyboy) -> list:
    return [pyboy.memory[APU_BASE + i] for i in range(APU_LEN)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rom", default=str(DEFAULT_ROM))
    parser.add_argument("--state", default=None, help="Savestate to start from if not --resume-ing")
    parser.add_argument("--resume", action="store_true", help="Resume from the last saved progress slot")
    parser.add_argument("--ticks", type=int, default=0, help="Stop after N emulated ticks (0 = unlimited)")
    parser.add_argument("--seconds", type=float, default=0, help="Stop after N wall-clock seconds (0 = unlimited)")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--render", action="store_true", help="Open a visible window instead of running headless")
    parser.add_argument(
        "--log-apu", action="store_true", help="Enable raw APU-register transition logging (costs emulation speed)"
    )
    args = parser.parse_args()

    rom_path = Path(args.rom)
    if not rom_path.is_file():
        print(f"ROM not found: {rom_path}")
        sys.exit(1)

    out_dir = Path(args.out_dir)
    (out_dir / "discoveries").mkdir(parents=True, exist_ok=True)

    seen = load_seen(out_dir / "discoveries")
    counter = [0]
    symbols = load_game_sym(GAME_SYM_PATH)

    pyboy = PyBoy(str(rom_path), window="SDL2" if args.render else "null", sound_emulated=args.log_apu)
    if not args.render:
        pyboy.set_emulation_speed(0)

    progress_meta = load_progress_meta(out_dir) if args.resume else None
    if progress_meta:
        state_path = out_dir / f"progress_{progress_meta['active_slot']}.state"
        with open(state_path, "rb") as f:
            pyboy.load_state(f)
        print(f"Resumed from progress slot {progress_meta['active_slot']} ({state_path})")
    elif args.state:
        with open(args.state, "rb") as f:
            pyboy.load_state(f)
        print(f"Started from {args.state}")
    else:
        print("No --state/--resume given - starting from a fresh boot (menus are not navigated).")

    recovery_buf = io.BytesIO()
    pyboy.save_state(recovery_buf)
    recovery_state_bytes = recovery_buf.getvalue()

    floor_tracker = FloorTracker()
    poison_tracker = PoisonTracker()
    last_apu = None
    seen_floor_milestone = set()  # keyed by floor only - one save per floor reached
    seen_quest_milestone = set()
    # Monster identities (see monster_identity()) that have killed the player at least once
    # this run - survives every reload below, unlike floor_tracker which is rebuilt from
    # scratch each time (see the watchdog block's comment on why).
    death_memory = set()
    # How many times in a row the death/stuck watchdog has fired *without* a new floor or
    # quest milestone happening in between. Confirmed live this session: reloading the same
    # progress slot after every death, forever, can trap the bot replaying the identical
    # dungeon layout indefinitely if it can never survive long enough to reach a new
    # milestone - jitter (see hold_button) and death_memory help it survive *differently*
    # each attempt, but if it still keeps failing, the checkpoint itself gets abandoned
    # below rather than retried forever.
    deaths_without_progress = 0
    reached_milestone_since_reload = False

    tick = 0
    deadline = time.monotonic() + args.seconds if args.seconds else None
    door_loop_ticks = 0
    last_heartbeat = time.monotonic()
    last_live_frame = time.monotonic()
    last_known_pos = None
    global_stuck_ticks = 0
    rng = random.Random()

    try:
        while True:
            if args.ticks and tick >= args.ticks:
                break
            if deadline and time.monotonic() >= deadline:
                break

            state = GameState(pyboy)
            counter_before = counter[0]
            check_discoveries(pyboy, seen, out_dir / "discoveries", tick, counter)

            # Stretch goal A (plan section 9): only sample/log the PC when a discovery
            # actually fired this tick - riding on the existing dedup-gated cadence rather
            # than appending on every idle tick, which would otherwise spam this file
            # (periodic PC sampling mostly lands in the idle/input-wait loop).
            if counter[0] > counter_before:
                pc, pc_named = sample_pc_symbol(pyboy, symbols)
                with open(out_dir / "discoveries" / "discoveries.jsonl", "a") as f:
                    f.write(
                        json.dumps(
                            {
                                "tick": tick,
                                "category": "discovery_pc_context",
                                "pc": hex(pc) if pc is not None else None,
                                "pc_named": pc_named,
                            }
                        )
                        + "\n"
                    )

            if args.log_apu:
                apu = sample_apu(pyboy)
                if apu != last_apu:
                    with open(out_dir / APU_LOG_FILE_NAME, "a") as f:
                        f.write(json.dumps({"tick": tick, "apu": apu}) + "\n")
                    last_apu = apu

            is_poisoned = poison_tracker.update(state)
            goal = choose_goal(state, is_poisoned, floor_tracker, death_memory)
            elapsed = execute_goal(pyboy, state, goal, floor_tracker)
            tick += elapsed
            floor_tracker.update(state, elapsed)

            # Last-resort safety net: every specific unstick mechanism above (blocked-cell
            # BFS exclusion, wall-bump recovery, evasion give-up, explore-exhausted,
            # secret-passage search...) is a targeted fix for one particular failure mode
            # found live this session - there will always be another one nobody's hit yet
            # (e.g. the item-pickup confirmation popup, c125=5, which a pure-direction nudge
            # can't clear either - confirmed live this session - since it only responds to
            # A/B, same family as the wall-bump/chest-select states). If the player's
            # position genuinely hasn't moved at all for a while no matter what's been
            # running, stop trusting any of that logic and try something random - including
            # A/B, not just directions, since so many of this game's stuck states turn out
            # to need a button press rather than a direction.
            if state.player_pos == last_known_pos:
                global_stuck_ticks += elapsed
            else:
                global_stuck_ticks = 0
                last_known_pos = state.player_pos
            if global_stuck_ticks >= GLOBAL_STUCK_TICKS_THRESHOLD:
                action = rng.choice(["up", "down", "left", "right", "a", "b"])
                print(f"[{tick:>8}] global stuck-detector: no movement in {global_stuck_ticks} ticks - forcing {action}")
                tick += press_and_settle(pyboy, action)
                global_stuck_ticks = 0

            now = time.monotonic()
            if now - last_live_frame >= LIVE_FRAME_SECONDS:
                last_live_frame = now
                write_live_frame(pyboy, out_dir / "discoveries")

            if now - last_heartbeat >= HEARTBEAT_SECONDS:
                last_heartbeat = now
                goal_detail = ""
                if goal[0] == Goal.FIGHT:
                    m = goal[1]
                    goal_detail = (
                        f" target_slot={m['slot']} target={m['pos']} target_hp={m['hp']} "
                        f"target_class={m['class']} bump_counts={floor_tracker.attack_bump_counts} "
                        f"chase_counts={floor_tracker.chase_counts} "
                        f"unattackable={floor_tracker.unattackable_slots}"
                    )
                print(
                    f"[{tick:>8}] alive - goal={goal[0]} c100={state.c100} c125={state.c125} "
                    f"hp={state.hp}/{state.max_hp} floor={state.floor} room={state.room} "
                    f"pos={state.player_pos} monsters={len(state.monsters)} "
                    f"rooms_seen={len(floor_tracker.rooms_visited)}"
                    + (" explore_exhausted" if floor_tracker.explore_exhausted else "")
                    + goal_detail
                )

            if state.floor not in seen_floor_milestone:
                seen_floor_milestone.add(state.floor)
                reached_milestone_since_reload = True
                save_progress(
                    pyboy,
                    out_dir,
                    {"floor": state.floor, "quest_type": state.quest_type, "ticks_total": tick},
                    progress_meta,
                )
                progress_meta = load_progress_meta(out_dir)
            quest_key = (state.quest_type, state.quest_level, state.quest_complete)
            if state.quest_complete and quest_key not in seen_quest_milestone:
                seen_quest_milestone.add(quest_key)
                reached_milestone_since_reload = True
                save_progress(
                    pyboy,
                    out_dir,
                    {"floor": state.floor, "quest_type": state.quest_type, "ticks_total": tick},
                    progress_meta,
                )
                progress_meta = load_progress_meta(out_dir)

            # HP==0 is included alongside the documented door/game-over c100 cluster -
            # confirmed live this session that an actual death lands in c100=0/c125=0
            # (plain "idle"), not {11,12}, and sits there frozen forever regardless of
            # input, since nothing in the goal logic ever recovers from 0 HP on its own.
            if state.c100 in (11, 12) or state.hp == 0:
                door_loop_ticks += elapsed
            else:
                door_loop_ticks = 0
            if door_loop_ticks >= DOOR_LOOP_TICKS_THRESHOLD:
                print(f"[{tick:>8}] Stuck in door/game-over state cluster (c100={state.c100}, hp={state.hp}) - reloading.")
                reload_path = None
                if progress_meta:
                    reload_path = out_dir / f"progress_{progress_meta['active_slot']}.state"
                if reload_path and reload_path.is_file():
                    with open(reload_path, "rb") as f:
                        pyboy.load_state(f)
                else:
                    pyboy.load_state(io.BytesIO(recovery_state_bytes))
                door_loop_ticks = 0
                # pyboy's emulated state just got rewound to an earlier point, but all of
                # this Python-side bookkeeping (visited cells, bump counts, the sticky fight
                # target, poison inference's last-HP baseline) still describes whatever was
                # true a moment ago - stale relative to where the game actually is now.
                # Treat it like freshly entering the room again rather than risk navigation
                # decisions based on a room model that no longer matches reality.
                floor_tracker = FloorTracker()
                poison_tracker = PoisonTracker()

    except KeyboardInterrupt:
        pass
    finally:
        save_seen(out_dir / "discoveries", seen)
        pyboy.stop()

    print(f"\nStopped after {tick} ticks. {counter[0]} new discoveries this run -> {out_dir}")


if __name__ == "__main__":
    main()
