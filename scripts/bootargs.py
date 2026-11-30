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
import re
import sys
from dataclasses import dataclass, field

# xnu-8796.141.3, pexpert/pexpert/arm64/boot.h
XNU_BOOT_LINE_LENGTH = 608
# UniXNU/DarwinBoot@d099354, DarwinBootPkg/Include/BootArgs.h before the P0-A patch. It is kept as evidence of the drift the patch
# removes, not as a capacity anything may use: `stale_capacity_findings` treats any other length as a finding.
LOADER_BOOT_LINE_LENGTH_BEFORE = 1024

# The window a command line may occupy. 608 bytes are reserved for the text *and* its NUL, so at most 607 bytes of UTF-8 text fit.
# Everything that composes or checks a command line reads these two values, so the capacity cannot be restated 1000 or 1024 anywhere.
COMMAND_LINE_CAPACITY = XNU_BOOT_LINE_LENGTH
COMMAND_LINE_MAX_BYTES = COMMAND_LINE_CAPACITY - 1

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


_XNU = {}


def pinned() -> Layout:
    """The pinned layout, computed once: every check below reads the same numbers."""
    if "layout" not in _XNU:
        _XNU["layout"] = xnu_layout()
    return _XNU["layout"]


def command_line_window() -> dict:
    """Where the command line sits, how long it may be, and where the kernel reads bootFlags.

    This is the one place the window is stated. `validate_command_line` quotes it, the preflight C model is generated against it,
    and scripts/check-bootargs-window.py uses it to reject a capacity that is not the pin's.
    """
    xnu = pinned()
    start = xnu.offsets["CommandLine"]
    capacity = xnu.field("CommandLine").size
    return {
        "offset": start,
        "first": start,
        "last": start + capacity - 1,
        "capacity": capacity,
        "max_bytes": capacity - 1,
        "boot_flags": xnu.offsets["bootFlags"],
        "struct_size": xnu.size,
    }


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


def validate_command_line(text: str, limit: int = COMMAND_LINE_CAPACITY) -> tuple[bool, str]:
    """A command line must fit the ABI with room for its NUL, and must not carry one of its own.

    Over-length is refused rather than truncated: truncating silently would put the boundary case exactly where start.s reads
    bootFlags, and a line that filled all 608 bytes would leave the kernel no NUL to stop at -- the boot-progress and early-map
    scanners walk the string until they meet one.
    """
    if "\0" in text:
        return False, "the command line carries a NUL, which would split the string the kernel reads"
    encoded = text.encode("utf-8")
    if len(encoded) > limit - 1:
        window = command_line_window()
        return False, (f"the command line is {len(encoded)} bytes; the ABI allows at most {limit - 1} so the NUL fits "
                       f"(start.s reads bootFlags at 0x{window['boot_flags']:x}, just past the NUL at "
                       f"0x{window['first'] + limit - 1:x})")
    return True, f"{len(encoded)} bytes, fits in {limit} with its NUL"


def command_line_bytes(text: str) -> int:
    """The only length that matters: what the kernel's CHAR8 window will hold."""
    return len(text.encode("utf-8"))


# The single `args = "..."` line a loader configuration carries for a kernel entry.
CONFIG_ARGS_LINE = re.compile(r'^args[ \t]*=[ \t]*"([^"\\]*)"[ \t]*$', re.M)


def command_line_of(config_text: str) -> str:
    """The command line a loader configuration holds, so a caller can extend it rather than restate it."""
    found = CONFIG_ARGS_LINE.findall(config_text)
    if len(found) != 1:
        raise ValueError(f"the configuration has {len(found)} `args = \"...\"` lines; exactly one is expected")
    return found[0]


def config_with_command_line(config_text: str, line: str) -> str:
    """Put `line` in the configuration's args line, refusing an over-length line instead of writing a truncated one.

    Every experiment helper in scripts/ that rewrites a staged `unixnu.toml` goes through this, because a helper that composes its
    own switch list is exactly where a 700-byte line used to reach the loader with nothing checking it.
    """
    ok, why = validate_command_line(line)
    if not ok:
        raise ValueError(why)
    new_text, count = CONFIG_ARGS_LINE.subn(lambda _match: f'args = "{line}"', config_text)
    if count != 1:
        raise ValueError(f"the configuration has {count} `args = \"...\"` lines; exactly one is expected")
    return new_text


