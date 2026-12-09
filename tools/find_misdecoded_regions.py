#!/usr/bin/env python3
"""Deterministic scanner for likely-misdecoded raw-data regions in src/bank_*.asm.

mgbdis disassembles every byte in a bank linearly, including bytes that are actually
data (inline jump tables) rather than code - these come out as a run of nonsense
instructions. The reliable signature for this, confirmed by hand multiple times in this
project (see wiki/Quest-System.md, wiki/Item-System.md): `rst RST_00` is, by this ROM's
own convention, always a computed-jump trampoline (`RST_28` is a different, unrelated
"hl += a" idiom and is NOT followed by data, so it's deliberately excluded here) - so
every byte immediately after it is guaranteed to be inline jump-table data, never
reachable code, up to wherever the table's own entries end.

Finding that end point precisely needs four different strategies, in priority order:

1. **Mask bound (hard fact).** When the instruction immediately before `rst RST_00` is
   `and $NN`, the dispatch index can only ever be one of NN+1 values, so the table has
   *exactly* that many 2-byte entries - no more, no fewer, regardless of what the bytes
   after it look like. This is the most reliable bound available and overrides anything
   else when present. One instruction is allowed to sit between the `and $NN` and the
   `rst RST_00` without invalidating the bound, provided it's on `A_PRESERVING_RE`'s
   safelist (`pop bc`/`pop de`/`pop hl`, or a plain store of A to memory) - i.e. it
   provably cannot change the masked value before the dispatch reads it. Found in
   practice at bank_001 $79bd (`and $03` / `pop hl` / `rst RST_00`): the forward-pointer
   heuristic alone can't confirm this table because its 4 entries point backward, below
   table_start, so it needed this one-instruction-lookback extension to be recognized as
   the same mask-bound convention as every other `and $NN` table in this codebase.
2. **Forward-pointer decode (heuristic).** Otherwise, decode the table as little-endian
   16-bit words and track the smallest in-range, forward-pointing target seen so far:
   when handlers are laid out directly after the table, its own entries point at exactly
   that boundary. This works for the project's three previously hand-verified cases, but
   is NOT reliable in general - it can walk arbitrarily far past the real end if the
   first several words of whatever non-table data follows (graphics, unrelated code,
   another table's entries) happen to coincidentally look like a plausible forward
   address. Confirmed failure modes found while building this: bank_001 $4875 (a real
   4-entry `and $03` table that the forward-decode alone stretched to 88 bytes before the
   mask-bound check was added) and large runs in bank_004/bank_005 that back onto
   non-code data. For this reason, any forward-decoded region bigger than the largest
   entry count seen anywhere with a hard mask bound in this codebase is reported
   separately as "oversized, needs manual review" rather than asserted as fact.
3. **State-variable-read resync (for sites strategy 2 leaves unresolved).** Many real
   tables in bank 0 (keyed on `$c100`/`$c125`/`$c126`/`$c512` etc.) have neither an `and`
   mask nor a forward-pointer min_target that strategy 2's cursor can land on exactly (see
   `resync_prefix_end`'s docstring for why). When the instruction right before `rst RST_00`
   is `ld a, [$cNNN]` - this project's other hard, unambiguous convention for "this is a
   real dispatch on a known state variable", confirmed throughout the wiki - decode each
   table entry's target and check whether it (or a short hand-decoded instruction chain
   from it, using `inst_len`'s opcode-length table) resyncs with mgbdis's own reported
   instruction boundaries; the table ends at the first entry that doesn't. Gating this on
   the `ld a, [$cNNN]` signal matters: trying the same resync walk at every one of the 204
   sites this project's manual review found with no mask and no forward min_target turned
   up 10 further "successes" that were actually false positives (a coincidental `$c7` byte
   sitting inside an already-unrelated/non-code data blob, often right next to mgbdis's
   own `db $NN` undefined-opcode marker) - see wiki/Known-Disassembly-Artifacts.md for the
   worked examples (bank_001 $789e, bank_002 $5c95, bank_003's four $6fxx sites, bank_004's
   three sites, bank_005 $4b02). Restricting this strategy to sites with the explicit state
   read removed all 10 of those while keeping the 12 genuine tables it was built for.
4. **Referenced-label-boundary resync (for sites strategies 1-3 all leave unresolved).**
   No mask, no `ld a, [$cNNN]` signal - but walking forward and requiring every entry's
   target to be an *exact* `mg_starts` address (no 2-hop fallback this time - see
   `label_boundary_resync`) can still land, after 2+ entries, on an address that mgbdis
   gave an actual *label* (`Call_xxx_YYYY:`/`Jump_xxx_YYYY:`/etc.) rather than just any
   instruction boundary - and crucially, that label is itself referenced by a `call`/`jp`/
   `jr` elsewhere in the file, i.e. independently proven to be real, reachable code, not
   just "this word happens to look like a valid address". Stop the walk the moment this
   happens (even if a coincidentally-valid word would let it continue further - see the
   worked example below) rather than walking to the first failure. Found in practice at
   bank_001 $7a19/$7a22: `Jump_001_7a19` is reached by two `jr`s and a `jp` from elsewhere,
   decodes to 4 entries ending exactly at `Call_001_7a22` (itself `call`ed from $79f7);
   `Call_001_7a22`'s own one-byte body (`rst RST_00`) is a reusable dispatch *stub* whose
   table starts right after it and decodes to another 4 entries ending exactly at
   `Call_001_7a2b` (`call`ed four times from elsewhere) - walking the naive way (no early
   stop at the label) overshoots by one further entry, because the next word
   coincidentally also matches a real instruction address (`$41fa`) elsewhere in the bank.
   Also requires no single entry value to make up more than half of all decoded entries,
   to reject the one degenerate case this would otherwise still catch: bank_001 $789e
   (24 of 28 "entries" are the same repeated address, the tell that it's a data blob with
   a coincidentally address-shaped byte pattern, not a real table - see
   wiki/Known-Disassembly-Artifacts.md).

Self-tested against cases already traced and documented by hand this session:
bank 1 $6199 (quest-target dispatch, 5 entries), $519c (item-use dispatch, 31 entries),
$4128 ($c540 effect-subtype dispatch, 6 entries). Run this script directly to check the
self-test passes before trusting its output on anything else.

This script only flags candidates - it does not edit the .asm files. Review each hit
before treating it as confirmed, especially anything in the "oversized" bucket.
"""
import re
import sys
from pathlib import Path

