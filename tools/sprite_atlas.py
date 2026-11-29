#!/usr/bin/env python3
"""Build an image-indexed sprite glossary for the wiki: scans every savestate under
scratch/states/ for each known raw terrain ID, item type ID, and monster (type, class)
pair, crops the actual in-game graphic for the first occurrence found, and writes it to
<wiki repo>/assets/sprites/<category>/<id>.png (or .gif for a 2-frame animated monster/
player sprite), plus a generated <wiki repo>/Sprite-Glossary.md table.

The wiki lives in a separate sibling git repo (the GitHub wiki, cloned next to this
project - see CLAUDE.md), not inside this repo - see WIKI_ROOT below. After running this,
cd into that repo and commit+push it yourself (or ask for that explicitly); this script
only writes files, it doesn't touch git.

Why scrape screenshots instead of decoding ROM graphics data directly: the room's raw
terrain byte is NOT the background tilemap ID (confirmed in a prior session - reading
$9800 directly for a known raw value `$23` cell gave an unrelated BG tile ID `$36` at that
screen position), so there's a translation table/routine between "logical tile" and
"rendered graphics" that hasn't been reverse-engineered yet. Grabbing the pixels exactly as
the game renders them sidesteps that gap entirely and is correct by construction.

Usage:
    source .venv/bin/activate
    python3 tools/sprite_atlas.py
"""
import json
import sys
from pathlib import Path

from PIL import Image

from pyboy import PyBoy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tile_grid import read_viewport_grid, OAM_BASE  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ROM = PROJECT_ROOT / "rom" / "Cave Noire (Japan).gb"
STATES_DIR = PROJECT_ROOT / "scratch" / "states"
WIKI_ROOT = PROJECT_ROOT.parent / "cave-noire-decomp.wiki"
ASSETS_DIR = WIKI_ROOT / "assets" / "sprites"
GLOSSARY_PATH = WIKI_ROOT / "Sprite-Glossary.md"

SCALE = 4  # upscale factor for the cropped 16x16 cell images, so they're visible in a table

# ---------------------------------------------------------------------------
# Identification tables - kept in sync by hand with the prose in the other wiki pages.
# "name" is shown in the glossary; "confidence" is free text.
# ---------------------------------------------------------------------------

TERRAIN_NAMES = {
    0x00: ("Open floor", "Confirmed"),
    0x01: ("Stone wall, outer corner NW", "Confirmed (user-reported)"),
    0x02: ("Stone wall, outer corner NE", "Confirmed (user-reported)"),
    0x03: ("Stone wall, outer corner SW", "Confirmed (user-reported)"),
    0x04: ("Stone wall, outer corner SE", "Confirmed (user-reported)"),
    0x05: ("Stone wall, north-facing", "Confirmed (user-reported)"),
    0x06: ("Stone wall, west-facing", "Confirmed (user-reported)"),
    0x07: ("Stone wall, south-facing", "Confirmed (user-reported)"),
    0x08: ("Stone wall, east-facing (plain - not a stairs/trigger tile)", "Confirmed (user-reported)"),
    0x09: ("Wall (border) - but see the collision caveat", "Confirmed as common, exact collision rule open"),
    0x0a: ("Stone wall, inner corner SE", "Confirmed (user-reported)"),
    0x0b: ("Stone wall, inner corner NE", "Confirmed (user-reported)"),
    0x0c: ("Stone wall, inner corner SW", "Confirmed (user-reported)"),
    0x0d: ("Stone wall, inner corner NW", "Confirmed (user-reported)"),
    0x0e: ("Hole (with overhanging foliage from the tile above)", "Confirmed (user-reported)"),
    0x10: ("Stairs down", "Confirmed live"),
    0x1b: ("Bridge pillar/pier poking out of lava (deck sits on top; stepping here falls in)", "Confirmed (user-clarified; matches the movement test's instant HP wipe)"),
    0x1d: ("Floor crack (\"!!\" warning)", "Confirmed live"),
    0x15: ("Part of the lava-crossing bridge (role vs. $16 not yet pinned down)", "User-reported"),
    0x19: ("Lava field (same texture as $1b)", "Plausible, untested individually"),
    0x1a: ("Lava field (same room/texture cluster as $1b)", "Plausible, untested individually"),
    0x25: ("Unidentified - ruled out as a secret-passage transition tile (tested: never changed, $c20f stayed 0)", "Open"),
    0x16: ("Part of a lava-crossing bridge", "User-reported, not yet live-tested"),
    0x17: ("Candidate Bridge", "Unconfirmed - unreachable without crossing lava first"),
    0x22: ("Fairy Cage", "Confirmed live (visual match + Fairy-quest HUD)"),
    0x11: ("Dungeon exit (Door)", "Confirmed (user-reported, corroborated via quest-progress check)"),
    0x24: ("Secret-passage opening (revealed after bumping a hidden wall)", "Confirmed (user-reported)"),
    0x0f: ("Harmless floor variant", "Confirmed walkable, no effect"),
    0x18: ("Pillar cap (decoration)", "Unconfirmed walkability"),
    0x1e: ("Pillar body (decoration)", "Unconfirmed walkability"),
    0x1f: ("Unidentified", "Open"),
    0x20: ("Unidentified", "Open - test inconclusive, see Open Questions"),
    0x23: ("Unidentified - sits behind an unexplained movement block", "Open"),
}

