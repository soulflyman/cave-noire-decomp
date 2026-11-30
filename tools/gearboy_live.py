#!/usr/bin/env python3
"""Text-rendered live view of a running Gearboy session, via the gearboy-mcp-server's
HTTP JSON-RPC endpoint (see CLAUDE.md / the gearboy MCP tool docs - this talks to the
same server directly over HTTP instead of going through individual tool calls, so one
Bash invocation replaces ~5-10 read_memory/list_sprites calls).

Reuses the room-grid decoding from tile_grid.py (written for a PyBoy session) against a
MemoryView backed by live reads from Gearboy's WRAM/ROM0/OAM areas - same addressing,
same known-ID tables, so it stays in sync with wiki/Dungeon-Mechanics.md and
wiki/Item-System.md automatically.

Usage:
    python3 tools/gearboy_live.py              # full report
    python3 tools/gearboy_live.py --grid-only   # just the ASCII map
"""
import argparse
import json
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tile_grid import (  # noqa: E402
    KNOWN_ITEM_TYPES,
    VIEWPORT_HEIGHT,
    VIEWPORT_WIDTH,
    read_sprite_cells,
    read_viewport_grid,
)

MCP_URL = "http://localhost:7777/mcp"
HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-11-25",
}

# area IDs from list_memory_areas
AREA_ROM0 = 0
AREA_WRAM = 6
AREA_OAM = 7

# Species tracks with class, not type (see wiki/Monster-System.md "Type is not a
# reliable species indicator"). Keep in sync with sprite_atlas.py's MONSTER_NAMES.
CLASS_NAMES = {
    3: "Tarantula",
    4: "Barokusu (stationary)",
    5: 'Skeleton ("Death")',
    6: "Crab",
    18: "Pester (2-tile)",
    19: "Minotaur",
    22: "(fog-of-war eye-pair, not a real monster)",
}

# $c125 main dispatcher states identified so far - see wiki/Dungeon-Mechanics.md
C125_NAMES = {
    0: "transient/idle (clears on next button press)",
    1: "idle",
    2: "item-use popup (use/toss/cancel)",
    5: "item-pickup confirmation popup",
    6: "combat/pickup target select (adjacent, direction+A)",
    7: "wall bump (clears on A/B, not direction)",
    8: "Fire's free-moving targeting cursor",
    12: "execute attack/pickup",
    14: "camp stats screen / Select+A lock (clears on Select)",
    23: "secret-passage reveal countdown",
}

def bcd(v: int) -> int:
    """Player HP/stats are BCD-encoded (see wiki/RAM-Map.md) - 0x10 means 10, not 16."""
    return (v >> 4) * 10 + (v & 0x0F)


_rpc_id = 0


def rpc(method: str, params: dict | None = None):
    global _rpc_id
    _rpc_id += 1
    body = {"jsonrpc": "2.0", "id": _rpc_id, "method": method, "params": params or {}}
    r = requests.post(MCP_URL, headers=HEADERS, data=json.dumps(body), timeout=10)
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"{method} failed: {data['error']}")
    return data["result"]


def call_tool(name: str, arguments: dict | None = None):
    result = rpc("tools/call", {"name": name, "arguments": arguments or {}})
    text = result["content"][0]["text"]
    try:
        return json.loads(text)
    except (ValueError, KeyError):
        return text


def read_bytes(area: int, offset: int, size: int) -> bytes:
    out = bytearray()
    remaining = size
    off = offset
    while remaining > 0:
        chunk = min(remaining, 2048)
        res = call_tool("read_memory", {"area": area, "offset": f"{off:04x}", "size": chunk})
        out += bytes.fromhex(res["data"].replace(" ", ""))
        off += chunk
        remaining -= chunk
    return bytes(out)


class GearboyMemory:
    """Absolute-GB-address __getitem__ view, backed by one bulk read per area - matches
    the plain `memory[addr]` interface tile_grid.py expects from a PyBoy instance."""

    def __init__(self):
        self.rom0 = read_bytes(AREA_ROM0, 0x0000, 0x4000)
        self.wram = read_bytes(AREA_WRAM, 0x0000, 0x2000)  # C000-DFFF
        self.oam = read_bytes(AREA_OAM, 0x0000, 0xA0)  # FE00-FE9F

    def __getitem__(self, addr: int) -> int:
        if 0x0000 <= addr < 0x4000:
            return self.rom0[addr]
        if 0xC000 <= addr < 0xE000:
            return self.wram[addr - 0xC000]
        if 0xFE00 <= addr < 0xFEA0:
            return self.oam[addr - 0xFE00]
        raise KeyError(f"address {addr:04x} not in any fetched area")


