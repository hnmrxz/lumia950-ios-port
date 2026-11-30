#!/usr/bin/env python3
"""Tests for scripts/qemu-beacon-check.py: the comparison, not the emulator.

The emulator run itself needs QEMU and a firmware image, so it is not tested here. What is tested is the decision the script makes about the bytes a
run returned: the expected pixel, a full row, a partial row, an unreadable row, and the note that keeps a pass from being read as a handset result.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load():
    spec = importlib.util.spec_from_file_location("qemu_beacon_check", ROOT / "scripts" / "qemu-beacon-check.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class QemuBeaconCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load()

    def test_the_expected_pixel_is_bgra_little_endian(self):
        # blue 0xFF0000FF stored little-endian is FF 00 00 FF; cyan 0xFF00FFFF is FF FF 00 FF
        self.assertEqual(self.module.EXPECTED_BYTES["B0"], "ff0000ff")
        self.assertEqual(self.module.EXPECTED_BYTES["B1"], "ffff00ff")

    def test_a_full_row_passes(self):
        row = self.module.expected_hex("B0")
        result = self.module.check_read(row, "B0")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["pixels"], 16)

    def test_a_row_of_another_colour_fails(self):
        row = self.module.expected_hex("B1")
        result = self.module.check_read(row, "B0")
        self.assertFalse(result["ok"])
        self.assertEqual(result["matching_pixels_from_the_start"], 0)

    def test_a_partially_written_row_says_how_far_it_got(self):
        row = self.module.EXPECTED_BYTES["B0"] * 3 + "00000000" * 13
        result = self.module.check_read(row, "B0")
        self.assertFalse(result["ok"])
        self.assertEqual(result["matching_pixels_from_the_start"], 3)

    def test_an_unreadable_row_fails_with_the_reason(self):
        result = self.module.check_read("unreadable: no such memory", "B1")
        self.assertFalse(result["ok"])
        self.assertIn("no such memory", result["problem"])

    def test_a_missing_read_fails(self):
        self.assertFalse(self.module.check_read(None, "B0")["ok"])

    def test_the_framebuffer_note_is_part_of_the_contract(self):
        text = (ROOT / "scripts" / "qemu-beacon-check.py").read_text(encoding="utf-8")
        self.assertIn("framebuffer_note", text)
        self.assertIn("does not prove the panel's identity mapping", " ".join(text.split()))
        self.assertIn("memory_row_observable", text)
        self.assertIn("registers_at_the_store_ok", text)
        self.assertIn("EMULATION ONLY", text)

    def test_a_row_below_the_ram_base_is_not_a_read_back(self):
        """The pass condition must not treat an all-zero non-RAM read as a memory observation."""
        text = (ROOT / "scripts" / "qemu-beacon-check.py").read_text(encoding="utf-8")
        self.assertIn("address >= ram_base", text)
        self.assertIn("memory_row_observable", text)


if __name__ == "__main__":
    sys.exit(unittest.main())
