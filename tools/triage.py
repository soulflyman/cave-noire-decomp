#!/usr/bin/env python3
"""Local triage tool for reviewing what tools/autowalker.py and tools/autowalker_smart.py
have dumped into scratch/ - screenshots, detail JSON, and savestates for every
not-yet-identified terrain/item/monster/dispatcher-state ID either bot has seen.

This is a *review* aid, not an auto-promotion pipeline: it never writes to
tools/sprite_index.yaml (that stays hand-edited only, per CLAUDE.md), discoveries.jsonl, or
seen.json. Tags/comments/status go into a small triage.json sidecar living in the same
source directory as the discoveries it annotates, so each bot's output folder stays
self-contained. The only thing it *acts* on is a temporary, bot-free PyBoy instance, either
to render a missing screenshot on demand or to open a passive, human-controlled viewer
window on a chosen savestate.

Usage:
    source .venv/bin/activate
    python3 tools/triage.py [--port 8765] [--rom PATH] [--dir LABEL:PATH ...]

Then open http://localhost:8765/ in a browser. Stop with Ctrl-C.
"""
import argparse
import io
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import known_ids  # noqa: E402
import sprite_index  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROM = PROJECT_ROOT / "rom" / "Cave Noire (Japan).gb"
TRIAGE_FILE_NAME = "triage.json"

# Default source directories for the two existing bots - see tools/autowalker.py (flat) and
# tools/autowalker_smart.py (nested under its self-contained out-dir). Either may not exist
# yet; that's normal, not an error - sources are scanned only if present.
DEFAULT_SOURCES = [
    ("autowalker", PROJECT_ROOT / "scratch" / "states" / "autowalker"),
    ("autowalker2", PROJECT_ROOT / "scratch" / "autowalker2" / "discoveries"),
]

QUEST_TYPE_NAMES = {1: "Monster", 2: "Gold", 3: "Orb", 4: "Fairy"}

# Each addressable grid cell is a 16x16px block with zero camera offset (see
# tools/tile_grid.py's module docstring) - row/col map directly to pixel position.
CELL_SIZE = 16
HIGHLIGHT_MARGIN = 3  # draw the box this many px outside the cell on every side
HIGHLIGHT_COLOR = (255, 0, 0, 255)

# Categories with a meaningful place in sprite_index.yaml - the only ones the UI offers a
# paste-ready YAML snippet for. $c100/$c125/quest/bonus-feature knowledge lives in wiki/
# prose instead (see CLAUDE.md), so no snippet is offered for those.
YAML_SNIPPET_CATEGORIES = {"terrain_id", "item_type", "monster_type"}

STATUSES = ["unreviewed", "confirmed", "rejected", "needs-retest"]


# --- Data loading (read-only against the bots' own files) --------------------------------
def read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            lines.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # tolerate a truncated last line from an interrupted run
    return lines


def load_triage(dir_path: Path) -> dict:
    path = dir_path / TRIAGE_FILE_NAME
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def save_triage_entry(dir_path: Path, state_file: str, status: str, tags: list, note: str) -> dict:
    data = load_triage(dir_path)
    entry = {
        "status": status,
        "tags": tags,
        "note": note,
        "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    data[state_file] = entry
    tmp_path = dir_path / f".{TRIAGE_FILE_NAME}.tmp"
    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp_path, dir_path / TRIAGE_FILE_NAME)
    return entry