ITEM_NAMES = {
    0x01: ("Heal (Kaifuku)", "Confirmed"),
    0x02: ("Cure Poison (Dokukeshi)", "Confirmed"),
    0x03: ("Fire (Faiyaa)", "Confirmed"),
    0x04: ("Scans for raw tile $09 (wall)", "Candidate unclear"),
    0x05: ("Scan state 8 (possibly Ganseki) - ground icon is a generic unidentified scroll", "Candidate: Ganseki; icon doesn't reveal the real item (user-reported)"),
    0x06: ("Temporary Attack buff", "Confirmed (likely Kougeki)"),
    0x07: ("Orb", "Confirmed"),
    0x08: ("Lucky-scaled buff", "Candidate: Mamori/Lucky, not told apart"),
    0x09: ("Lucky-scaled buff", "Candidate: Mamori/Lucky, not told apart"),
    0x0a: ("Invisibility (Toumei)", "Confirmed"),
    0x0b: ("Lucky-scaled buff", "Candidate: Mamori/Lucky, not told apart"),
    0x0c: ("Scan state 8 (possibly Ganseki/Oriru)", "Candidate unclear"),
    0x0d: ("Light room (Akari)", "Confirmed"),
    0x0e: ("Examine all 4 neighbors (possibly Oriru)", "Candidate: Oriru"),
    0x12: ("+1 Max HP (HP no Moto)", "Confirmed"),
    0x13: ("Type-targeted monster effect", "Structurally traced, name unconfirmed"),
    0x14: ("Fairy Cage key (Kagi)", "Confirmed (static), not live-tested"),
    0x18: ("Sword +1 (Mahou no Ken)", "Confirmed"),
    0x19: ("Sword +2", "Confirmed"),
    0x1a: ("Sword +3", "Confirmed"),
    0x1b: ("Sword +5 (Densetsu no Ken)", "Confirmed"),
    0x1c: ("Shield +1", "Confirmed"),
    0x1d: ("Shield +2", "Confirmed"),
    0x1e: ("Shield +3", "Confirmed"),
    0x1f: ("Shield +5", "Confirmed"),
    0x20: ("Self-upgrading item (-> $21)", "Structurally traced, name unconfirmed"),
}

MONSTER_NAMES = {
    (0x01, 6): ("Crab - this capture was taken mid combat-target-selection, so the "
                "target-selector cursor (VRAM tiles `$2c`/`$2e`) would otherwise land in "
                "the same cell; explicitly excluded from this crop (see "
                "`UI_SELECTOR_TILES`) so this shows only the crab itself, not the cursor "
                "blinking on top of it - see \"UI overlay / cursor sprites\" below for "
                "that sprite in isolation", "Confirmed"),
    (0x02, 6): ("Crab - another confirmation that class, not type, tracks species (same "
                "class as $01/6 above, different type byte)", "Confirmed"),
    (0x02, 4): ("Barokusu (rock-like, does not move at all)", "Confirmed (user-reported)"),
    (0x01, 4): ("Barokusu (rock-like, does not move at all)", "Confirmed (user-reported) - "
                "same class as $02/4 above, different type byte: species tracks with class, not type"),
    (0x03, 3): ("Tarantula", "Confirmed"),
    (0x01, 5): ("Skeleton with sickle (\"Death\")", "Confirmed (user-reported)"),
    (0x01, 19): ("Minotaur", "Confirmed (user-reported)"),
    (0x03, 19): ("Minotaur", "Confirmed (user-reported) - same class as $01/19, different type"),
    (0x03, 18): ("Pester (ペスター) - the 2-tile-wide monster", "Confirmed (user-reported)"),
    (0x01, 22): ("Not a distinct species - the darkness/fog-of-war \"glowing eyes\" "
                 "placeholder sprite shown for any hidden monster (see "
                 "[Dungeon Mechanics](Dungeon-Mechanics) \"Darkness / torch visibility\")",
                 "Confirmed (user-reported) - resolves the old 'non-monster entry' mystery for class 22"),
}

# Hand-curated UI screenshots - not auto-scanned (they live in specific $c125 menu states,
# not the dungeon tile grid or monster array). Images are pre-placed in
# wiki/assets/sprites/misc/ by hand; this table just describes them for the glossary.
MISC_ENTRIES = [
    ("item_use_menu.png", "$c125=2", "Item-use menu (use/toss/cancel)", "Confirmed"),
    ("item_pickup_popup.png", "$c125=5", "Item-pickup confirmation popup", "Confirmed"),
    ("camp_stats_screen.png", "$c125=14", "Camp stats screen (Start button)", "Confirmed"),
]

