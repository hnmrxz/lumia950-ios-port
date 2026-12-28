#!/usr/bin/env python3
"""Tests for ci/boot-progress.py: two calls, the first inside arm_init, once, and checkable."""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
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

    def test_the_band_geometry_is_nine_pages_with_cross_row_fragments(self):
        """stride 4320 > 4096, so the eight rows cross nine pages and one page holds two fragments."""
        pages = self.module.band_pages(300)
        self.assertEqual(len(pages), 9)
        offsets = [page for page, _ in pages]
        self.assertEqual(offsets[0], 300 * 4320 & ~4095)
        self.assertEqual(pages[0][1], [(300, 0, 608)])
        self.assertEqual(pages[1][1], [(300, 608, 1080), (301, 0, 552)])
        self.assertEqual(pages[-1][1], [(307, 216, 1080)])
        total = sum(end - start for _, fragments in pages for _, start, end in fragments)
        self.assertEqual(total, 8 * 1080, "every pixel of the eight rows is covered exactly once")

    def test_the_pre_vm_cover_compares_each_page_and_paints_only_verified_ones(self):
        module = self.module
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        path = tree / "arm_init.c"
        path.write_text(SAMPLE, encoding="utf-8")
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--apply"]), 0)
        text = path.read_text(encoding="utf-8")
        # the entry side records TTBR0 and the descriptor path of each page, after the draw
        self.assertIn("lumia_band_entry_pages[snap_index] = snap_page;", text)
        self.assertIn("lumia_band_entry_l1[snap_index] = snap_l1e;", text)
        self.assertIn("lumia_band_entry_l2[snap_index] = snap_l2e;", text)
        self.assertIn("lumia_band_entry_l3[snap_index] = snap_l3e;", text)
        self.assertIn("snap_index == LUMIA_BAND_PAGES", text)
        # the coverage side compares the recorded descriptors, requires EL1 write, and paints per page, rows 301-307 only
        start = text.index("per page, prove the mapping")
        block = text[start:text.index("arm_vm_init(xmaxmem, args);", start)]
        for required in ("cover_l1e != lumia_band_entry_l1[cover_i]",
                         "cover_l2e != lumia_band_entry_l2[cover_i]",
                         "cover_l3e != lumia_band_entry_l3[cover_i]",
                         "cover_desc & (1ULL << 7)",
                         "cover_desc & (1ULL << 10)",
                         "0xFFFF80FFu",
                         "piece_first",
                         "piece_last",
                         "dc civac",
                         "for (cover_row = 1; cover_row < 8; cover_row++)",
                         "lumia_band_entry_first",
                         "lumia_band_entry_last",
                         "lumia_band_entry_stride",
                         "lumia_band_entry_width",
                         "lumia_band_entry_delta"):
            self.assertIn(required, block, f"missing {required}")
        self.assertIsNone(re.search(r"(?<![0-9])(300|307)UL", block),
                          "the coverage block must cover the recorded band, not restate its rows")
        self.assertNotIn("300", block, "the coverage block must not write row 300")
        # the entry side computes its range from the row constant, never from the cache-cleaning loop's row
        snapshot = text[text.index("{ /* snapshot begin"):text.index("}", text.index("/* snapshot end")) + 1]
        self.assertIn("(unsigned long)pa + 300UL * stride", snapshot)
        self.assertIn("(unsigned long)pa + 307UL * stride + width * 4", snapshot)
        self.assertIsNone(re.search(r"\brow\b", snapshot), "the snapshot must not reuse the loop variable")
        self.assertNotIn("kprintf", block)
        self.assertNotIn("PE_parse_boot_argn", block)
        for table in ("cover_l1t", "cover_l2t", "cover_l3t"):
            self.assertIsNone(re.search(rf"{table}\[[^\]]*\]\s*=", block), f"the block must not modify {table}")
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--check"]), 0)
        self.assertEqual(module.main(["--root", temporary, "--band-row", "300", "--check"]), 1)