SRC = Path(__file__).parent.parent / "src"
BANK_FILES = sorted(SRC.glob("bank_*.asm"))

INSN_RE = re.compile(r"^\s{4}(\S.*?)\s*; \$([0-9a-f]{4}): ((?:\$[0-9a-f]{2}\s*)+)$")
LABEL_RE = re.compile(r"^(\S+):\s*$")
AND_IMM_RE = re.compile(r"^and \$([0-9a-f]{2})$")
LD_A_STATE_RE = re.compile(r"^ld a, \[\$c[0-9a-f]{3}\]$")
# A single instruction allowed between `and $NN` and `rst RST_00` without invalidating the
# mask bound, PROVIDED it provably never writes register A: `pop` of anything but `af`
# (which would clobber A and the flags), or a plain store of A to memory (reads A, leaves
# it untouched). Found in practice at bank_001 $79bd (`and $03` / `pop hl` / `rst RST_00`)
# - the forward-pointer heuristic can't confirm that table on its own because its 4
# entries point backward to earlier code, below table_start.
A_PRESERVING_RE = re.compile(r"^pop (bc|de|hl)$|^ld \[\$c[0-9a-f]{3}\], a$|^ld \[hl\], a$")

# Hand-built GB (LR35902) opcode-length table, used only by `resync_prefix_end` to hand-
# decode one or two instructions forward from a candidate table-entry target and check
# whether that lands on an address mgbdis itself already recognizes as an instruction
# start. GB has no undefined CB-prefixed opcodes, so 0xcb is always exactly 2 bytes total
# without needing to look at the suffix byte.
INVALID_OPCODES = {0xd3, 0xdb, 0xdd, 0xe3, 0xe4, 0xeb, 0xec, 0xed, 0xf4, 0xfc, 0xfd}
LEN3_OPCODES = {
    0x01, 0x11, 0x21, 0x31, 0x08, 0xc2, 0xc3, 0xc4, 0xca, 0xcc, 0xcd, 0xd2, 0xd4, 0xda, 0xdc, 0xea, 0xfa,
}
LEN2_OPCODES = {
    0x06, 0x0e, 0x16, 0x1e, 0x26, 0x2e, 0x36, 0x3e, 0x18, 0x20, 0x28, 0x30, 0x38,
    0xc6, 0xce, 0xd6, 0xde, 0xe6, 0xee, 0xf6, 0xfe, 0xe0, 0xf0, 0xe8, 0xf8, 0x10, 0xcb,
}


