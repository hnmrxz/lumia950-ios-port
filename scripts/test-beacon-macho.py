#!/usr/bin/env python3
"""Tests for scripts/check-beacon-macho.py on synthetic llvm-objdump output.

The real gate runs against the linked image (see out/xnu-beacon/beacon-macho.txt for the phase-2 result). What is tested here is the decision
logic: the exact nine instructions are required, once, as the first code after the right symbol, and every deviation -- a changed colour, a changed
row, a missing beacon, a second copy, a write to a kernel register, an unreadable disassembly -- fails rather than warns.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load():
    spec = importlib.util.spec_from_file_location("check_beacon_macho", ROOT / "scripts" / "check-beacon-macho.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def instruction(address: int, mnemonic: str, operands: str) -> str:
    """The shape llvm-objdump produces: address, encoding, then tab-separated mnemonic and operands."""
    return f"{address:x}: d503201f     \t{mnemonic}\t{operands}"


def beacon(row: int, colour: int, start: int) -> list[str]:
    address = 0x400000 + row * 4320
    return [
        instruction(start + 0x00, "mov", f"x9, #0x{address & 0xFFFF:x}"),
        instruction(start + 0x04, "movk", f"x9, #0x{(address >> 16) & 0xFFFF:x}, lsl #16"),
        instruction(start + 0x08, "mov", f"w10, #0x{colour & 0xFFFF:x}"),
        instruction(start + 0x0C, "movk", f"w10, #0x{(colour >> 16) & 0xFFFF:x}, lsl #16"),
        instruction(start + 0x10, "mov", "x11, #0x438"),
        instruction(start + 0x14, "str", "w10, [x9], #0x4"),
        instruction(start + 0x18, "subs", "x11, x11, #0x1"),
        instruction(start + 0x1C, "b.ne", f"0x{start + 0x14:x} <common+0x14>"),
        instruction(start + 0x20, "dmb", "sy"),
    ]


class BeaconMachoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checker = load()

    def write(self, body: str) -> Path:
        handle = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
        handle.write(body)
        handle.close()
        path = Path(handle.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def full(self, b0=True, b1=True) -> str:
        lines = ["Disassembly of mach.development.bcm2837.unstripped:"]
        lines += [f"{0x100000000 + 4 * i:x}: d503201f     \tnop" for i in range(4)]
        lines += [f"{0x100001000:x} <__start>:"] if b0 else []
        if b0:
            lines += beacon(200, 0xFF0000FF, 0x100001000)
        lines += [f"{0x100002000:x} <common_start>:"] if b1 else []
        if b1:
            lines += beacon(202, 0xFF00FFFF, 0x100002000)
        return "\n".join(lines) + "\n"

    def test_both_beacons_pass(self):
        report = self.checker.check(self.write(self.full()), "both")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["beacons"]["B0"]["occurrences"], 1)
        self.assertEqual(report["beacons"]["B1"]["occurrences"], 1)
        self.assertEqual(report["beacons"]["B0"]["offset_from_start"], 0, "B0 is the first code after __start")
        self.assertEqual(report["beacons"]["B1"]["offset_from_common_start"], 0)

    def test_no_beacon_expected_passes_on_a_clean_image(self):
        report = self.checker.check(self.write(self.full(b0=False, b1=False)), "none")
        self.assertTrue(report["ok"], report)

    def test_asking_for_a_missing_beacon_fails(self):
        report = self.checker.check(self.write(self.full(b0=True, b1=False)), "both")
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing"], ["B1"])

    def test_a_wrong_colour_fails(self):
        text = self.full().replace("#0xff00, lsl #16", "#0xffff, lsl #16", 1)
        report = self.checker.check(self.write(text), "both")
        self.assertFalse(report["ok"], "a different stored value is not the beacon")

    def test_a_wrong_row_fails(self):
        text = self.full().replace("#0x2f00", "#0x3000", 1)
        report = self.checker.check(self.write(text), "both")
        self.assertFalse(report["ok"])

    def test_a_duplicated_sequence_fails(self):
        text = self.full() + "\n".join(beacon(200, 0xFF0000FF, 0x100003000)) + "\n"
        report = self.checker.check(self.write(text), "both")
        self.assertFalse(report["ok"])
        self.assertIn("copies", report["beacons"]["B0"].get("problem", ""))

    def test_a_beacon_that_writes_a_kernel_register_fails(self):
        text = self.full().replace("mov\tx11, #0x438", "mov\tx0, #0x438", 1)
        report = self.checker.check(self.write(text), "both")
        self.assertFalse(report["ok"])

    def test_an_empty_disassembly_fails(self):
        report = self.checker.check(self.write(""), "both")
        self.assertFalse(report["ok"])
        self.assertTrue(report["problems"])

    def test_a_beacon_moved_away_from_its_symbol_fails(self):
        lines = [f"{0x100001000:x} <__start>:"]
        lines += [f"{0x100001000 + 4 * i:x}: d503201f     \tnop" for i in range(16)]
        lines += beacon(200, 0xFF0000FF, 0x100001040)
        lines += [f"{0x100002000:x} <common_start>:"]
        lines += beacon(202, 0xFF00FFFF, 0x100002000)
        report = self.checker.check(self.write("\n".join(lines) + "\n"), "both")
        self.assertFalse(report["ok"])

    def test_the_cli_exit_code_is_the_decision(self):
        path = self.write(self.full())
        output = Path(tempfile.mkdtemp()) / "report.json"
        code = self.checker.main(["--disasm", str(path), "--expect", "both", "--json", str(output)])
        self.assertEqual(code, 0)
        report = json.loads(output.read_text(encoding="utf-8"))
        self.assertTrue(report["ok"])
        bad = self.write(self.full(b0=False, b1=False))
        self.assertEqual(self.checker.main(["--disasm", str(bad), "--expect", "both"]), 1)


if __name__ == "__main__":
    sys.exit(unittest.main())
