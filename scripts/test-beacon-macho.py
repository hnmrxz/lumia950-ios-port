#!/usr/bin/env python3
"""Tests for scripts/check-beacon-macho.py on synthetic llvm-objdump output.

The real gate runs on the macOS runner against the linked image. What can be tested here is the decision logic: the exact nine-instruction
sequence is required, once, behind the right symbol, and every deviation -- a changed colour, a changed row, a missing beacon, a write to a
kernel register, an empty disassembly -- has to fail rather than print a warning.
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


def instruction(address: int, text: str) -> str:
    return f"{address:x}:\td2800009 \t{text.replace(' ', '\t', 1)}"


def sequence(row: int, colour: int, start: int) -> list[str]:
    address = 0x400000 + row * 4320
    return [
        instruction(start + 0x00, f"movz\tx9, #0x{address & 0xFFFF:x}"),
        instruction(start + 0x04, f"movk\tx9, #0x{(address >> 16) & 0xFFFF:x}, lsl #16"),
        instruction(start + 0x08, f"movz\tw10, #0x{colour & 0xFFFF:x}"),
        instruction(start + 0x0C, f"movk\tw10, #0x{(colour >> 16) & 0xFFFF:x}, lsl #16"),
        instruction(start + 0x10, f"movz\tx11, #0x{1080:x}"),
        instruction(start + 0x14, "str\tw10, [x9], #4"),
        instruction(start + 0x18, "subs\tx11, x11, #1"),
        instruction(start + 0x1C, "b.ne\t0x1000"),
        instruction(start + 0x20, "dmb\tsy"),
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
        lines = ["(__TEXT,__text) section"] + [f"{0x100000000 + 4 * i:x}:\td503201f \tnop" for i in range(4)]
        if b0:
            lines += sequence(200, 0xFF0000FF, 0x100001000)
        if b1:
            lines += sequence(202, 0xFF00FFFF, 0x100002000)
        lines += ["0000000100001000 (__TEXT,__text) _start",
                  "0000000100002000 (__TEXT,__text) _common_start"]
        return "\n".join(lines) + "\n"

    def test_both_beacons_pass(self):
        report = self.checker.check(self.write(self.full()), "both")
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["beacons"]["B0"]["occurrences"], 1)
        self.assertEqual(report["beacons"]["B1"]["occurrences"], 1)
        self.assertEqual(report["beacons"]["B0"]["offset_from_start"], 0, "B0 is the first code after _start")
        self.assertEqual(report["beacons"]["B1"]["offset_from_common_start"], 0)

    def test_no_beacon_expected_passes_on_a_clean_image(self):
        report = self.checker.check(self.write(self.full(b0=False, b1=False)), "none")
        self.assertTrue(report["ok"], report)

    def test_asking_for_a_missing_beacon_fails(self):
        report = self.checker.check(self.write(self.full(b0=True, b1=False)), "both")
        self.assertFalse(report["ok"])
        self.assertEqual(report["missing"], ["B1"])

    def test_a_wrong_colour_fails(self):
        text = self.full().replace("#0xff00", "#0xffff", 1)      # B0's blue half changed to yellow
        report = self.checker.check(self.write(text), "both")
        self.assertFalse(report["ok"], "a different stored value is not the beacon")

    def test_a_wrong_row_fails(self):
        text = self.full().replace("#0x2f00", "#0x3000", 1)      # row 200 address replaced
        report = self.checker.check(self.write(text), "both")
        self.assertFalse(report["ok"])

    def test_a_duplicated_sequence_fails(self):
        text = self.full() + "\n".join(sequence(200, 0xFF0000FF, 0x100003000)) + "\n"
        report = self.checker.check(self.write(text), "both")
        self.assertFalse(report["ok"])
        self.assertIn("copies", report["beacons"]["B0"].get("problem", ""))

    def test_a_beacon_that_writes_a_kernel_register_fails(self):
        text = self.full().replace("movz\tx11,\t#0x438", "movz\tx0,\t#0x438", 1)
        report = self.checker.check(self.write(text), "both")
        self.assertFalse(report["ok"])

    def test_an_empty_disassembly_fails(self):
        report = self.checker.check(self.write(""), "both")
        self.assertFalse(report["ok"])
        self.assertTrue(report["problems"])

    def test_a_beacon_moved_away_from_its_symbol_fails(self):
        text = "\n".join(["(__TEXT,__text) section",
                          *["%x:\t00000000 \tnop" % (0x100001000 + 4 * i) for i in range(16)],
                          *sequence(200, 0xFF0000FF, 0x100001040),
                          *sequence(202, 0xFF00FFFF, 0x100002000),
                          "0000000100001000 (__TEXT,__text) _start",
                          "0000000100002000 (__TEXT,__text) _common_start"]) + "\n"
        report = self.checker.check(self.write(text), "both")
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
