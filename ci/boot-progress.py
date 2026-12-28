#!/usr/bin/env python3
"""Call the boot-progress instrument from the earliest kernel stages.

Upstream does this with patches/xnu/zzz-boot-progress.patch, gated behind an audited storage closure this board
cannot satisfy. This inserts the equivalent calls for the Lumia 950:

  * after `PE_init_platform(FALSE, args);` in `osfmk/arm/arm_init.c` -- before `arm_vm_init` turns the MMU on,
    so the framebuffer physical address is still identity-mapped;
  * immediately before `arm_vm_init(xmaxmem, args);`
  * (nothing after it: `arm_vm_init` turns the MMU on, and a store to the framebuffer physical address without
    a mapping raises a synchronous exception -- measured in run 45764900801, which stopped at
    `_sleh_synchronous_sp1` before VM setup when a third call was placed after the call).

One bar per stage reaches the panel, so the number of bars is how far the kernel got. `--apply` is idempotent
and `--check` re-reads the edit, the same contract the other ci/ patches use.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

MARKER = "native_boot_progress_stage"

# The panel parameters come from boot_args.Video, measured in pexpert/pexpert/arm/boot.h of the pinned
# source: `unsigned long v_baseAddr, v_rowBytes, v_height`. Hard-coding them drew into unmapped space
# in QEMU (run 45764900801, synchronous exception before VM setup).
DECLARATION = ("\textern void native_boot_progress_remember(void *base, unsigned long stride, "
               "unsigned long height, const char *command_line);\n"
               "\textern void native_boot_progress_stage(void *base, unsigned long stride, "
               "unsigned long height, const char *command_line, int stage);\n")

# A bar drawn from vinfo, not from boot_args, and placed right after the platform expert has run.
#
# The stage-0 and stage-1 bars take their address from `args->Video.v_baseAddr`, which is the *physical* address the loader
# reported; storing there before the VM work faults. The console, however, is set up by PE_init_platform() through
# video_console.c, which maps the framebuffer and publishes the mapped address in `vinfo.v_baseaddr`. That is the address the
# bsd_init bar already uses successfully, so a store through it may work far earlier -- which would give the handset an
# observable point before the five bisect candidates instead of after them.
#
# It is behind its own boot argument so an ordinary boot is unchanged.
EARLY_BAR = (
    "\n\t/* Bring-up instrument: draw through the console's own mapping, before the rest of arm_init. */\n"
    "\tif (PE_parse_boot_argn(\"lumia-early-bar\", NULL, 0)) {\n"
    "\t\textern struct vc_info vinfo;\n"
    "\t\textern void native_boot_progress_stage(void *base, unsigned long stride, unsigned long height,\n"
    "\t\t        const char *command_line, int stage);\n"
    "\t\tif (vinfo.v_baseaddr != 0 && vinfo.v_rowbytes != 0 && vinfo.v_height != 0) {\n"
    "\t\t\tnative_boot_progress_stage((void *)vinfo.v_baseaddr, vinfo.v_rowbytes, vinfo.v_height,\n"
    "\t\t\t                           \"lumia-bars\", 0);\n"
    "\t\t}\n"
    "\t}\n"
)

AFTER_CONSOLE = (
    "\tPE_init_platform(FALSE, args); /* Get platform expert set up */\n"
)

# PE_init_platform() is what initialises the graphics console with the video parameters from boot_args, so this is the first
# point in the kernel where a line of text can reach the panel. On the handset that matters: the photograph of the hand-off page
# proves the loader ran, and a line printed here is what distinguishes "the kernel started" from "the kernel never ran". The
# marker is deliberately a plain kprintf, not a framebuffer store -- it goes through the console the platform expert set up,
# which is exactly what we want to test.
# Measured, not assumed: printing from arm_init faults. Run 45918861169 put a kprintf immediately after
# PE_init_platform(FALSE, args) and the kernel stopped at _sleh_synchronous_sp1 before VM setup, so the graphics console is
# not writable at that point -- the platform expert installs it, but its framebuffer mapping arrives later, with the VM work.
# The bars at the same point are fine because they store through the address the loader reported; the console's own write path
# is what faults. Any text from the kernel therefore has to wait until after arm_vm_init, which is why the first kernel line in
# this port is the one in bsd_init.

# The pre-VM band: a second witness immediately before arm_vm_init(). It does not assume the early mapping that EARLY_MAP installed is still
# valid; it walks the current TTBR0 tables, requires every page the band touches to be a valid descriptor with AF set and to map the same physical
# page (identity), and only then writes. It allocates nothing, modifies no table and calls nothing. The colour is orange, distinct from the
# loader's green, B0's blue, B1's cyan and the entry band's red; the rows sit below the entry band.

# Taken inside the entry band, after its draw and cache clean: TTBR0 and the descriptor path of each page the band touched. The pre-VM
# coverage block compares against these values, so "the mapping changed" is a comparison and not a guess.
def entry_snapshot(row: int = 300) -> str:
    """The mapping snapshot, taken inside the entry band after its draw and cache clean.

    The range is computed from the row the band was drawn at, never from a variable the drawing or cache-cleaning loops leave
    behind. That was the 7451F8FD defect: `row` is 20790 after the clean loop (308 * stride / 64), so the snapshot recorded a
    range 88 MB past the band, the pre-VM coverage found no fragment to paint, and a kernel that did reach the coverage block
    still showed a red band. The two comparisons at the top repeat the constants, so any future edit that reuses a loop variable
    fails the guard and paints nothing rather than walking a wrong range.
    """
    last = row + 7
    return (
        "\t\t\t\t\t{ /* snapshot begin: the mapping the band drew through: TTBR0 and the descriptor path of every page */\n"
        "\t\t\t\t\t\tunsigned long snap_first = (unsigned long)pa + %dUL * stride;\n"
        "\t\t\t\t\t\tunsigned long snap_last = (unsigned long)pa + %dUL * stride + width * 4;\n"
        "\t\t\t\t\t\tunsigned long snap_first_page = snap_first & ~4095UL;\n"
        "\t\t\t\t\t\tunsigned long snap_last_page = (snap_last - 1) & ~4095UL;\n"
        "\t\t\t\t\t\tunsigned long snap_page;\n"
        "\t\t\t\t\t\tint snap_index = 0;\n"
        "\t\t\t\t\t\tint snap_bad = 0;\n"
        "\t\t\t\t\t\tlumia_band_entry_ttbr0 = ttbr0;\n"
        "\t\t\t\t\t\tlumia_band_entry_first = 0;\n"
        "\t\t\t\t\t\tlumia_band_entry_last = 0;\n"
        "\t\t\t\t\t\tlumia_band_entry_stride = stride;\n"
        "\t\t\t\t\t\tlumia_band_entry_width = width;\n"
        "\t\t\t\t\t\tlumia_band_entry_delta = to_va;\n"
        "\t\t\t\t\t\tlumia_band_entry_row_first = %d;\n"
        "\t\t\t\t\t\tlumia_band_entry_row_last = %d;\n"
        "\t\t\t\t\t\tlumia_band_entry_valid = 0;\n"
        "\t\t\t\t\t\tif (snap_first == (unsigned long)pa + %dUL * stride &&\n"
        "\t\t\t\t\t\t    snap_last == (unsigned long)pa + %dUL * stride + width * 4 &&\n"
        "\t\t\t\t\t\t    snap_last > snap_first &&\n"
        "\t\t\t\t\t\t    snap_last_page - snap_first_page == 8UL * 4096UL) {\n"
        "\t\t\t\t\t\t\tlumia_band_entry_first = snap_first;\n"
        "\t\t\t\t\t\t\tlumia_band_entry_last = snap_last;\n"
        "\t\t\t\t\t\t\tfor (snap_page = snap_first_page; snap_page <= snap_last_page && snap_index < LUMIA_BAND_PAGES; snap_page += 4096) {\n"
        "\t\t\t\t\t\t\t\tuint64_t *snap_l1t = (uint64_t *)((ttbr0 & ARM_TTE_TABLE_MASK) + to_va);\n"
        "\t\t\t\t\t\t\t\tuint64_t snap_l1e = snap_l1t[(snap_page >> 30) & 0x1FF];\n"
        "\t\t\t\t\t\t\t\tuint64_t snap_l2e = 0;\n"
        "\t\t\t\t\t\t\t\tuint64_t snap_l3e = 0;\n"
        "\t\t\t\t\t\t\t\tint snap_level = 0;\n"
        "\t\t\t\t\t\t\t\tif ((snap_l1e & 3) == 1) {\n"
        "\t\t\t\t\t\t\t\t\tsnap_level = 1;\n"
        "\t\t\t\t\t\t\t\t} else if ((snap_l1e & 3) == 3) {\n"
        "\t\t\t\t\t\t\t\t\tuint64_t *snap_l2t = (uint64_t *)((snap_l1e & ARM_TTE_TABLE_MASK) + to_va);\n"
        "\t\t\t\t\t\t\t\t\tsnap_l2e = snap_l2t[(snap_page >> 21) & 0x1FF];\n"
        "\t\t\t\t\t\t\t\t\tif ((snap_l2e & 3) == 1) {\n"
        "\t\t\t\t\t\t\t\t\t\tsnap_level = 2;\n"
        "\t\t\t\t\t\t\t\t\t} else if ((snap_l2e & 3) == 3) {\n"
        "\t\t\t\t\t\t\t\t\t\tuint64_t *snap_l3t = (uint64_t *)((snap_l2e & ARM_TTE_TABLE_MASK) + to_va);\n"
        "\t\t\t\t\t\t\t\t\t\tsnap_l3e = snap_l3t[(snap_page >> 12) & 0x1FF];\n"
        "\t\t\t\t\t\t\t\t\t\tif ((snap_l3e & 3) == 3) {\n"
        "\t\t\t\t\t\t\t\t\t\t\tsnap_level = 3;\n"
        "\t\t\t\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t\t\tif (snap_level == 0) {\n"
        "\t\t\t\t\t\t\t\t\tsnap_bad = 1; /* the walk did not end in a leaf: no identity claim is possible */\n"
        "\t\t\t\t\t\t\t\t} else {\n"
        "\t\t\t\t\t\t\t\t\tuint64_t snap_desc = (snap_level == 3) ? snap_l3e : ((snap_level == 2) ? snap_l2e : snap_l1e);\n"
        "\t\t\t\t\t\t\t\t\tuint64_t snap_out = snap_desc & ARM_TTE_TABLE_MASK;\n"
        "\t\t\t\t\t\t\t\t\tuint64_t snap_want = snap_page;\n"
        "\t\t\t\t\t\t\t\t\tif (snap_level == 2) {\n"
        "\t\t\t\t\t\t\t\t\t\tsnap_out = snap_desc & 0x0000FFFFFFE00000ULL;\n"
        "\t\t\t\t\t\t\t\t\t\tsnap_want = snap_page & ~0x1FFFFFUL;\n"
        "\t\t\t\t\t\t\t\t\t} else if (snap_level == 1) {\n"
        "\t\t\t\t\t\t\t\t\t\tsnap_out = snap_desc & 0x0000FFFFC0000000ULL;\n"
        "\t\t\t\t\t\t\t\t\t\tsnap_want = snap_page & ~0x3FFFFFFFUL;\n"
        "\t\t\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t\t\t\tif ((snap_desc & 1) == 0 || (snap_desc & (1ULL << 10)) == 0 || (snap_desc & (1ULL << 7)) != 0) {\n"
        "\t\t\t\t\t\t\t\t\t\tsnap_bad = 1; /* invalid, AF clear, or read-only for EL1 */\n"
        "\t\t\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t\t\t\tif (snap_out != snap_want) {\n"
        "\t\t\t\t\t\t\t\t\t\tsnap_bad = 1; /* the descriptor does not map the page it was indexed with */\n"
        "\t\t\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t\t\tlumia_band_entry_pages[snap_index] = snap_page;\n"
        "\t\t\t\t\t\t\t\tlumia_band_entry_l1[snap_index] = snap_l1e;\n"
        "\t\t\t\t\t\t\t\tlumia_band_entry_l2[snap_index] = snap_l2e;\n"
        "\t\t\t\t\t\t\t\tlumia_band_entry_l3[snap_index] = snap_l3e;\n"
        "\t\t\t\t\t\t\t\tlumia_band_entry_level[snap_index] = snap_level;\n"
        "\t\t\t\t\t\t\t\tsnap_index++;\n"
        "\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t\t/* all nine pages recorded, the cursor past the last page, and every descriptor proved identity and EL1-writable */\n"
        "\t\t\t\t\t\t\tlumia_band_entry_count = snap_index;\n"
        "\t\t\t\t\t\t\tlumia_band_entry_valid = (snap_index == LUMIA_BAND_PAGES && snap_page > snap_last_page && snap_bad == 0) ? 1 : 0;\n"
        "\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t/* snapshot end */\n"
        "\t\t\t\t\t}\n"
    ) % (row, last, row, last, row, last)


def entry_yellow_band(row: int = 300) -> str:
    """The yellow band: an unconditional witness that the snapshot block returned.

    It is emitted after the snapshot's closing brace and before the state assignment, so it runs whether the snapshot
    accepted the range or refused it; a fault inside the snapshot stops execution before this block. It writes exactly the
    rows the red band used, through the same mapping, and it uses its own loop variables: `row` is 20790 after the red band's
    cache-cleaning loop, and reusing it was the 7451F8FD defect.

    No new page is touched: rows 300..307 cover the same nine 4 KiB pages the red band proved writable, at the same base,
    stride and width. The cache cleaning covers exactly the bytes this loop writes (here stride == width * 4, so the eight
    rows are contiguous).
    """
    last = row + 8
    return (
        "\t\t\t\t\t{ /* yellow band begin: the snapshot returned; draw unconditionally through the same band mapping */\n"
        "\t\t\t\t\t\tvolatile unsigned int *yellow_fb = (volatile unsigned int *)pa;\n"
        "\t\t\t\t\t\tunsigned long yellow_row;\n"
        "\t\t\t\t\t\tunsigned long yellow_col;\n"
        "\t\t\t\t\t\tunsigned long yellow_clean;\n"
        "\t\t\t\t\t\tfor (yellow_row = %d; yellow_row < %d; yellow_row++) {\n"
        "\t\t\t\t\t\t\tfor (yellow_col = 0; yellow_col < width; yellow_col++) {\n"
        "\t\t\t\t\t\t\t\tyellow_fb[(yellow_row * stride) / 4 + yellow_col] = 0xFFFFFF00u; /* BGRA yellow */\n"
        "\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\tfor (yellow_clean = (%d * stride) / 64; yellow_clean < (%d * stride) / 64; yellow_clean++) {\n"
        "\t\t\t\t\t\t\t__asm__ volatile(\"dc civac, %%0\" :: \"r\"((unsigned long)yellow_fb + yellow_clean * 64) : \"memory\");\n"
        "\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t__asm__ volatile(\"dsb sy\" ::: \"memory\");\n"
        "\t\t\t\t\t\t/* yellow band end */\n"
        "\t\t\t\t\t}\n"
    ) % (row, last, row, last)


def entry_status_segment(row: int = 300) -> str:
    """The snapshot verdict, as 108 pixels at the start of row 300.

    Row 300 starts at offset row*stride; the first 108 pixels are 432 bytes and live entirely inside relative framebuffer
    page 316, the page the red band already proved writable. Blue means the snapshot accepted all nine pages; orange means it
    returned but refused. This runs after the yellow band, so yellow is the completion signal and this segment the verdict.
    """
    return (
        "\t\t\t\t\t{ /* snapshot status begin: 108 pixels at x0-107 of line 300, inside page 316 */\n"
        "\t\t\t\t\t\tvolatile unsigned int *status_fb = (volatile unsigned int *)pa;\n"
        "\t\t\t\t\t\tunsigned long status_offset = %dUL * stride;\n"
        "\t\t\t\t\t\tunsigned long status_clean;\n"
        "\t\t\t\t\t\tunsigned int status_value = (lumia_band_entry_valid && lumia_band_entry_count == LUMIA_BAND_PAGES) ? 0xFF0000FFu : 0xFFFF8000u;\n"
        "\t\t\t\t\t\tint status_col;\n"
        "\t\t\t\t\t\tfor (status_col = 0; status_col < 108; status_col++) {\n"
        "\t\t\t\t\t\t\tstatus_fb[status_offset / 4 + status_col] = status_value;\n"
        "\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\tfor (status_clean = status_offset & ~63UL; status_clean < status_offset + 108UL * 4; status_clean += 64) {\n"
        "\t\t\t\t\t\t\t__asm__ volatile(\"dc civac, %%0\" :: \"r\"((unsigned long)status_fb + status_clean) : \"memory\");\n"
        "\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t__asm__ volatile(\"dsb sy\" ::: \"memory\");\n"
        "\t\t\t\t\t\t/* snapshot status end */\n"
        "\t\t\t\t\t}\n"
        "\t\t\t\t\t"
    ) % row


POST_PE_CYAN = """
	/* post-PE cyan begin: the platform expert returned. Re-walk the pages the entry band recorded and paint rows 301-307 cyan
	 * where the mapping is still the one the band used. This sits before the early boot-argument check on purpose: no parse
	 * call may sit between the return and this witness. No allocation, no table write, no TLB operation. */
	{
		uint64_t cyan_ttbr0 = 0;
		__asm__ volatile("mrs %0, ttbr0_el1" : "=r"(cyan_ttbr0));
		if (lumia_band_entry_valid && lumia_band_entry_count == LUMIA_BAND_PAGES &&
		    lumia_band_entry_last > lumia_band_entry_first &&
		    cyan_ttbr0 == lumia_band_entry_ttbr0) {
			uint64_t cyan_delta = lumia_band_entry_delta;
			unsigned long cyan_stride = lumia_band_entry_stride;
			unsigned long cyan_width = lumia_band_entry_width;
			unsigned long cyan_first = lumia_band_entry_first;
			unsigned long cyan_last = lumia_band_entry_last;
			int cyan_i;
			for (cyan_i = 0; cyan_i < LUMIA_BAND_PAGES; cyan_i++) {
				unsigned long cyan_page = lumia_band_entry_pages[cyan_i];
				uint64_t *cyan_l1t = (uint64_t *)((cyan_ttbr0 & 0x0000FFFFFFFFF000ULL) + cyan_delta);
				uint64_t cyan_l1e = cyan_l1t[(cyan_page >> 30) & 0x1FF];
				uint64_t cyan_l2e = 0;
				uint64_t cyan_l3e = 0;
				uint64_t cyan_desc;
				int cyan_level = lumia_band_entry_level[cyan_i];
				if (cyan_l1e != lumia_band_entry_l1[cyan_i]) {
					continue;
				}
				if (cyan_level == 2 || cyan_level == 3) {
					uint64_t *cyan_l2t = (uint64_t *)((cyan_l1e & 0x0000FFFFFFFFF000ULL) + cyan_delta);
					cyan_l2e = cyan_l2t[(cyan_page >> 21) & 0x1FF];
					if (cyan_l2e != lumia_band_entry_l2[cyan_i]) {
						continue;
					}
				}
				if (cyan_level == 3) {
					uint64_t *cyan_l3t = (uint64_t *)((cyan_l2e & 0x0000FFFFFFFFF000ULL) + cyan_delta);
					cyan_l3e = cyan_l3t[(cyan_page >> 12) & 0x1FF];
					if (cyan_l3e != lumia_band_entry_l3[cyan_i]) {
						continue;
					}
				}
				cyan_desc = (cyan_level == 3) ? cyan_l3e : ((cyan_level == 2) ? cyan_l2e : cyan_l1e);
				if ((cyan_desc & 3) == 0 || (cyan_desc & (1ULL << 10)) == 0 || (cyan_desc & (1ULL << 7)) != 0) {
					continue;
				}
				{
					unsigned long cyan_start = cyan_page;
					unsigned long cyan_end = cyan_page + 4096;
					unsigned long piece_first = 0;
					unsigned long piece_last = 0;
					int cyan_row;
					int painted = 0;
					for (cyan_row = 1; cyan_row < 8; cyan_row++) {
						unsigned long row_start = cyan_first + (unsigned long)cyan_row * cyan_stride;
						unsigned long row_end = row_start + cyan_width * 4;
						unsigned long piece_start = row_start > cyan_start ? row_start : cyan_start;
						unsigned long piece_end = row_end < cyan_end ? row_end : cyan_end;
						if (piece_start < piece_end && piece_start >= cyan_first && piece_end <= cyan_last) {
							volatile unsigned int *piece = (volatile unsigned int *)piece_start;
							unsigned long words = (piece_end - piece_start) / 4;
							unsigned long word;
							for (word = 0; word < words; word++) {
								piece[word] = 0xFF00FFFFu;  /* BGRA cyan */
							}
							if (!painted) {
								piece_first = piece_start;
								piece_last = piece_end;
								painted = 1;
							} else {
								if (piece_start < piece_first) {
									piece_first = piece_start;
								}
								if (piece_end > piece_last) {
									piece_last = piece_end;
								}
							}
						}
					}
					if (painted) {
						unsigned long clean;
						for (clean = piece_first & ~63UL; clean < piece_last; clean += 64) {
							__asm__ volatile("dc civac, %0" :: "r"(clean) : "memory");
						}
					}
				}
			}
			__asm__ volatile("dsb sy" ::: "memory");
		}
	}