def resolve_identity(category: str, detail: dict) -> dict:
    """Looks the detail fields up against sprite_index.yaml (via sprite_index.py) so the
    reviewer sees the real name/confidence - or a c125 state's documented meaning - inline,
    instead of having to cross-reference the YAML/known_ids.py by hand."""
    try:
        if category == "terrain_id":
            tid = int(detail["raw"], 16)
            name, confidence = sprite_index.terrain_names().get(tid, (None, None))
            return {"id": hex(tid), "name": name, "confidence": confidence}
        if category == "item_type":
            iid = int(detail["item_type"], 16)
            name, confidence = sprite_index.item_names().get(iid, (None, None))
            return {"id": hex(iid), "name": name, "confidence": confidence}
        if category == "monster_type":
            mtype = int(detail["monster_type"], 16)
            cls = detail["class"]
            name, confidence = sprite_index.monster_names().get((mtype, cls), (None, None))
            class_name = sprite_index.class_names().get(cls)
            return {"id": f"{hex(mtype)},{cls}", "name": name, "confidence": confidence, "class_name": class_name}
        if category == "c125_state":
            return {"description": known_ids.C125_STATES.get(detail.get("c125"))}
        if category == "quest_combo":
            return {"quest_name": QUEST_TYPE_NAMES.get(detail.get("quest_type"))}
    except (KeyError, ValueError):
        pass
    return {}


def load_source_entries(label: str, dir_path: Path) -> list[dict]:
    if not dir_path.is_dir():
        return []
    raw_lines = read_jsonl(dir_path / "discoveries.jsonl")
    triage = load_triage(dir_path)

    # discovery_pc_context lines have no state_file of their own - index by tick so they
    # can be attached to whichever real discovery(ies) fired on the same tick.
    pc_context_by_tick: dict[int, list[dict]] = {}
    main_lines = []
    for line in raw_lines:
        if line.get("category") == "discovery_pc_context":
            pc_context_by_tick.setdefault(line.get("tick"), []).append(
                {"pc": line.get("pc"), "pc_named": line.get("pc_named")}
            )
        else:
            main_lines.append(line)

    entries = []
    for line in main_lines:
        state_file = line.get("state_file")
        detail = {k: v for k, v in line.items() if k not in ("tick", "category", "state_file")}
        png_name = state_file.rsplit(".", 1)[0] + ".png" if state_file else None
        entries.append(
            {
                "source": label,
                "category": line.get("category"),
                "tick": line.get("tick"),
                "state_file": state_file,
                "detail": detail,
                "identity": resolve_identity(line.get("category"), detail),
                "pc_context": pc_context_by_tick.get(line.get("tick"), []),
                "has_screenshot": bool(png_name and (dir_path / png_name).is_file()),
                "png_name": png_name,
                "annotation": triage.get(
                    state_file, {"status": "unreviewed", "tags": [], "note": "", "reviewed_at": None}
                ),
                "yaml_eligible": line.get("category") in YAML_SNIPPET_CATEGORIES,
            }
        )
    return entries


# --- Bot-free PyBoy actions ----------------------------------------------------------------
def highlight_cell(png_bytes: bytes, row: int, col: int) -> bytes:
    """Draws a red outline a few pixels outside the given grid cell, so the reviewer sees
    exactly which tile/sprite a discovery was about instead of having to guess from a
    screenshot of the whole room."""
    from PIL import Image, ImageDraw

    image = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    draw = ImageDraw.Draw(image)
    x0, y0 = col * CELL_SIZE - HIGHLIGHT_MARGIN, row * CELL_SIZE - HIGHLIGHT_MARGIN
    x1, y1 = x0 + CELL_SIZE + 2 * HIGHLIGHT_MARGIN - 1, y0 + CELL_SIZE + 2 * HIGHLIGHT_MARGIN - 1
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(image.width - 1, x1), min(image.height - 1, y1)
    draw.rectangle([x0, y0, x1, y1], outline=HIGHLIGHT_COLOR, width=2)
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def render_screenshot(rom_path: Path, state_path: Path) -> None:
    from pyboy import PyBoy

    pyboy = PyBoy(str(rom_path), window="null", sound_emulated=False)
    try:
        with open(state_path, "rb") as f:
            pyboy.load_state(f)
        pyboy.tick()  # one frame so the just-loaded state is actually on screen
        pyboy.screen.image.save(state_path.with_suffix(".png"))
    finally:
        pyboy.stop()