# Any declaration of a command-line buffer, in the spellings the repository uses (C, EDK2 C, Python models, headers).
_CAPACITY_PATTERNS = (
    re.compile(r"\bCommandLine\s*\[\s*(\d+)\s*\]"),
    re.compile(r"\bcommand_line\s*\[\s*(\d+)\s*\]"),
    re.compile(r"\bBOOT_LINE_LENGTH\s*[= ]\s*(\d+)"),
    re.compile(r"\bCOMMAND_LINE_CAPACITY\s*=\s*(\d+)"),
)


def stale_capacity_findings(text: str, where: str = "") -> list[str]:
    """Every place this text declares, or re-states, a command-line capacity that is not the pinned one.

    A finding is `<where>:<line>: message`, so an audit can print it and an exemption can name it. The historical 1024 is not
    exempted here: the file that records the drift is allowlisted by path in scripts/check-bootargs-window.py, with its reason.
    """
    findings = []
    window = command_line_window()
    for number, line in enumerate(text.splitlines(), start=1):
        for pattern in _CAPACITY_PATTERNS:
            for match in pattern.finditer(line):
                declared = int(match.group(1))
                if declared != window["capacity"]:
                    findings.append(f"{where}:{number}: declares a command-line capacity of {declared}; the pin is "
                                    f"{window['capacity']} ({window['max_bytes']} text bytes plus the NUL)")
    return findings


def render_xnu_boot_args_c() -> str:
    """The pinned `struct boot_args` as freestanding C, generated from the field list above.

    scripts/preflight-injectors.py compiles code against the structure XNU itself sees. Hand-writing that model is how it drifted
    to `char CommandLine[1024]` and 32-bit pointer fields while claiming to be the pin; generating it means the model cannot
    disagree with the layout every other check uses.
    """
    xnu = pinned()
    types = {"u8": "uint8_t", "u16": "uint16_t", "u32": "uint32_t", "u64": "uint64_t", "ptr": "void *"}
    lines = [
        "/* generated by scripts/bootargs.py: render_xnu_boot_args_c() -- do not edit by hand */",
        "/* xnu-8796.141.3 pexpert/pexpert/arm64/boot.h, BOOT_LINE_LENGTH "
        f"{xnu.field('CommandLine').size} */",
        "#include <stddef.h>",
        "#include <stdint.h>",
        "",
        "struct Boot_Video {",
        "    unsigned long v_baseAddr;",
        "    unsigned long v_display;",
        "    unsigned long v_rowBytes;",
        "    unsigned long v_width;",
        "    unsigned long v_height;",
        "    unsigned long v_depth;",
        "};",
        "",
        "typedef struct boot_args {",
    ]
    for item in xnu.fields:
        if item.name == "Video":
            lines.append("    struct Boot_Video Video;" + _trailing(item, xnu))
        elif item.kind == "array":
            lines.append(f"    char {item.name}[{item.count}];" + _trailing(item, xnu))
        elif item.kind == "ptr":
            lines.append(f"    {types[item.kind]}{item.name};" + _trailing(item, xnu))
        else:
            lines.append(f"    {types[item.kind]} {item.name};" + _trailing(item, xnu))
    lines += [
        "} boot_args;",
        "",
        "/* The offsets are asserted at compile time, so a model that drifts stops the preflight build rather than a phone. */",
    ]
    for name in ("Revision", "Version", "virtBase", "physBase", "memSize", "topOfKernelData", "Video", "machineType",
                 "deviceTreeP", "deviceTreeLength", "CommandLine", "bootFlags", "memSizeActual"):
        lines.append(f'_Static_assert(offsetof(boot_args, {name}) == 0x{xnu.offsets[name]:x}, "boot_args.{name} ABI");')
    lines.append(f'_Static_assert(sizeof(boot_args) == 0x{xnu.size:x}, "sizeof(boot_args) ABI");')
    lines.append(f'_Static_assert(sizeof(((boot_args *)0)->CommandLine) == {xnu.field("CommandLine").size}, '
                 '"command line capacity ABI");')
    return "\n".join(lines) + "\n"


def _trailing(item: Field, xnu: Layout) -> str:
    if item.name == "CommandLine":
        return f"  /* 0x{xnu.offsets['CommandLine']:x}..0x{xnu.offsets['CommandLine'] + item.size - 1:x}, text then NUL */"
    return f"  /* 0x{xnu.offsets[item.name]:x} */"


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