def inst_len(opcode):
    """Byte length of one GB instruction given its opcode, or None if undefined on GB."""
    if opcode in INVALID_OPCODES:
        return None
    if opcode in LEN3_OPCODES:
        return 3
    if opcode in LEN2_OPCODES:
        return 2
    return 1

# The largest hand-verified real table in this codebase (bank 1 $519c, 31 entries) is 62
# bytes; a forward-decoded region without a mask bound that's bigger than this is flagged
# for manual review instead of being asserted as fact.
OVERSIZED_THRESHOLD_BYTES = 64

SELF_TEST_CASES = [
    # (bank file stem, rst RST_00 address, expected entry count)
    ("bank_001", 0x6199, 5),
    ("bank_001", 0x519c, 31),
    ("bank_001", 0x4128, 6),
    ("bank_001", 0x4875, 4),  # and $03-masked: mask cap (4) matches forward decode
    ("bank_001", 0x5c3e, 4),  # and $07-masked: mask cap (8) is wrong, real table is 4
    ("bank_001", 0x79bd, 4),  # and $03 / pop hl (A-preserving) / rst: mask still applies
    ("bank_001", 0x7a19, 4),  # label-boundary resync: ends exactly at Call_001_7a22
    ("bank_001", 0x7a22, 4),  # label-boundary resync: 1-byte dispatch stub, own table
]


def parse_bank(path):
    """Returns ({address: byte_value}, [(rst_addr, mask_entries_or_None, state_signal),
    ...], {addr, ...} of every address mgbdis reports as an instruction start, {addr, ...}
    of every address that additionally has its own label definition - i.e. is referenced
    by a call/jump elsewhere in the file, not just a generic instruction boundary)."""
    bytes_by_addr = {}
    rst_sites = []
    mg_starts = set()
    label_starts = set()
    prev_mnemonic = None
    prev_prev_mnemonic = None
    pending_label = False
    for line in path.read_text().splitlines():
        m = INSN_RE.match(line)
        if not m:
            if LABEL_RE.match(line):
                pending_label = True
            continue
        mnemonic, addr_hex, byte_str = m.groups()
        addr = int(addr_hex, 16)
        mg_starts.add(addr)
        if pending_label:
            label_starts.add(addr)
        pending_label = False
        for i, b in enumerate(byte_str.split()):
            bytes_by_addr[addr + i] = int(b.lstrip("$"), 16)
        if mnemonic == "rst RST_00":
            mask_entries = None
            if prev_mnemonic:
                am = AND_IMM_RE.match(prev_mnemonic)
                if am:
                    mask_entries = int(am.group(1), 16) + 1
                elif A_PRESERVING_RE.match(prev_mnemonic) and prev_prev_mnemonic:
                    am = AND_IMM_RE.match(prev_prev_mnemonic)
                    if am:
                        mask_entries = int(am.group(1), 16) + 1
            state_signal = bool(prev_mnemonic and LD_A_STATE_RE.match(prev_mnemonic))
            rst_sites.append((addr, mask_entries, state_signal))
        prev_prev_mnemonic = prev_mnemonic
        prev_mnemonic = mnemonic
    return bytes_by_addr, rst_sites, mg_starts, label_starts