def replay_main(rom_path: Path, state_path: Path) -> None:
    """Passive viewer: loads the chosen savestate into a real SDL2 window and just ticks
    the emulator, never sending its own input - the window's own keyboard focus drives
    PyBoy's input handling, so the user gets manual control from the exact frame the
    discovery happened. Deliberately NOT tools/autowalker.py --render --state X, which
    would resume the bot's own decision loop and walk away from the moment within ~1s."""
    from pyboy import PyBoy

    pyboy = PyBoy(str(rom_path), window="SDL2", sound_emulated=False)
    try:
        with open(state_path, "rb") as f:
            pyboy.load_state(f)
    except Exception as exc:
        print(f"Failed to load {state_path}: {exc}", file=sys.stderr)
        pyboy.stop()
        return
    while pyboy.tick():
        pass
    pyboy.stop()


# --- HTTP server -----------------------------------------------------------------------------
class TriageHandler(BaseHTTPRequestHandler):
    sources: list[tuple[str, Path]] = []
    rom_path: Path = DEFAULT_ROM
    script_path: Path = Path(__file__).resolve()

    def _source_dir(self, label: str) -> Path | None:
        for src_label, path in self.sources:
            if src_label == label:
                return path
        return None

    def _send_json(self, code: int, payload) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        return json.loads(self.rfile.read(length))

    def log_message(self, fmt, *args):  # quieter default logging
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self._send_bytes(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if parsed.path == "/api/entries":
            entries = []
            for label, path in self.sources:
                entries.extend(load_source_entries(label, path))
            self._send_json(200, entries)
            return
        if parsed.path == "/api/sources":
            # Configured source labels, independent of whether any discoveries have
            # happened yet - a fresh run still has a live.png to show in the live view
            # before its first discovery exists.
            self._send_json(200, [label for label, _ in self.sources])
            return
        if parsed.path.startswith("/img/"):
            self._serve_image(parsed.path, parse_qs(parsed.query))
            return
        self._send_json(404, {"error": "not found"})

    def _serve_image(self, url_path: str, query: dict) -> None:
        parts = unquote(url_path).split("/", 3)  # "", "img", "<source>", "<filename>"
        if len(parts) != 4:
            self._send_json(400, {"error": "bad path"})
            return
        _, _, label, filename = parts
        src_dir = self._source_dir(label)
        if src_dir is None:
            self._send_json(404, {"error": "unknown source"})
            return
        root = src_dir.resolve()
        candidate = (root / filename).resolve()
        if root not in candidate.parents or not candidate.is_file():
            self._send_json(404, {"error": "no image"})
            return
        image_bytes = candidate.read_bytes()
        row = query.get("hl_row", [None])[0]
        col = query.get("hl_col", [None])[0]
        if row is not None and col is not None:
            try:
                image_bytes = highlight_cell(image_bytes, int(row), int(col))
            except (ValueError, OSError):
                pass  # bad/garbled query params or image - just serve the plain screenshot
        self._send_bytes(200, image_bytes, "image/png")

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json(400, {"error": "bad json"})
            return

        if parsed.path == "/api/annotate":
            self._handle_annotate(body)
        elif parsed.path == "/api/render_screenshot":
            self._handle_render_screenshot(body)
        elif parsed.path == "/api/replay":
            self._handle_replay(body)
        else:
            self._send_json(404, {"error": "not found"})

    def _resolve_state_path(self, body: dict) -> Path | None:
        src_dir = self._source_dir(body.get("source", ""))
        state_file = body.get("state_file")
        if src_dir is None or not state_file:
            return None
        candidate = (src_dir.resolve() / state_file).resolve()
        if src_dir.resolve() not in candidate.parents or not candidate.is_file():
            return None
        return candidate

    def _handle_annotate(self, body: dict) -> None:
        src_dir = self._source_dir(body.get("source", ""))
        state_file = body.get("state_file")
        if src_dir is None or not state_file:
            self._send_json(400, {"error": "unknown source/state_file"})
            return
        status = body.get("status", "unreviewed")
        if status not in STATUSES:
            self._send_json(400, {"error": f"status must be one of {STATUSES}"})
            return
        entry = save_triage_entry(src_dir, state_file, status, body.get("tags", []), body.get("note", ""))
        self._send_json(200, entry)

    def _handle_render_screenshot(self, body: dict) -> None:
        state_path = self._resolve_state_path(body)
        if state_path is None:
            self._send_json(400, {"error": "unknown source/state_file"})
            return
        try:
            render_screenshot(self.rom_path, state_path)
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, {"ok": True})

    def _handle_replay(self, body: dict) -> None:
        state_path = self._resolve_state_path(body)
        if state_path is None:
            self._send_json(400, {"error": "unknown source/state_file"})
            return
        # Detached subprocess, not an in-process call: the SDL2 window needs to stay open
        # for as long as the human wants to look at it, and the server must keep answering
        # other requests in the meantime.
        subprocess.Popen(
            [sys.executable, str(self.script_path), "--replay-state", str(state_path), "--rom", str(self.rom_path)],
            cwd=str(PROJECT_ROOT),
        )
        self._send_json(200, {"ok": True})