"""


def post_pe_cyan() -> str:
    """The post-PE witness. It must run before the lumia-early-bar boot-argument check, not after it."""
    return POST_PE_CYAN


# The band covers eight rows of `stride` bytes; a page is 4096, so the rows cross pages and one page can hold the tail of one row and the head
# of the next. This is the arithmetic the injected C walks, kept here so the check and the tests can state the page count and the fragments.
PAGE = 4096


def band_pages(row: int, stride: int = 4320, width: int = 1080, rows: int = 8) -> list[tuple[int, list[tuple[int, int, int]]]]:
    """[(page_offset, [(row, first_x, last_x_exclusive), ...]), ...] for the eight-row band."""
    first = row * stride
    last = (row + rows - 1) * stride + width * 4
    pages = []
    page = first & ~(PAGE - 1)
    while page < last:
        fragments = []
        for r in range(row, row + rows):
            row_start = r * stride
            row_end = row_start + width * 4
            start = max(page, row_start)
            end = min(page + PAGE, row_end)
            if start < end:
                fragments.append((r, (start - row_start) // 4, (end - row_start) // 4))
        pages.append((page, fragments))
        page += PAGE
    return pages


PRE_VM_BAND = """
	/* Bring-up instrument: per page, prove the mapping the entry band used is unchanged and still EL1-writable, and only then
	 * paint that page's fragments magenta, rows 301-307 only. A page that fails keeps its colour. Nothing is allocated, no table is
	 * written, no TLB operation is added. The geometry is the geometry the snapshot recorded when the band was drawn. */
	{
		uint64_t cover_ttbr0 = 0;
		__asm__ volatile("mrs %0, ttbr0_el1" : "=r"(cover_ttbr0));
		if (lumia_band_entry_valid && lumia_band_entry_count == LUMIA_BAND_PAGES &&
		    lumia_band_entry_last > lumia_band_entry_first &&
		    cover_ttbr0 == lumia_band_entry_ttbr0) {
			uint64_t cover_delta = lumia_band_entry_delta;
			unsigned long cover_stride = lumia_band_entry_stride;
			unsigned long cover_width = lumia_band_entry_width;
			unsigned long cover_first = lumia_band_entry_first;
			unsigned long cover_last = lumia_band_entry_last;
			int cover_i;
			for (cover_i = 0; cover_i < LUMIA_BAND_PAGES; cover_i++) {
				unsigned long cover_page = lumia_band_entry_pages[cover_i];
				uint64_t *cover_l1t = (uint64_t *)((cover_ttbr0 & 0x0000FFFFFFFFF000ULL) + cover_delta);
				uint64_t cover_l1e = cover_l1t[(cover_page >> 30) & 0x1FF];
				uint64_t cover_l2e = 0;
				uint64_t cover_l3e = 0;
				uint64_t cover_desc;
				int cover_level = lumia_band_entry_level[cover_i];
				if (cover_l1e != lumia_band_entry_l1[cover_i]) {
					continue;
				}
				if (cover_level == 2 || cover_level == 3) {
					uint64_t *cover_l2t = (uint64_t *)((cover_l1e & 0x0000FFFFFFFFF000ULL) + cover_delta);
					cover_l2e = cover_l2t[(cover_page >> 21) & 0x1FF];
					if (cover_l2e != lumia_band_entry_l2[cover_i]) {
						continue;
					}
				}
				if (cover_level == 3) {
					uint64_t *cover_l3t = (uint64_t *)((cover_l2e & 0x0000FFFFFFFFF000ULL) + cover_delta);
					cover_l3e = cover_l3t[(cover_page >> 12) & 0x1FF];
					if (cover_l3e != lumia_band_entry_l3[cover_i]) {
						continue;
					}
				}
				cover_desc = (cover_level == 3) ? cover_l3e : ((cover_level == 2) ? cover_l2e : cover_l1e);
				/* valid, AF set, and not read-only for EL1 (AP[2] clear); equality above already proved identity and the level */
				if ((cover_desc & 3) == 0 || (cover_desc & (1ULL << 10)) == 0 || (cover_desc & (1ULL << 7)) != 0) {
					continue;
				}
				{
					unsigned long cover_start = cover_page;
					unsigned long cover_end = cover_page + 4096;
					unsigned long piece_first = 0;
					unsigned long piece_last = 0;
					int cover_row;
					int painted = 0;
					for (cover_row = 1; cover_row < 8; cover_row++) {
						unsigned long row_start = cover_first + (unsigned long)cover_row * cover_stride;
						unsigned long row_end = row_start + cover_width * 4;
						unsigned long piece_start = row_start > cover_start ? row_start : cover_start;
						unsigned long piece_end = row_end < cover_end ? row_end : cover_end;
						if (piece_start < piece_end && piece_start >= cover_first && piece_end <= cover_last) {
							volatile unsigned int *piece = (volatile unsigned int *)piece_start;
							unsigned long words = (piece_end - piece_start) / 4;
							unsigned long word;
							for (word = 0; word < words; word++) {
								piece[word] = 0xFFFF80FFu;  /* BGRA magenta */
							}
							if (!painted) {
								piece_first = piece_start;
								piece_last = piece_end;
								painted = 1;
							} else {
								if (piece_start < piece_first) {
									piece_first = piece_start;
								}
								if (piece_end > piece_last) {
									piece_last = piece_end;
								}
							}
						}
					}
					if (painted) {
						unsigned long clean;
						for (clean = piece_first & ~63UL; clean < piece_last; clean += 64) {
							__asm__ volatile("dc civac, %0" :: "r"(clean) : "memory");
						}
					}
				}
			}
			__asm__ volatile("dsb sy" ::: "memory");
		}
	}