# A host harness for the snapshot block the injector actually emits. The block is lifted out of the generated arm_init.c and
# compiled against a hand-built identity page table, so the test exercises the C the kernel would run -- not a Python model of
# it. It is how the 7451F8FD defect would have been caught: `row` is 20790 after the cache-clean loop, and a snapshot that reuses
# it cannot record the band's pages.
SNAPSHOT_HARNESS = r'''
#include <stdint.h>
#include <stdio.h>
#define ARM_TTE_TABLE_MASK 0x0000FFFFFFFFF000ULL
#define LUMIA_BAND_PAGES 9
#if defined(_MSC_VER)
#define SNAPSHOT_ALIGN(n) __declspec(align(n))
#else
#define SNAPSHOT_ALIGN(n) __attribute__((aligned(n)))
#endif
static unsigned long lumia_band_entry_pages[9];
static uint64_t lumia_band_entry_l1[9];
static uint64_t lumia_band_entry_l2[9];
static uint64_t lumia_band_entry_l3[9];
static int lumia_band_entry_level[9];
static int lumia_band_entry_count;
static int lumia_band_entry_valid;
static int lumia_band_entry_row_first;
static int lumia_band_entry_row_last;
static unsigned long lumia_band_entry_first;
static unsigned long lumia_band_entry_last;
static unsigned long lumia_band_entry_stride;
static unsigned long lumia_band_entry_width;
static uint64_t lumia_band_entry_delta;
static uint64_t lumia_band_entry_ttbr0;
static SNAPSHOT_ALIGN(4096) uint64_t lumia_tables[3][512];

int main(void)
{
	unsigned long pa = 0x00400000UL;
	unsigned long stride = 4320UL;
	unsigned long width = 1080UL;
	unsigned long to_va = 0;
	uint64_t ttbr0 = (uint64_t)(uintptr_t)&lumia_tables[0][0];
	unsigned long i;
	lumia_tables[0][0] = ((uint64_t)(uintptr_t)&lumia_tables[1][0]) | 3ULL;
	lumia_tables[1][2] = ((uint64_t)(uintptr_t)&lumia_tables[2][0]) | 3ULL;
	for (i = 0; i < 512; i++) {
		lumia_tables[2][i] = ((pa & ~0x1FFFFFUL) + i * 4096UL) | 0x443ULL;
	}
%(preamble)s
%(block)s
	printf("valid=%%d count=%%d first=%%lu last=%%lu row_first=%%d row_last=%%d p0=%%lu p8=%%lu levels=%%d%%d%%d%%d%%d%%d%%d%%d%%d\n",
	       lumia_band_entry_valid, lumia_band_entry_count, lumia_band_entry_first, lumia_band_entry_last,
	       lumia_band_entry_row_first, lumia_band_entry_row_last,
	       lumia_band_entry_pages[0], lumia_band_entry_pages[8],
	       lumia_band_entry_level[0], lumia_band_entry_level[1], lumia_band_entry_level[2],
	       lumia_band_entry_level[3], lumia_band_entry_level[4], lumia_band_entry_level[5],
	       lumia_band_entry_level[6], lumia_band_entry_level[7], lumia_band_entry_level[8]);
	return 0;
}
'''