def bank_code_range(bank_name):
    if bank_name == "bank_000":
        return 0x0000, 0x3fff
    return 0x4000, 0x7fff


def decode_table_end(bytes_by_addr, table_start, lo, hi, max_words=256):
    """Returns (end, confident) from the forward-pointer heuristic (see module
    docstring, strategy 2) - decode little-endian words and track the minimum in-range,
    forward-pointing target seen so far; confident is True only when that tracking
    actually resolved a target, not when it fell back to "first implausible word" or the
    max_words safety cap.

    The implausible-word check fires unconditionally, even after a min_target has
    already been found - a table can contain one early word that coincidentally looks
    like a plausible forward address (this happened in practice: $5c3e's `and $07`-masked
    table has 4 real entries, but its first decoded word looked like a valid target 75
    bytes further out, which would otherwise have made the scan run straight through the
    real code that starts right after those 4 entries). Catching the first genuinely
    implausible word regardless of what was found earlier is what makes that real
    boundary visible.

    Deliberately does NOT try to "rescue" an unresolved table from a min_target that was
    found but never reached (e.g. because it's an odd number of bytes past table_start,
    so the every-other-byte cursor can never land on it exactly) by just trusting that
    min_target anyway - tried that while chasing bank 0's $c100/$c125/$c126/$c512-keyed
    tables and it silently produced wrong (too-long, by exactly one phantom entry)
    boundaries for several of them, because an early, coincidentally-small forward-looking
    word doesn't actually prove anything about where real code resumes. Strategy 3
    (`resync_prefix_end`) is the principled fix for exactly this case - see its docstring
    and wiki/Known-Disassembly-Artifacts.md for the worked examples."""
    min_target = None
    cursor = table_start
    for _ in range(max_words):
        if cursor not in bytes_by_addr or (cursor + 1) not in bytes_by_addr:
            return cursor, False
        word = bytes_by_addr[cursor] | (bytes_by_addr[cursor + 1] << 8)
        if min_target is not None and cursor >= min_target:
            return min_target, True
        if not (lo <= word <= hi):
            return cursor, False
        if word >= table_start and (min_target is None or word < min_target):
            min_target = word
        cursor += 2
    return (min_target, True) if min_target is not None else (cursor, False)


def resync_prefix_end(bytes_by_addr, mg_starts, table_start, lo, hi, max_words=256):
    """Strategy 3 (see module docstring): walk forward from table_start treating each
    word as a target address, and keep going only while that target resyncs with
    mgbdis's own reported instruction boundaries - either directly, or after hand-
    decoding up to two instructions forward from it using `inst_len`'s opcode-length
    table. Returns the address of the first entry that fails this check, i.e. the table's
    end - this is a strictly stronger (and, where they disagree, more trustworthy) check
    than strategy 2's "is this word a plausible address" range test, since it was built
    specifically to fix the handful of cases where strategy 2 found the right end but
    confirmed it two bytes too late or too early (see the worked examples in
    wiki/Known-Disassembly-Artifacts.md)."""
    def resyncs(target):
        if target in mg_starts:
            return True
        op = bytes_by_addr.get(target)
        if op is None:
            return False
        length = inst_len(op)
        if length is None:
            return False
        nxt = target + length
        if nxt in mg_starts:
            return True
        op2 = bytes_by_addr.get(nxt)
        if op2 is None:
            return False
        length2 = inst_len(op2)
        return length2 is not None and (nxt + length2) in mg_starts

    cursor = table_start
    for _ in range(max_words):
        if cursor not in bytes_by_addr or (cursor + 1) not in bytes_by_addr:
            break
        word = bytes_by_addr[cursor] | (bytes_by_addr[cursor + 1] << 8)
        if not (lo <= word <= hi) or not resyncs(word):
            break
        cursor += 2
    return cursor


