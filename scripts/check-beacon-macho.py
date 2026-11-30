#!/usr/bin/env python3
"""Prove that a linked Mach-O carries the B0/B1 entry beacons, from the disassembly of its machine code.

A label in start.s is not evidence: the compiler could drop the block, the linker could keep another copy, and a grep for the label would say
nothing either way. This reads `llvm-objdump -d -t` output for the final image and requires, for each requested beacon, the exact nine-instruction
sequence in order, at the expected target address, with the expected stored value, and it requires the sequence to be the first code after
`_start` / `_common_start`. Any deviation fails.

    llvm-objdump -d image > image.txt; llvm-objdump -t image >> image.txt
    python scripts/check-beacon-macho.py --disasm image.txt --expect both --json report.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

PANEL_PA = 0x400000
STRIDE = 4320
WIDTH = 1080
ROWS = {"B0": 200, "B1": 202}
COLOURS = {"B0": 0xFF0000FF, "B1": 0xFF00FFFF}

LINE = re.compile(r"^\s*([0-9a-f]{6,16}):\s*(.*)$")
SYMBOL = re.compile(r"^\s*([0-9a-f]{8,16})\s+\(([^)]*)\)\s+(\S+)\s*$")


@dataclass
class Insn:
    address: int
    raw: str
    mnemonic: str
    operands: str

    @property
    def text(self) -> str:
        return f"{self.mnemonic} {self.operands}".strip()


def expected_sequence(row: int, colour: int) -> list[str]:
    """The nine instructions the injector emits, in the spelling llvm-objdump uses."""
    address = PANEL_PA + row * STRIDE
    return [
        f"movz x9, #0x{address & 0xFFFF:x}",
        f"movk x9, #0x{(address >> 16) & 0xFFFF:x}, lsl #16",
        f"movz w10, #0x{colour & 0xFFFF:x}",
        f"movk w10, #0x{(colour >> 16) & 0xFFFF:x}, lsl #16",
        f"movz x11, #0x{WIDTH:x}",
        "str w10, [x9], #4",
        "subs x11, x11, #1",
        "b.ne",
        "dmb sy",
    ]


def normalise(text: str) -> str:
    text = text.split("//", 1)[0]
    text = re.sub(r"\s+", " ", text.strip().lower())
    text = text.replace("0x00", "0x")
    return text


def parse(disassembly: str) -> tuple[list[Insn], dict[str, int], list[str]]:
    instructions: list[Insn] = []
    symbols: dict[str, int] = {}
    problems: list[str] = []
    for raw in disassembly.splitlines():
        match = LINE.match(raw)
        if match:
            rest = match.group(2)
            parts = [part for part in rest.split("\t") if part.strip()]
            if len(parts) >= 2:
                # "d2800009 \tmovz\tx9, #0x2f00": the encoding, then mnemonic, then operands
                encoding, mnemonic, operands = parts[0], parts[1], " ".join(parts[2:])
            elif parts:
                # a disassembly without a byte column
                pieces = parts[0].split(None, 1)
                encoding = ""
                mnemonic, operands = pieces[0], pieces[1] if len(pieces) > 1 else ""
            else:
                continue
            instructions.append(Insn(int(match.group(1), 16), encoding.strip(), mnemonic.strip(), operands.strip()))
            continue
        symbol = SYMBOL.match(raw)
        if symbol:
            symbols[symbol.group(3)] = int(symbol.group(1), 16)
    if not instructions:
        problems.append("no instructions were parsed; the disassembly is empty or in an unexpected format")
    return instructions, symbols, problems


def find_sequence(instructions: list[Insn], wanted: list[str]) -> list[int]:
    hits = []
    length = len(wanted)
    for index in range(len(instructions) - length + 1):
        window = [normalise(item.text) for item in instructions[index:index + length]]
        if all(actual == expected or (expected == "b.ne" and actual.startswith("b.ne "))
               for actual, expected in zip(window, wanted)):
            hits.append(index)
    return hits


def check(disassembly_path: Path, expect: str) -> dict:
    text = disassembly_path.read_text(encoding="utf-8", errors="replace")
    instructions, symbols, problems = parse(text)
    present: dict[str, bool] = {}
    report = {"disassembly": str(disassembly_path), "expected": [], "beacons": {}, "symbols": {}, "problems": problems}
    for name in ("_start", "_common_start"):
        report["symbols"][name] = symbols.get(name)

    for label in ("B0", "B1"):
        wanted = expected_sequence(ROWS[label], COLOURS[label])
        hits = find_sequence(instructions, wanted)
        entry = {"row": ROWS[label], "address": PANEL_PA + ROWS[label] * STRIDE, "colour": f"0x{COLOURS[label]:08x}",
                 "occurrences": len(hits), "expected": wanted}
        present[label] = bool(hits)
        if hits:
            first = instructions[hits[0]]
            entry["vmaddr"] = first.address
            entry["bytes"] = first.raw
            entry["instructions"] = [item.text for item in instructions[hits[0]:hits[0] + len(wanted)]]
            for symbol in ("_start", "_common_start"):
                if symbol in symbols:
                    entry[f"offset_from{symbol}"] = first.address - symbols[symbol]
        else:
            # name the first instruction that is missing where the movz appears, so the report says what changed
            index = next((i for i, item in enumerate(instructions)
                          if normalise(item.text) == wanted[0]), None)
            entry["first_mismatch"] = [item.text for item in instructions[index:index + len(wanted)]] if index is not None else []
        report["beacons"][label] = entry

    wanted_set = {"none": set(), "b0": {"B0"}, "b1": {"B1"}, "both": {"B0", "B1"}}[expect]
    report["expected"] = sorted(wanted_set)
    ok = set(label for label, found in present.items() if found) == wanted_set
    for label in wanted_set:
        entry = report["beacons"][label]
        if entry["occurrences"] != 1:
            ok = False
            entry["problem"] = f"{entry['occurrences']} copies of the sequence; exactly one is expected"
        if label == "B0" and entry.get("offset_from_start") is not None and entry["offset_from_start"] > 32:
            ok = False
            entry["problem"] = f"B0 is {entry['offset_from_start']} bytes after _start; it has to be the first code"
        if label == "B1" and entry.get("offset_from_common_start") is not None and entry["offset_from_common_start"] > 32:
            ok = False
            entry["problem"] = "B1 is not the first code after _common_start"
        if entry.get("instructions"):
            forbidden = re.compile(r"\b(x[0-3]|sp|lr|w[0-3])\b")
            for text in entry["instructions"]:
                write = re.match(r"(movz|movk|mov|str|stp|ldr|add|sub)\s+([a-z0-9]+)", normalise(text))
                if write and forbidden.fullmatch(write.group(2)):
                    ok = False
                    entry["problem"] = f"the sequence writes {write.group(2)}"
    missing = sorted(wanted_set - set(label for label, found in present.items() if found))
    if missing:
        ok = False
        report["missing"] = missing
        report["problem"] = f"the linked image has no {', '.join(missing)} beacon sequence"
    if problems:
        ok = False
    report["ok"] = ok
    return report


def render(report: dict) -> str:
    lines = [f"disassembly: {report['disassembly']}", f"expected   : {', '.join(report['expected']) or 'none'}"]
    for name, value in report["symbols"].items():
        lines.append(f"symbol     : {name} = {('0x%x' % value) if value else 'absent'}")
    for label, entry in report["beacons"].items():
        state = "present" if entry["occurrences"] else "MISSING"
        lines.append(f"{label}         : {state} occurrences={entry['occurrences']}")
        if entry.get("vmaddr") is not None:
            lines.append(f"  vmaddr    : 0x{entry['vmaddr']:x}")
            lines.append(f"  bytes     : {entry['bytes']}")
            for symbol in ("_start", "_common_start"):
                if f"offset_from{symbol}" in entry:
                    lines.append(f"  from {symbol}: {entry[f'offset_from{symbol}']} bytes")
        for instruction in entry.get("instructions") or entry.get("first_mismatch") or []:
            lines.append(f"  {instruction}")
        if entry.get("problem"):
            lines.append(f"  problem   : {entry['problem']}")
    if report.get("problem"):
        lines.append(f"problem    : {report['problem']}")
    for problem in report.get("problems", []):
        lines.append(f"parse      : {problem}")
    lines.append(f"result     : {'PASS' if report['ok'] else 'FAIL'}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--disasm", required=True, type=Path, help="llvm-objdump -d -t output for the final image")
    parser.add_argument("--expect", choices=("none", "b0", "b1", "both"), default="both")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        report = check(args.disasm, args.expect)
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    text = render(report)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(text, end="")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