"""


def pre_vm_band() -> str:
    """The coverage block. It paints only rows 301-307, so the row-300 status segment survives."""
    return PRE_VM_BAND


PRE_VM_BAND_V1 = """
	/* Bring-up instrument: per page, prove the mapping the entry band used is unchanged and still EL1-writable, and only then paint that
	 * page's fragments magenta. A page that fails keeps its red. Nothing is allocated, no table is written, no TLB operation is added.
	 * The geometry is the geometry the snapshot recorded when the band was drawn, so this block cannot drift from it. */
	{
		uint64_t cover_ttbr0 = 0;
		__asm__ volatile("mrs %0, ttbr0_el1" : "=r"(cover_ttbr0));
		if (lumia_band_entry_valid && lumia_band_entry_count == LUMIA_BAND_PAGES &&
		    lumia_band_entry_last > lumia_band_entry_first &&
		    cover_ttbr0 == lumia_band_entry_ttbr0) {
			uint64_t cover_delta = lumia_band_entry_delta;
			unsigned long cover_stride = lumia_band_entry_stride;
			unsigned long cover_width = lumia_band_entry_width;
			unsigned long cover_first = lumia_band_entry_first;
			unsigned long cover_last = lumia_band_entry_last;
			unsigned long cover_written_first = 0;
			unsigned long cover_written_last = 0;
			int cover_i;
			for (cover_i = 0; cover_i < LUMIA_BAND_PAGES; cover_i++) {
				unsigned long cover_page = lumia_band_entry_pages[cover_i];
				uint64_t *cover_l1t = (uint64_t *)((cover_ttbr0 & 0x0000FFFFFFFFF000ULL) + cover_delta);
				uint64_t cover_l1e = cover_l1t[(cover_page >> 30) & 0x1FF];
				uint64_t cover_l2e = 0;
				uint64_t cover_l3e = 0;
				uint64_t cover_desc;
				int cover_level = lumia_band_entry_level[cover_i];
				if (cover_l1e != lumia_band_entry_l1[cover_i]) {
					continue;
				}
				if (cover_level == 2 || cover_level == 3) {
					uint64_t *cover_l2t = (uint64_t *)((cover_l1e & 0x0000FFFFFFFFF000ULL) + cover_delta);
					cover_l2e = cover_l2t[(cover_page >> 21) & 0x1FF];
					if (cover_l2e != lumia_band_entry_l2[cover_i]) {
						continue;
					}
				}
				if (cover_level == 3) {
					uint64_t *cover_l3t = (uint64_t *)((cover_l2e & 0x0000FFFFFFFFF000ULL) + cover_delta);
					cover_l3e = cover_l3t[(cover_page >> 12) & 0x1FF];
					if (cover_l3e != lumia_band_entry_l3[cover_i]) {
						continue;
					}
				}
				cover_desc = (cover_level == 3) ? cover_l3e : ((cover_level == 2) ? cover_l2e : cover_l1e);
				/* valid, AF set, and not read-only for EL1 (AP[2] clear); equality above already proved identity and the level */
				if ((cover_desc & 3) == 0 || (cover_desc & (1ULL << 10)) == 0 || (cover_desc & (1ULL << 7)) != 0) {
					continue;
				}
				{
					unsigned long cover_start = cover_page;
					unsigned long cover_end = cover_page + 4096;
					int cover_row;
					int painted = 0;
					for (cover_row = 0; cover_row < 8; cover_row++) {
						unsigned long row_start = cover_first + (unsigned long)cover_row * cover_stride;
						unsigned long row_end = row_start + cover_width * 4;
						unsigned long piece_start = row_start > cover_start ? row_start : cover_start;
						unsigned long piece_end = row_end < cover_end ? row_end : cover_end;
						if (piece_start < piece_end && piece_start >= cover_first && piece_end <= cover_last) {
							volatile unsigned int *piece = (volatile unsigned int *)piece_start;
							unsigned long words = (piece_end - piece_start) / 4;
							unsigned long word;
							for (word = 0; word < words; word++) {
								piece[word] = 0xFFFF80FFu;  /* BGRA magenta */
							}
							if (!painted) {
								cover_written_first = piece_start;
								cover_written_last = piece_end;
								painted = 1;
							} else {
								if (piece_start < cover_written_first) {
									cover_written_first = piece_start;
								}
								if (piece_end > cover_written_last) {
									cover_written_last = piece_end;
								}
							}
						}
					}
				}
			}
			if (cover_written_first != 0 && cover_written_last > cover_written_first) {
				unsigned long clean;
				for (clean = cover_written_first & ~63UL; clean < cover_written_last; clean += 64) {
					__asm__ volatile("dc civac, %0" :: "r"(clean) : "memory");
				}
				__asm__ volatile("dsb sy" ::: "memory");
			}
		}
	}