YELLOW_HARNESS = r'''
#include <stdint.h>
#include <stdio.h>
#define LUMIA_BAND_PAGES 9
/* the witness must not depend on the snapshot's verdict */
static int lumia_band_entry_valid = 0;
static unsigned long lumia_band_entry_first;
static unsigned long lumia_band_entry_last;

int main(void)
{
	static unsigned int frame[334000];
	unsigned long long pa = (unsigned long long)(uintptr_t)frame;
	unsigned long stride = 4320UL;
	unsigned long width = 1080UL;
	unsigned long i;
	unsigned long dirty = 0;
	unsigned long bad = 0;
	for (i = 0; i < 334000UL; i++) {
		frame[i] = 0xA5A5A5A5u;
	}
%(block)s
	for (i = 0; i < 300UL * 1080UL; i++) {
		if (frame[i] != 0xA5A5A5A5u) { dirty++; }
	}
	for (i = 300UL * 1080UL; i < 308UL * 1080UL; i++) {
		if (frame[i] != 0xFFFFFF00u) { bad++; }
	}
	for (i = 308UL * 1080UL; i < 334000UL; i++) {
		if (frame[i] != 0xA5A5A5A5u) { dirty++; }
	}
	printf("valid=%%d dirty=%%lu bad=%%lu written=%%lu\n", lumia_band_entry_valid, dirty, bad,
	       308UL * 1080UL - 300UL * 1080UL);
	return 0;
}
'''


STATUS_HARNESS = r'''
#include <stdint.h>
#include <stdio.h>
#define LUMIA_BAND_PAGES 9
static int lumia_band_entry_valid;
static int lumia_band_entry_count;
#if defined(_MSC_VER)
#define STATUS_ALIGN(n) __declspec(align(n))
#else
#define STATUS_ALIGN(n) __attribute__((aligned(n)))
#endif
static STATUS_ALIGN(4096) unsigned int frame[334000];
int main(int argc, char **argv)
{
	unsigned long long pa = (unsigned long long)(uintptr_t)frame;
	unsigned long stride = 4320UL;
	unsigned long width = 1080UL;
	unsigned long i;
	unsigned long blue = 0;
	unsigned long orange = 0;
	unsigned long dirty = 0;
	lumia_band_entry_valid = (argc > 1 && argv[1][0] == '1') ? 1 : 0;
	lumia_band_entry_count = lumia_band_entry_valid ? 9 : 0;
	for (i = 0; i < 334000UL; i++) {
		frame[i] = 0xA5A5A5A5u;
	}
%(block)s
	for (i = 0; i < 108UL; i++) {
		if (frame[300UL * 1080UL + i] == 0xFF0000FFu) { blue++; }
		if (frame[300UL * 1080UL + i] == 0xFFFF8000u) { orange++; }
	}
	for (i = 0; i < 300UL * 1080UL; i++) {
		if (frame[i] != 0xA5A5A5A5u) { dirty++; }
	}
	for (i = 300UL * 1080UL + 108UL; i < 334000UL; i++) {
		if (frame[i] != 0xA5A5A5A5u) { dirty++; }
	}
	printf("valid=%%d blue=%%lu orange=%%lu dirty=%%lu\n", lumia_band_entry_valid, blue, orange, dirty);
	return 0;
}
'''


