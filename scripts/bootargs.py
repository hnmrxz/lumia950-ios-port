#!/usr/bin/env python3
"""The boot_args ABI, computed from both sides, so a drift is a failing check rather than a silent read.

P0-A of M1-B: the pinned XNU (xnu-8796.141.3) owns this ABI. Its header is authoritative; the loader must match it field for field. This module
encodes both layouts as data, derives every offset with the LP64 alignment rules, and refuses to pretend a mismatch is fine.

    python scripts/bootargs.py                 # print the two tables and the comparison
    python scripts/bootargs.py --json out/...  # write the same as JSON

Used by scripts/test-bootargs-abi.py and by the deployment scripts through `validate_command_line`.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field

# xnu-8796.141.3, pexpert/pexpert/arm64/boot.h
XNU_BOOT_LINE_LENGTH = 608
# UniXNU/DarwinBoot@d099354, DarwinBootPkg/Include/BootArgs.h before the P0-A patch
LOADER_BOOT_LINE_LENGTH_BEFORE = 1024

ALIGN = 8


@dataclass
class Field:
    name: str
    kind: str          # "u8", "u16", "u32", "u64", "ptr", "array"
    count: int = 1
    size_of: int = 0   # for arrays of a fixed element size

    @property
    def size(self) -> int:
        base = {"u8": 1, "u16": 2, "u32": 4, "u64": 8, "ptr": 8}[self.kind] if self.kind != "array" else self.size_of
        return base * self.count

    @property
    def alignment(self) -> int:
        if self.kind == "array":
            return 1
        return {"u8": 1, "u16": 2, "u32": 4, "u64": 8, "ptr": 8}[self.kind]


@dataclass
class Layout:
    name: str
    fields: list[Field]
    offsets: dict[str, int] = field(default_factory=dict)
    size: int = 0

    def compute(self) -> "Layout":
        cursor = 0
        for item in self.fields:
            pad = (-cursor) % item.alignment
            cursor += pad
            self.offsets[item.name] = cursor
            cursor += item.size
        self.size = ((cursor + ALIGN - 1) // ALIGN) * ALIGN
        return self

    def field(self, name: str) -> Field:
        for item in self.fields:
            if item.name == name:
                return item
        raise KeyError(name)


def xnu_layout() -> Layout:
    return Layout("xnu-8796.141.3", [
        Field("Revision", "u16"),
        Field("Version", "u16"),
        Field("virtBase", "u64"),
        Field("physBase", "u64"),
        Field("memSize", "u64"),
        Field("topOfKernelData", "u64"),
        Field("Video", "array", count=6, size_of=8),
        Field("machineType", "u32"),
        Field("deviceTreeP", "ptr"),
        Field("deviceTreeLength", "u32"),
        Field("CommandLine", "array", count=XNU_BOOT_LINE_LENGTH, size_of=1),
        Field("bootFlags", "u64"),
        Field("memSizeActual", "u64"),
    ]).compute()


def loader_layout(boot_line_length: int) -> Layout:
    """The loader writes an explicit Padding after Version and a FlagsPadding before BootFlags; both keep the same alignment."""
    return Layout("DarwinBoot", [
        Field("Revision", "u16"),
        Field("Version", "u16"),
        Field("Padding", "u32"),
        Field("VirtualBase", "u64"),
        Field("PhysicalBase", "u64"),
        Field("MemorySize", "u64"),
        Field("TopOfKernelData", "u64"),
        Field("Video", "array", count=6, size_of=8),
        Field("MachineType", "u32"),
        Field("TreePadding", "u32"),
        Field("DeviceTree", "ptr"),
        Field("DeviceTreeLength", "u32"),
        Field("CommandLine", "array", count=boot_line_length, size_of=1),
        Field("FlagsPadding", "u32"),
        Field("BootFlags", "u64"),
        Field("MemorySizeActual", "u64"),
    ]).compute()


# the two names that mean the same thing on both sides
PAIRS = [
    ("Revision", "Revision"),
    ("Version", "Version"),
    ("virtBase", "VirtualBase"),
    ("physBase", "PhysicalBase"),
    ("memSize", "MemorySize"),
    ("topOfKernelData", "TopOfKernelData"),
    ("machineType", "MachineType"),
    ("deviceTreeP", "DeviceTree"),
    ("deviceTreeLength", "DeviceTreeLength"),
    ("bootFlags", "BootFlags"),
    ("memSizeActual", "MemorySizeActual"),
]


def compare(boot_line_length: int = XNU_BOOT_LINE_LENGTH) -> list[str]:
    """Every difference between the pinned XNU layout and the loader layout, as readable lines. Empty means aligned."""
    xnu = xnu_layout()
    loader = loader_layout(boot_line_length)
    problems: list[str] = []
    if xnu.size != loader.size:
        problems.append(f"sizeof: xnu 0x{xnu.size:x} vs loader 0x{loader.size:x}")
    for xnu_name, loader_name in PAIRS:
        xnu_offset = xnu.offsets[xnu_name]
        loader_offset = loader.offsets[loader_name]
        if xnu_offset != loader_offset:
            problems.append(f"{xnu_name}/{loader_name}: xnu 0x{xnu_offset:x} vs loader 0x{loader_offset:x}")
    if xnu.field("CommandLine").size != loader.field("CommandLine").size:
        problems.append(f"CommandLine length: xnu {xnu.field('CommandLine').size} vs loader "
                        f"{loader.field('CommandLine').size}")
    if xnu.offsets["CommandLine"] != loader.offsets["CommandLine"]:
        problems.append(f"CommandLine offset: xnu 0x{xnu.offsets['CommandLine']:x} vs loader "
                        f"0x{loader.offsets['CommandLine']:x}")
    return problems


def validate_command_line(text: str, limit: int = XNU_BOOT_LINE_LENGTH) -> tuple[bool, str]:
    """A command line must fit the ABI with room for its NUL, and must not carry one of its own.

    Over-length is refused rather than truncated: truncating silently would put the boundary case exactly where start.s reads bootFlags.
    """
    if "\0" in text:
        return False, "the command line carries a NUL, which would split the string the kernel reads"
    encoded = text.encode("utf-8")
    if len(encoded) > limit - 1:
        return False, (f"the command line is {len(encoded)} bytes; the ABI allows at most {limit - 1} so the NUL fits "
                       f"(start.s reads bootFlags at 0x{0x6c + limit + 4:x}, just past the NUL)")
    return True, f"{len(encoded)} bytes, fits in {limit} with its NUL"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", default=None, help="write the comparison as JSON here")
    parser.add_argument("--loader-command-line", type=int, default=XNU_BOOT_LINE_LENGTH,
                        help="the loader's CommandLine length to check (default: the pinned ABI, 608)")
    args = parser.parse_args(argv)

    xnu = xnu_layout()
    loader = loader_layout(args.loader_command_line)
    print(f"{'field':<20} {'xnu':>8} {'loader':>8}")
    for name, loader_name in PAIRS + [("CommandLine", "CommandLine")]:
        xnu_offset = xnu.offsets.get(name)
        loader_offset = loader.offsets.get(loader_name)
        print(f"{name:<20} {('0x%x' % xnu_offset) if xnu_offset is not None else '-':>8} "
              f"{('0x%x' % loader_offset) if loader_offset is not None else '-':>8}")
    print(f"{'sizeof':<20} {('0x%x' % xnu.size):>8} {('0x%x' % loader.size):>8}")

    problems = compare(args.loader_command_line)
    if problems:
        print("\nMISMATCH:")
        for problem in problems:
            print(f"  {problem}")
    else:
        print("\naligned: the loader layout equals the pinned XNU layout")

    if args.json:
        payload = {
            "xnu": {"name": xnu.name, "size": xnu.size, "offsets": xnu.offsets},
            "loader": {"name": loader.name, "size": loader.size, "offsets": loader.offsets,
                       "command_line": args.loader_command_line},
            "problems": problems,
        }
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        print(f"wrote {args.json}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