# UI overlay/cursor sprites - rendered directly from VRAM OBJ tile data (not a screenshot
# crop), so they show the graphic in isolation with no monster/background behind it. Found
# by hand while investigating the Crab capture's extra OAM entries (user-reported: a
# blinking corner-marker overlay, not the crab itself, blinks in that GIF).
# Each entry: (output filename, VRAM tile index, [(x_flip, y_flip), ...] to compose,
# grid_cols, description, confidence, source savestate).
UI_OVERLAY_ENTRIES = [
    (
        "target_selector_corner.gif", [0x2c, 0x2e],
        [(False, False), (True, False), (False, True), (True, True)], 2,
        "Combat/chest target-selection box - one corner tile, reused 4x via X/Y sprite "
        "flip to form the full bracket box drawn around a selected monster or chest. "
        "**Animated**: the \"blink\" isn't a visibility toggle, it's a genuine 2-frame "
        "animation alternating between tiles `$2c` (thinner bracket) and `$2e` (thicker "
        "bracket), confirmed by dumping OAM at two different tick counts against the same "
        "savestate. See [Combat System](Combat-System) and "
        "[Dungeon Mechanics](Dungeon-Mechanics) chest-flow for the already-documented "
        "\"blinking corner markers\" mechanic this is the actual graphic for",
        "Confirmed (user-reported + VRAM tile dump)",
        "scratch/states/after_fight.state",
    ),
]

# Flattened from UI_OVERLAY_ENTRIES - every VRAM tile index known to be a UI overlay
# (not a monster), so monster crops can exclude them if one happens to land in the same
# cell (e.g. a monster captured mid combat-target-selection).
UI_SELECTOR_TILES = frozenset(ti for _f, tis, *_rest in UI_OVERLAY_ENTRIES for ti in tis)


def read_obj_tile_rows(memory, tile_index, height):
    """Decodes one OBJ (sprite) tile's raw 2bpp pixel data straight from VRAM - sprite tile
    data always lives at $8000 + tile_index*16 (unsigned), regardless of the BG addressing
    mode (LCDC bit 4), which only affects background tiles. Returns a height x 8 grid of
    2-bit color indices (0 = transparent for sprites)."""
    base = 0x8000 + tile_index * 16
    rows = []
    for r in range(height):
        lo = memory[base + r * 2]
        hi = memory[base + r * 2 + 1]
        row = []
        for bit in range(7, -1, -1):
            b0 = (lo >> bit) & 1
            b1 = (hi >> bit) & 1
            row.append(b0 | (b1 << 1))
        rows.append(row)
    return rows


SPRITE_SHADES = {0: (0, 0, 0, 0), 1: (80, 80, 80, 255), 2: (150, 150, 150, 255), 3: (0, 0, 0, 255)}


def sprite_content_bbox(memory, tile_index, x_flip, y_flip, height):
    """Returns (top, bottom, left, right) - the inclusive local pixel bounds (post-flip,
    screen-oriented) of a sprite's actual non-transparent content, or None if fully blank.

    Several OBJ tiles in this ROM are 8x16 (tall-sprite mode) but only draw into part of
    that height (e.g. the target-selector corner only uses ~6 of 16 rows, the rest
    transparent) - assuming the full nominal height/width is always "content" produces
    crops with a dead blank bar on one side (user-reported for the selector and for the
    Crab, whose capture also includes two mostly-blank selector-corner sprites unioned
    into the same bounding box). Computing the real per-sprite content box and unioning
    *that* across a group fixes it."""
    rows = read_obj_tile_rows(memory, tile_index, height)
    w = len(rows[0])
    content_rows = [y for y in range(height) if any(v != 0 for v in rows[height - 1 - y if y_flip else y])]
    if not content_rows:
        return None
    top, bottom = min(content_rows), max(content_rows)
    content_cols = [x for x in range(w) if any(rows[y][w - 1 - x if x_flip else x] != 0 for y in range(height))]
    left, right = min(content_cols), max(content_cols)
    return top, bottom, left, right


def obj_tile_to_image(rows, x_flip, y_flip):
    """Renders a decoded tile (see read_obj_tile_rows) to an RGBA image, color 0
    transparent (matches real sprite transparency), applying the given OAM flip flags."""
    h = len(rows)
    w = len(rows[0])
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    for y, row in enumerate(rows):
        yy = h - 1 - y if y_flip else y
        for x, val in enumerate(row):
            xx = w - 1 - x if x_flip else x
            img.putpixel((xx, yy), SPRITE_SHADES[val])
    return img