class GeneratedSnapshotTests(unittest.TestCase):
    """The snapshot block is judged as generated C, with the page table it walks built by the test."""

    @classmethod
    def setUpClass(cls):
        cls.module = load()

    def injected(self, band_row: int = 300) -> str:
        """The generated C, from a committed fixture rather than a cached build tree.

        `build/` is ignored, so a test that needed `build/local/xnu-arm_init.c` would skip on every CI runner and
        the generated-C checks would never execute there. SAMPLE already carries the two anchors the injector needs.
        """
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        path = tree / "arm_init.c"
        path.write_text(SAMPLE, encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", str(band_row),
                                           "--pre-vm-cover", "--apply"]), 0)
        return path.read_text(encoding="utf-8")

    @staticmethod
    def snapshot(text: str) -> str:
        start = text.index("{ /* snapshot begin")
        end = text.index("}", text.index("/* snapshot end", start)) + 1
        return text[start:end]

    def run_generated(self, block: str, preamble: str = "") -> dict:
        compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if compiler is None:
            self.skipTest("no C compiler on this host; the generated-C harness runs on the Linux CI runner")
        work = pathlib.Path(tempfile.mkdtemp())
        source = work / "snapshot.c"
        executable = work / "snapshot"
        source.write_text(SNAPSHOT_HARNESS % {"preamble": preamble, "block": block}, encoding="utf-8")
        compiled = subprocess.run([compiler, "-std=c99", "-O0", "-o", str(executable), str(source)],
                                  capture_output=True, text=True)
        self.assertEqual(compiled.returncode, 0,
                         "the generated snapshot does not compile:\n" + compiled.stderr + "\n" + source.read_text()[:4000])
        run = subprocess.run([str(executable)], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        values = {key: int(value) for key, value in re.findall(r"(\w+)=(\d+)", run.stdout) if key != "levels"}
        match = re.search(r"levels=(\d{9})", run.stdout)
        self.assertIsNotNone(match, run.stdout)
        values["levels"] = match.group(1)
        return values

    def test_the_generated_snapshot_records_the_nine_band_pages(self):
        text = self.injected()
        block = self.snapshot(text)
        self.assertIn("(unsigned long)pa + 300UL * stride", block)
        self.assertIn("(unsigned long)pa + 307UL * stride + width * 4", block)
        self.assertIsNone(re.search(r"\brow\b", block),
                          "the snapshot must not reuse the drawing loop's row variable")
        values = self.run_generated(block)
        first = 0x00400000 + 300 * 4320
        last = 0x00400000 + 307 * 4320 + 1080 * 4
        self.assertEqual(values["valid"], 1)
        self.assertEqual(values["count"], 9)
        self.assertEqual(values["first"], first)
        self.assertEqual(values["last"], last)
        self.assertEqual(values["p0"], first & ~4095)
        self.assertEqual(values["p8"], (last - 1) & ~4095)
        self.assertEqual(values["row_first"], 300)
        self.assertEqual(values["row_last"], 307)
        self.assertEqual(values["levels"], "333333333")

    def test_the_generated_snapshot_refuses_the_cache_loop_row(self):
        """The 7451F8FD shape: with `row` at its post-loop 20790 the block must refuse, not walk the wrong range."""
        block = self.snapshot(self.injected())
        polluted = block.replace(
            "unsigned long snap_first = (unsigned long)pa + 300UL * stride;",
            "unsigned long snap_first = (unsigned long)pa + row * stride;")
        polluted = polluted.replace(
            "unsigned long snap_last = (unsigned long)pa + 307UL * stride + width * 4;",
            "unsigned long snap_last = (unsigned long)pa + (row + 7) * stride + width * 4;")
        self.assertNotEqual(polluted, block, "the mutation must change the generated snapshot")
        values = self.run_generated(polluted, preamble="unsigned long row = 20790;")
        self.assertEqual(values["valid"], 0)
        self.assertEqual(values["count"], 0, "a wrong range must not be walked or recorded")

    def test_the_generated_snapshot_rejects_a_truncated_span(self):
        """A ten-page span with nine slots: the ninth page is not the last page, so nothing may be painted."""
        block = self.snapshot(self.injected())
        block = block.replace("(unsigned long)pa + 307UL * stride + width * 4",
                              "(unsigned long)pa + 308UL * stride + width * 4")
        block = block.replace("snap_last_page - snap_first_page == 8UL * 4096UL",
                              "snap_last_page - snap_first_page == 9UL * 4096UL")
        values = self.run_generated(block)
        self.assertEqual(values["count"], 9)
        self.assertEqual(values["valid"], 0, "a span whose cursor never reaches the last page must be refused")

    def test_the_generated_snapshot_rejects_a_page_without_a_leaf(self):
        values = self.run_generated(self.snapshot(self.injected()), preamble="lumia_tables[2][319] = 0;")
        self.assertEqual(values["count"], 9)
        self.assertEqual(values["valid"], 0)

    def test_the_generated_snapshot_rejects_a_read_only_page(self):
        values = self.run_generated(self.snapshot(self.injected()), preamble="lumia_tables[2][317] |= (1ULL << 7);")
        self.assertEqual(values["valid"], 0)

    def test_the_generated_snapshot_rejects_a_page_that_is_not_identity(self):
        values = self.run_generated(self.snapshot(self.injected()),
                                    preamble="lumia_tables[2][318] = (7UL << 12) | 0x443ULL;")
        self.assertEqual(values["valid"], 0)

    def test_the_generated_snapshot_rejects_a_page_without_af(self):
        values = self.run_generated(self.snapshot(self.injected()), preamble="lumia_tables[2][320] &= ~(1ULL << 10);")
        self.assertEqual(values["valid"], 0)

    # The yellow completion witness: it runs after the snapshot and must write exactly the red band's rows, through the same
    # base/stride, with its own loop variables. This harness compiles the generated block against a plain word buffer: the
    # buffer is the "framebuffer", so a write outside the eight rows shows up as a dirty sentinel.
    @staticmethod
    def yellow(text: str) -> str:
        start = text.index("{ /* yellow band begin")
        end = text.index("}", text.index("/* yellow band end", start)) + 1
        return text[start:end]

    def run_yellow(self, block: str) -> dict:
        compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if compiler is None:
            self.skipTest("no C compiler on this host; the generated-C harness runs on the Linux CI runner")
        work = pathlib.Path(tempfile.mkdtemp())
        source = work / "yellow.c"
        executable = work / "yellow"
        # `dc civac`/`dsb sy` are AArch64 instructions: a host x86 gcc assembler rejects them. They are verified as text
        # above and compiled for the target by the kernel build (clang, AArch64). What this harness executes is the store
        # loop, which is architecture-neutral C -- so the host copy drops only the asm lines.
        local = "\n".join("" if "__asm__" in line else line for line in block.splitlines())
        source.write_text(YELLOW_HARNESS % {"block": local}, encoding="utf-8")
        compiled = subprocess.run([compiler, "-std=c99", "-O0", "-o", str(executable), str(source)],
                                  capture_output=True, text=True)
        self.assertEqual(compiled.returncode, 0,
                         "the generated yellow band does not compile:\n" + compiled.stderr + "\n" + source.read_text()[:4000])
        run = subprocess.run([str(executable)], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        return {key: int(value) for key, value in re.findall(r"(\w+)=(\d+)", run.stdout)}

    def test_the_generated_yellow_band_writes_only_the_red_band_rows(self):
        text = self.injected()
        block = self.yellow(text)
        # the same rows, the same value, and no reuse of the variables the red band's loops leave behind
        self.assertIn("for (yellow_row = 300; yellow_row < 308; yellow_row++)", block)
        self.assertIn("for (yellow_col = 0; yellow_col < width; yellow_col++)", block)
        self.assertIn("for (yellow_clean = (300 * stride) / 64; yellow_clean < (308 * stride) / 64; yellow_clean++)", block)
        self.assertIn("0xFFFFFF00u", block)
        self.assertIsNone(re.search(r"(?<![A-Za-z0-9_])(row|column)(?![A-Za-z0-9_])", block))
        values = self.run_yellow(block)
        self.assertEqual(values["dirty"], 0, "nothing outside rows 300..307 may change")
        self.assertEqual(values["bad"], 0, "every word of the eight rows must be the yellow value")
        self.assertEqual(values["written"], 8 * 1080)
        self.assertEqual(values["valid"], 0, "the witness runs even with lumia_band_entry_valid at zero")

    def test_the_yellow_band_follows_the_snapshot_and_precedes_the_platform_call(self):
        text = self.injected()
        snapshot_end = text.index("/* snapshot end")
        yellow = text.index("{ /* yellow band begin")
        platform = text.index("PE_init_platform(FALSE, args);")
        vm = text.index("arm_vm_init(xmaxmem, args);")
        self.assertLess(snapshot_end, yellow, "the yellow band has to be after the whole snapshot block")
        self.assertLess(yellow, platform, "and before the platform call, not after it")
        self.assertLess(platform, vm)
        block = self.yellow(text)
        self.assertNotIn("if (", block, "the yellow band must be unconditional")
        self.assertNotIn("lumia_band_entry_valid", block)
        self.assertNotIn("snap_", block)
        for forbidden in ("296", "298"):
            self.assertNotIn(forbidden, block, "the witness must not touch rows outside 300..307")

    def test_check_rejects_a_yellow_band_that_reuses_row_or_moves(self):
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        path = tree / "arm_init.c"
        path.write_text(SAMPLE, encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--apply"]), 0)
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--check"]), 0)
        original = path.read_text(encoding="utf-8")
        # the 7451F8FD shape, now in the witness: the drawing and cleaning loops share one variable
        path.write_text(original.replace(
            "for (yellow_row = 300; yellow_row < 308; yellow_row++)",
            "for (row = 300; row < 308; row++)", 1), encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--check"]), 1)
        # a witness on another row is not the red band's row
        path.write_text(original.replace(
            "for (yellow_row = 300; yellow_row < 308; yellow_row++)",
            "for (yellow_row = 296; yellow_row < 304; yellow_row++)", 1), encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--check"]), 1)

    @staticmethod
    def status(text: str) -> str:
        start = text.index("{ /* snapshot status begin")
        end = text.index("}", text.index("/* snapshot status end", start)) + 1
        return text[start:end]

    @staticmethod
    def cyan(text: str) -> str:
        start = text.index("/* post-PE cyan begin")
        early = text.index('PE_parse_boot_argn("lumia-early-bar"', start)
        return text[start:text.rindex("}", start, early) + 1]

    def run_status(self, block: str, valid: bool) -> dict:
        compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if compiler is None:
            self.skipTest("no C compiler on this host; the generated-C harness runs on the Linux CI runner")
        work = pathlib.Path(tempfile.mkdtemp())
        source = work / "status.c"
        executable = work / "status"
        local = "\n".join("" if "__asm__" in line else line for line in block.splitlines())
        source.write_text(STATUS_HARNESS % {"block": local}, encoding="utf-8")
        compiled = subprocess.run([compiler, "-std=c99", "-O0", "-o", str(executable), str(source)],
                                  capture_output=True, text=True)
        self.assertEqual(compiled.returncode, 0,
                         "the generated status segment does not compile:\n" + compiled.stderr + "\n" + source.read_text()[:4000])
        run = subprocess.run([str(executable), "1" if valid else "0"], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        return {key: int(value) for key, value in re.findall(r"(\w+)=(\d+)", run.stdout)}

    def test_the_status_segment_is_108_pixels_inside_page_316(self):
        text = self.injected()
        block = self.status(text)
        self.assertIn("for (status_col = 0; status_col < 108; status_col++)", block)
        self.assertIn("unsigned long status_offset = 300UL * stride;", block)
        self.assertIn("0xFF0000FFu", block)
        self.assertIn("0xFFFF8000u", block)
        self.assertIn("status_offset + 108UL * 4", block, "the cache cleaning must cover exactly 432 bytes")
        self.assertLess(text.index("/* yellow band end"), text.index("/* snapshot status begin"))
        self.assertLess(text.index("/* snapshot status begin"), text.index("PE_init_platform(FALSE, args);"))
        accepted = self.run_status(block, True)
        self.assertEqual(accepted["blue"], 108)
        self.assertEqual(accepted["orange"], 0)
        self.assertEqual(accepted["dirty"], 0)
        refused = self.run_status(block, False)
        self.assertEqual(refused["blue"], 0)
        self.assertEqual(refused["orange"], 108)
        self.assertEqual(refused["dirty"], 0)

    def test_the_post_pe_witness_sits_before_the_early_bar_parse(self):
        text = self.injected()
        platform = text.index("PE_init_platform(FALSE, args);")
        cyan = text.index("/* post-PE cyan begin")
        early = text.index('PE_parse_boot_argn("lumia-early-bar"')
        self.assertLess(platform, cyan, "the witness must follow the platform call")
        self.assertLess(cyan, early, "the witness must precede the first boot-argument parse")
        block = self.cyan(text)
        self.assertIn("for (cyan_row = 1; cyan_row < 8; cyan_row++)", block)
        self.assertIn("0xFF00FFFFu", block)
        self.assertNotIn("300", block, "the witness must not touch row 300")
        for required in ("cyan_ttbr0 == lumia_band_entry_ttbr0", "cyan_l1e != lumia_band_entry_l1[cyan_i]",
                         "piece_first", "piece_last", "1ULL << 10", "1ULL << 7", "dc civac"):
            self.assertIn(required, block, f"missing {required}")
        for forbidden in ("PE_parse_boot_argn", "kprintf", "lumia_gpt_selfcheck"):
            self.assertNotIn(forbidden, block)

    def test_check_rejects_a_post_pe_witness_on_row_300_or_after_the_parse(self):
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        path = tree / "arm_init.c"
        path.write_text(SAMPLE, encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--apply"]), 0)
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--check"]), 0)
        original = path.read_text(encoding="utf-8")
        path.write_text(original.replace("for (cyan_row = 1; cyan_row < 8; cyan_row++)",
                                         "for (cyan_row = 0; cyan_row < 7; cyan_row++)", 1), encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--check"]), 1)
        path.write_text(original.replace("0xFF00FFFFu", "0xFFFF80FFu", 1), encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--check"]), 1)
        block = self.cyan(original)
        moved = original.replace(block, "", 1) + block
        path.write_text(moved, encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover", "--check"]), 1)


    def test_the_status_only_variant_is_round5_plus_the_status_segment(self):
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        path = tree / "arm_init.c"
        path.write_text(SAMPLE, encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover",
                                           "--status-only", "--apply"]), 0)
        text = path.read_text(encoding="utf-8")
        self.assertIn("/* snapshot status begin", text)
        self.assertIn("0xFF0000FFu", text)
        self.assertNotIn("/* post-PE cyan begin", text)
        self.assertIn("for (cover_row = 0; cover_row < 8; cover_row++)", text)
        self.assertIn("cover_written_first", text)
        self.assertNotIn("for (cover_row = 1; cover_row < 8; cover_row++)", text)
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover",
                                           "--status-only", "--check"]), 0)
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover",
                                           "--check"]), 1)


    def test_the_cyan_only_variant_is_round5_plus_the_cyan_witness(self):
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        path = tree / "arm_init.c"
        path.write_text(SAMPLE, encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover",
                                           "--cyan-only", "--apply"]), 0)
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("/* snapshot status begin", text)
        self.assertIn("/* post-PE cyan begin", text)
        self.assertIn("0xFF00FFFFu", text)
        self.assertIn("for (cover_row = 0; cover_row < 8; cover_row++)", text)
        self.assertIn("cover_written_first", text)
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover",
                                           "--cyan-only", "--check"]), 0)
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover",
                                           "--check"]), 1)

    def test_the_magenta_only_variant_is_round5_plus_the_new_magenta(self):
        temporary = tempfile.mkdtemp()
        tree = pathlib.Path(temporary) / "osfmk" / "arm"
        tree.mkdir(parents=True)
        path = tree / "arm_init.c"
        path.write_text(SAMPLE, encoding="utf-8")
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover",
                                           "--magenta-only", "--apply"]), 0)
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("/* snapshot status begin", text)
        self.assertNotIn("/* post-PE cyan begin", text)
        self.assertIn("for (cover_row = 1; cover_row < 8; cover_row++)", text)
        self.assertIn("piece_first", text)
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover",
                                           "--magenta-only", "--check"]), 0)
        self.assertEqual(self.module.main(["--root", temporary, "--band-row", "300", "--pre-vm-cover",
                                           "--check"]), 1)


if __name__ == "__main__":
    unittest.main()
