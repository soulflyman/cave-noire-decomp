# Cave Noire Decomp

A work-in-progress disassembly/decompilation project for **Cave Noire** (Konami, Game Boy,
1991), aiming for a bit-identical rebuild of the original ROM.

```sh
cd src
make
```

rebuilds `game.gb` from the disassembly in `src/`; it must match the original ROM's MD5
(`10d92861e262069ce31559e12b927aa0`) exactly.

For everything else — mechanics documented so far, RAM map, how much of the code is
identified, and what's still open — see the
**[wiki](https://github.com/soulflyman/cave-noire-decomp/wiki)**.

## Tooling

Dynamic analysis (verifying a mechanic by actually watching RAM change, not just reading
the disassembly) uses two complementary emulators, both driven by Python under `tools/`:

- **[PyBoy](https://github.com/Baekalfen/PyBoy)** — headless scripting: memory
  watchpoints, savestate comparisons, scripted input, automated exploration
  (`tools/autowalker.py` for undirected random walking, `tools/autowalker_smart.py` for a
  heuristic-driven walker that uses `tools/nav.py`'s BFS pathing to target unexplored
  tiles), and generating the wiki's sprite image crops (`tools/sprite_atlas.py`). Both
  walkers share `tools/discovery.py`'s "is this ID new?" bookkeeping, and
  `tools/known_ids.py` is the single source of known terrain/item/monster IDs (derived
  from `sprite_index.yaml`) that all three consult instead of each keeping its own copy.
  `tools/triage.py` is a local web UI for reviewing what a walker run turned up
  (screenshots/states) before deciding what's worth adding to `sprite_index.yaml`. Also
  has an interactive play mode (`tools/play_and_save.py` + `tools/tile_grid_window.py`)
  for capturing savestates by hand.
- **[Gearboy](https://github.com/drhelius/Gearboy)**, via its MCP server — live,
  interactive debugging (breakpoints, memory/CPU inspection, sprite viewing) during a
  session where a human and Claude play together in real time. `tools/gearboy_live.py`
  renders the current room/player/monster state as plain text from Gearboy's live memory,
  so routine navigation doesn't need a screenshot every step. See `CLAUDE.md` for the full
  workflow (how to connect, what each tool call does, troubleshooting).

`tools/sprite_index.yaml` is the shared identification index (terrain/item/monster ID ->
name) both `sprite_atlas.py` and `gearboy_live.py` read from - edit it when something new
is identified, not the scripts themselves.

`tools/find_misdecoded_regions.py` is a static-only scanner (no ROM/savestates needed)
that flags byte ranges in `src/bank_*.asm` mgbdis disassembled as bogus code when they're
actually inline jump-table data - see wiki/Known-Disassembly-Artifacts.md for what it
found, its confidence tiers, and why the detection rule (but not every size estimate) is
reliable. Self-tests against 3 hand-verified cases on every run.

`tools/openrouter_assist.py` is an optional single-shot helper that delegates small,
well-scoped static-analysis sub-tasks (e.g. summarizing one disassembly snippet) to a
cheaper model via the [OpenRouter](https://openrouter.ai) API, with Claude staying the
coordinator. Needs a personal API key in a local, gitignored `tools/.openrouter_key`
(or the `OPENROUTER_API_KEY` env var) - never committed. Ask before use in a new session.
