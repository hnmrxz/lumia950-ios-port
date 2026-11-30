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

# llvm-objdump prints "<address>: <encoding> \t<mnemonic>\t<operands>" and, for a locally defined symbol, a separate line
# "<address> <name>:". Both shapes are parsed here; a symbol table (-t) row is accepted as a third form.
LINE = re.compile(r"^\s*([0-9a-f]{6,16}):\s*([0-9a-f ]*?)\s*\t\s*([a-z][a-z0-9.]*)\s*(.*)$")
LABEL = re.compile(r"^\s*([0-9a-f]{6,16})\s+<?([A-Za-z_.$][\w.$]*)>?:\s*$")
TABLE = re.compile(r"^\s*([0-9a-f]{8,16})\s+(?:\(([^)]*)\)|[a-zA-Z ]{1,4}\s+(?:__[A-Z]+,)?\S*)\s+([A-Za-z_.$][\w.$]*)\s*$")

NUM = r"(?:0x([0-9a-f]+)|([0-9]+))"


@dataclass
class Insn:
    address: int
    raw: str
    mnemonic: str
    operands: str
    kind: tuple | None = None

    @property
    def text(self) -> str:
        return f"{self.mnemonic} {self.operands}".strip()


def number(hexadecimal: str | None, decimal: str | None) -> int:
    return int(hexadecimal, 16) if hexadecimal is not None else int(decimal or "0")


def classify(mnemonic: str, operands: str) -> tuple | None:
    """Turn one instruction into the tuple the sequence is compared with.

    llvm-objdump prints a movz as `mov` when the immediate fits; the comparison is on the meaning, not the spelling, so `mov x9, #0x2f00` and
    `movz x9, #0x2f00` are the same instruction. Numeric operands are compared as numbers, so `#0x4` and `#4` are the same too.
    """
    text = operands.split(";", 1)[0].strip()
    text = text.replace(" ", "")
    if mnemonic in ("mov", "movz"):
        match = re.fullmatch(rf"([xw])(\d+),#(?:0x([0-9a-f]+)|([0-9]+))", text)
        if match:
            return ("movz", match.group(1), int(match.group(2)), number(match.group(3), match.group(4)))
    if mnemonic == "movk":
        match = re.fullmatch(rf"([xw])(\d+),#(?:0x([0-9a-f]+)|([0-9]+))(?:,lsl#(\d+))?", text)
        if match:
            return ("movk", match.group(1), int(match.group(2)), number(match.group(3), match.group(4)),
                    int(match.group(5) or "0"))
    if mnemonic == "str":
        match = re.fullmatch(rf"w(\d+),\[x(\d+)\],#(?:0x([0-9a-f]+)|([0-9]+))", text)
        if match:
            return ("str", int(match.group(1)), int(match.group(2)), number(match.group(3), match.group(4)))
    if mnemonic == "subs":
        match = re.fullmatch(rf"x(\d+),x(\d+),#(?:0x([0-9a-f]+)|([0-9]+))", text)
        if match:
            return ("subs", int(match.group(1)), int(match.group(2)), number(match.group(3), match.group(4)))
    if mnemonic.startswith("b.ne"):
        return ("b.ne",)
    if mnemonic == "dmb":
        return ("dmb", text.upper())
    return None


def expected_sequence(row: int, colour: int) -> list[tuple]:
    address = PANEL_PA + row * STRIDE
    return [
        ("movz", "x", 9, address & 0xFFFF),
        ("movk", "x", 9, (address >> 16) & 0xFFFF, 16),
        ("movz", "w", 10, colour & 0xFFFF),
        ("movk", "w", 10, (colour >> 16) & 0xFFFF, 16),
        ("movz", "x", 11, WIDTH),
        ("str", 10, 9, 4),
        ("subs", 11, 11, 1),
        ("b.ne",),
        ("dmb", "SY"),
    ]


def describe(insn: Insn) -> str:
    if insn.kind and insn.kind[0] in ("movz", "movk", "str", "subs"):
        return f"{insn.mnemonic} {insn.operands}"
    return insn.text


def parse(disassembly: str) -> tuple[list[Insn], dict[str, int], list[str]]:
    instructions: list[Insn] = []
    symbols: dict[str, int] = {}
    problems: list[str] = []
    for raw in disassembly.splitlines():
        label = LABEL.match(raw)
        if label:
            symbols.setdefault(label.group(2).lstrip("_"), int(label.group(1), 16))
            continue
        match = LINE.match(raw)
        if match:
            instruction = Insn(int(match.group(1), 16), match.group(2).strip(), match.group(3).strip(),
                               match.group(4).strip())
            instruction.kind = classify(instruction.mnemonic, instruction.operands)
            instructions.append(instruction)
            continue
        table = TABLE.match(raw)
        if table and table.group(3):
            symbols.setdefault(table.group(3).lstrip("_"), int(table.group(1), 16))
    if not instructions:
        problems.append("no instructions were parsed; the disassembly is empty or in an unexpected format")
    return instructions, symbols, problems


def find_sequence(instructions: list[Insn], wanted: list[tuple]) -> list[int]:
    hits = []
    length = len(wanted)
    for index in range(len(instructions) - length + 1):
        window = [item.kind for item in instructions[index:index + length]]
        if window == wanted:
            hits.append(index)
    return hits


def check(disassembly_path: Path, expect: str) -> dict:
    text = disassembly_path.read_text(encoding="utf-8", errors="replace")
    instructions, symbols, problems = parse(text)
    present: dict[str, bool] = {}
    report = {"disassembly": str(disassembly_path), "expected": [], "beacons": {}, "symbols": {}, "problems": problems}
    for name in ("start", "common_start"):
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
            entry["instructions"] = [describe(item) for item in instructions[hits[0]:hits[0] + len(wanted)]]
            for symbol in ("start", "common_start"):
                if symbol in symbols:
                    entry[f"offset_from_{symbol}"] = first.address - symbols[symbol]
        else:
            # name the instructions at the first place a movz with this target register appears, so the report says what changed
            index = next((i for i, item in enumerate(instructions)
                          if item.kind is not None and item.kind[0] in ("movz", "movk") and item.kind[2] in (9, 10)), None)
            entry["first_mismatch"] = [describe(item) for item in instructions[index:index + len(wanted)]] if index is not None else []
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
            for item in instructions[(hits[0] if hits else 0):(hits[0] if hits else 0) + len(wanted)]:
                kind = item.kind
                if kind is None:
                    ok = False
                    entry["problem"] = f"the sequence carries an instruction this checker does not recognise: {item.text}"
                    break
                target = None
                if kind[0] in ("movz", "movk") and kind[2] in (0, 1, 2, 3):
                    target = f"{kind[1]}{kind[2]}"
                elif kind[0] == "str" and kind[1] in (0, 1, 2, 3):
                    target = f"w{kind[1]}"
                elif kind[0] == "subs" and (kind[1] in (0, 1, 2, 3) or kind[2] in (0, 1, 2, 3)):
                    target = f"x{kind[1]}"
                if target:
                    ok = False
                    entry["problem"] = f"the sequence writes {target}"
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