def label_boundary_resync(bytes_by_addr, mg_starts, label_starts, table_start, lo, hi, max_words=256):
    """Strategy 4 (see module docstring): walk forward requiring each entry's target to be
    an *exact* mg_starts address (no 2-hop fallback - this is a stricter check than
    strategy 3's `resyncs`, since there's no explicit dispatch signal to gate on here).
    Stop as soon as the address right after an accepted entry is itself a referenced label
    (`label_starts`) - independent proof real, reachable code resumes there - even if a
    coincidentally-valid word would let the walk continue further (see the module
    docstring's bank_001 $7a22 example for why stopping early here matters). Returns
    (end, entries, hit_label); callers must also reject degenerate near-constant entry
    runs themselves (see `resolve_table`) - this function only checks the label boundary."""
    cursor = table_start
    entries = []
    for _ in range(max_words):
        if cursor not in bytes_by_addr or (cursor + 1) not in bytes_by_addr:
            break
        word = bytes_by_addr[cursor] | (bytes_by_addr[cursor + 1] << 8)
        if not (lo <= word <= hi) or word not in mg_starts:
            break
        entries.append(word)
        cursor += 2
        if cursor in label_starts:
            return cursor, entries, True
    return cursor, entries, False


def resolve_table(bytes_by_addr, mg_starts, label_starts, rst_addr, mask_entries, state_signal, lo, hi):
    """Returns (end, status) where status is "mask" (hard fact - an upper bound, not
    necessarily the exact count: the real table can end earlier, caught by running the
    forward heuristic too and taking the smaller of the two), "resolved" (forward
    heuristic found a target), "state_signal" (strategy 3: no mask, forward heuristic
    unresolved, but the `ld a, [$cNNN]` read right before `rst RST_00` lets the stricter
    resync walk confirm an exact boundary), "label_boundary" (strategy 4: no mask, no
    state signal, forward heuristic unresolved, but a strict exact-mg_starts walk lands,
    after 2+ sufficiently distinct entries, exactly on an externally-referenced label),
    "oversized" (forward heuristic resolved but implausibly large and unsupported by a
    mask bound - needs manual review), or "unresolved" (none of the above found a
    plausible target at all)."""
    table_start = rst_addr + 1
    end, confident = decode_table_end(bytes_by_addr, table_start, lo, hi)
    if mask_entries is not None:
        mask_end = table_start + mask_entries * 2
        return min(mask_end, end), "mask"
    if not confident:
        if state_signal:
            resync_end = resync_prefix_end(bytes_by_addr, mg_starts, table_start, lo, hi)
            if resync_end > table_start:
                return resync_end, "state_signal"
        label_end, entries, hit_label = label_boundary_resync(
            bytes_by_addr, mg_starts, label_starts, table_start, lo, hi
        )
        if hit_label and len(entries) >= 2:
            most_common = max(entries.count(x) for x in set(entries))
            if most_common / len(entries) <= 0.5:
                return label_end, "label_boundary"
        return end, "unresolved"
    if end - table_start > OVERSIZED_THRESHOLD_BYTES:
        return end, "oversized"
    return end, "resolved"


