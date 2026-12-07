#!/usr/bin/env python3
"""Headless PyBoy bot that plays Cave Noire semi-randomly and auto-saves a
savestate whenever it sees something not yet documented in the wiki.

Rationale: most entries left in wiki/Open-Questions.md just need *some*
savestate showing a particular tile/item/monster/state - not a specific one.
Rather than hunting those by hand, let the emulator run at full speed with a
dumb movement policy and flag anything new as it goes.

The actual "is this new" bookkeeping (savestate/screenshot dumping, seen.json
dedup, discoveries.jsonl logging) lives in tools/discovery.py, shared with the
goal-directed tools/autowalker_smart.py - this script is just the dumb random
movement policy plus the stuck/game-over watchdogs on top of it. The two bots
never share an --out-dir, so they never race on the same files.

Does NOT attempt to use items, navigate quest-select menus, or get through the
door/results-screen loop on purpose - those need deliberate, targeted
interaction, not random walking. If the top-level state machine gets stuck in
that loop (or dies) for a while, the bot just reloads its starting savestate
and keeps going, so one Game Over doesn't end the run.

Usage:
    source .venv/bin/activate
    python3 tools/autowalker.py [--rom PATH] [--state PATH] [--ticks N] [--seconds N]
                                 [--seed N] [--out-dir DIR] [--render]

With no --state, starts from a fresh boot and just mashes Start/A for a while
to get past the title/guild menus - works, but a real dungeon savestate (see
scratch/states/*.state) gets to the interesting part immediately.
"""
import argparse
import io
import random
import sys
import time
from pathlib import Path

from pyboy import PyBoy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from discovery import check_discoveries, load_seen, save_seen, write_live_frame  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROM = PROJECT_ROOT / "rom" / "Cave Noire (Japan).gb"
DEFAULT_OUT_DIR = PROJECT_ROOT / "scratch" / "states" / "autowalker"

STATE_C100_ADDR = 0xC100
PLAYER_HP_ADDR = 0xC120  # BCD-encoded, but 0x00 ("dead") reads the same as decoded 0

STUCK_TICKS_THRESHOLD = 180  # ~3s of game time with no position/room change
DOOR_LOOP_TICKS_THRESHOLD = 1200  # ~20s stuck in the door/results/dying state cluster
LIVE_FRAME_SECONDS = 1  # wall-clock cadence for tools/triage.py's near-live view

DIRECTIONS = ["up", "down", "left", "right"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rom", default=str(DEFAULT_ROM))
    parser.add_argument("--state", default=None, help="Savestate to resume from (recommended)")
    parser.add_argument("--ticks", type=int, default=0, help="Stop after N emulated ticks (0 = unlimited)")
    parser.add_argument("--seconds", type=float, default=0, help="Stop after N wall-clock seconds (0 = unlimited)")
    parser.add_argument("--seed", type=int, default=None, help="Random seed for the movement policy")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--render", action="store_true", help="Open a visible window instead of running headless")
    args = parser.parse_args()

    rom_path = Path(args.rom)
    if not rom_path.is_file():
        print(f"ROM not found: {rom_path}")
        sys.exit(1)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rng = random.Random(args.seed)
    seen = load_seen(out_dir)
    counter = [0]

    pyboy = PyBoy(str(rom_path), window="SDL2" if args.render else "null", sound_emulated=False)
    if not args.render:
        pyboy.set_emulation_speed(0)  # uncapped

    if args.state:
        with open(args.state, "rb") as f:
            pyboy.load_state(f)
        print(f"Resumed from {args.state}")
    else:
        print("No --state given - starting from a fresh boot (will mash Start/A for a bit).")

    buf = io.BytesIO()
    pyboy.save_state(buf)
    start_state_bytes = buf.getvalue()

    memory = pyboy.memory
    last_room_pos = None
    stuck_ticks = 0
    door_loop_ticks = 0

    tick = 0
    deadline = time.monotonic() + args.seconds if args.seconds else None
    current_action = None
    action_ticks_left = 0
    last_live_frame = time.monotonic()

    try:
        while True:
            if args.ticks and tick >= args.ticks:
                break
            if deadline and time.monotonic() >= deadline:
                break

            if action_ticks_left <= 0:
                roll = rng.random()
                if roll < 0.75:
                    current_action = rng.choice(DIRECTIONS)
                elif roll < 0.90:
                    current_action = "a"
                else:
                    current_action = "b"
                action_ticks_left = rng.randint(6, 14)
                pyboy.button(current_action, delay=min(4, action_ticks_left))

            pyboy.tick()
            tick += 1
            action_ticks_left -= 1

            now = time.monotonic()
            if now - last_live_frame >= LIVE_FRAME_SECONDS:
                last_live_frame = now
                write_live_frame(pyboy, out_dir)

            if tick % 15 == 0:
                check_discoveries(pyboy, seen, out_dir, tick, counter)

                room = memory[0xC500]
                row = memory[0xC503]
                col = memory[0xC504]
                pos = (room, row, col)
                if pos == last_room_pos:
                    stuck_ticks += 15
                else:
                    stuck_ticks = 0
                    last_room_pos = pos

                if stuck_ticks >= STUCK_TICKS_THRESHOLD:
                    # Force a different direction next decision, and nudge with B in
                    # case a popup/menu is eating inputs.
                    pyboy.button("b")
                    action_ticks_left = 0
                    stuck_ticks = 0

                c100 = memory[STATE_C100_ADDR]
                # HP==0 is included alongside the documented door/game-over c100 cluster -
                # confirmed live (via autowalker_smart.py's trace this session) that an
                # actual death lands in c100=0 ("idle"), not {11,12}, and sits there frozen
                # forever - the random-walk policy never presses the right thing to recover.
                if c100 in (11, 12) or memory[PLAYER_HP_ADDR] == 0:
                    door_loop_ticks += 15
                else:
                    door_loop_ticks = 0

                if door_loop_ticks >= DOOR_LOOP_TICKS_THRESHOLD:
                    print(f"[{tick:>8}] Stuck in door/game-over state cluster (c100={c100}) - reloading start state.")
                    pyboy.load_state(io.BytesIO(start_state_bytes))
                    door_loop_ticks = 0
                    stuck_ticks = 0
                    last_room_pos = None

    except KeyboardInterrupt:
        pass
    finally:
        save_seen(out_dir, seen)
        pyboy.stop()

    print(f"\nStopped after {tick} ticks. {counter[0]} new discoveries this run -> {out_dir}")


if __name__ == "__main__":
    main()