def compose_ui_tile_grid(memory, tile_index, flip_combos, grid_cols, sprite_height):
    """Composes several flipped copies of one OBJ tile into a grid (e.g. 4 flips of one
    corner tile forming a full selection-box graphic) - rendered straight from VRAM tile
    data, so there's no monster/background behind it the way a screenshot crop would have.
    Returns (composite RGBA image, list of each placed tile's real content box
    (x0,y0,x1,y1) within that composite) - some tiles only draw into part of their nominal
    8x16 box (e.g. the selector corner uses ~6 of 16 rows), so the content boxes are needed
    to crop out the dead transparent padding rather than assuming the full grid is "content"."""
    rows = read_obj_tile_rows(memory, tile_index, sprite_height)
    tiles = [obj_tile_to_image(rows, xf, yf) for xf, yf in flip_combos]
    grid_rows = (len(tiles) + grid_cols - 1) // grid_cols
    cell_w, cell_h = tiles[0].size
    composite = Image.new("RGBA", (cell_w * grid_cols, cell_h * grid_rows), (0, 0, 0, 0))
    content_boxes = []
    for i, (tile_img, (x_flip, y_flip)) in enumerate(zip(tiles, flip_combos)):
        ox, oy = (i % grid_cols) * cell_w, (i // grid_cols) * cell_h
        composite.paste(tile_img, (ox, oy), tile_img)
        bbox = sprite_content_bbox(memory, tile_index, x_flip, y_flip, sprite_height)
        if bbox is None:
            continue
        top, bottom, left, right = bbox
        content_boxes.append((ox + left, oy + top, ox + right + 1, oy + bottom + 1))
    return composite, content_boxes


def crop_cell(img, row, col, scale=SCALE):
    box = (col * 16, row * 16, col * 16 + 16, row * 16 + 16)
    cell = img.crop(box)
    return cell.resize((16 * scale, 16 * scale), Image.NEAREST)


def bg_tiles_at(memory, row, col):
    """Returns the 4 raw background-tilemap tile IDs ($9800-based) underneath a logical
    16x16 cell (2x2 actual 8x8 BG tiles), plus the LCDC addressing-mode bit - so the
    glossary can show exactly how many distinct hardware tiles compose what's rendered,
    instead of just a flattened screenshot crop. This does NOT tell us the raw room byte
    -> BG tile ID mapping (still unsolved - see the module docstring); it's the ground
    truth of what's physically in VRAM at that screen position, nothing more."""
    base_row, base_col = row * 2, col * 2
    tiles = [memory[0x9800 + (base_row + dr) * 32 + (base_col + dc)] for dr in range(2) for dc in range(2)]
    lcdc = memory[0xFF40]
    addressing = "$8000" if (lcdc & 0x10) else "$8800"
    return tiles, addressing


def oam_sprites_at_cell(memory, row, col, extra_cols=0, exclude_tiles=frozenset()):
    """Returns the list of raw OAM entries (index, y, x, tile, attr) whose zero-offset
    16px screen cell matches row `row` and a column in `[col, col+extra_cols]` - see
    tile_grid.read_sprite_cells for the mapping this bucketing is based on. This is the
    actual hardware sprite composition, not a guess from pixel bounding boxes.

    `extra_cols` matters for multi-tile ("big") monsters: the monster-array struct only
    records one (row, col), but a 2-tile-wide monster's sprites span that column *and* the
    next one over (confirmed for Pester, class 18, which always extends one column right of
    its recorded position - see struct offset $04 below).

    `exclude_tiles` filters out known non-monster overlay sprites (e.g. the target-
    selection cursor, see UI_SELECTOR_TILES) that can land in the same cell by coincidence
    (a monster captured mid combat-target-selection) - user-reported: the Crab's "blink"
    GIF was actually the selector cursor blinking on top of it, not the crab's own
    animation."""
    hits = []
    for i in range(40):
        y = memory[OAM_BASE + i * 4]
        x = memory[OAM_BASE + i * 4 + 1]
        if y == 0 or x == 0:
            continue
        tile = memory[OAM_BASE + i * 4 + 2]
        if tile in exclude_tiles:
            continue
        sprite_col = (x - 8) // 16
        if (y - 16) // 16 == row and col <= sprite_col <= col + extra_cols:
            attr = memory[OAM_BASE + i * 4 + 3]
            hits.append((i, y, x, tile, attr))
    return hits


def compose_sprites_from_vram(memory, sprites, sprite_height):
    """Renders a list of OAM entries (index, y, x, tile, attr) directly from their own VRAM
    tile data onto a fresh transparent canvas, instead of cropping a rectangle out of the
    live composited screenshot. This matters when something else on screen can overlap the
    desired sprites' bounding box (user-reported: excluding the target-selector cursor's
    tiles from the *bounding-box calculation* wasn't enough - the screenshot crop still
    physically contained its pixels, since the crop rectangle still overlapped where the
    cursor was drawn on the real screen). Composing straight from VRAM can only ever
    contain pixels from the sprites explicitly passed in. Returns an RGBA image (sized to
    the union of the given sprites' real content, not their nominal tile boxes) or None if
    every sprite turned out fully blank."""
    boxes = []
    placed = []
    for (_i, y, x, tile, attr) in sprites:
        x_flip, y_flip = bool(attr & 0x20), bool(attr & 0x40)
        bbox = sprite_content_bbox(memory, tile, x_flip, y_flip, sprite_height)
        rows = read_obj_tile_rows(memory, tile, sprite_height)
        tile_img = obj_tile_to_image(rows, x_flip, y_flip)
        placed.append((x - 8, y - 16, tile_img))
        if bbox is not None:
            top, bottom, left, right = bbox
            boxes.append((x - 8 + left, y - 16 + top, x - 8 + right + 1, y - 16 + bottom + 1))
    if not boxes:
        return None

    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[2] for b in boxes)
    y1 = max(b[3] for b in boxes)
    canvas = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
    for (ox, oy, tile_img) in placed:
        canvas.paste(tile_img, (ox - x0, oy - y0), tile_img)
    return canvas


