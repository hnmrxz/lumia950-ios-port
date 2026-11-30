#!/usr/bin/env python3
"""Repository audit: nothing may restate, widen or re-derive the kernel's command-line window.

The pinned XNU reserves 608 bytes for `CommandLine` and `osfmk/arm64/start.s` reads `bootFlags` at 0x2D0, four bytes past the last
byte of that window. `scripts/bootargs.py` owns the number, `validate_command_line()` is the only judgement about it, and every
producer of a command line has to ask it. This audit is what makes that true of the whole tree rather than of the files someone
remembered:

  1. capacity  -- any declared command-line buffer or re-stated length constant must be 608 (607 text bytes plus the NUL). A second
                  spelling of the number is how the loader came to have 1024 while the kernel read 608.
  2. producer  -- a file that emits a loader configuration's `args = "..."`, or that mentions the command line with a length limit of
                  its own, must call `validate_command_line()`; refusing there is the only place a truncation can be avoided.
  3. patch     -- ci/darwinboot-bootargs-abi.patch is the loader change, which cannot be compiled here. Its added declaration must be
                  the pin, its removed declaration must be the historical 1024, and its STATIC_ASSERTs must pin bootFlags 0x2d0,
                  MemorySizeActual 0x2d8, sizeof 0x2e0 and the 608-byte length.

Documentation is out of scope on purpose: docs/hardware/m1b-*.md quote the *old* numbers as the record of the drift, and rewriting
them would erase the evidence this audit is built from.

    python scripts/check-bootargs-window.py            # fail if anything restates the window
    python scripts/check-bootargs-window.py --list     # show every file and how it was classified
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bootargs  # noqa: E402  (the pin, and the findings helper that reads it)

WINDOW = bootargs.command_line_window()

# Where executable text lives. docs/ is excluded by the docstring's argument; build/ and out/ are generated.
ROOTS = ("scripts", "ci", "payload", "tools", "drivers", ".github")
SUFFIXES = {".py", ".sh", ".ps1", ".c", ".h", ".cpp", ".S", ".toml", ".yml", ".yaml", ".patch"}

# A file that emits the loader configuration's args line, i.e. a producer of the kernel command line.
ARGS_ASSIGNMENT = re.compile(r"""args\s*=\s*["']""")
# The two reviewed ways to measure a line: the rule itself, or the helper that puts it in a configuration.
SATISFIED = re.compile(r"validate_command_line|config_with_command_line")
# A home-grown length limit: `len(something) > 1000`, `len(x) >= 612`, `if len(line) == 1000`.
LENGTH_LIMIT = re.compile(r"len\s*\([^)]*\)\s*(?:[<>]=?|==)\s*(\d{2,})")
# Words that make a file's own length limit a statement about the kernel's window.
COMMAND_LINE_WORDS = re.compile(r"CommandLine|command line|command_line|kernel_args|boot_args")


def emits_args_line(text: str) -> bool:
    """Does this file write an `args = "..."` line into a loader configuration?

    `parser.add_argument(..., nargs="?")` is the same shape and is not a producer, so a match preceded by the `n` of a keyword is
    skipped -- unless that `n` is the tail of an escaped newline (`\\nargs = ...`), which is how most of these helpers spell it.
    """
    for match in ARGS_ASSIGNMENT.finditer(text):
        start = match.start()
        if text[start - 1:start] == "n" and text[start - 2:start] != "\\n":
            continue
        return True
    return False

# Patches are the third rule's business: a `-` line is the pre-patch state and may carry the old number.
PATCH_DECLARATION = re.compile(r"^\s*([+-]).*\bCommandLine\s*\[\s*(\d+)\s*\]")
PATCH_ASSERT = re.compile(r"^\+\s*STATIC_ASSERT\s*\((.*?),")

# Files allowed to fail a rule, each with the reason it is a decision rather than an accident.
EXEMPT = {
    "bootargs.py": ("1", "is the pin's home: it declares COMMAND_LINE_CAPACITY from XNU_BOOT_LINE_LENGTH and keeps "
                        "LOADER_BOOT_LINE_LENGTH_BEFORE = 1024 as the record of the drift the patch removes"),
    "darwinboot-bootargs-abi.patch": ("1/3", "a patch: its `-` line is the loader header before the change, and rule 3 checks "
                                           "that its `+` line and its asserts are the pin"),
    "test-bootargs-abi.py": ("2", "names the old 1024 on purpose: it asserts that the old layout is reported as a mismatch"),
}

REQUIRED_ASSERTS = {
    "BootFlags": 0x2D0,
    "MemorySizeActual": 0x2D8,
}


def scanned() -> list[Path]:
    found = []
    for name in ROOTS:
        base = ROOT / name
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in SUFFIXES:
                continue
            if any(part in {"__pycache__", "out", "build"} for part in path.parts):
                continue
            found.append(path)
    return found


def capacity_findings(path: Path, text: str) -> list[str]:
    if path.suffix == ".patch":
        return []          # rule 3 reads patches
    return bootargs.stale_capacity_findings(text, path.relative_to(ROOT).as_posix())


