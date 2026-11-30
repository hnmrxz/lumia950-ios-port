#!/usr/bin/env python3
"""P0-A tests: the loader's boot_args must be the structure the pinned XNU reads.

Every case here is executable on the host: the layouts are computed from the field lists both sides declare, and the command-line rules are
checked against the boundary where start.s reads bootFlags.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class BootArgsAbiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.abi = load("bootargs", "bootargs.py")

    def test_the_pinned_layout_is_what_the_header_says(self):
        xnu = self.abi.xnu_layout()
        self.assertEqual(xnu.size, 0x2E0, "sizeof(boot_args) in xnu-8796.141.3")
        self.assertEqual(xnu.offsets["CommandLine"], 0x6C)
        self.assertEqual(xnu.field("CommandLine").size, 608)
        self.assertEqual(xnu.offsets["bootFlags"], 0x2D0)
        self.assertEqual(xnu.offsets["memSizeActual"], 0x2D8)
        self.assertEqual(xnu.offsets["Video"], 0x28)
        self.assertEqual(xnu.offsets["deviceTreeP"], 0x60)

    def test_the_aligned_loader_layout_equals_it_field_for_field(self):
        self.assertEqual(self.abi.compare(608), [], "a 608-byte command line must line every field up")

    def test_the_old_loader_layout_is_reported_as_a_mismatch(self):
        problems = self.abi.compare(1024)
        self.assertTrue(any("sizeof" in problem for problem in problems))
        self.assertTrue(any("bootFlags" in problem for problem in problems))
        self.assertTrue(any("CommandLine length" in problem for problem in problems))

    def test_every_field_offset_is_compared_not_only_the_known_ones(self):
        """A drift in any field must fail, even one that happens to work today."""
        loader = self.abi.loader_layout(608)
        xnu = self.abi.xnu_layout()
        for xnu_name, loader_name in self.abi.PAIRS:
            self.assertEqual(xnu.offsets[xnu_name], loader.offsets[loader_name],
                             f"{xnu_name} must sit where XNU reads it")

    def test_a_command_line_at_the_limit_is_accepted(self):
        ok, message = self.abi.validate_command_line("a" * 607)
        self.assertTrue(ok, message)

    def test_a_command_line_one_byte_over_is_refused(self):
        ok, message = self.abi.validate_command_line("a" * 608)
        self.assertFalse(ok, "608 bytes leaves no room for the NUL")
        self.assertIn("at most 607", message)

    def test_a_command_line_with_an_embedded_nul_is_refused(self):
        ok, message = self.abi.validate_command_line("-v x\0y")
        self.assertFalse(ok)
        self.assertIn("NUL", message)

    def test_the_refusal_explains_the_boundary(self):
        """The message has to name the address where start.s reads bootFlags, or the reader cannot see why 607 matters."""
        _, message = self.abi.validate_command_line("a" * 608)
        self.assertIn("0x2d0", message)

    def test_multibyte_text_is_measured_in_bytes_not_characters(self):
        ok, _ = self.abi.validate_command_line("测" * 203)   # 609 bytes
        self.assertFalse(ok, "UTF-8 length is what the kernel sees")
        ok, _ = self.abi.validate_command_line("测" * 202)   # 606 bytes
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