def crop_oam_monster(memory, type_id, class_id, scale=SCALE):
    """Finds the OAM sprite group for a monster slot matching (type_id, class_id) and
    renders it straight from VRAM (see compose_sprites_from_vram), returning the matching
    raw OAM entries alongside it so the glossary can report exactly how many hardware
    sprites (and which VRAM tile IDs) compose it. Returns (None, []) if not found on screen
    right now."""
    target_rc = None
    is_big = False
    for slot in range(0x24):
        base = 0xC5C0 + slot * 0x10
        if memory[base] == class_id and memory[base + 1] == type_id:
            target_rc = (memory[base + 2], memory[base + 3])
            is_big = memory[base + 4] != 0  # struct offset $04 - the "big monster" flag
            break
    if target_rc is None:
        return None, []

    row, col = target_rc
    # Confirmed for Pester (class 18): a "big" monster's sprites extend one extra column
    # to the right of its recorded (row, col) - without this, the crop only grabbed the
    # left half (2 of 4 sprites), user-reported.
    sprites = oam_sprites_at_cell(
        memory, row, col, extra_cols=1 if is_big else 0, exclude_tiles=UI_SELECTOR_TILES
    )
    if not sprites:
        return None, []
    # LCDC bit 2 selects 8x8 vs 8x16 OBJ size - confirmed set (8x16) in every monster
    # savestate checked.
    sprite_height = 16 if (memory[0xFF40] & 0x04) else 8

    canvas = compose_sprites_from_vram(memory, sprites, sprite_height)
    if canvas is None:
        return None, sprites
    return canvas.resize((canvas.width * scale, canvas.height * scale), Image.NEAREST), sprites


def build_index():
    """Scans every savestate once, returns dicts mapping raw ID -> (state_path, row, col)
    for terrain/items, and (type, class) -> state_path for monsters - first sighting wins.

    Item sightings prefer an *exposed* cell (chest already opened, or a plain floor drop)
    over a still-closed chest, since a closed chest renders as the chest graphic, not the
    item's own icon (see tile_grid.py's module docstring on the $d500 overlay bit) - a
    closed-chest sighting is only used as a fallback if that item type was never seen
    exposed anywhere, and is flagged as such in item_hits so the glossary can say so."""
    terrain_hits = {}
    item_hits_open = {}
    item_hits_closed = {}
    monster_hits = {}

    state_paths = sorted(STATES_DIR.glob("*.state")) + sorted(STATES_DIR.glob("autowalker/*.state"))

    pyboy = PyBoy(str(ROM), window="null")
    for state_path in state_paths:
        try:
            with open(state_path, "rb") as f:
                pyboy.load_state(f)
        except Exception as e:
            print(f"skip {state_path.name}: {e}")
            continue
        for _ in range(30):
            pyboy.tick()
        memory = pyboy.memory

        try:
            room, prow, pcol, _, _, grid = read_viewport_grid(memory)
        except Exception:
            continue

        for r, row_cells in enumerate(grid):
            for c, cell in enumerate(row_cells):
                if cell.is_item:
                    if cell.closed_chest:
                        item_hits_closed.setdefault(cell.item_type, (state_path, r, c))
                    else:
                        item_hits_open.setdefault(cell.item_type, (state_path, r, c))
                else:
                    terrain_hits.setdefault(cell.raw, (state_path, r, c))

        for slot in range(0x24):
            base = 0xC5C0 + slot * 0x10
            cls = memory[base]
            if cls == 0:
                continue
            mtype = memory[base + 1]
            monster_hits.setdefault((mtype, cls), state_path)

    pyboy.stop()

    item_hits = {}
    for item_type, loc in item_hits_open.items():
        item_hits[item_type] = (*loc, False)
    for item_type, loc in item_hits_closed.items():
        if item_type not in item_hits:
            item_hits[item_type] = (*loc, True)

    return terrain_hits, item_hits, monster_hits


