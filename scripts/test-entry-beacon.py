#!/usr/bin/env python3
"""Static tests for ci/entry-beacon.py: placement, register discipline, and the rows a photograph has to distinguish.

Nothing here builds the kernel. What it can prove is what the design review asked for: the beacon sits at the right place, touches only scratch
registers, calls nothing, reads no argument, and writes a row that cannot be confused with the loader's green bar or the existing red band.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PINNED = ROOT / "build" / "local" / "xnu-start.s"


def load(name: str, filename: str, directory: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / directory / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class EntryBeaconTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not PINNED.is_file():
            raise unittest.SkipTest(f"{PINNED} is not cached; fetch the pinned start.s first")
        cls.beacon = load("entry_beacon", "entry-beacon.py", "ci")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        target = self.root / "osfmk" / "arm64"
        target.mkdir(parents=True)
        self.source = target / "start.s"
        shutil.copy2(PINNED, self.source)

    def tearDown(self):
        self.temporary.cleanup()

    def apply(self, *flags):
        return self.beacon.main(["--root", str(self.root), "--apply", *flags])

    def text(self):
        return self.source.read_text(encoding="utf-8")

    def block(self, label: str) -> str:
        text = self.text()
        start = text.index(f"LUMIA_BEACON_{label}")
        end = text.index("dmb", start)
        return text[start:end]

    def test_b0_runs_before_the_first_branch(self):
        self.assertEqual(self.apply("--b0"), 0)
        text = self.text()
        entry = text.index("LEXT(_start)")
        beacon = text.index("LUMIA_BEACON_B0")
        branch = text.index("b\tEXT(start_first_cpu)")
        self.assertLess(entry, beacon)
        self.assertLess(beacon, branch, "the beacon has to run before the branch into the kernel body")

    def test_b1_sits_after_the_stacks_exist(self):
        self.assertEqual(self.apply("--b1"), 0)
        text = self.text()
        self.assertLess(text.index("common_start:"), text.index("LUMIA_BEACON_B1"),
                        "B1 runs in common_start, where the stacks and lr are already set")

    def test_the_beacons_never_touch_the_live_registers(self):
        self.assertEqual(self.apply("--b0", "--b1"), 0)
        for label in ("B0", "B1"):
            block = self.block(label)
            for register in ("x0", "x1", "x2", "x3", "sp", "lr", "w0", "w1", "w2", "w3"):
                self.assertNotRegex(block, rf"(?m)^\s*(mov|movz|movk|ldr|add|sub)[a-z]*\s+{register}\s*,",
                                    f"{label} must not write {register}")

    def test_the_beacons_call_nothing_and_read_no_argument(self):
        self.assertEqual(self.apply("--b0", "--b1"), 0)
        for label in ("B0", "B1"):
            block = self.block(label)
            self.assertNotIn("bl ", block, f"{label} must not call")
            self.assertNotIn("blr", block, f"{label} must not call through a register")
            self.assertNotIn("[x0", block, f"{label} must not read boot_args")
            self.assertNotIn("ldr", block, f"{label} must not load from memory")

    def test_the_rows_avoid_the_green_bar_and_the_red_band(self):
        green = (0, 119)          # Entry.S fills the top 1/16 of the framebuffer
        red = (8, 15)             # the existing arm_init marker
        for row in (self.beacon.B0_ROW, self.beacon.B1_ROW):
            self.assertFalse(green[0] <= row <= green[1], f"row {row} is inside the loader's green bar")
            self.assertFalse(red[0] <= row <= red[1], f"row {row} is inside the red band")

    def test_the_address_is_the_panel_row(self):
        self.assertEqual(self.apply("--b0", "--b1"), 0)
        for label, row in (("B0", self.beacon.B0_ROW), ("B1", self.beacon.B1_ROW)):
            expected = self.beacon.PANEL_PA + row * self.beacon.STRIDE
            low = int(re.search(rf"LUMIA_BEACON_{label}:.*?movz\s+x9, #\(0x([0-9a-f]+)\)", self.text(), re.S).group(1), 16)
            high = int(re.search(rf"LUMIA_BEACON_{label}:.*?movk\s+x9, #\(0x([0-9a-f]+)\)", self.text(), re.S).group(1), 16)
            self.assertEqual((high << 16) | low, expected, f"{label} must write row {row}")

    def test_the_bands_are_full_panel_width(self):
        self.assertEqual(self.apply("--b0"), 0)
        self.assertIn(f"movz\tx11, #(0x{self.beacon.WIDTH:04x})", self.block("B0"))

    def test_a_plain_build_carries_nothing(self):
        self.assertEqual(self.apply(), 0)
        self.assertNotIn("LUMIA_ENTRY_BEACON", self.text())
        self.assertEqual(self.beacon.main(["--root", str(self.root), "--b0", "--check"]), 1,
                         "the check must fail when a requested beacon is absent")

    def test_injection_is_idempotent(self):
        self.assertEqual(self.apply("--b0", "--b1"), 0)
        once = self.text()
        self.assertEqual(self.apply("--b0", "--b1"), 0)
        self.assertEqual(self.text().count("LUMIA_ENTRY_BEACON"), once.count("LUMIA_ENTRY_BEACON"))


if __name__ == "__main__":
    unittest.main()