def find_rst_table_regions(bank_name, bytes_by_addr, mg_starts, label_starts, rst_sites):
    lo, hi = bank_code_range(bank_name)
    hits = []
    resolved_ranges = []
    for rst_addr, mask_entries, state_signal in rst_sites:
        table_start = rst_addr + 1
        end, status = resolve_table(
            bytes_by_addr, mg_starts, label_starts, rst_addr, mask_entries, state_signal, lo, hi
        )
        hits.append((bank_name, rst_addr, table_start, end, status))
        if status != "unresolved":
            resolved_ranges.append((table_start, end))

    # An "unresolved" rst site whose own address falls inside another rst site's
    # already-resolved table is not a second, independent trampoline - it's just a data
    # byte of that table that happens to also equal RST_00's opcode ($c7), so mgbdis
    # decodes it as its own bogus instruction too. Reclassify these rather than count them
    # as open questions: the byte is already accounted for by the table that contains it.
    out = []
    for bank_name, rst_addr, table_start, end, status in hits:
        if status == "unresolved" and any(s <= rst_addr < e for s, e in resolved_ranges):
            status = "contained"
        out.append((bank_name, rst_addr, table_start, end, status))
    return out


def run_self_test(all_bytes, all_mg_starts, all_labels, all_rst):
    print("=== self-test ===")
    ok = True
    rst_by_addr = {
        (bank, addr): (mask, sig) for bank, sites in all_rst.items() for addr, mask, sig in sites
    }
    for bank_name, rst_addr, expected_entries in SELF_TEST_CASES:
        bytes_by_addr = all_bytes[bank_name]
        lo, hi = bank_code_range(bank_name)
        mask_entries, state_signal = rst_by_addr.get((bank_name, rst_addr), (None, False))
        table_start = rst_addr + 1
        end, status = resolve_table(
            bytes_by_addr, all_mg_starts[bank_name], all_labels[bank_name],
            rst_addr, mask_entries, state_signal, lo, hi
        )
        entries = (end - table_start) // 2
        ok_case = entries == expected_entries
        ok = ok and ok_case
        print(
            f"{'OK' if ok_case else 'FAIL'}: {bank_name} rst ${rst_addr:04x} -> table ${table_start:04x}-${end:04x} "
            f"({entries} entries, expected {expected_entries}, status={status})"
        )
    print()
    return ok