def render_ui_overlays():
    (ASSETS_DIR / "ui").mkdir(parents=True, exist_ok=True)
    pyboy = PyBoy(str(ROM), window="null")
    files = {}
    for filename, tile_indices, flip_combos, grid_cols, _desc, _conf, state_rel in UI_OVERLAY_ENTRIES:
        with open(PROJECT_ROOT / state_rel, "rb") as f:
            pyboy.load_state(f)
        for _ in range(10):
            pyboy.tick()
        sprite_height = 16 if (pyboy.memory[0xFF40] & 0x04) else 8

        composites, all_boxes = [], []
        for ti in tile_indices:
            composite, boxes = compose_ui_tile_grid(pyboy.memory, ti, flip_combos, grid_cols, sprite_height)
            composites.append(composite)
            all_boxes.extend(boxes)

        # Crop every frame to the SAME union content box (not each frame's own box), so the
        # animation doesn't visibly jump around between frames of different tight sizes.
        if all_boxes:
            x0 = min(b[0] for b in all_boxes)
            y0 = min(b[1] for b in all_boxes)
            x1 = max(b[2] for b in all_boxes)
            y1 = max(b[3] for b in all_boxes)
            composites = [c.crop((x0, y0, x1, y1)) for c in composites]

        frames = [c.resize((c.width * SCALE, c.height * SCALE), Image.NEAREST) for c in composites]
        out = ASSETS_DIR / "ui" / filename
        if len(frames) > 1:
            bg = [Image.new("RGB", f.size, (255, 255, 255)) for f in frames]
            for b, f in zip(bg, frames):
                b.paste(f, (0, 0), f)
            bg[0].save(out, save_all=True, append_images=bg[1:], duration=400, loop=0)
        else:
            frames[0].save(out)
        files[filename] = out
    pyboy.stop()
    return files


def render_assets(terrain_hits, item_hits, monster_hits):
    for sub in ("terrain", "items", "monsters"):
        (ASSETS_DIR / sub).mkdir(parents=True, exist_ok=True)

    pyboy = PyBoy(str(ROM), window="null")

    def load(path):
        with open(path, "rb") as f:
            pyboy.load_state(f)
        for _ in range(30):
            pyboy.tick()

    terrain_files = {}
    terrain_tiles = {}
    for raw, (state_path, row, col) in sorted(terrain_hits.items()):
        load(state_path)
        img = pyboy.screen.image.convert("RGB")
        out = ASSETS_DIR / "terrain" / f"{raw:02x}.png"
        crop_cell(img, row, col).save(out)
        terrain_files[raw] = out
        terrain_tiles[raw] = bg_tiles_at(pyboy.memory, row, col)

    item_files = {}
    item_tiles = {}
    for item_type, (state_path, row, col, _closed) in sorted(item_hits.items()):
        load(state_path)
        img = pyboy.screen.image.convert("RGB")
        out = ASSETS_DIR / "items" / f"{item_type:02x}.png"
        crop_cell(img, row, col).save(out)
        item_files[item_type] = out
        item_tiles[item_type] = bg_tiles_at(pyboy.memory, row, col)

    def flatten_white(rgba_img):
        bg = Image.new("RGB", rgba_img.size, (255, 255, 255))
        bg.paste(rgba_img, (0, 0), rgba_img)
        return bg

    monster_files = {}
    monster_sprites = {}
    monster_animated = {}
    for (mtype, cls), state_path in sorted(monster_hits.items()):
        load(state_path)
        frame1, sprites1 = crop_oam_monster(pyboy.memory, mtype, cls)
        if frame1 is None:
            continue
        for _ in range(16):
            pyboy.tick()
        frame2, sprites2 = crop_oam_monster(pyboy.memory, mtype, cls)

        # Compare tile+attr content (not position) to tell a real blink-toggle change from
        # a static standing pose - a differently-sized-but-pixel-identical GIF would
        # otherwise "animate" between two frames that look the same (user-reported for
        # Minotaur/Death/Tarantula: no visible change, because the struct's offset $04/$05
        # blink fields happen to be 0 for those classes - see Monster System).
        content1 = sorted((tile, attr) for (_i, _y, _x, tile, attr) in sprites1)
        content2 = sorted((tile, attr) for (_i, _y, _x, tile, attr) in sprites2) if sprites2 else None
        animated = content2 is not None and content1 != content2

        out = ASSETS_DIR / "monsters" / f"type{mtype:02x}_class{cls}.gif"
        if animated and frame2 is not None and frame2.size == frame1.size:
            flat1, flat2 = flatten_white(frame1), flatten_white(frame2)
            flat1.save(out, save_all=True, append_images=[flat2], duration=400, loop=0)
        else:
            out = out.with_suffix(".png")
            flatten_white(frame1).save(out)
        monster_files[(mtype, cls)] = out
        monster_sprites[(mtype, cls)] = (sprites1, sprites2)
        monster_animated[(mtype, cls)] = animated

    pyboy.stop()
    return terrain_files, terrain_tiles, item_files, item_tiles, monster_files, monster_sprites, monster_animated


def rel(path: Path) -> str:
    return path.relative_to(WIKI_ROOT).as_posix()


def format_bg_tiles(tiles_and_mode):
    tiles, addressing = tiles_and_mode
    unique = len(set(tiles))
    ids = ",".join(f"${t:02x}" for t in tiles)
    return f"{unique} unique ({ids}, {addressing})"


def format_oam_sprites(sprites_frame1):
    if not sprites_frame1:
        return "no sprite found here"
    parts = [f"${tile:02x}/attr ${attr:02x}" for (_i, _y, _x, tile, attr) in sprites_frame1]
    return f"{len(sprites_frame1)} sprite(s): " + "; ".join(parts)