# Short mnemonics for raw terrain IDs worth acting on, overriding the plain hex label -
# keep in sync with wiki/Dungeon-Mechanics.md's terrain-ID table.
ACTION_TILES = {
    0x10: "STRS",  # stairs down
    0x11: "DOOR",  # dungeon exit
    0x20: "WARP",  # warp tile
    0x1B: "LAVA",  # bridge pillar / instant death if stepped on
    0x22: "CAGE",  # fairy cage
    0x24: "SECR",  # revealed secret-passage opening
}


def render_grid(mem: GearboyMemory) -> str:
    room, prow, pcol, _, _, grid = read_viewport_grid(mem)
    sprite_cells = read_sprite_cells(mem, prow, pcol, VIEWPORT_WIDTH, VIEWPORT_HEIGHT)
    lines = [f"Room {room}, player at (row={prow}, col={pcol})"]
    header = "     " + " ".join(f"{c:^4}" for c in range(VIEWPORT_WIDTH))
    lines.append(header)
    for r in range(VIEWPORT_HEIGHT):
        row_cells = []
        for c in range(VIEWPORT_WIDTH):
            cell = grid[r][c]
            if (r, c) == (prow, pcol):
                label = " @@ "
            elif (r, c) in sprite_cells:
                label = " ** "
            elif not cell.is_item and cell.raw in ACTION_TILES:
                label = f"{ACTION_TILES[cell.raw]:^4}"
            else:
                label = f"{cell.label:^4}"
                if not cell.known:
                    label = f"{label.strip()}?".center(4)
            row_cells.append(label)
        lines.append(f"r{r:<3}" + " ".join(row_cells))
    lines.append("(@@ = player, ** = non-player sprite/monster, .XX = terrain id, "
                 "[XX]/ XX = closed/open item, ?=unidentified id)")
    return "\n".join(lines)


def read_monsters(mem: GearboyMemory):
    monsters = []
    for slot in range(36):
        base = 0xC5C0 + slot * 16
        cls = mem[base]
        if cls == 0:
            continue
        mtype = mem[base + 1]
        row = mem[base + 2]
        col = mem[base + 3]
        hp = mem[base + 6]
        name = CLASS_NAMES.get(cls, f"unidentified class {cls}")
        monsters.append(
            f"  slot {slot}: class {cls} ({name}), type {mtype:#04x}, "
            f"pos (row={row},col={col}), HP {hp}"
        )
    return monsters


def read_inventory(mem: GearboyMemory):
    slots = [mem[0xC140 + i] for i in range(8)]
    return [f"{i}: {v:#04x}" for i, v in enumerate(slots) if v != 0]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--grid-only", action="store_true")
    args = parser.parse_args()

    mem = GearboyMemory()

    if args.grid_only:
        print(render_grid(mem))
        return

    c100, c101, c102, c104 = mem[0xC100], mem[0xC101], mem[0xC102], mem[0xC104]
    c125, c126 = mem[0xC125], mem[0xC126]
    hp, atk, dfn, lucky, maxhp = (
        bcd(mem[0xC120]), bcd(mem[0xC121]), bcd(mem[0xC122]), bcd(mem[0xC123]), bcd(mem[0xC124])
    )
    quest_names = {1: "Monster", 2: "Gold", 3: "Orb", 4: "Fairy"}
    progress_addrs = {1: (0xC16A, 0xC16B), 2: (0xC128, 0xC16E), 3: (0xC16C, 0xC16D), 4: (0xC16F, 0xC170)}
    prog_addr, target_addr = progress_addrs.get(c101, (None, None))
    progress = f"{mem[prog_addr]}/{mem[target_addr]}" if prog_addr else "?"

    print(f"Quest {c101} ({quest_names.get(c101, '?')}), level {c102}, floor B{c104}F")
    print(f"HP {hp}/{maxhp}  ATK {atk}  DEF {dfn}  Lucky {lucky}  Progress {progress}")
    print(f"c100={c100} c125={c125} ({C125_NAMES.get(c125, 'unknown')}) c126={c126}")
    print()
    print(render_grid(mem))
    print()
    monsters = read_monsters(mem)
    print("Monsters:" if monsters else "Monsters: none active")
    for m in monsters:
        print(m)
    print()
    inv = read_inventory(mem)
    print("Inventory:", ", ".join(inv) if inv else "empty")


if __name__ == "__main__":
    main()
