#!/usr/bin/env python3
"""Deterministic scanner for likely-misdecoded raw-data regions in src/bank_*.asm.

mgbdis disassembles every byte in a bank linearly, including bytes that are actually
data (sprite tiles, jump tables, string tables) rather than code - these come out as
a run of nonsense instructions. Two reliable signatures for this, both previously found
by hand in this project (see wiki/Quest-System.md, wiki/Item-System.md,
wiki/Dungeon-Mechanics.md "Ambiguous labels in bank_002.asm"):

1. Anything immediately following `rst RST_00` is an inline computed-jump table (by
   convention in this ROM - `RST_28` is a different, unrelated "hl += a" idiom and is
   NOT followed by data, so it's deliberately excluded here), never real code.
2. A labeled instruction block where every single incoming jr/jp/call reference to it
   originates from inside its own small byte range, AND the instruction right before it
   is an unconditional terminator (ret/reti/unconditional jp/jr) - i.e. normal control
   flow can't fall into it either. These are "island" labels: disassembly artifacts, not
   reachable code (confirmed pattern for jr_002_6e0d/jr_002_6e39).

This script only flags candidates - it does not edit the .asm files. Review each hit
before treating it as confirmed (cross-bank `jp`/`call` to a *computed* address, which
this script can't see, could still legitimately target something that looks isolated).
"""
import re
import sys
from pathlib import Path

SRC = Path(__file__).parent.parent / "src"
BANK_FILES = sorted(SRC.glob("bank_*.asm"))

LABEL_RE = re.compile(r"^(\w+):\s*$")
INSN_RE = re.compile(r"^\s{4}(\S.*?)\s*; \$([0-9a-f]{4}): ((?:\$[0-9a-f]{2}\s*)+)$")
LABEL_OPERAND_RE = re.compile(r"\b((?:Call|Jump|jr)_\d{3}_[0-9a-f]+(?:_\w+)?)\b")
UNCONDITIONAL_TERMINATORS = {"ret", "reti"}


def is_unconditional_jump(mnemonic: str) -> bool:
    op = mnemonic.split()[0]
    if op not in ("jp", "jr"):
        return False
    # "jp nn" / "jr n" with no condition code has no comma; "jp hl" also unconditional.
    return "," not in mnemonic


class Insn:
    __slots__ = ("addr", "mnemonic", "nbytes", "labels_here")

    def __init__(self, addr, mnemonic, nbytes):
        self.addr = addr
        self.mnemonic = mnemonic
        self.nbytes = nbytes
        self.labels_here = []


def parse_bank(path):
    insns = []
    pending_labels = []
    for line in path.read_text().splitlines():
        m = LABEL_RE.match(line)
        if m:
            pending_labels.append(m.group(1))
            continue
        m = INSN_RE.match(line)
        if not m:
            continue
        mnemonic, addr_hex, byte_str = m.groups()
        addr = int(addr_hex, 16)
        nbytes = len(byte_str.split())
        insn = Insn(addr, mnemonic, nbytes)
        insn.labels_here = pending_labels
        pending_labels = []
        insns.append(insn)
    return insns


def find_rst_table_regions(bank_name, insns):
    """Flag every instruction run immediately after rst RST_00 / RST_28 up to the next
    instruction whose address has an externally-referenced label (or a cap)."""
    label_addrs = {addr for i in insns for addr in [i.addr] if i.labels_here}
    hits = []
    for idx, insn in enumerate(insns):
        if insn.mnemonic != "rst RST_00":
            continue
        start = insn.addr + insn.nbytes
        end = start
        count = 0
        for j in range(idx + 1, len(insns)):
            nxt = insns[j]
            if nxt.labels_here and nxt.addr in label_addrs and count > 0:
                break
            end = nxt.addr + nxt.nbytes
            count += 1
            if count >= 32:
                break
        hits.append((bank_name, insn.addr, start, end))
    return hits


def find_island_labels(bank_name, insns, all_refs):
    """Flag labels only ever referenced from within ~128 bytes of themselves, preceded
    by an unconditional terminator (so fallthrough can't reach them either)."""
    addr_to_insn = {i.addr: i for i in insns}
    sorted_addrs = sorted(addr_to_insn)
    hits = []
    for idx, insn in enumerate(insns):
        for label in insn.labels_here:
            refs = all_refs.get(label)
            if not refs:
                continue
            # external = reference from outside a +/-128 byte neighborhood of this label
            external = [r for r in refs if abs(r - insn.addr) > 128]
            if external:
                continue
            if idx == 0:
                continue
            prev = insns[idx - 1]
            if not (prev.mnemonic in UNCONDITIONAL_TERMINATORS or is_unconditional_jump(prev.mnemonic)):
                continue
            hits.append((bank_name, insn.addr, label, sorted(refs)))
    return hits


def main():
    all_insns = {}
    all_refs = {}  # label name -> list of referencing addresses (any bank)
    for path in BANK_FILES:
        bank_name = path.stem
        insns = parse_bank(path)
        all_insns[bank_name] = insns
        for insn in insns:
            for m in LABEL_OPERAND_RE.finditer(insn.mnemonic):
                all_refs.setdefault(m.group(1), []).append(insn.addr)

    print("=== rst RST_00 inline table regions (100% confidence - never code) ===")
    total_rst = 0
    for bank_name, insns in all_insns.items():
        for bank_name2, rst_addr, start, end in find_rst_table_regions(bank_name, insns):
            size = end - start
            if size <= 2:
                continue  # trivial/no garbage, e.g. table immediately re-labeled
            total_rst += 1
            print(f"{bank_name}: rst at ${rst_addr:04x} -> table/garbage ${start:04x}-${end:04x} ({size} bytes)")
    print(f"-> {total_rst} regions\n")

    # The "island label" heuristic (only self-referenced + preceded by an unconditional
    # terminator) is NOT reliable enough to report by default: being called from only
    # one nearby place is completely normal for small local helper routines/shared
    # branch tails, so it drowns real hits in ~550 false positives. Kept as a function
    # (find_island_labels) for future refinement - e.g. also requiring the referencing
    # code itself to look like nonsense - rather than deleted, but not wired into main().


if __name__ == "__main__":
    sys.exit(main())