def write_glossary(
    terrain_hits, terrain_files, terrain_tiles,
    item_hits, item_files, item_tiles,
    monster_hits, monster_files, monster_sprites, monster_animated,
    ui_overlay_files,
):
    lines = []
    lines.append("# Sprite Glossary")
    lines.append("")
    lines.append(
        "Every raw ID below shows the graphic exactly as the game renders it - cropped "
        "directly from a real savestate screenshot, not decoded from ROM graphics data "
        "(see `tools/sprite_atlas.py` for why: the room's raw terrain byte isn't the "
        "background tilemap ID directly, so there's a translation step that hasn't been "
        "reverse-engineered yet; scraping the rendered pixels sidesteps that gap)."
    )
    lines.append("")
    lines.append(
        "Auto-generated by `tools/sprite_atlas.py` by scanning every savestate under "
        "`scratch/states/`. Re-run it after adding new savestates (e.g. from "
        "`tools/autowalker.py`) to pick up anything newly captured - it will not "
        "overwrite entries for IDs it already has an image for from a previous run "
        "unless you delete the file first."
    )
    lines.append("")
    lines.append(
        "**Caveat:** a few crops may show a blank/dark square instead of real art. The "
        "scanner reads the logical room data in WRAM directly, which always holds the "
        "real byte - but the *visual* tilemap only draws tiles the darkness/fog-of-war "
        "system has actually revealed so far (see [Dungeon Mechanics](Dungeon-Mechanics) "
        "\"Darkness / torch visibility\"). If the automated scan happened to grab a "
        "savestate before the player visually reached that spot, the crop shows "
        "undrawn/dark fog rather than the tile's real graphic. Re-running against a "
        "savestate where that cell has actually been seen fixes it."
    )
    lines.append("")

    lines.append("## Map / terrain tiles")
    lines.append("")
    lines.append(
        "**\"BG tiles\" column:** the actual hardware background-tilemap tile IDs "
        "underneath this cell (2x2 real 8x8 tiles per logical 16x16 cell), read directly "
        "from `$9800` - i.e. ground truth for how many *distinct* tiles are actually "
        "stacked/arranged here, independent of the flattened screenshot crop. This is "
        "**not** the room's raw terrain byte translated to graphics (that mapping is "
        "still unsolved, see the caveat above) - it's simply what's physically in VRAM."
    )
    lines.append("")
    lines.append("| Image | Raw ID | BG tiles | Identified as | Confidence | Source |")
    lines.append("|---|---|---|---|---|---|")
    for raw in sorted(terrain_hits):
        if raw not in terrain_files:
            continue
        state_path, row, col = terrain_hits[raw]
        name, conf = TERRAIN_NAMES.get(raw, ("Unknown", "Unidentified"))
        img_rel = rel(terrain_files[raw])
        src = state_path.relative_to(PROJECT_ROOT).as_posix()
        tiles_desc = format_bg_tiles(terrain_tiles[raw])
        lines.append(f"| ![]({img_rel}) | `${raw:02x}` | {tiles_desc} | {name} | {conf} | `{src}` ({row},{col}) |")
    lines.append("")

    lines.append("## Items")
    lines.append("")
    lines.append(
        "Item/chest floor icons are background tiles too (the `$d500` overlay system "
        "swaps tilemap entries, see [Dungeon Mechanics](Dungeon-Mechanics)), so the same "
        "BG-tile ground truth applies here as for terrain above. The scanner prefers an "
        "*exposed* sighting (chest already opened, or a plain floor drop) over a "
        "still-closed chest, since a closed chest renders as the chest graphic, not the "
        "item's own icon - a row marked \"still a closed chest\" below means no exposed "
        "sighting of that item type exists in any scanned savestate yet, so the crop shows "
        "the chest, not the item. Separately, some item types (confirmed for `$05`) use a "
        "generic \"unidentified scroll\" ground icon shared by several different effects - "
        "see [Item System](Item-System) \"A generic 'unidentified scroll' ground icon\" - "
        "so even an exposed crop isn't always the item's own unique art."
    )
    lines.append("")
    lines.append("| Image | Type ID | BG tiles | Identified as | Confidence | Source |")
    lines.append("|---|---|---|---|---|---|")
    for item_type in sorted(item_hits):
        if item_type not in item_files:
            continue
        state_path, row, col, closed = item_hits[item_type]
        name, conf = ITEM_NAMES.get(item_type, ("Unknown", "Unidentified"))
        if closed:
            conf = f"{conf} - **still a closed chest, not the item's own icon**"
        img_rel = rel(item_files[item_type])
        src = state_path.relative_to(PROJECT_ROOT).as_posix()
        tiles_desc = format_bg_tiles(item_tiles[item_type])
        lines.append(f"| ![]({img_rel}) | `${item_type:02x}` | {tiles_desc} | {name} | {conf} | `{src}` ({row},{col}) |")
    lines.append("")

    lines.append("## Monsters")
    lines.append("")
    lines.append(
        "Animated (2-frame GIF, 16 ticks apart) where the blink-toggle struct field "
        "(offset `$04`/`$05`, see [Monster System](Monster-System)) actually changes the "
        "sprite in that window; falls back to a static PNG otherwise. **\"OAM sprites\" "
        "column:** the exact hardware sprite count and VRAM tile ID/attribute for each "
        "one composing frame 1 - read directly from OAM, not inferred from pixels, so "
        "it's unambiguous whether one, two, or more sprites are stacked here."
    )
    lines.append("")
    lines.append("| Image | Type | Class | OAM sprites (frame 1) | Identified as | Confidence | Source |")
    lines.append("|---|---|---|---|---|---|---|")
    for (mtype, cls) in sorted(monster_hits):
        if (mtype, cls) not in monster_files:
            continue
        state_path = monster_hits[(mtype, cls)]
        name, conf = MONSTER_NAMES.get((mtype, cls), ("Unknown", "Unidentified"))
        img_rel = rel(monster_files[(mtype, cls)])
        src = state_path.relative_to(PROJECT_ROOT).as_posix()
        sprites1, _sprites2 = monster_sprites[(mtype, cls)]
        sprites_desc = format_oam_sprites(sprites1)
        if not monster_animated.get((mtype, cls), False):
            conf = f"{conf} - static PNG, no blink-toggle change observed over 16 ticks"
        lines.append(f"| ![]({img_rel}) | `${mtype:02x}` | `{cls}` | {sprites_desc} | {name} | {conf} | `{src}` |")
    lines.append("")

    lines.append("## UI overlay / cursor sprites")
    lines.append("")
    lines.append(
        "Rendered straight from VRAM OBJ tile data (not a screenshot crop), so these show "
        "the graphic in isolation with no monster/background layered behind it - see "
        "`render_ui_overlay` in `tools/sprite_atlas.py`. Found while investigating the "
        "Crab capture above."
    )
    lines.append("")
    lines.append("| Image | VRAM tile(s) | Description | Confidence | Source |")
    lines.append("|---|---|---|---|---|")
    for filename, tile_indices, _flips, _cols, desc, conf, state_rel in UI_OVERLAY_ENTRIES:
        if filename not in ui_overlay_files:
            continue
        img_rel = f"assets/sprites/ui/{filename}"
        tiles_desc = ", ".join(f"${t:02x}" for t in tile_indices)
        lines.append(f"| ![]({img_rel}) | `{tiles_desc}` | {desc} | {conf} | `{state_rel}` |")
    lines.append("")

    lines.append("## Menu sprites, fonts, misc")
    lines.append("")
    lines.append(
        "Hand-curated full-screen captures (not auto-scanned - these live in specific "
        "`$c125` UI states, not the dungeon tile grid or monster array). Add more rows to "
        "`MISC_ENTRIES` in `tools/sprite_atlas.py` and drop the matching PNG into "
        "`wiki/assets/sprites/misc/` as more screens get identified; no dedicated font "
        "glyph table or standalone menu-icon crops exist yet."
    )
    lines.append("")
    lines.append("| Image | State | Description | Confidence |")
    lines.append("|---|---|---|---|")
    for filename, state_desc, desc, conf in MISC_ENTRIES:
        img_rel = f"assets/sprites/misc/{filename}"
        lines.append(f"| ![]({img_rel}) | `{state_desc}` | {desc} | {conf} |")
    lines.append("")

    lines.append("## Unknown / not yet categorized")
    lines.append("")
    uncategorized_terrain = [r for r in terrain_hits if r not in TERRAIN_NAMES]
    uncategorized_items = [i for i in item_hits if i not in ITEM_NAMES]
    if uncategorized_terrain or uncategorized_items:
        lines.append(
            f"{len(uncategorized_terrain)} terrain ID(s) and {len(uncategorized_items)} "
            "item ID(s) above have no name yet (shown as \"Unknown\" in their table) - "
            "see [Open Questions](Open-Questions) for what's needed to identify them."
        )
    else:
        lines.append("Nothing outstanding right now - every scanned ID has at least a candidate name.")
    lines.append("")

    GLOSSARY_PATH.write_text("\n".join(lines))


if __name__ == "__main__":
    print("Scanning savestates...")
    terrain_hits, item_hits, monster_hits = build_index()
    print(f"Found {len(terrain_hits)} terrain IDs, {len(item_hits)} item types, {len(monster_hits)} monster (type,class) pairs")

    print("Rendering crops...")
    (terrain_files, terrain_tiles, item_files, item_tiles,
     monster_files, monster_sprites, monster_animated) = render_assets(terrain_hits, item_hits, monster_hits)
    ui_overlay_files = render_ui_overlays()

    print("Writing glossary...")
    write_glossary(
        terrain_hits, terrain_files, terrain_tiles,
        item_hits, item_files, item_tiles,
        monster_hits, monster_files, monster_sprites, monster_animated,
        ui_overlay_files,
    )
    print(f"Done -> {GLOSSARY_PATH}")
