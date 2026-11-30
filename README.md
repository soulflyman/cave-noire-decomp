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
  (`tools/autowalker.py`), and generating the wiki's sprite image crops
  (`tools/sprite_atlas.py`). Also has an interactive play mode
  (`tools/play_and_save.py` + `tools/tile_grid_window.py`) for capturing savestates by
  hand.
- **[Gearboy](https://github.com/drhelius/Gearboy)**, via its MCP server — live,
  interactive debugging (breakpoints, memory/CPU inspection, sprite viewing) during a
  session where a human and Claude play together in real time. `tools/gearboy_live.py`
  renders the current room/player/monster state as plain text from Gearboy's live memory,
  so routine navigation doesn't need a screenshot every step. See `CLAUDE.md` for the full
  workflow (how to connect, what each tool call does, troubleshooting).

`tools/sprite_index.yaml` is the shared identification index (terrain/item/monster ID ->
name) both `sprite_atlas.py` and `gearboy_live.py` read from - edit it when something new
is identified, not the scripts themselves.