def producer_findings(path: Path, text: str) -> list[str]:
    where = path.relative_to(ROOT).as_posix()
    findings = []
    if SATISFIED.search(text):
        return findings
    if emits_args_line(text):
        findings.append(f"{where}: emits a loader `args = \"...\"` line without calling validate_command_line(), so nothing "
                        f"refuses a line longer than {WINDOW['max_bytes']} bytes")
    # A length limit only matters when the statement is about a command line: the search covers the line and the message that
    # follows it, so `len(registers) < 268` next to a GDB register dump is not a finding.
    lines = text.splitlines()
    for number, line in enumerate(lines, start=1):
        match = LENGTH_LIMIT.search(line)
        if not match:
            continue
        window = " ".join(lines[number - 1:number + 1])
        if COMMAND_LINE_WORDS.search(window):
            findings.append(f"{where}:{number}: compares a length with {match.group(1)} instead of asking "
                            f"validate_command_line(); the window is {WINDOW['capacity']} bytes")
    return findings


def patch_findings(path: Path, text: str) -> list[str]:
    """The loader change, checked as text because the loader cannot be built in this repository."""
    where = path.relative_to(ROOT).as_posix()
    findings = []
    if "CommandLine" not in text:
        return findings
    added, removed = [], []
    for line in text.splitlines():
        match = PATCH_DECLARATION.match(line)
        if match:
            (added if match.group(1) == "+" else removed).append(int(match.group(2)))
    if not added:
        findings.append(f"{where}: changes the command-line declaration but adds no CommandLine[] line")
    for size in added:
        if size != WINDOW["capacity"]:
            findings.append(f"{where}: adds CommandLine[{size}]; the pin is {WINDOW['capacity']}")
    for size in removed:
        if size == WINDOW["capacity"]:
            findings.append(f"{where}: removes CommandLine[{size}], which is already the pin; the patch would be a no-op")
    asserts = "\n".join(line for line in text.splitlines() if PATCH_ASSERT.match(line))
    for field, offset in REQUIRED_ASSERTS.items():
        if f"{field}) == 0x{offset:x}" not in asserts:
            findings.append(f"{where}: no STATIC_ASSERT pins {field} at 0x{offset:x}")
    if f"sizeof (DARWIN_BOOT_ARGS) == 0x{WINDOW['struct_size']:x}" not in asserts:
        findings.append(f"{where}: no STATIC_ASSERT pins sizeof(DARWIN_BOOT_ARGS) at 0x{WINDOW['struct_size']:x}")
    if str(WINDOW["capacity"]) + ", \"command line length ABI\"" not in asserts:
        findings.append(f"{where}: no STATIC_ASSERT pins the {WINDOW['capacity']}-byte command line")
    return findings


def classified(path: Path) -> tuple[bool, list[str], str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    findings = capacity_findings(path, text) + producer_findings(path, text)
    if path.suffix == ".patch":
        findings += patch_findings(path, text)
    if not findings:
        return True, [], "names the window and agrees with it, or does not name it at all"
    if path.name in EXEMPT:
        rules, reason = EXEMPT[path.name]
        return True, [], f"exempt from rule {rules}: {reason}"
    return False, findings, ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true", help="show every file and how it was classified")
    args = parser.parse_args(argv)

    print(f"the window: CommandLine {WINDOW['capacity']} bytes at 0x{WINDOW['offset']:x}..0x{WINDOW['last']:x}, "
          f"at most {WINDOW['max_bytes']} text bytes plus the NUL, bootFlags at 0x{WINDOW['boot_flags']:x}, "
          f"sizeof 0x{WINDOW['struct_size']:x}")

    offenders = []
    checked = 0
    used = set()
    for path in scanned():
        checked += 1
        ok, findings, note = classified(path)
        if not ok:
            offenders.append((path.relative_to(ROOT).as_posix(), findings))
        else:
            if findings:
                used.add(path.name)
            if args.list:
                print(f"ok   {path.relative_to(ROOT).as_posix():<52} {note}")

    # An exemption that no longer suppresses anything is a reason nobody re-read; one that names a missing file is rot.
    stale = sorted(name for name in EXEMPT if name not in used)
    missing = sorted(name for name in EXEMPT if not (HERE / name).is_file() and not list(ROOT.rglob(name)))
    for name in missing:
        offenders.append((name, [f"the exemption table names {name}, which is not in the tree"]))
    if args.list and stale:
        print(f"unused exemptions ({len(stale)}), kept as the record of a decision: {', '.join(stale)}")

    print(f"checked {checked} files under {', '.join(ROOTS)}")
    if offenders:
        print("\nFILES THAT RESTATE OR BYPASS THE COMMAND-LINE WINDOW:")
        for where, findings in offenders:
            for finding in findings:
                print(f"  {finding}")
        return 1
    print(f"every command line in the tree is measured against the pinned {WINDOW['capacity']}-byte window "
          f"({len(EXEMPT)} documented exemptions)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