"""


def pre_vm_band_v1() -> str:
    """The Round 5 pre-VM block: rows 300-307, one cache range over the written fragments."""
    return PRE_VM_BAND_V1


BEFORE_VM_INIT = "\tarm_vm_init(xmaxmem, args);\n"

# Text from the kernel has to wait until the VM work is done: a kprintf right after PE_init_platform() faulted at SP1 before VM
# setup (run 45918861169), because the console exists then but its framebuffer mapping does not. The first line that can safely be
# printed is therefore this one, immediately after arm_vm_init() returns -- and it is the line that answers the handset
# question, because a kernel that reaches it has run through the whole early boot path.
# The handset stops before arm_vm_init can print, so nothing on the panel says where. The way out is to remove one candidate at a
# time and watch for the post-VM marker to appear: a candidate that is skipped and lets the marker print is the one that hangs.
# Each switch is a boot argument, so one kernel can test all of them without rebuilding, and nothing changes without the argument.
#
# The candidates are the calls between the platform expert and the VM work that touch hardware the emulator does not model.
SWITCHED_CALLS = {
    "lumia-skip-rtclock": "\trtclock_early_init();\n",
    "lumia-skip-topology": "\tml_parse_cpu_topology();\n",
    "lumia-skip-timercall": "\ttimer_call_init();\n",
    "lumia-skip-cpuinit": "\tcpu_init();\n",
    "lumia-skip-processor": "\tprocessor_bootstrap();\n",
    # Measured and withdrawn: wrapping wfe_timeout_configure()/wfe_timeout_init() or kernel_startup_bootstrap() this way makes the
    # kernel fault at _sleh_synchronous_sp1 before the VM work even with both switches off (four configurations tested in QEMU, all
    # stopped at el1_sp0_synchronous_vector_long+0x34 while the same kernel without these two guards reached root-wait). Until that is
    # understood, the bisect stops at the five calls above; going earlier needs an observable, not more switches.
}

AFTER_VM_INIT_MARKER = (
    "\n\t/* Bring-up instrument: the VM work is done, so the console can be written. */\n"
    "\tkprintf(\"LUMIA: arm_vm_init returned, entering the rest of arm_init\\n\");\n"
    "\tkprintf(\"LUMIA: early map state %u\\n\", lumia_early_map_state);\n"
)

# The GPT self check is a separate instrument, with its own provider (ci/inject-gpt-parser.py). It is off by default: a bring-up experiment about
# whether execution reaches arm_init must not fail to link because an unrelated parser is absent. Ask for it with --gpt-selfcheck.
GPT_SELFCHECK_MARKER = (
    "\t{\n"
    "\t\textern unsigned int lumia_gpt_selfcheck(void);\n"
    "\t\tunsigned int gpt_state = lumia_gpt_selfcheck();\n"
    "\t\tkprintf(\"LUMIA: gpt self-check %u (0 ok, 1 valid refused, 2 wrong partition, 3 corrupt accepted, 4 wrong reason)\\n\",\n"
    "\t\t        gpt_state);\n"
    "\t}\n"
)
PLATFORM_CALL = "\tPE_init_platform(FALSE, args); /* Get platform expert set up */\n"
# The third bar is drawn after the platform expert has installed the video console, through the same mapping the
# console itself writes to. That mapping comes from the kernel's own `vinfo`, declared in
# osfmk/console/video_console.h: `v_rowbytes` is bytes and `v_baseaddr` is the mapped address, so the instrument needs
# no address translation of its own and no guess about a structure's layout.
BSD_INCLUDE_ANCHOR = "#include <sys/param.h>\n"
BSD_INCLUDE = "#include <console/video_console.h>\n"
BSD_ANCHOR = "\tthrottle_init();\n"
BSD_STAGE = ("\n\t/* Bring-up instrument: report what it can see, then draw if the panel has a mapping. */\n"
             "\textern struct vc_info vinfo;\n"
             "\textern void native_boot_progress_stage(void *base, unsigned long stride, unsigned long height, "
             "const char *command_line, int stage);\n"
             "\tkprintf(\"LUMIA: vinfo base=%lx row=%u height=%u args=%s\\n\",\n"
             "\t       (unsigned long)vinfo.v_baseaddr, vinfo.v_rowbytes, vinfo.v_height,\n"
             "\t       PE_boot_args());\n"
             "\tnative_boot_progress_stage((void *)vinfo.v_baseaddr, vinfo.v_rowbytes, vinfo.v_height,\n"
             "\t                           PE_boot_args(), 2);\n"
             "\t/* The storage driver, loaded from the container this image carries. */\n"
             "\textern int lumia_kext_load(const char *command_line);\n"
             "\tlumia_kext_load(PE_boot_args());\n")

# The first marker that can reach the panel before the VM work, now that ci/framebuffer-map.py maps one block containing the
# framebuffer from the bootstrap tables. It deliberately does not use PE_parse_boot_argn: that call at this point is the one thing the
# withdrawn skip switches had in common with their failure, so the token is matched with a plain scan of CommandLine instead.
#
# The block template is write-back normal memory, so every line the marker writes is cleaned with `dc civac`; without that the panel
# may never see the data. The physical address comes from boot_args.Video, and the mapped KVA base is the constant the start.s patch
# uses, so the two halves cannot drift.
# A marker that can reach the panel before the VM work, built from the two facts the measurements left:
#
#   * the kernel's bootstrap page tables are the only mapping that exists that early, and start.s is patched by the framework's own
#     4K-baseline series -- so this code builds the one extra mapping itself, in C, from `bootstrap_pagetables` (a global in
#     arm_vm_init.c), which needs no change to start.s and no fight with a patch series;
#   * `ARM_TTE_BOOT_BLOCK` is write-back normal memory, so every line the marker touches is cleaned with `dc civac` afterwards.
#
# The layout it relies on is the one start.s builds: `bootstrap_pagetables + 0` is the V=P L1 table, `+ PGBYTES` the KVA L1 table, and
# the L2 tables follow. The L1 entry is pointed at a page in this file's own BSS instead of the array's next free page, so a mistaken
# page-count cannot overwrite a table the kernel is using; the BSS page's physical address comes from the boot arguments' physBase and
# virtBase, the same relation start.s uses.
#
# It is behind 'lumia-early-map', matched with a plain scan of CommandLine rather than PE_parse_boot_argn -- the call the withdrawn skip
# switches had in common with their failure.
# A marker that can reach the panel before the VM work. It builds its own mapping from the bootstrap tables, because that is the only
# mapping that exists that early and start.s itself is patched by the framework's 4K-baseline series.
#
# The measured failure this version fixes: the first attempt wrote the L1 entry unconditionally and the kernel then took a translation
# fault at VA 0x158 (ESR 0x96000005, FAR 0x158, ELR in the text, while the drawing loop had already run -- x8 held the mapped base,
# x9 the stride, x10 the width, x15 the colour). Writing an L1 slot without knowing whether it is free is the one thing that can damage
# a mapping the kernel is relying on, so now the entry is only written when the slot reads back as empty, every index is bounds
# checked, and nothing at all is drawn unless the mapping was installed. The address, stride and size are validated first, and the loop
# is skipped when the panel is too short for the marker's rows.
# A marker that can reach the panel before the VM work. It installs its own mapping from the bootstrap tables, because that is the
# only mapping that exists that early and start.s is patched by the framework's 4K-baseline series.
#
# Two measured failures shaped it. The first version wrote an L1 entry unconditionally and the kernel then took a translation fault at VA
# 0x158 (ESR 0x96000005, FAR 0x158) with the drawing loop already run (x8 the mapped base, x9 the stride, x10 the width, x15 the colour),
# so the entry is only written when the slot reads back empty, both indices are bounds checked, and nothing is drawn unless the mapping
# was installed. The second version emitted its statements without newlines -- Python concatenates adjacent literals -- and the kernel
# build stopped at "expected expression" in arm_init.c, so every line below ends in an explicit newline escape.
# A marker that can reach the panel before the VM work. It installs its own mapping from the bootstrap tables, because that is the
# only mapping that exists that early and start.s is patched by the framework's 4K-baseline series.
#
# Three measurements shaped it. The first version wrote an L1 entry unconditionally and the kernel took a translation fault at VA 0x158
# (ESR 0x96000005, FAR 0x158) with the drawing loop already run -- x8 held the mapped base, x9 the stride, x10 the width, x15 the colour
# -- so the entry is written only when the slot reads back empty, both indices are bounds checked, and nothing is drawn unless the mapping
# was installed. The second version emitted the block without newlines (adjacent string literals concatenate) and the kernel build stopped
# at "expected expression" in arm_init.c, so the snippet below is one string with real newlines, written to this file by repr().
# A marker that can reach the panel before the VM work. It installs its own mapping, because that is the only thing that exists that
# early and start.s is patched by the framework's 4K-baseline series.
#
# Three measurements shaped this version, and the fourth (below) is what the QEMU failure taught:
#   * drawing through boot_args.Video.v_baseAddr before arm_vm_init is a guaranteed fault (physical address, no mapping) -- STAGE_0 no
#     longer does it;
#   * the mapping is written only into an empty L1 slot, both indices are bounds checked, and nothing is drawn unless it was installed;
#   * the snippet is one string with real newlines (adjacent literals concatenate, which once put every statement on one line).
#
# And the assumption that did not survive: that the KVA L1 table sits at bootstrap_pagetables + ARM_PGBYTES. The QEMU run stopped in the
# exception vector with FAR 0x158 rather than at the framebuffer, so this version does not assume -- it reads TTBR1_EL1, follows the root
# entry for the chosen virtual address, and uses the L1 table the MMU actually walks, with ARM_TT_ROOT_* / ARM_TT_L1_* naming the levels so
# the same code is right for a 4K and a 16K kernel.
# The marker records what it managed to do in a plain global, because the only place a value can be read back from is after the VM work:
# by then PE_create_console() has cleared the panel, so an early bar cannot be seen in a framebuffer dump at the end of the boot. The
# post-VM marker prints this number, which turns "did the mapping install?" into a measured value instead of an inference from a fault
# that is no longer there.
# 4 = token absent, 3 = invalid panel arguments, 2 = the guard refused, 1 = mapping installed, 0 = drawn. A static local of arm_init so
# both the marker and the post-VM report see the same object without touching anything at file scope.
EARLY_STATE = (
    "\n/* 4 = token absent, 3 = invalid panel arguments, 2 = refused, 1 = usable, 0 = drawn. */\n"
    "/* What the entry band drew, recorded so the pre-VM coverage block can require the mapping is unchanged. File scope:\n"
    " * the coverage block is later in arm_init, where a block-local static would not be visible. */\n"
    "static uint64_t lumia_band_entry_ttbr0;\n"
    "static unsigned long lumia_band_entry_pages[9];\n"
    "static uint64_t lumia_band_entry_l1[9];\n"
    "static uint64_t lumia_band_entry_l2[9];\n"
    "static uint64_t lumia_band_entry_l3[9];\n"
    "static int lumia_band_entry_level[9];\n"
    "static int lumia_band_entry_count;\n"
    "static int lumia_band_entry_valid;\n"
    "/* The band's own extent and geometry, recorded when it was drawn, so the coverage block paints the range that was red\n"
    " * rather than a range recomputed later from possibly different boot arguments. */\n"
    "static unsigned long lumia_band_entry_first;\n"
    "static unsigned long lumia_band_entry_last;\n"
    "static unsigned long lumia_band_entry_stride;\n"
    "static unsigned long lumia_band_entry_width;\n"
    "static uint64_t lumia_band_entry_delta;\n"
    "static int lumia_band_entry_row_first;\n"
    "static int lumia_band_entry_row_last;\n"
    "#define LUMIA_BAND_PAGES 9\n"
    "static volatile unsigned int lumia_early_map_state = 4;\n"
    "static volatile unsigned int lumia_probe_word;\n"
    "static int lumia_token_at(const char *p, const char *want)\n"
    "{\n"
    "\tconst char *a = p;\n"
    "\tconst char *b = want;\n"
    "\twhile (*a != \'\\0\' && *b != \'\\0\' && *a == *b) { a++; b++; }\n"
    "\treturn *b == \'\\0\' && (*a == \'\\0\' || *a == \' \' || *a == \'\\t\');\n"
    "}\n"
)

# A marker that can reach the panel before the VM work, with a self-test for the branch the handset takes.
#
# Boot arguments:
#   lumia-early-map            map and draw rows 8..15 of the panel
#   lumia-early-map-dry        map only                                   (state 1)
#   lumia-early-map-noclean    draw without the cache clean
#   lumia-early-map-notlbi     draw without the TLB invalidate
#   lumia-early-map-probe      two single stores: kernel data, then the framebuffer
#   lumia-early-map-selftest   run the existing-table branch on the marker's own buffer, with sentinels
#
# The self-test exists because the handset's framebuffer shares the kernel image's gigabyte -- that identity entry is already a table, so
# hardware only adds a leaf -- while the emulator's framebuffer sits in an empty gigabyte and needs a table first. The self-test therefore
# points the marker at its own 16 KB buffer, uses its own geometry (stride 256, width 64, rows 0..7 inside the buffer), keeps sentinels at
# both ends of that same buffer, and reports 30 when the existing-table branch was taken and the sentinels survived, 31 when a table had to be
# created, and 32 when a sentinel broke.
#
# States: 0 drawn, 1 usable but not drawn, 2 refused, 3 bad panel arguments, 4 token absent, 6 index out of range, 7 the leaf slot holds
# another block, 9 a block stands in the way, 30/31/32 the self-test outcomes above.
EARLY_MAP = (
    '\n\t/* Bring-up marker: map the framebuffer through the identity tables, then draw -- or run the self-test. */\n\t{\n\t\tconst char *line = args->CommandLine;\n\t\tint hit = 0;\n\t\tint dry_run = 0;\n\t\tint no_clean = 0;\n\t\tint no_tlbi = 0;\n\t\tint probe = 0;\n\t\tint selftest = 0;\n\t\tconst char *p = line;\n\t\twhile (*p != \'\\0\') {\n\t\t\tif (p != line && p[-1] != \' \' && p[-1] != \'\\t\') { p++; continue; }\n\t\t\tif (lumia_token_at(p, "lumia-early-map")) { hit = 1; }\n\t\t\telse if (lumia_token_at(p, "lumia-early-map-dry")) { hit = 1; dry_run = 1; }\n\t\t\telse if (lumia_token_at(p, "lumia-early-map-noclean")) { hit = 1; no_clean = 1; }\n\t\t\telse if (lumia_token_at(p, "lumia-early-map-notlbi")) { hit = 1; no_tlbi = 1; }\n\t\t\telse if (lumia_token_at(p, "lumia-early-map-probe")) { hit = 1; probe = 1; dry_run = 1; }\n\t\t\telse if (lumia_token_at(p, "lumia-early-map-selftest")) { hit = 1; selftest = 1; }\n\t\t\tp++;\n\t\t}\n\t\tif (hit) {\n\t\t\t/* The self-test exists for the branch the handset takes and the emulator does not: the framebuffer\'s gigabyte already has a\n\t\t\t * table. It points the marker at its own buffer with its own geometry, keeps sentinels in that same buffer, and reports whether\n\t\t\t * the existing-table branch was really the one taken -- a store range that overruns the buffer would break a sentinel and be\n\t\t\t * reported rather than corrupting whatever follows. */\n\t\t\tstatic uint64_t lumia_l2[ARM_PGBYTES / 8] __attribute__((aligned(ARM_PGBYTES)));\n\t\t\tstatic unsigned int lumia_test_pixels[18432] __attribute__((aligned(ARM_PGBYTES)));\n\t\t\tconst uint64_t entries = (uint64_t)(ARM_PGBYTES / 8);\n\t\t\tconst uint64_t block = (uint64_t)ARM_TT_L2_SIZE;\n\t\t\tconst uint64_t own_delta = (uint64_t)args->virtBase - (uint64_t)args->physBase;\n\t\t\tuint64_t pa = (uint64_t)args->Video.v_baseAddr;\n\t\t\tunsigned long stride = (unsigned long)args->Video.v_rowBytes;\n\t\t\tunsigned long width = (unsigned long)args->Video.v_width;\n\t\t\tunsigned long height = (unsigned long)args->Video.v_height;\n\t\t\tuint64_t block_pa;\n\t\t\tuint64_t to_va;\n\t\t\tuint64_t l2_pa;\n\t\t\tuint64_t ttbr0;\n\t\t\tuint64_t *l1;\n\t\t\tuint64_t l1_index;\n\t\t\tuint64_t l1_entry;\n\t\t\tuint64_t *l2;\n\t\t\tuint64_t l2_index;\n\t\t\tint installed = 0;\n\t\t\tint created_table = 0;\n\t\t\tint usable = 0;\n\t\t\tint drawn_via_existing = 0;\n\t\t\tif (selftest) {\n\t\t\t\tpa = (uint64_t)lumia_test_pixels - own_delta;\n\t\t\t\tstride = 4320;\n\t\t\t\twidth = 1080;\n\t\t\t\theight = 1920;\n\t\t\t}\n\t\t\tblock_pa = pa & ~(block - 1);\n\t\t\tto_va = own_delta;\n\t\t\tl2_pa = (uint64_t)lumia_l2 - to_va;\n\t\t\tlumia_early_map_state = 2;\n\t\t\t__asm__ volatile("mrs %0, ttbr0_el1" : "=r"(ttbr0));\n\t\t\tl1 = (uint64_t *)((ttbr0 & ARM_TTE_TABLE_MASK) + to_va);\n\t\t\tif (pa == 0 || stride == 0 || width == 0 || height == 0) {\n\t\t\t\tlumia_early_map_state = 3;\n\t\t\t} else {\n\t\t\t\tl1_index = (block_pa & ARM_TT_L1_INDEX_MASK) >> ARM_TT_L1_SHIFT;\n\t\t\t\tif (l1_index >= entries) {\n\t\t\t\t\tlumia_early_map_state = 6;\n\t\t\t\t} else {\n\t\t\t\t\tl1_entry = l1[l1_index];\n\t\t\t\t\tif ((l1_entry & 3) == 1) {\n\t\t\t\t\t\tlumia_early_map_state = (l1_entry & ARM_TTE_TABLE_MASK) <= block_pa ? 1 : 9;\n\t\t\t\t\t\tusable = (lumia_early_map_state == 1);\n\t\t\t\t\t} else {\n\t\t\t\t\t\tif ((l1_entry & 3) == 3) {\n\t\t\t\t\t\t\tl2 = (uint64_t *)((l1_entry & ARM_TTE_TABLE_MASK) + to_va);\n\t\t\t\t\t\t} else {\n\t\t\t\t\t\t\tl2 = lumia_l2;\n\t\t\t\t\t\t\tl1[l1_index] = ARM_TTE_BOOT_TABLE | (l2_pa & ARM_TTE_TABLE_MASK);\n\t\t\t\t\t\t\tcreated_table = 1;\n\t\t\t\t\t\t\t__asm__ volatile("dsb ish" ::: "memory");\n\t\t\t\t\t\t}\n\t\t\t\t\t\tl2_index = (block_pa & ARM_TT_L2_INDEX_MASK) >> ARM_TT_L2_SHIFT;\n\t\t\t\t\t\tif (l2_index >= entries) {\n\t\t\t\t\t\t\tlumia_early_map_state = 6;\n\t\t\t\t\t\t} else if (l2[l2_index] != 0 && (l2[l2_index] & 3) == 3) {\n\t\t\t\t\t\t\t/* The loader mapped this range finer than 2 MiB, so the block slot holds a table. The pages are already there: prove that\n\t\t\t\t\t\t\t * every page the band touches is a valid page descriptor with AF set, and draw through them instead of refusing. The band is\n\t\t\t\t\t\t\t * 8 rows starting at row 8, so it touches about nine pages of a 4320-byte stride. */\n\t\t\t\t\t\t\tuint64_t *l3 = (uint64_t *)((l2[l2_index] & ARM_TTE_TABLE_MASK) + to_va);\n\t\t\t\t\t\t\tunsigned long band_first = ((unsigned long)pa + 8 * stride) & ~4095UL;\n\t\t\t\t\t\t\tunsigned long band_last = ((unsigned long)pa + 15 * stride + width * 4 - 1) & ~4095UL;\n\t\t\t\t\t\t\tunsigned long page;\n\t\t\t\t\t\t\tint pages_ok = 1;\n\t\t\t\t\t\t\tfor (page = band_first; page <= band_last; page += 4096) {\n\t\t\t\t\t\t\t\tuint64_t descriptor = l3[(page >> 12) & 0x1FF];\n\t\t\t\t\t\t\t\tif ((descriptor & 3) != 3 || (descriptor & (1ULL << 10)) == 0) {\n\t\t\t\t\t\t\t\t\tpages_ok = 0;\n\t\t\t\t\t\t\t\t\tbreak;\n\t\t\t\t\t\t\t\t}\n\t\t\t\t\t\t\t}\n\t\t\t\t\t\t\tlumia_early_map_state = pages_ok ? 22 : 7;\n\t\t\t\t\t\t\tusable = pages_ok;\n\t\t\t\t\t\t\tif (pages_ok) {\n\t\t\t\t\t\t\t\tdrawn_via_existing = 1;\n\t\t\t\t\t\t\t}\n\t\t\t\t\t\t} else if (l2[l2_index] != 0 && (l2[l2_index] & ARM_TTE_BLOCK_L2_MASK) != block_pa) {\n\t\t\t\t\t\t\tlumia_early_map_state = 7;\n\t\t\t\t\t\t} else {\n\t\t\t\t\t\t\tif ((l2[l2_index] & ARM_TTE_BLOCK_L2_MASK) != block_pa) {\n\t\t\t\t\t\t\t\tl2[l2_index] = ARM_TTE_BOOT_BLOCK | (block_pa & ARM_TTE_BLOCK_L2_MASK);\n\t\t\t\t\t\t\t}\n\t\t\t\t\t\t\tlumia_early_map_state = 1;\n\t\t\t\t\t\t\tusable = 1;\n\t\t\t\t\t\t\tinstalled = 1;\n\t\t\t\t\t\t}\n\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t}\n\t\t\tif (usable && selftest) {\n\t\t\t\tvolatile unsigned int *buffer = (volatile unsigned int *)pa;\n\t\t\t\tunsigned long row;\n\t\t\t\tunsigned long column;\n\t\t\t\tint sentinels_ok;\n\t\t\t\tfor (column = 0; column < 16; column++) {\n\t\t\t\t\tbuffer[column] = 0x5AA5C33Cu;\n\t\t\t\t\tbuffer[18400 + column] = 0xC33C5AA5u;\n\t\t\t\t}\n\t\t\t\t__asm__ volatile("dsb ish" ::: "memory");\n\t\t\t\t__asm__ volatile("tlbi vmalle1" ::: "memory");\n\t\t\t\t__asm__ volatile("dsb ish" ::: "memory");\n\t\t\t\t__asm__ volatile("isb" ::: "memory");\n\t\t\t\t/* the drawn region starts after the leading sentinel and ends well before the trailing one */\n\t\t\t\tfor (row = 8; row < 16; row++) {\n\t\t\t\t\tfor (column = 0; column < width; column++) {\n\t\t\t\t\t\tbuffer[16 + (row * stride) / 4 + column] = 0x00E03030u;\n\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t\tfor (row = 16 + (8 * stride) / 64; row < 16 + (16 * stride) / 64; row++) {\n\t\t\t\t\tunsigned long address = (unsigned long)buffer + row * 64;\n\t\t\t\t\t__asm__ volatile("dc civac, %0" :: "r"(address) : "memory");\n\t\t\t\t}\n\t\t\t\t__asm__ volatile("dsb sy" ::: "memory");\n\t\t\t\tsentinels_ok = 1;\n\t\t\t\tfor (column = 0; column < 16; column++) {\n\t\t\t\t\tif (buffer[column] != 0x5AA5C33Cu || buffer[18400 + column] != 0xC33C5AA5u) {\n\t\t\t\t\t\tsentinels_ok = 0;\n\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t\tif (!sentinels_ok) {\n\t\t\t\t\tlumia_early_map_state = 32;\n\t\t\t\t} else if (created_table) {\n\t\t\t\t\tlumia_early_map_state = 31;\n\t\t\t\t} else {\n\t\t\t\t\tlumia_early_map_state = 30;\n\t\t\t\t}\n\t\t\t}\n\t\t\tif (usable && probe) {\n\t\t\t\tlumia_probe_word = 0xA5A5A5A5u;\n\t\t\t\t*(volatile unsigned int *)pa = 0x00E03030u;\n\t\t\t\tlumia_early_map_state = 0;\n\t\t\t}\n\t\t\tif (usable && !dry_run && !selftest) {\n\t\t\t\tvolatile unsigned int *fb;\n\t\t\t\tunsigned long row;\n\t\t\t\tunsigned long column;\n\t\t\t\tif (!no_tlbi) {\n\t\t\t\t\t__asm__ volatile("dsb ish" ::: "memory");\n\t\t\t\t\t__asm__ volatile("tlbi vmalle1" ::: "memory");\n\t\t\t\t\t__asm__ volatile("dsb ish" ::: "memory");\n\t\t\t\t\t__asm__ volatile("isb" ::: "memory");\n\t\t\t\t}\n\t\t\t\tfb = (volatile unsigned int *)pa;\n\t\t\t\tif (height > 16 && width <= 16384 && stride <= 65536) {\n\t\t\t\t\tfor (row = 8; row < 16; row++) {\n\t\t\t\t\t\tfor (column = 0; column < width; column++) {\n\t\t\t\t\t\t\tfb[(row * stride) / 4 + column] = 0x00E03030u;\n\t\t\t\t\t\t}\n\t\t\t\t\t}\n\t\t\t\t\tif (!no_clean) {\n\t\t\t\t\t\tfor (row = (8 * stride) / 64; row < (16 * stride) / 64; row++) {\n\t\t\t\t\t\t\tunsigned long address = (unsigned long)fb + row * 64;\n\t\t\t\t\t\t\t__asm__ volatile("dc civac, %0" :: "r"(address) : "memory");\n\t\t\t\t\t\t}\n\t\t\t\t\t\t__asm__ volatile("dsb sy" ::: "memory");\n\t\t\t\t\t}\n\t\t\t\t\t/* 22 says the band went through a mapping the loader already had; 0 that the marker made one. */\n\t\t\t\t\tlumia_early_map_state = drawn_via_existing ? 22 : 0;\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n'
)

# A last-resort probe for a frame that never changes: draw the band under the assumption that TTBR0 is an identity map, reading nothing from
# boot_args. It exists because every args-dependent instrument is silent if the kernel dies before the marker, and "silent" is then
# indistinguishable from "refused". It writes only when the walk proves a mapping, so a machine whose TTBR0 is not identity faults on a table
# read instead of scribbling somewhere -- which is itself an answer, and why the flag is off by default.
IDENTITY_PROBE = (
    "\n\t/* identity probe: draw the band if TTBR0 maps the panel identity, without reading boot_args */\n"
    "\t{\n"
    "\t\tuint64_t ttbr0;\n"
    "\t\tuint64_t entry;\n"
    "\t\tuint64_t l1_index;\n"
    "\t\tuint64_t l2_index;\n"
    "\t\tunsigned long pa = 0x00400000UL;\n"
    "\t\tunsigned long stride = 4320UL;\n"
    "\t\tunsigned long width = 1080UL;\n"
    "\t\tint mapped = 0;\n"
    "\t\t__asm__ volatile(\"mrs %0, ttbr0_el1\" : \"=r\"(ttbr0));\n"
    "\t\tentry = ((uint64_t *)(ttbr0 & ARM_TTE_TABLE_MASK))[(pa & ARM_TT_L1_INDEX_MASK) >> ARM_TT_L1_SHIFT];\n"
    "\t\tif ((entry & 3) == 1) {\n"
    "\t\t\tmapped = 1;\n"
    "\t\t} else if ((entry & 3) == 3) {\n"
    "\t\t\tentry = ((uint64_t *)(entry & ARM_TTE_TABLE_MASK))[(pa & ARM_TT_L2_INDEX_MASK) >> ARM_TT_L2_SHIFT];\n"
    "\t\t\tif ((entry & 3) == 1) {\n"
    "\t\t\t\tmapped = 1;\n"
    "\t\t\t} else if ((entry & 3) == 3) {\n"
    "\t\t\t\tentry = ((uint64_t *)(entry & ARM_TTE_TABLE_MASK))[(pa >> 12) & 0x1FF];\n"
    "\t\t\t\tif ((entry & 3) == 3 && (entry & (1ULL << 10)) != 0) {\n"
    "\t\t\t\t\tmapped = 1;\n"
    "\t\t\t\t}\n"
    "\t\t\t}\n"
    "\t\t}\n"
    "\t\tif (mapped) {\n"
    "\t\t\tvolatile unsigned int *fb = (volatile unsigned int *)pa;\n"
    "\t\t\tunsigned long row;\n"
    "\t\t\tunsigned long column;\n"
    "\t\t\tfor (row = 8; row < 16; row++) {\n"
    "\t\t\t\tfor (column = 0; column < width; column++) {\n"
    "\t\t\t\t\tfb[(row * stride) / 4 + column] = 0x00FFFFFFu;\n"
    "\t\t\t\t}\n"
    "\t\t\t}\n"
    "\t\t\tfor (row = (8 * stride) / 64; row < (16 * stride) / 64; row++) {\n"
    "\t\t\t\t__asm__ volatile(\"dc civac, %0\" :: \"r\"((unsigned long)fb + row * 64) : \"memory\");\n"
    "\t\t\t}\n"
    "\t\t\t__asm__ volatile(\"dsb sy\" ::: \"memory\");\n"
    "\t\t}\n"
    "\t}\n"
)

STAGE_0 = (
    "\n\t/* Bring-up instrument: remember the panel; drawing before the VM work needs a mapping, which comes later. */\n"
    + DECLARATION
    + "\tnative_boot_progress_remember((void *)args->Video.v_baseAddr, args->Video.v_rowBytes, "
    + "args->Video.v_height, args->CommandLine);\n"
)
# Withdrawn for the same reason as the stage call in STAGE_0: it hands the physical video base to a driver that stores through it, and at
# this point in arm_init the framebuffer still has no mapping. The mapping the early marker installs is the only pre-VM drawing path, and
# it is behind its own boot argument; the console stage draws through vinfo once PE_create_console() has run.
STAGE_2 = ""

def find(root: Path) -> list[Path]:
    found: list[Path] = []
    for candidate in sorted(root.rglob("arm_init.c")):
        if candidate.parent.name == "arm":
            found.append(candidate)
    return found




def find_bsd_init(root: Path) -> list[Path]:
    found: list[Path] = []
    for candidate in sorted(root.rglob("bsd_init.c")):
        if candidate.parent.name == "kern" and candidate.parent.parent.name == "bsd":
            found.append(candidate)
    return found


def arm_init_body(text: str):
    """The index just past the opening brace of the arm_init definition, or None.

    The pinned source writes it as the name on one line and the parameter on the next:

        arm_init(
            boot_args       *args)
        {
    """
    match = re.search(r"\narm_init\s*\([^)]*\)\s*\n?\{", text)
    if not match:
        return None
    return match.end()


def apply_bsd(path: Path, band_row: int = 8) -> tuple[bool, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if "native_boot_progress_stage((void *)vinfo.v_baseaddr" in text:
        return True, "already carries the third bar"
    if BSD_ANCHOR not in text:
        return False, "skipped: no throttle_init() in this copy of bsd_init.c"
    if BSD_INCLUDE not in text:
        if BSD_INCLUDE_ANCHOR not in text:
            return False, "skipped: no <sys/param.h> include to anchor the console header"
        text = text.replace(BSD_INCLUDE_ANCHOR, BSD_INCLUDE_ANCHOR + BSD_INCLUDE, 1)
    text = text.replace(BSD_ANCHOR, BSD_STAGE + BSD_ANCHOR, 1)
    text = retarget_band(text, band_row)
    path.write_text(text, encoding="utf-8")
    return True, f"patched (band rows {band_row}..{band_row + 7})"


def check_bsd(path: Path, band_row: int = 8) -> tuple[bool, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if "native_boot_progress_stage((void *)vinfo.v_baseaddr" not in text:
        if BSD_ANCHOR not in text:
            return False, "skipped: no throttle_init() in this copy of bsd_init.c"
        return False, "missing the third bar"
    if BSD_INCLUDE not in text:
        return False, "missing the console header include"
    return True, "ok"


def retarget_band(text: str, row: int) -> str:
    """Move the early-map band from row 8 to `row`, keeping its height and its cache cleaning in step.

    The band is eight rows; every bound below was written for the original 8..15. Moving one without the others would draw rows outside the
    range whose cache lines are cleaned, which is exactly how a band disappears.
    """
    text = text.replace("ENTRY_ROW_VALUE", str(row))
    if row == 8:
        return text
    replacements = (
        ("for (row = 8; row < 16; row++)", f"for (row = {row}; row < {row + 8}; row++)"),
        ("for (row = (8 * stride) / 64; row < (16 * stride) / 64; row++)",
         f"for (row = ({row} * stride) / 64; row < ({row + 8} * stride) / 64; row++)"),
        ("for (row = 16 + (8 * stride) / 64; row < 16 + (16 * stride) / 64; row++)",
         f"for (row = 16 + ({row} * stride) / 64; row < 16 + ({row + 8} * stride) / 64; row++)"),
        ("((unsigned long)pa + 8 * stride) & ~4095UL", f"((unsigned long)pa + {row} * stride) & ~4095UL"),
        ("((unsigned long)pa + 15 * stride + width * 4 - 1) & ~4095UL",
         f"((unsigned long)pa + {row + 7} * stride + width * 4 - 1) & ~4095UL"),
        ("8 rows starting at row 8", f"8 rows starting at row {row}"),
    )
    for old, new in replacements:
        text = text.replace(old, new)
    return text


def apply_to(path: Path, identity: bool = False, band_row: int = 8, gpt_selfcheck: bool = False,
             pre_vm_cover: bool = False, status_only: bool = False, cyan_only: bool = False,
             magenta_only: bool = False) -> tuple[bool, str]:
    if sum((status_only, cyan_only, magenta_only)) > 1:
        return False, "skipped: choose at most one isolation variant"
    text = path.read_text(encoding="utf-8", errors="replace")
    if MARKER in text:
        return True, "already carries the calls"
    if BEFORE_VM_INIT not in text:
        return False, "skipped: no arm_vm_init call in this copy"

    if PLATFORM_CALL not in text:
        return False, "skipped: no PE_init_platform(FALSE, args) call in this copy"

    # Stage 0 goes immediately before the first statement of arm_init, not at the top of the body: the body
    # opens with declarations (`unsigned int maxmem;` ...), and a statement above them would make every later
    # declaration a declaration-after-statement.
    if "lumia_token_at" not in text:
        # Insert before the definition of arm_init, not between its return type and its name: the source puts the return type on its own
        # line, and an earlier version split "void" from "arm_init(" that way, which the compiler rejected.
        pattern = re.compile(r"(?m)^arm_init\(\s*$")
        match = pattern.search(text)
        if match is None:
            return False, "skipped: no arm_init definition to put the marker before"
        start = match.start()
        # walk back over the attribute macro and the return type, so the declaration lands before both of them
        for token in ("\n__startup_func", "\nvoid"):
            found = text.rfind(token, 0, start)
            if found >= 0:
                start = min(start, found + 1)
        anchor = start
        text = text[:anchor] + EARLY_STATE + text[anchor:]
    if identity and IDENTITY_PROBE not in text:
        body = arm_init_body(text)
        if body is None:
            return False, "skipped: no arm_init body to put the identity probe in"
        text = text[:body] + IDENTITY_PROBE + text[body:]
    text = text.replace(PLATFORM_CALL, EARLY_MAP + STAGE_0 + PLATFORM_CALL, 1)
    text = text.replace(PLATFORM_CALL + EARLY_BAR, PLATFORM_CALL + EARLY_BAR, 1)
    if EARLY_BAR not in text:
        insertion = text.find(PLATFORM_CALL) + len(PLATFORM_CALL)
        text = text[:insertion] + EARLY_BAR + text[insertion:]
        # struct vc_info comes from console/video_console.h; arm_init.c does not include it
        if BSD_INCLUDE not in text:
            anchor = "#include <arm/pmap.h>\n"
            text = text.replace(anchor, anchor + BSD_INCLUDE, 1)
    marker = AFTER_VM_INIT_MARKER + (GPT_SELFCHECK_MARKER if gpt_selfcheck else "")
    before = (pre_vm_band_v1() if (status_only or cyan_only) else pre_vm_band()) if pre_vm_cover else ""
    if pre_vm_cover and "snap_index" not in text:
        state = "lumia_early_map_state = drawn_via_existing ? 22 : 0;"
        if state not in text:
            return False, "skipped: no band state assignment to hang the mapping snapshot on"
        entry = entry_snapshot(band_row) + entry_yellow_band(band_row)
        if not (cyan_only or magenta_only):
            entry += entry_status_segment(band_row)
        text = text.replace(state, entry + state, 1)
    if pre_vm_cover and not (status_only or magenta_only):
        # The cyan witness goes between the platform call and the lumia-early-bar boot-argument check: a
        # PE_parse_boot_argn call must not sit between PE_init_platform returning and the witness.
        pair = PLATFORM_CALL + EARLY_BAR
        if pair not in text:
            return False, "skipped: no platform/early-bar pair to put the post-PE witness between"
        text = text.replace(pair, PLATFORM_CALL + post_pe_cyan() + EARLY_BAR, 1)
    text = text.replace(BEFORE_VM_INIT, STAGE_2 + before + BEFORE_VM_INIT + marker, 1)
    for switch, call in SWITCHED_CALLS.items():
        if call not in text:
            continue
        guard = (
            "\t/* Bring-up bisect: this call is skipped when '%s' is in the boot arguments. */\n"
            "\tif (!PE_parse_boot_argn(\"%s\", NULL, 0)) {\n"
            "%s"
            "\t}\n" % (switch, switch, call)
        )
        text = text.replace(call, guard, 1)
    text = retarget_band(text, band_row)
    path.write_text(text, encoding="utf-8")
    return True, f"patched (band rows {band_row}..{band_row + 7})"


def check(path: Path, band_row: int = 8, gpt_selfcheck: bool = False, pre_vm_cover: bool = False,
          status_only: bool = False, cyan_only: bool = False, magenta_only: bool = False) -> tuple[bool, str]:
    if sum((status_only, cyan_only, magenta_only)) > 1:
        return False, "choose at most one isolation variant"
    """Verify the instrument the injector now writes, in the place it writes it.

    The old check looked for stage calls that no longer exist (the pre-VM stage was withdrawn because the framebuffer has no mapping there), so it
    could report a failure for a correct tree. This checks the current design instead: the remember call, the early-map block with the band at the
    requested rows and the matching cache cleaning and page bounds, the position inside arm_init, and whether the optional GPT call is present or
    absent as requested.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    body = arm_init_body(text)
    if body is None:
        return False, "skipped: no arm_init body in this copy"
    remember = text.find("native_boot_progress_remember((void *)args->Video.v_baseAddr")
    if remember < 0:
        return False, "missing the remember call that records the panel"
    if remember < body:
        return False, "the remember call is above arm_init instead of inside it"
    platform = text.find("PE_init_platform(FALSE, args);")
    if platform >= 0 and remember > platform:
        return False, "the remember call landed after the platform call"
    if "lumia_early_map_state" not in text:
        return False, "missing the early-map block"
    if "args->Video.v_baseAddr" not in text:
        return False, "the early-map block does not read the video base from boot_args"
    # the band: drawing loop, both cache-cleaning loops and the page-range bounds must agree on the row
    drawing = f"for (row = {band_row}; row < {band_row + 8}; row++)"
    if drawing not in text:
        return False, f"the band is not drawn at row {band_row}"
    if f"for (row = ({band_row} * stride) / 64; row < ({band_row + 8} * stride) / 64; row++)" not in text:
        return False, f"the cache cleaning does not follow the band at row {band_row}"
    if f"for (row = 16 + ({band_row} * stride) / 64; row < 16 + ({band_row + 8} * stride) / 64; row++)" not in text:
        return False, f"the self-test cache cleaning does not follow the band at row {band_row}"
    if f"((unsigned long)pa + {band_row} * stride) & ~4095UL" not in text:
        return False, "the page-range start does not follow the band"
    if f"((unsigned long)pa + {band_row + 7} * stride + width * 4 - 1) & ~4095UL" not in text:
        return False, "the page-range end does not follow the band"
    if band_row != 8:
        # a stale bound hides inside a moved one as a substring ("308 * stride" contains "8 * stride"), so these are matched as whole tokens
        for stale in (r"for \(row = 8; row < 16; row\+\+\)", r"(?<![0-9])15 \* stride", r"(?<![0-9])8 \* stride"):
            if re.search(stale, text):
                return False, f"a bound is still at the old row: {stale}"
    vm = text.find("arm_vm_init(xmaxmem, args);")
    if vm >= 0 and text.find("lumia_early_map_state") > vm:
        return False, "the band block landed after arm_vm_init"
    if pre_vm_cover:
        start = text.find("per page, prove the mapping")
        if start < 0:
            return False, "the pre-VM coverage block is missing"
        stop = text.find("arm_vm_init(xmaxmem, args);", start)
        if stop < 0:
            return False, "the pre-VM coverage block is not immediately before the arm_vm_init call"
        block = text[start:stop]
        if "0xFFFF80FFu" not in block:
            return False, "the pre-VM coverage block does not write the magenta value"
        if "lumia_band_entry_pages[cover_i]" not in block or "cover_first" not in block:
            return False, "the pre-VM coverage block does not use the pages the entry band recorded"
        if len(band_pages(band_row)) != 9:
            return False, "the band does not cover nine pages with these panel parameters"
        if status_only or cyan_only:
            if "for (cover_row = 0; cover_row < 8; cover_row++)" not in block:
                return False, "the Round 5 pre-VM block must paint rows 300-307"
            if "cover_written_first" not in block or "cover_written_last" not in block:
                return False, "the Round 5 pre-VM block is missing its single cache range"
            for required in ("cover_ttbr0 == lumia_band_entry_ttbr0", "lumia_band_entry_valid", "ttbr0_el1",
                             "dc civac", "1ULL << 10",
                             "cover_l1e != lumia_band_entry_l1[cover_i]",
                             "lumia_band_entry_first", "lumia_band_entry_last",
                             "lumia_band_entry_stride", "lumia_band_entry_width",
                             "lumia_band_entry_delta"):
                if required not in block:
                    return False, f"the pre-VM coverage block is missing its mapping gate: {required}"
        else:
            if "for (cover_row = 1; cover_row < 8; cover_row++)" not in block:
                return False, "the pre-VM coverage block must paint rows 301-307 only"
            if re.search(r"band_row\s*=\s*\d+", block):
                return False, "the pre-VM coverage block chooses its own row instead of covering the entry band's"
            for required in ("cover_ttbr0 == lumia_band_entry_ttbr0", "lumia_band_entry_valid", "ttbr0_el1",
                             "dc civac", "piece_first", "piece_last", "1ULL << 10",
                             "cover_l1e != lumia_band_entry_l1[cover_i]",
                             "lumia_band_entry_first", "lumia_band_entry_last",
                             "lumia_band_entry_stride", "lumia_band_entry_width",
                             "lumia_band_entry_delta"):
                if required not in block:
                    return False, f"the pre-VM coverage block is missing its mapping gate: {required}"
        if re.search(r"(?<![0-9])(300|307)UL", block):
            return False, "the pre-VM coverage block chooses its own rows instead of covering the entry band's"
        for forbidden in ("kprintf", "PE_parse_boot_argn", "lumia_gpt_selfcheck"):
            if forbidden in block:
                return False, f"the pre-VM coverage block must not contain {forbidden}"
        for table in ("band_l1", "band_l2", "band_l3"):
            if re.search(rf"{table}\[[^\]]*\]\s*=", block):
                return False, f"the pre-VM coverage block must not modify {table}"
        if "lumia_band_entry_pages[snap_index] = snap_page;" not in text:
            return False, "the entry band does not record the page descriptors it drew through"
        if "snap_index == LUMIA_BAND_PAGES" not in text:
            return False, "the entry band does not require all nine pages to be recorded"
        snap_start = text.find("{ /* snapshot begin")
        snap_end = text.find("/* snapshot end", snap_start)
        if snap_start < 0 or snap_end < 0:
            return False, "the entry band carries no mapping snapshot with begin/end markers"
        snap = text[snap_start:text.find("}", snap_end) + 1]
        if f"(unsigned long)pa + {band_row}UL * stride" not in snap:
            return False, f"the snapshot start is not computed from row {band_row}"
        if f"(unsigned long)pa + {band_row + 7}UL * stride + width * 4" not in snap:
            return False, f"the snapshot end is not computed from row {band_row + 7}"
        if re.search(r"(?<![A-Za-z0-9_])row(?![A-Za-z0-9_])", snap):
            return False, "the snapshot reuses the drawing loop's row variable"
        for required in ("snap_last_page - snap_first_page == 8UL * 4096UL",
                         "snap_page > snap_last_page", "snap_bad == 0",
                         "lumia_band_entry_count = snap_index",
                         "snap_level == 0", "snap_out != snap_want",
                         "1ULL << 10", "1ULL << 7",
                         "lumia_band_entry_delta = to_va",
                         "lumia_band_entry_stride = stride",
                         "lumia_band_entry_width = width"):
            if required not in snap:
                return False, f"the snapshot is missing its integrity rule: {required}"
        yellow_start = text.find("{ /* yellow band begin")
        yellow_end = text.find("/* yellow band end", yellow_start)
        if yellow_start < 0 or yellow_end < 0:
            return False, "the entry band carries no yellow completion witness"
        if not snap_start < yellow_start:
            return False, "the yellow band is not after the snapshot"
        if platform < 0 or yellow_start > platform:
            return False, "the yellow band is not before the platform call"
        yellow = text[yellow_start:text.find("}", yellow_end) + 1]
        if f"for (yellow_row = {band_row}; yellow_row < {band_row + 8}; yellow_row++)" not in yellow:
            return False, f"the yellow band is not drawn at rows {band_row}..{band_row + 7}"
        if (f"for (yellow_clean = ({band_row} * stride) / 64; "
                f"yellow_clean < ({band_row + 8} * stride) / 64; yellow_clean++)") not in yellow:
            return False, "the yellow band's cache cleaning does not follow its rows"
        if "0xFFFFFF00u" not in yellow:
            return False, "the yellow band does not write the yellow value"
        if re.search(r"(?<![A-Za-z0-9_])(row|column)(?![A-Za-z0-9_])", yellow):
            return False, "the yellow band reuses the drawing loop's variables"
        if "lumia_band_entry_valid" in yellow or "snap_" in yellow:
            return False, "the yellow band is gated on the snapshot result"
        if "if (" in yellow:
            return False, "the yellow band must be unconditional"
        if "dc civac" not in yellow or "dsb sy" not in yellow:
            return False, "the yellow band does not maintain its cache"
        if "296" in yellow or "298" in yellow:
            return False, "the yellow band must not write outside the red band's rows"
        if cyan_only or magenta_only:
            if "/* snapshot status begin" in text:
                return False, "this variant must not carry the snapshot status segment"
        else:
            status_start = text.find("{ /* snapshot status begin")
            status_end = text.find("/* snapshot status end", status_start)
            if status_start < 0 or status_end < 0:
                return False, "the entry band carries no snapshot status segment"
            if not yellow_start < status_start:
                return False, "the status segment is not after the yellow band"
            if status_start > platform:
                return False, "the status segment is not before the platform call"
            status = text[status_start:text.find("}", status_end) + 1]
            if "for (status_col = 0; status_col < 108; status_col++)" not in status:
                return False, "the status segment is not 108 pixels wide"
            if f"unsigned long status_offset = {band_row}UL * stride;" not in status:
                return False, f"the status segment is not at row {band_row}"
            if "0xFF0000FFu" not in status or "0xFFFF8000u" not in status:
                return False, "the status segment does not carry the blue/orange verdict"
            if "status_offset + 108UL * 4" not in status:
                return False, "the status segment's cache cleaning does not cover exactly its 432 bytes"
            if re.search(r"(?<![A-Za-z0-9_])(row|column)(?![A-Za-z0-9_])", status):
                return False, "the status segment reuses the drawing loop's variables"
        if status_only or magenta_only:
            if "/* post-PE cyan begin" in text:
                return False, "this variant must not carry the post-PE cyan witness"
        else:
            cyan_start = text.find("/* post-PE cyan begin")
            if cyan_start < 0:
                return False, "the post-PE cyan witness is missing"
            early_bar = text.find('PE_parse_boot_argn("lumia-early-bar"', cyan_start)
            if early_bar < 0:
                return False, "the lumia-early-bar check is missing"
            if not platform < cyan_start:
                return False, "the post-PE witness is not after the platform call"
            if cyan_start > early_bar:
                return False, "the post-PE witness is after the lumia-early-bar parse call"
            cyan = text[cyan_start:text.rindex("}", cyan_start, early_bar) + 1]
            if "for (cyan_row = 1; cyan_row < 8; cyan_row++)" not in cyan:
                return False, "the post-PE witness must paint rows 301-307 only"
            if "0xFF00FFFFu" not in cyan:
                return False, "the post-PE witness does not write the cyan value"
            if "300" in cyan:
                return False, "the post-PE witness must not touch row 300"
            for required in ("cyan_ttbr0 == lumia_band_entry_ttbr0", "lumia_band_entry_valid",
                             "cyan_l1e != lumia_band_entry_l1[cyan_i]", "dc civac",
                             "piece_first", "piece_last", "1ULL << 10",
                             "lumia_band_entry_first", "lumia_band_entry_last",
                             "lumia_band_entry_stride", "lumia_band_entry_width"):
                if required not in cyan:
                    return False, f"the post-PE witness is missing its mapping gate: {required}"
            for forbidden in ("PE_parse_boot_argn", "kprintf", "lumia_gpt_selfcheck"):
                if forbidden in cyan:
                    return False, f"the post-PE witness must not contain {forbidden}"
    elif "per page, prove the mapping" in text:
        return False, "the source carries the pre-VM coverage block although it was not requested"
    elif "yellow band begin" in text:
        return False, "the source carries the yellow band although it was not requested"
    if "arm_vm_init returned" not in text:
        return False, "missing the after-VM marker"
    has_gpt = "lumia_gpt_selfcheck" in text
    if gpt_selfcheck and not has_gpt:
        return False, "the GPT self check was requested and is not in the source"
    if not gpt_selfcheck and has_gpt:
        return False, "the source carries the GPT self check although it was not requested"
    if "extern void native_boot_progress_stage(" not in text:
        return False, "missing the declaration"
    return True, f"ok (band {band_row}..{band_row + 7}, gpt {'on' if gpt_selfcheck else 'off'})"


def check_bsd(path: Path, band_row: int = 8) -> tuple[bool, str]:
    """The post-VM console bar: the call, its stage, and the header the call needs."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if BSD_ANCHOR not in text:
        return False, "skipped: no throttle_init() in this copy of bsd_init.c"
    if "native_boot_progress_stage((void *)vinfo.v_baseaddr" not in text:
        return False, "missing the third bar"
    if ", 1);" not in text:
        return False, "the console bar is not passed stage 1"
    if BSD_INCLUDE not in text:
        return False, "missing the console header include"
    if "extern struct vc_info vinfo;" not in text:
        return False, "missing the vinfo declaration the bar draws through"
    # the block is inserted immediately before throttle_init(), so the anchor has to come after the call, not before it
    stage = text.find("native_boot_progress_stage((void *)vinfo.v_baseaddr")
    anchor = text.find(BSD_ANCHOR, stage)
    if anchor < 0:
        return False, "the console bar is not immediately before throttle_init()"
    if "report what it can see" not in text:
        return False, "the console bar block is not the instrumented one"
    return True, "ok"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", action="append", default=[], type=Path)
    parser.add_argument("--band-row", type=int, default=8,
                        help="first panel row of the early-map band (default 8). The handset experiment uses a row below the "
                             "loader's green block (rows 0-119) and away from the B0/B1 beacons (rows 200/202)")
    parser.add_argument("--identity", action="store_true",
                        help="also emit the identity-map probe (draws only if TTBR0 maps the panel identity)")
    parser.add_argument("--pre-vm-cover", action="store_true",
                        help="also inject the pre-VM coverage block: it overwrites the entry band's own rows in magenta, but only if TTBR0 and "
                             "the recorded pages are unchanged and every page is still valid identity with AF set")
    variant = parser.add_mutually_exclusive_group()
    variant.add_argument("--status-only", action="store_true",
                         help="Round 7 variant A: Round 5 base plus the snapshot status segment only")
    variant.add_argument("--cyan-only", action="store_true",
                         help="Round 7 variant B: Round 5 base plus the post-PE cyan witness only")
    variant.add_argument("--magenta-only", action="store_true",
                         help="Round 7 variant C: Round 5 base plus the rows 301-307 magenta block only")
    parser.add_argument("--gpt-selfcheck", action="store_true",
                        help="also inject the GPT self check; off by default, because it needs its own provider and an "
                             "arm_init experiment must not fail to link over an unrelated parser")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)

    roots = args.root or [Path.cwd()]
    files = find(roots[0])
    bsd_files = find_bsd_init(roots[0])
    if not files:
        print(f"error: no osfmk/arm/arm_init.c under {roots[0]}", file=sys.stderr)
        return 2

    patched = 0
    skipped = 0
    failed = 0
    for path in files + bsd_files:
        if path.name == "bsd_init.c":
            ok, message = apply_bsd(path, args.band_row) if args.apply else check_bsd(path, args.band_row)
        else:
            ok, message = (apply_to(path, identity=args.identity, band_row=args.band_row,
                                    gpt_selfcheck=args.gpt_selfcheck, pre_vm_cover=args.pre_vm_cover,
                                    status_only=args.status_only, cyan_only=args.cyan_only,
                                    magenta_only=args.magenta_only)
                           if args.apply else check(path, args.band_row, args.gpt_selfcheck,
                                                    args.pre_vm_cover, args.status_only,
                                                    args.cyan_only, args.magenta_only))
        if ok:
            print(f"ok   {path}: {message}")
            patched += 1
        elif message.startswith("skipped"):
            print(f"skip {path}: {message}")
            skipped += 1
        else:
            print(f"FAIL {path}: {message}")
            failed += 1
    if failed:
        print(f"error: {failed} source file(s) failed the check", file=sys.stderr)
        return 1
    if patched == 0:
        print("error: no osfmk/arm/arm_init.c in this tree could be patched", file=sys.stderr)
        return 1
    print(f"ok: {patched} tree(s) patched, {skipped} skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
