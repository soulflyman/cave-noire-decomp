"""Pure grid-walkability and BFS pathing logic for tools/autowalker_smart.py - no PyBoy
dependency, so it can be reasoned about (and unit-tested) in isolation from the emulator.

Operates on the grid[row][col] of tile_grid.Cell objects produced by
tile_grid.read_viewport_grid()/read_room_grid() - see that module's docstring for how a raw
terrain byte vs. an item-overlay byte is distinguished (Cell.is_item).
"""
from collections import deque

# Confirmed-safe-to-walk-on terrain IDs (see tools/sprite_index.yaml). Deliberately NOT the
# same as known_ids.known_terrain_ids() - that set means "we've identified what this ID is,"
# which includes every wall, pillar, and lava ID. Walkability is a narrower, hand-curated
# claim.
WALKABLE = {0x00, 0x0F, 0x10, 0x11, 0x14, 0x15, 0x16, 0x17, 0x24}

# sprite_index.yaml itself says the general collision rule for $09 is still open (confirmed
# walkable in only one specific room so far) - try it rather than ruling it out, but don't
# assume it always works (see the bump-and-reroute fallback in autowalker_smart.py).
ATTEMPT_WALKABLE = {0x09}

# Lethal - never pathed onto, full stop, regardless of any bump/retry logic.
HAZARD = {0x19, 0x1A, 0x1B}

# Walkable, but drops a floor (fall damage) - callers may want to avoid routing through
# these except when the current goal actually wants to descend.
HOLE = {0x0E}

DIRECTIONS = {
    "up": (-1, 0),
    "down": (1, 0),
    "left": (0, -1),
    "right": (0, 1),
}


def is_walkable(cell, blocked: set[tuple[int, int]] | None = None, pos: tuple[int, int] | None = None) -> bool:
    if blocked and pos in blocked:
        return False
    if cell.is_item:
        # Exposed items never block movement (confirmed in wiki/Dungeon-Mechanics.md's
        # chest/item pickup flow - walking onto one is how you collect it). A still-closed
        # chest is different: the wiki describes the same adjacent-approach +
        # direction-select + A flow as targeting a monster, implying it blocks movement the
        # same way - never confirmed walkable, so treat it as solid like a monster.
        return not cell.closed_chest
    if cell.raw in HAZARD:
        return False
    return cell.raw in WALKABLE or cell.raw in ATTEMPT_WALKABLE


def find_path(
    grid: list[list],
    start: tuple[int, int],
    target: tuple[int, int],
    blocked: set[tuple[int, int]] | None = None,
) -> list[str] | None:
    """BFS from start to target over grid[row][col] Cell objects. Returns the list of
    direction names to walk, or None if target is unreachable. Both start and target are
    (row, col) and must be in-bounds; target's own walkability isn't checked (it's fine to
    path onto e.g. a monster-occupied cell as the final destination for a FIGHT goal)."""
    height = len(grid)
    width = len(grid[0]) if height else 0
    if not (0 <= start[0] < height and 0 <= start[1] < width):
        return None
    if start == target:
        return []

    visited = {start}
    queue = deque([(start, [])])
    while queue:
        (row, col), path = queue.popleft()
        for direction, (drow, dcol) in DIRECTIONS.items():
            nrow, ncol = row + drow, col + dcol
            if not (0 <= nrow < height and 0 <= ncol < width):
                continue
            npos = (nrow, ncol)
            if npos in visited:
                continue
            if npos != target and not is_walkable(grid[nrow][ncol], blocked, npos):
                continue
            new_path = path + [direction]
            if npos == target:
                return new_path
            visited.add(npos)
            queue.append((npos, new_path))
    return None


def adjacent_cells(pos: tuple[int, int]) -> list[tuple[int, int]]:
    row, col = pos
    return [(row + drow, col + dcol) for drow, dcol in DIRECTIONS.values()]


def manhattan(a: tuple[int, int], b: tuple[int, int]) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


_DELTA_TO_DIRECTION = {delta: name for name, delta in DIRECTIONS.items()}


def direction_for_delta(delta: tuple[int, int]) -> str | None:
    return _DELTA_TO_DIRECTION.get(delta)


def find_nearest(
    grid: list[list],
    start: tuple[int, int],
    predicate,
    blocked: set[tuple[int, int]] | None = None,
) -> tuple[list[str] | None, tuple[int, int] | None]:
    """BFS from start to the nearest cell where predicate(cell, pos) is True (pos != start).
    A matching cell is a valid destination even if it wouldn't otherwise be walkable (e.g.
    searching for a specific monster's own tile) - but cells along the way still have to be
    walkable to be traversed. Returns (path, matched_pos), or (None, None) if nothing
    matches anything reachable."""
    height = len(grid)
    width = len(grid[0]) if height else 0
    if not (0 <= start[0] < height and 0 <= start[1] < width):
        return None, None

    visited = {start}
    queue = deque([(start, [])])
    while queue:
        (row, col), path = queue.popleft()
        for direction, (drow, dcol) in DIRECTIONS.items():
            nrow, ncol = row + drow, col + dcol
            if not (0 <= nrow < height and 0 <= ncol < width):
                continue
            npos = (nrow, ncol)
            if npos in visited:
                continue
            cell = grid[nrow][ncol]
            is_target = predicate(cell, npos)
            if not is_target and not is_walkable(cell, blocked, npos):
                continue
            new_path = path + [direction]
            if is_target:
                return new_path, npos
            visited.add(npos)
            queue.append((npos, new_path))
    return None, None
