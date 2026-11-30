# Cave Noire Decompilation

See `README.md`'s "Tooling" section for a short overview of the two emulators this
project's dynamic-analysis workflow uses (PyBoy, Gearboy) before reading the
Gearboy-specific detail below.

## Wiki location

The project wiki is **not** a folder in this repo. It's the GitHub wiki
(`soulflyman/cave-noire-decomp.wiki`), checked out as a sibling directory next to this
project:

```
../cave-noire-decomp.wiki/
```

To read or edit wiki pages, go there directly - it's a normal git repo, just `cd`, edit,
`git add`/`commit`/`push` like any other repo. If it's missing (fresh machine), clone it:

```
git clone git@github.com:soulflyman/cave-noire-decomp.wiki.git ../cave-noire-decomp.wiki
```

`tools/sprite_atlas.py` writes directly into that sibling repo (see `WIKI_ROOT` in the
script) - it only writes files, it does not commit or push for you.

## Identification index and the glossary pipeline

`tools/sprite_index.yaml` is the single source of truth for terrain/item/monster
identification (name + confidence) - edit it when something new is identified, not the
dicts inside `tools/sprite_atlas.py` (it loads from the YAML via `tools/sprite_index.py`,
as does `tools/gearboy_live.py`'s `CLASS_NAMES`). It's pure text, no ROM bytes, so it's
also what `.github/workflows/glossary-stats.yml` reads (together with a freshly-rebuilt
`src/game.sym`) to regenerate `wiki/Glossary-Stats.md` on every push - that workflow needs
a repo secret `WIKI_DEPLOY_TOKEN` (classic PAT, `repo` scope) to actually push; without it,
it just logs a warning and skips the push step.

Image generation (`tools/sprite_atlas.py`, needs a local ROM + savestates) stays a local
step - run `git config core.hooksPath tools/hooks` once to enable a pre-commit hook
(`tools/hooks/pre-commit`) that re-runs it automatically whenever `sprite_index.yaml` (or
its reader) changes, so the wiki image assets don't silently drift out of sync with the
index. The hook only touches the sibling wiki checkout - you still need to commit+push
that separately.

## Live play / reverse-engineering with Gearboy MCP

For sessions where we play the game live (not just static disassembly) to verify
mechanics or complete `wiki/Sprite-Glossary.md`: the user runs **Gearboy** with its MCP
server listening on `http://localhost:7777` (the `gearboy-mcp-server` MCP tools,
`mcp__gearboy__*`). First-time setup each session:

1. `mcp__gearboy__get_media_info` / `get_cpu_status` to confirm it's connected and see
   what's loaded.
2. `mcp__gearboy__load_symbols` with `src/game.sym` (built by `make` in `src/`) so
   `lookup_symbol_at_address`/the disassembler show real label names instead of raw
   addresses.
3. Drive input via `mcp__gearboy__controller_macro` (tap/press/release/wait commands) -
   single isolated presses with ~20 frame holds are more reliable than long chained
   macros, which sometimes drop inputs.

**Don't rely on `get_screenshot` for routine navigation** - it costs image tokens and
needs visual interpretation every time. Instead use `tools/gearboy_live.py`, which talks
directly to the same MCP server over its HTTP JSON-RPC endpoint (bypassing individual
tool-call overhead - one `Bash` call replaces ~5-10 `read_memory`/`list_sprites` calls)
and renders room layout, player/monster positions, HP/stats, inventory, and the main
dispatcher state as plain text, decoded the same way `tools/tile_grid.py` already does
for PyBoy sessions:

```
python3 tools/gearboy_live.py              # full status + ASCII room map
python3 tools/gearboy_live.py --grid-only   # just the map
```

Terrain/monster-class names come from `tools/sprite_index.yaml` (see "Identification
index" above) - edit that file, not the script, when something new is identified. The
script's own `ACTION_TILES`/`C125_NAMES` dicts (short mnemonics for actionable tiles and
`$c125` dispatcher states - not sprite identifications, so out of sprite_index.yaml's
scope) and `tile_grid.py`'s `KNOWN_TERRAIN_IDS` still need a manual update when a new one
gets confirmed. Only fall back to `get_screenshot`/`list_sprites` when something shows up
that isn't in these tables yet (a new monster class, an unrecognized tile) - that's
exactly the signal that it's worth investigating and adding.

The HTTP endpoint itself (useful if the script ever needs extending): POST JSON-RPC to
`http://localhost:7777/mcp` with headers `Content-Type: application/json`,
`Accept: application/json, text/event-stream`, `MCP-Protocol-Version: 2025-11-25` - no
session handshake needed, `initialize` isn't even required before `tools/call`. Call
`get_media_info`/`get_cpu_status` by hand first if the tool-based connection is ever in
doubt (confirms Gearboy is actually running and has a ROM loaded).

## Standing rules

- Only push to any remote (this repo or the wiki repo) when explicitly asked.
- Always verify a bit-identical rebuild (`cd src && make`, MD5
  `10d92861e262069ce31559e12b927aa0`) after any `.asm` source change, before committing.
