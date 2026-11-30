#!/usr/bin/env python3
"""B0/B1 entry beacons for osfmk/arm64/start.s -- source and tests only; nothing is built here.

The frame shows nothing after the hand-off, and every instrument so far runs inside arm_init, i.e. after the code under suspicion. These two
beacons are the earliest possible evidence that the kernel executed:

    B0  before the first instruction of __start: a blue band at row 200 of the handset panel, written with the loader's own (identity) mapping,
        using no stack, no arguments, no function call and only scratch registers x9/x10/x11;
    B1  in common_start, after the stacks exist and lr points at arm_init: a cyan band at row 202, same technique, x0-x3/SP/LR untouched.

Both are build-time selected (--b0 / --b1) because a boot argument cannot be read at B0 without the very structures that are under test.

    python ci/entry-beacon.py --root out/lumia950/tree --b0 --b1 --apply
    python ci/entry-beacon.py --root out/lumia950/tree --b0 --check

The rows are outside the loader's green bar (rows 0..119) and outside the existing red band (rows 8..15) deliberately: a photograph must
never make two instruments look like one.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys

MARKER = "LUMIA_ENTRY_BEACON"
PANEL_PA = 0x00400000
STRIDE = 4320
WIDTH = 1080

B0_ROW = 200
B1_ROW = 202
B0_COLOUR = 0x00FF0000      # BGRA: blue
B1_COLOUR = 0x00FFFF00      # BGRA: cyan


def band(row: int, colour: int, label: str) -> str:
    """A band written through the identity mapping, with the register discipline the design requires."""
    address = PANEL_PA + row * STRIDE
    return f"""
/* {MARKER} {label}: row {row}, colour 0x{colour:08x}. No stack, no arguments, no call; x0-x3 are never written. */
LUMIA_BEACON_{label}:
	movz	x9, #(0x{address & 0xFFFF:04x})
	movk	x9, #(0x{(address >> 16) & 0xFFFF:04x}), lsl #16
	movz	w10, #(0x{colour & 0xFFFF:04x})
	movk	w10, #(0x{(colour >> 16) & 0xFFFF:04x}), lsl #16
	movz	x11, #(0x{WIDTH & 0xFFFF:04x})
1:	str	w10, [x9], #4
	subs	x11, x11, #1
	b.ne	1b
	dmb	sy
"""


def LUMIA_LABEL(label: str) -> str:
    return f"LUMIA_BEACON_{label}"


B0 = band(B0_ROW, B0_COLOUR, "B0")
B1 = band(B1_ROW, B1_COLOUR, "B1")


def candidates(roots: list[pathlib.Path]) -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        found.extend(sorted(path for path in root.rglob("start.s") if path.parent.name == "arm64"))
    return found


def apply_to(path: pathlib.Path, b0: bool, b1: bool) -> tuple[bool, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if MARKER in text:
        return True, "already carries the beacons"
    if b0:
        # the entry symbol is _start, whose only instruction is "b start_first_cpu"; the beacon goes immediately after that label so it runs
        # before the branch, not after it
        match = re.search(r"(?m)^LEXT\(_start\)\s*$", text)
        if match is None:
            return False, "skipped: no _start entry label"
        insert = match.end() + 1
        text = text[:insert] + B0 + "\n" + text[insert:]
    if b1:
        anchor = "common_start:"
        if anchor not in text:
            return False, "skipped: no common_start label"
        text = text.replace(anchor, anchor + "\n" + B1.strip("\n"), 1)
    path.write_text(text, encoding="utf-8")
    return True, "patched"


def check(path: pathlib.Path, b0: bool, b1: bool) -> tuple[bool, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if b0 and LUMIA_LABEL("B0") not in text:
        return False, "B0 was requested and is not in the file"
    if b1 and LUMIA_LABEL("B1") not in text:
        return False, "B1 was requested and is not in the file"
    if not b0 and not b1 and MARKER in text:
        return False, "a beacon is present although none was requested"
    return True, "ok"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", action="append", default=[], type=pathlib.Path)
    parser.add_argument("--b0", action="store_true", help="emit the pre-first-instruction blue band")
    parser.add_argument("--b1", action="store_true", help="emit the post-stack cyan band in common_start")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)

    roots = args.root or [pathlib.Path.cwd()]
    files = candidates(roots)
    if not files:
        print(f"error: no osfmk/arm64/start.s under {', '.join(str(root) for root in roots)}", file=sys.stderr)
        return 2
    good = 0
    for path in files:
        ok, message = apply_to(path, args.b0, args.b1) if args.apply else check(path, args.b0, args.b1)
        print(f"{'ok  ' if ok else 'FAIL'} {path}: {message}")
        good += 1 if ok else 0
    return 0 if good == len(files) else 1


if __name__ == "__main__":
    sys.exit(main())