def parse_dir_arg(value: str) -> tuple[str, Path]:
    label, _, path = value.partition(":")
    if not path:
        raise argparse.ArgumentTypeError("--dir expects LABEL:PATH")
    return label, Path(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--rom", default=str(DEFAULT_ROM))
    parser.add_argument(
        "--dir", dest="dirs", action="append", type=parse_dir_arg, default=None, help="Repeatable LABEL:PATH"
    )
    parser.add_argument("--replay-state", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()

    rom_path = Path(args.rom)

    if args.replay_state:
        replay_main(rom_path, Path(args.replay_state))
        return

    if not rom_path.is_file():
        print(f"ROM not found: {rom_path}")
        sys.exit(1)

    sources = args.dirs if args.dirs else DEFAULT_SOURCES
    present = [(label, path) for label, path in sources if path.is_dir()]
    missing = [(label, path) for label, path in sources if not path.is_dir()]
    for label, path in missing:
        print(f"(skipping source '{label}': {path} does not exist yet)")
    if not present:
        print("No source directories exist yet - run one of the bots first.")

    TriageHandler.sources = present
    TriageHandler.rom_path = rom_path

    server = ThreadingHTTPServer(("127.0.0.1", args.port), TriageHandler)
    print(f"Triage tool running at http://127.0.0.1:{args.port}/  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


PAGE_HTML = r"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Cave Noire - discovery triage</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 1.5rem; background: #15161a; color: #e6e6e6; }
  h1 { font-size: 1.3rem; }
  #controls { display: flex; gap: 0.75rem; margin-bottom: 1rem; flex-wrap: wrap; }
  #controls select, #controls input { background: #23242a; color: #e6e6e6; border: 1px solid #3a3b42; padding: 0.3rem; }
  #count { opacity: 0.7; font-size: 0.85rem; }
  .live-row { display: flex; gap: 0.75rem; margin-bottom: 1rem; flex-wrap: wrap; }
  .live-tile { background: #1f2024; border: 1px solid #333; border-radius: 6px; padding: 0.5rem; width: 220px; }
  .live-tile img { width: 100%; image-rendering: pixelated; background: #000; border-radius: 4px; }
  .live-tile .placeholder { width: 100%; aspect-ratio: 160/144; background: #000; display: flex; align-items: center;
                            justify-content: center; color: #666; font-size: 0.7rem; border-radius: 4px; text-align: center; }
  .live-tile .meta { text-align: center; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 0.75rem; }
  .card { background: #1f2024; border: 1px solid #333; border-radius: 6px; padding: 0.6rem; }
  .card img { width: 100%; image-rendering: pixelated; background: #000; border-radius: 4px; }
  .placeholder { width: 100%; aspect-ratio: 160/144; background: #000; display: flex; align-items: center;
                 justify-content: center; color: #666; font-size: 0.75rem; border-radius: 4px; }
  .cat { font-weight: 600; }
  .meta { font-size: 0.75rem; opacity: 0.75; margin: 0.2rem 0; }
  pre.detail { font-size: 0.7rem; background: #111; padding: 0.4rem; border-radius: 4px; overflow-x: auto; margin: 0.3rem 0; }
  .badge { display: inline-block; padding: 0.05rem 0.4rem; border-radius: 3px; font-size: 0.7rem; margin-left: 0.3rem; }
  .known { background: #1c4a2a; }
  .unknown { background: #4a1c1c; }
  textarea { width: 100%; background: #111; color: #e6e6e6; border: 1px solid #3a3b42; font-size: 0.8rem; }
  .row { display: flex; gap: 0.4rem; margin: 0.3rem 0; }
  button { cursor: pointer; }
  .yaml { font-size: 0.7rem; background: #0e2a0e; padding: 0.4rem; border-radius: 4px; white-space: pre-wrap; }
</style>
</head>
<body>
<h1>Cave Noire - discovery triage</h1>
<div id="controls">
  <select id="f-source"><option value="">all sources</option></select>
  <select id="f-category"><option value="">all categories</option></select>
  <select id="f-status"><option value="">all statuses</option></select>
  <input id="f-text" placeholder="search note/detail...">
  <span id="count"></span>
  <span class="meta" id="refresh-status"></span>
</div>
<div class="live-row" id="live-row"></div>
<div class="grid" id="grid"></div>
<script>
let ENTRIES = [];
const AUTO_REFRESH_MS = 12000;

function cardKey(e) {
  return e.source + '::' + e.state_file;
}

// A card counts as "busy" - and is left alone by auto-refresh - if the user has focus
// somewhere inside it, or has typed something into it that hasn't been saved yet. Without
// this, a periodic refresh would blow away whatever they're mid-typing by replacing the
// whole card's DOM.
function isCardBusy(card) {
  if (card.dataset.dirty === '1') return true;
  return card.contains(document.activeElement) && document.activeElement !== document.body;
}

async function load() {
  const res = await fetch('/api/entries');
  ENTRIES = await res.json();
  populateFilters();
  render();
  document.getElementById('refresh-status').textContent = 'auto-refreshing every ' + (AUTO_REFRESH_MS / 1000) + 's';
}

async function refreshEntries() {
  let newEntries;
  try {
    const res = await fetch('/api/entries');
    newEntries = await res.json();
  } catch (err) {
    return; // network hiccup - just try again on the next tick
  }
  ENTRIES = newEntries;
  reconcile(newEntries);
}

function reconcile(newEntries) {
  const grid = document.getElementById('grid');
  const existingByKey = {};
  grid.querySelectorAll('.card').forEach(c => { existingByKey[c.dataset.key] = c; });

  const seenKeys = new Set();
  let visibleCount = 0;
  for (const e of newEntries) {
    const key = cardKey(e);
    const existing = existingByKey[key];
    const shouldShow = matches(e);

    if (!shouldShow) {
      if (existing) existing.remove();
      continue;
    }
    seenKeys.add(key);
    visibleCount++;

    if (existing && isCardBusy(existing)) {
      continue; // leave the in-progress edit exactly as the user left it
    }
    const fresh = renderCard(e);
    if (existing) {
      existing.replaceWith(fresh);
    } else {
      grid.appendChild(fresh);
    }
  }
  // Anything still in the DOM at this point that isn't a currently-shown key was either
  // already removed above (filtered out) or belongs to an entry that no longer exists at
  // all (discoveries.jsonl shouldn't normally shrink, but don't leave orphaned cards if it
  // ever does, e.g. a fresh/reset run).
  grid.querySelectorAll('.card').forEach(c => {
    if (!seenKeys.has(c.dataset.key)) c.remove();
  });
  document.getElementById('count').textContent = visibleCount + ' / ' + newEntries.length + ' entries';
}

setInterval(refreshEntries, AUTO_REFRESH_MS);

function populateFilters() {
  const sources = [...new Set(ENTRIES.map(e => e.source))].sort();
  const cats = [...new Set(ENTRIES.map(e => e.category))].sort();
  fillSelect('f-source', sources);
  fillSelect('f-category', cats);
  fillSelect('f-status', {{STATUSES}});
}

function fillSelect(id, values) {
  const sel = document.getElementById(id);
  const current = sel.value;
  sel.querySelectorAll('option[data-dyn]').forEach(o => o.remove());
  for (const v of values) {
    const opt = document.createElement('option');
    opt.value = v; opt.textContent = v; opt.dataset.dyn = '1';
    sel.appendChild(opt);
  }
  sel.value = current;
}

function matches(e) {
  const src = document.getElementById('f-source').value;
  const cat = document.getElementById('f-category').value;
  const status = document.getElementById('f-status').value;
  const text = document.getElementById('f-text').value.toLowerCase();
  if (src && e.source !== src) return false;
  if (cat && e.category !== cat) return false;
  if (status && e.annotation.status !== status) return false;
  if (text) {
    const haystack = (e.note_search || '') + JSON.stringify(e.detail) + JSON.stringify(e.identity);
    if (!haystack.toLowerCase().includes(text)) return false;
  }
  return true;
}

function render() {
  const grid = document.getElementById('grid');
  grid.innerHTML = '';
  const visible = ENTRIES.filter(matches);
  document.getElementById('count').textContent = visible.length + ' / ' + ENTRIES.length + ' entries';
  for (const e of visible) grid.appendChild(renderCard(e));
}

function renderCard(e) {
  const card = document.createElement('div');
  card.className = 'card';
  card.dataset.key = cardKey(e);

  const known = e.identity && e.identity.name;
  const hasPos = e.detail && e.detail.row !== undefined && e.detail.col !== undefined;
  const hlQuery = hasPos ? `?hl_row=${e.detail.row}&hl_col=${e.detail.col}` : '';
  const img = e.has_screenshot
    ? `<img src="/img/${e.source}/${e.png_name}${hlQuery}">`
    : `<div class="placeholder">no screenshot yet</div>`;

  const idLine = e.identity && e.identity.id
    ? `<div class="meta">${e.identity.name ? e.identity.name : 'unidentified'} (${e.identity.id})
       <span class="badge ${known ? 'known' : 'unknown'}">${known ? 'known' : 'unknown'}</span></div>`
    : '';

  const pcLine = (e.pc_context && e.pc_context.length)
    ? `<div class="meta">pc: ${e.pc_context.map(p => `${p.pc} (${p.pc_named === null ? '?' : p.pc_named ? 'named' : 'bare'})`).join(', ')}</div>`
    : '';

  card.innerHTML = `
    ${img}
    <div class="cat">${e.category}</div>
    <div class="meta">${e.source} · tick ${e.tick} · ${e.state_file || '(no state file)'}</div>
    ${idLine}
    ${pcLine}
    <pre class="detail">${escapeHtml(JSON.stringify(e.detail))}</pre>
    <div class="row">
      ${e.has_screenshot ? '' : `<button data-action="render">render screenshot</button>`}
      ${e.state_file ? `<button data-action="replay">replay in PyBoy</button>` : ''}
    </div>
    <div class="row">
      <select data-field="status">${statusOptions(e.annotation.status)}</select>
      <input data-field="tags" placeholder="tags, comma-separated" value="${escapeHtml((e.annotation.tags || []).join(', '))}">
    </div>
    <textarea data-field="note" rows="2" placeholder="note...">${escapeHtml(e.annotation.note || '')}</textarea>
    <div class="row">
      <button data-action="save">save</button>
      <span class="meta">${e.annotation.reviewed_at || 'not reviewed yet'}</span>
    </div>
    <div class="yaml-slot"></div>
  `;

  card.querySelector('[data-action="save"]').onclick = () => saveAnnotation(e, card);
  const renderBtn = card.querySelector('[data-action="render"]');
  if (renderBtn) renderBtn.onclick = () => renderScreenshot(e, card);
  const replayBtn = card.querySelector('[data-action="replay"]');
  if (replayBtn) replayBtn.onclick = () => replay(e);

  card.dataset.dirty = '0';
  card.querySelectorAll('[data-field]').forEach(field => {
    field.addEventListener('input', () => { card.dataset.dirty = '1'; });
  });

  updateYamlSlot(e, card);
  return card;
}

function statusOptions(current) {
  return {{STATUSES}}.map(s => `<option value="${s}" ${s === current ? 'selected' : ''}>${s}</option>`).join('');
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function saveAnnotation(e, card) {
  const status = card.querySelector('[data-field="status"]').value;
  const tags = card.querySelector('[data-field="tags"]').value.split(',').map(s => s.trim()).filter(Boolean);
  const note = card.querySelector('[data-field="note"]').value;
  const res = await fetch('/api/annotate', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({source: e.source, state_file: e.state_file, status, tags, note})
  });
  e.annotation = await res.json();
  card.dataset.dirty = '0'; // saved - safe for the next auto-refresh to touch this card again
  updateYamlSlot(e, card);
}

async function renderScreenshot(e, card) {
  await fetch('/api/render_screenshot', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({source: e.source, state_file: e.state_file})
  });
  // Only swap this one card's image, not a full-page reload - a plain load() would wipe
  // out any other card the user happens to be mid-edit on right now.
  e.has_screenshot = true;
  e.png_name = e.state_file.replace(/\.state$/, '.png');
  card.replaceWith(renderCard(e));
}

async function replay(e) {
  await fetch('/api/replay', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({source: e.source, state_file: e.state_file})
  });
}

function updateYamlSlot(e, card) {
  const slot = card.querySelector('.yaml-slot');
  if (!e.yaml_eligible || e.annotation.status !== 'confirmed') { slot.innerHTML = ''; return; }
  const snippet = buildYamlSnippet(e);
  slot.innerHTML = `<div class="yaml">${escapeHtml(snippet)}</div>`;
}

function buildYamlSnippet(e) {
  const note = e.annotation.note || '(describe it)';
  if (e.category === 'terrain_id') {
    return `${e.detail.raw}: {name: "${note}", confidence: "Confirmed live"}`;
  }
  if (e.category === 'item_type') {
    return `${e.detail.item_type}: {name: "${note}", confidence: "Confirmed live"}`;
  }
  if (e.category === 'monster_type') {
    return `"${e.detail.monster_type},${e.detail.class}": {name: "${note}", confidence: "Confirmed live"}`;
  }
  return '';
}

document.getElementById('f-source').onchange = render;
document.getElementById('f-category').onchange = render;
document.getElementById('f-status').onchange = render;
document.getElementById('f-text').oninput = render;

load();
initLive();

const LIVE_REFRESH_MS = 1000;

async function initLive() {
  let sources;
  try {
    const res = await fetch('/api/sources');
    sources = await res.json();
  } catch (err) {
    return;
  }
  const row = document.getElementById('live-row');
  row.innerHTML = '';
  for (const source of sources) {
    const tile = document.createElement('div');
    tile.className = 'live-tile';
    tile.dataset.source = source;
    tile.innerHTML = `
      <img style="display:none">
      <div class="placeholder">no live frame yet</div>
      <div class="meta">${escapeHtml(source)} (live)</div>
    `;
    row.appendChild(tile);
  }
  refreshLiveFrames();
  setInterval(refreshLiveFrames, LIVE_REFRESH_MS);
}

function refreshLiveFrames() {
  document.querySelectorAll('.live-tile').forEach(tile => {
    const source = tile.dataset.source;
    const img = tile.querySelector('img');
    const placeholder = tile.querySelector('.placeholder');
    // Preload off-screen first so a missing frame (bot not running / not started yet)
    // shows the placeholder instead of flashing a broken-image icon over the last frame.
    const probe = new Image();
    probe.onload = () => {
      img.src = probe.src;
      img.style.display = '';
      placeholder.style.display = 'none';
    };
    probe.onerror = () => {
      img.style.display = 'none';
      placeholder.style.display = '';
    };
    probe.src = `/img/${source}/live.png?t=${Date.now()}`;
  });
}
</script>
</body>
</html>
""".replace("{{STATUSES}}", json.dumps(STATUSES))


if __name__ == "__main__":
    main()
