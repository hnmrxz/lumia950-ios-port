#!/usr/bin/env python3
"""Tests for ci/boot-progress.py: two calls, the first inside arm_init, once, and checkable."""

from __future__ import annotations

import importlib.util
import re
import sys
import tempfile
import pathlib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SAMPLE = '''#include <pexpert/pexpert.h>

void arm_init(boot_args * args);

void
arm_init(
	boot_args       *args)
{
	int early = 0;

	PE_init_platform(FALSE, args); /* Get platform expert set up */

	configure_timer_apple_regs();

	arm_vm_init(xmaxmem, args);

	if (debug_boot_arg) {
		patch_low_glo();
	}
}
'''


def load():
    spec = importlib.util.spec_from_file_location("boot_progress_hook", ROOT / "ci" / "boot-progress.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class BootProgressHookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.tree = Path(self.temporary.name) / "osfmk" / "arm"
        self.tree.mkdir(parents=True)
        self.file = self.tree / "arm_init.c"
        self.file.write_text(SAMPLE, encoding="utf-8")

    def tearDown(self):
        self.temporary.cleanup()

    def test_arm_init_remembers_the_panel_without_drawing_through_it(self):
        """The record call is allowed before the platform expert; a store through the physical address is not.

        Before arm_vm_init the boot arguments' video base is a physical address with no mapping, so the old stage call was a guaranteed
        fault. Recording the numbers is harmless and that is all this position may do.
        """
        ok, message = self.module.apply_to(self.file)
        self.assertTrue(ok, message)
        text = self.file.read_text(encoding="utf-8")
        body = self.module.arm_init_body(text)
        self.assertIsNotNone(body, "the sample has no arm_init to anchor on")
        record = text.index("native_boot_progress_remember((void *)args->Video.v_baseAddr")
        self.assertGreater(record, body, "the record call must be inside arm_init")
        self.assertLess(record, text.index("PE_init_platform"), "it must come before the platform call")
        self.assertNotIn("native_boot_progress_stage((void *)args->Video.v_baseAddr", text,
                         "nothing may draw through the physical video base")

    def test_no_stage_draws_before_arm_vm_init(self):
        ok, message = self.module.apply_to(self.file)
        self.assertTrue(ok, message)
        text = self.file.read_text(encoding="utf-8")
        for stage in ("CommandLine, 0)", "CommandLine, 1)", "CommandLine, 2)"):
            self.assertNotIn(stage, text, "no stage may draw from the boot arguments' physical video base")

    def test_the_panel_comes_from_boot_args(self):
        self.assertTrue(self.module.apply_to(self.file)[0])
        text = self.file.read_text(encoding="utf-8")
        self.assertIn("(void *)args->Video.v_baseAddr", text)
        self.assertIn("args->Video.v_rowBytes", text)

    def test_apply_is_idempotent(self):
        self.assertTrue(self.module.apply_to(self.file)[0])
        once = self.file.read_text(encoding="utf-8")
        ok, message = self.module.apply_to(self.file)
        self.assertTrue(ok)
        self.assertIn("already", message)
        self.assertEqual(once, self.file.read_text(encoding="utf-8"))

    def test_check_rejects_an_untouched_file(self):
        ok, message = self.module.check(self.file)
        self.assertFalse(ok)
        self.assertIn("missing", message)

    def test_a_copy_without_arm_vm_init_is_skipped_not_failed(self):
        self.file.write_text("void arm_init(void)\n{\n}\n", encoding="utf-8")
        ok, message = self.module.apply_to(self.file)
        self.assertFalse(ok)
        self.assertTrue(message.startswith("skipped"), message)

    def test_one_patchable_copy_is_enough(self):
        other = Path(self.temporary.name) / "feeds" / "osfmk" / "arm"
        other.mkdir(parents=True)
        (other / "arm_init.c").write_text("int unrelated;\n", encoding="utf-8")
        code = self.module.main(["--root", self.temporary.name, "--apply"])
        self.assertEqual(code, 0, "a tree without the anchors must not fail the run on its own")

    def test_the_band_row_can_be_moved_without_losing_its_cache_cleaning(self):
        """A band moved to row 300 must clean rows 300..307, not the rows it used to occupy."""
        source = (ROOT / "ci" / "boot-progress.py").read_text(encoding="utf-8")
        spec = importlib.util.spec_from_file_location("boot_progress_band", ROOT / "ci" / "boot-progress.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        text = module.retarget_band(module.EARLY_MAP, 300)
        self.assertIn("for (row = 300; row < 308; row++)", text)
        self.assertIn("for (row = (300 * stride) / 64; row < (308 * stride) / 64; row++)", text)
        self.assertIn("((unsigned long)pa + 300 * stride) & ~4095UL", text)
        self.assertIn("((unsigned long)pa + 307 * stride + width * 4 - 1) & ~4095UL", text)
        self.assertNotIn("for (row = 8; row < 16; row++)", text, "no loop may stay at the old rows")
        self.assertNotIn("15 * stride", text, "and no bound may stay at the old last row")
        self.assertIn("--band-row", source, "the injector exposes the choice")

    def test_check_catches_a_band_that_was_not_moved(self):
        """A tree whose band still draws at rows 8..15 is not a tree for the row-300 experiment."""
        module = self.module
        source = (ROOT / "build" / "local" / "xnu-arm_init.c")
        if not source.is_file():
            self.skipTest("the cached arm_init.c is not present")
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        (tree / "arm_init.c").write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--apply"]), 0)
        text = (tree / "arm_init.c").read_text(encoding="utf-8")
        self.assertIn("for (row = 300; row < 308; row++)", text)
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--check"]), 0)
        # the same tree judged for row 400 must fail: the check is about the rows, not about the marker existing
        self.assertEqual(module.main(["--root", temporary, "--band-row", "400", "--check"]), 1)

    def test_a_failed_arm_init_check_is_not_hidden_by_a_passing_bsd_check(self):
        """The old dispatcher returned 0 when only bsd_init.c passed; a failure in any file it should check is fatal."""
        module = self.module
        source = (ROOT / "build" / "local" / "xnu-arm_init.c")
        if not source.is_file():
            self.skipTest("the cached arm_init.c is not present")
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        (tree / "arm_init.c").write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--apply"]), 0)
        # corrupt the band while leaving the rest of the injection intact
        path = tree / "arm_init.c"
        path.write_text(path.read_text(encoding="utf-8").replace("for (row = 300; row < 308; row++)",
                                                                 "for (row = 8; row < 16; row++)", 1),
                        encoding="utf-8")
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--check"]), 1)

    def test_the_gpt_self_check_is_off_unless_asked(self):
        module = self.module
        source = (ROOT / "build" / "local" / "xnu-arm_init.c")
        if not source.is_file():
            self.skipTest("the cached arm_init.c is not present")
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        (tree / "arm_init.c").write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--apply"]), 0)
        text = (tree / "arm_init.c").read_text(encoding="utf-8")
        self.assertNotIn("lumia_gpt_selfcheck", text, "no parser dependency by default")
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--check"]), 0)
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--gpt-selfcheck", "--check"]), 1)

    def test_the_pre_vm_cover_uses_the_entry_rows_behind_a_mapping_gate(self):
        """The coverage block must overwrite the entry band's own rows, and only when the mapping it recorded is still in force."""
        module = self.module
        source = (ROOT / "build" / "local" / "xnu-arm_init.c")
        if not source.is_file():
            self.skipTest("the cached arm_init.c is not present")
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        path = tree / "arm_init.c"
        path.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--apply"]), 0)
        text = path.read_text(encoding="utf-8")
        # the entry side records what the coverage side compares against
        self.assertIn("lumia_band_entry_ttbr0 = ttbr0;", text)
        self.assertIn("lumia_band_entry_first = (unsigned long)pa + band_row * stride;", text)
        self.assertIn("lumia_band_entry_last = (unsigned long)pa + (band_row + 7) * stride + width * 4 - 1;", text)
        # the coverage side covers those rows, not a row of its own
        start = text.index("overwrite the entry band")
        block = text[start:text.index("arm_vm_init(xmaxmem, args);", start)]
        self.assertIn("0xFFFF80FFu", block)
        self.assertIn("lumia_band_entry_first", block)
        self.assertIn("lumia_band_entry_last", block)
        self.assertIsNone(re.search(r"band_row\s*=\s*\d+", block), "the block must not choose its own row")
        for required in ("band_ttbr0 == lumia_band_entry_ttbr0", "lumia_band_entry_valid", "ttbr0_el1", "dc civac",
                         "band_mapped", "1ULL << 10"):
            self.assertIn(required, block)
        for forbidden in ("kprintf", "PE_parse_boot_argn", "lumia_gpt_selfcheck"):
            self.assertNotIn(forbidden, block)
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--check"]), 0)
        # a tree carrying the block fails when it was not requested, and the coverage is judged against the entry rows
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--check"]), 1)


if __name__ == "__main__":
    unittest.main()