def main():
    all_bytes = {}
    all_rst = {}
    all_mg_starts = {}
    all_labels = {}
    for path in BANK_FILES:
        bank_name = path.stem
        bytes_by_addr, rst_sites, mg_starts, label_starts = parse_bank(path)
        all_bytes[bank_name] = bytes_by_addr
        all_rst[bank_name] = rst_sites
        all_mg_starts[bank_name] = mg_starts
        all_labels[bank_name] = label_starts

    if not run_self_test(all_bytes, all_mg_starts, all_labels, all_rst):
        print("Self-test FAILED - fix the decoder before trusting the scan below.", file=sys.stderr)
        return 1

    buckets = {
        "mask": [], "resolved": [], "state_signal": [], "label_boundary": [],
        "oversized": [], "contained": [], "unresolved": [],
    }
    for bank_name in all_bytes:
        for bank_name2, rst_addr, start, end, status in find_rst_table_regions(
            bank_name, all_bytes[bank_name], all_mg_starts[bank_name], all_labels[bank_name], all_rst[bank_name]
        ):
            buckets[status].append((bank_name, rst_addr, start, end))

    overlaps = []
    for bucket in ("mask", "resolved", "state_signal", "label_boundary"):
        regions = sorted(buckets[bucket], key=lambda r: (r[0], r[2]))
        for i in range(1, len(regions)):
            prev, cur = regions[i - 1], regions[i]
            if prev[0] == cur[0] and cur[2] < prev[3]:
                overlaps.append((prev, cur))
    if overlaps:
        print("=== OVERLAP CHECK FAILED - two high-confidence regions overlap ===", file=sys.stderr)
        for prev, cur in overlaps:
            print(f"  {prev} overlaps {cur}", file=sys.stderr)
        return 1

    print("=== rst RST_00 inline table regions - mask-bound (hard fact: and $NN before rst) ===")
    for bank_name, rst_addr, start, end in buckets["mask"]:
        print(f"{bank_name}: rst at ${rst_addr:04x} -> table ${start:04x}-${end:04x} ({end - start} bytes)")
    print(f"-> {len(buckets['mask'])} regions, {sum(e - s for _, _, s, e in buckets['mask'])} bytes\n")

    print("=== rst RST_00 inline table regions - forward-resolved (heuristic, plausible size) ===")
    for bank_name, rst_addr, start, end in buckets["resolved"]:
        print(f"{bank_name}: rst at ${rst_addr:04x} -> table ${start:04x}-${end:04x} ({end - start} bytes)")
    print(f"-> {len(buckets['resolved'])} regions, {sum(e - s for _, _, s, e in buckets['resolved'])} bytes\n")

    print("=== rst RST_00 inline table regions - state-signal-resolved (`ld a, [$cNNN]`")
    print("    right before rst RST_00, boundary confirmed by the stricter resync walk) ===")
    for bank_name, rst_addr, start, end in buckets["state_signal"]:
        print(f"{bank_name}: rst at ${rst_addr:04x} -> table ${start:04x}-${end:04x} ({end - start} bytes)")
    print(f"-> {len(buckets['state_signal'])} regions, {sum(e - s for _, _, s, e in buckets['state_signal'])} bytes\n")

    print("=== rst RST_00 inline table regions - label-boundary-resolved (no mask, no state")
    print("    signal; a strict exact-mg_starts walk of 2+ distinct entries lands exactly on")
    print("    an externally-referenced label) ===")
    for bank_name, rst_addr, start, end in buckets["label_boundary"]:
        print(f"{bank_name}: rst at ${rst_addr:04x} -> table ${start:04x}-${end:04x} ({end - start} bytes)")
    print(f"-> {len(buckets['label_boundary'])} regions, {sum(e - s for _, _, s, e in buckets['label_boundary'])} bytes\n")

    total = len(buckets["mask"]) + len(buckets["resolved"]) + len(buckets["state_signal"]) + len(buckets["label_boundary"])
    total_bytes = sum(
        e - s for _, _, s, e in buckets["mask"] + buckets["resolved"] + buckets["state_signal"] + buckets["label_boundary"]
    )
    print(f"=== high-confidence total: {total} regions, {total_bytes} bytes ===\n")

    print("=== oversized (forward heuristic found a target, but it's bigger than any known")
    print(f"    mask-bound table ({OVERSIZED_THRESHOLD_BYTES}B) - likely walked into unrelated")
    print("    data/code; needs manual review, NOT counted above) ===")
    for bank_name, rst_addr, start, end in buckets["oversized"]:
        print(f"{bank_name}: rst at ${rst_addr:04x} -> ${start:04x}-${end:04x} ({end - start} bytes, oversized)")
    print(f"-> {len(buckets['oversized'])} oversized sites\n")

    print("=== contained (this rst site's own address falls inside another rst site's already-")
    print("    resolved table - it's a data byte that happens to equal RST_00's opcode, not a")
    print("    second trampoline; not counted above, since those bytes are already counted) ===")
    for bank_name, rst_addr, start, end in buckets["contained"]:
        print(f"{bank_name}: rst at ${rst_addr:04x} (inside table ending ${end:04x})")
    print(f"-> {len(buckets['contained'])} contained sites\n")

    print("=== unresolved (no plausible forward target found at all - possibly a stray $c7")
    print("    byte inside already-nonsensical data, not a real trampoline; needs manual")
    print("    review, NOT counted above) ===")
    for bank_name, rst_addr, start, end in buckets["unresolved"]:
        print(f"{bank_name}: rst at ${rst_addr:04x} -> ${start:04x}-${end:04x} ({end - start} bytes, unresolved)")
    print(f"-> {len(buckets['unresolved'])} unresolved sites")
    return 0


if __name__ == "__main__":
    sys.exit(main())
