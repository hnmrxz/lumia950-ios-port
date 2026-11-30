#!/usr/bin/env python3
"""Repository audit: every writer that can reach a protected boot-chain object has to go through the gate.

The rule this enforces is the one the guard states: replacing `EFI/UniXNU/**`, `EFI/BOOT/BOOTAA64.EFI`, `bootarm.efi`, `BootShim.efi`,
`UEFI.elf` or the BCD needs a backup, a matching hash, a reason and a verification, and the only place those are recorded is
scripts/boot-chain-io.py.

The first version of this audit looked at `scripts/*.py` and at a short list of Python calls. That missed the shapes a writer actually
takes here: a shell `cp` into a staged tree, a `dd`, a PowerShell `bcdedit /store`, an `os.replace` or a `Path.rename` that swaps a
file in one syscall -- a rename is a write, and the object it leaves behind is not verified unless the gate verified it. So the audit
walks every executable form in the repository, matches a per-language set of write markers, and requires that a file which both names a
protected object and writes one either imports the gate or is on an allowlist with a written reason.

Two further properties keep the list honest: an allowlist entry that names a file which no longer exists fails the audit, and an entry
that has become unnecessary is reported -- an exemption nobody re-read is how a rule gets weaker without anyone deciding it should.

    python scripts/check-protected-writers.py            # fail if a writer bypasses the gate
    python scripts/check-protected-writers.py --list     # show every file and how it was classified
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Where a writer can live: the deployment scripts, the CI injectors, the tools, the workflow, the staged payload tree.
ROOTS = ("scripts", "ci", "ci-tools", "tools", "drivers", "payload", ".github")
SKIP_PARTS = {"__pycache__", "out", "build", ".git", "node_modules", "zig-global-cache", "zig-local-cache"}

# The objects the guard protects, as they are spelled in the tree (both separators, and the bare names a PowerShell path uses).
PROTECTED_MARKERS = [
    "EFI/UniXNU", "EFI\\UniXNU", "EFI/BOOT/BOOTAA64.EFI", "EFI\\BOOT\\BOOTAA64.EFI", "efi/boot/bootaa64.efi",
    "bootarm.efi", "BootShim.efi", "UEFI.elf", "BCD",
]

# A write, spelled the way each language spells one. A rename is here because it replaces the object just as a copy does.
WRITE_MARKERS = {
    ".py": [r"write_bytes", r"write_text", r"open\s*\([^)]*['\"][wa]b?['\"]", r"\bcopy2\b", r"\bcopyfile\b", r"shutil\.copy\b",
            r"\bcopytree\b", r"shutil\.move", r"\bunlink\b", r"\brmtree\b", r"\brmdir\b", r"os\.replace", r"os\.rename",
            r"\.rename\s*\(", r"\.replace\s*\(\s*[^)]*,\s*[^)]*\)\s*$", r"\.touch\s*\(", r"\.mkdir\s*\(", r"\.write\s*\("],
    ".sh": [r"\bcp\b", r"\bmv\b", r"\brm\b", r"\bdd\b", r"\btee\b", r"\binstall\b", r"\btruncate\b", r"\bsed -i\b",
            r">\s*\S+", r">>\s*\S+"],
    ".ps1": [r"Set-Content", r"Out-File", r"Copy-Item", r"Move-Item", r"Remove-Item", r"New-Item", r"Rename-Item",
             r"\[IO\.File\]", r"\[System\.IO\.File\]", r"\bbcdedit\b", r"/import", r"/export", r"\.Delete\s*\("],
    ".yml": [r"\bcp\b", r"\bdd\b", r"\bmv\b", r"\brm\b", r"\btee\b", r">\s*\S+", r">>\s*\S+", r"\bpython[0-9.]*\s+scripts/"],
}

# The gate: a file that names it *and* calls it has asked the one place that records a decision. Naming it in a comment is not
# asking it -- the workflow quotes the path, and treating that as gating would let a step write a volume without a decision.
GATE_REFERENCES = ("boot-chain-io", "boot_chain_io")
GATE_CALL = re.compile(r"\b(authorise|write_protected|target_lock|prove_backup_is_external)\s*\(")

# Files that may name protected paths, or write, without being a gated writer. Each is a decision with a reason and a category, so a
# reader can tell a test from a deployment without reading the file.
ALLOWED = {
    # the protection machinery itself
    "boot-chain-guard.py": ("gate", "defines the protected classes"),
    "boot-chain-io.py": ("gate", "is the gate"),
    "check-protected-writers.py": ("gate", "this audit"),
    "check-bootargs-window.py": ("gate", "audits the command-line window, not a volume"),
    # tests: they run against temporary directories, never a mounted volume
    "test-protected-writers.py": ("test", "tests the gate, on temporary volumes"),
    "test-boot-chain-guard.py": ("test", "tests the guard"),
    "test-boot-chain-io.py": ("test", "tests the gate"),
    "test-protection-is-wired.py": ("test", "asserts the wiring of every installer"),
    "test-swap-loader.py": ("test", "tests a writer, on a temporary volume"),
    "test-deploy-kernel.py": ("test", "tests a writer, on a temporary volume"),
    "test-deploy-early-map.py": ("test", "tests a writer, on temporary volumes"),
    "test-stage-kernel.py": ("test", "tests the stager, into build/"),
    "test-native-install.py": ("test", "tests the installer, on a fake volume"),
    "test-native-bringup.py": ("test", "tests the stager"),
    "test-phone-install.py": ("test", "tests the installer, on temporary volumes"),
    "test-check-bcd-layout.py": ("test", "tests the BCD layout data"),
    "test-handoff-qemu.py": ("test", "QEMU fixture"),
    "test-menu-render.py": ("test", "tests a renderer"),
    "test-native-xnu-entry.py": ("test", "QEMU fixture"),
    "test-probe-qemu.py": ("test", "QEMU fixture"),
    "test-xnu-entry-adt.py": ("test", "QEMU fixture"),
    # stagers: they write build products under out/ and build/, never a volume
    "stage-kernel.py": ("stager", "writes build output under out/ and build/"),
    "stage-native-bringup.py": ("stager", "writes build output under build/"),
    "stage-phone-esp.py": ("stager", "writes build output under out/"),
    "stage-phone-esp-skmem.py": ("stager", "rewrites a staged copy under out/"),
    "menu_render.py": ("stager", "renders a configuration in memory"),
    "build-payload.sh": ("stager", "writes out/payload, and applies loader patches to a source checkout"),
    "build-probe.sh": ("stager", "writes out/<name>/esp, including a BOOTAA64.EFI the probe runs from"),
    "ci-clear-example.py": ("stager", "clears a scratch copy of the checkout for a compile experiment"),
    # readers and renderers
    "phone-snapshot.py": ("reader", "reads a volume into out/"),
    "read-vinfo-early.py": ("reader", "reads a QEMU report"),
    "read-identity-tables.py": ("reader", "reads a QEMU report"),
    "gpt-read.py": ("reader", "reads a disk image"),
    "check-payload.py": ("reader", "reads the staged configuration"),
    "verify-after-vm-marker.py": ("reader", "reads QEMU output"),
    "verify-diaf-fix.py": ("reader", "reads QEMU output"),
    "verify-early-bar.py": ("reader", "reads QEMU output and a staged copy"),
    "verify-pre-vm-bar.py": ("reader", "reads QEMU output and a staged copy"),
    "verify-seven-switches.py": ("reader", "reads QEMU output and a staged copy"),
    "verify-sysctl-skip.py": ("reader", "reads QEMU output and a staged copy"),
    "verify-early-mapping.py": ("reader", "reads QEMU output and a staged copy"),
    "verify-early-split.py": ("reader", "reads QEMU output and a staged copy"),
    "verify-leaf-after-dry.py": ("reader", "reads QEMU output and a staged copy"),
    "verify-probe-word.py": ("reader", "reads QEMU output and a staged copy"),
    "verify-sdhci-probe.py": ("reader", "reads QEMU output and a staged copy"),
    "verify-table-after-dry.py": ("reader", "reads QEMU output and a staged copy"),
    "trace-page-tables.py": ("reader", "traces a staged copy in QEMU"),
    "check-staged-tree.py": ("reader", "runs a staged copy in QEMU"),
    "bisect-switch-combinations.py": ("reader", "runs staged copies in QEMU"),
    "summarize-xnu-entry.py": ("reader", "reads a QEMU report"),
    # build products and image editors: their output is an artifact, not a volume
    "prepare-armcpu.py": ("artifact", "patches a fetched source tree"),
    "embed-blob.py": ("artifact", "writes a C blob under build/"),
    "make-mkext.py": ("artifact", "writes a container under build/"),
    "make-gpt-fixture.py": ("artifact", "writes a synthetic image under out/"),
    "make-lumia950-adt.py": ("artifact", "writes an ADT under the output directory"),
    "add-prelink-entry.py": ("artifact", "edits an image under out/"),
    "append-prelink-kext.py": ("artifact", "edits an image under out/"),
    "grow-prelink-segment.py": ("artifact", "edits an image under out/"),
    "extract-embedded-kext.py": ("artifact", "reads an image"),
    "get-ntfs-driver.py": ("artifact", "writes a package under tools/"),
    "build-windows-gpu-demo.py": ("artifact", "writes a demo under out/"),
    # rehearsals: they copy a volume into a temporary tree and write only there
    "rehearse-phone-install.py": ("rehearsal", "rehearses on copies"),
    "rehearse-phone-rollback.py": ("rehearsal", "rehearses on copies"),
    "rehearse-handset-run.py": ("rehearsal", "rehearses on copies"),
    "rehearse-ci-injectors.py": ("rehearsal", "rehearses injectors on copies"),
    # writers that are gated through their own module
    "handset-m1.py": ("wrapper", "wraps the gated deployer"),
    "update-native-bringup.py": ("wrapper", "gated: it asks boot-chain-io for every delete it makes"),
    # bcdedit writes the store through the OS, not through a path this repository can hash. Each of these refuses an unrecognised store
    # and exports it before changing anything, and none of them writes a file on the volume; the gate cannot authorise what it cannot see.
    "add-uefi-bcd-entry.ps1": ("host-store", "edits the BCD with bcdedit after /export; it writes no file on the volume"),
    "fix-bcd-windows-boot.ps1": ("host-store", "edits the BCD with bcdedit; it writes no file on the volume"),
    "set-bootshim-default.ps1": ("host-store", "edits the BCD with bcdedit; it writes no file on the volume"),
    # the workflow stages into build/ and out/ and never mounts a volume
    "build.yml": ("ci", "stages into build/ and out/; no step mounts or writes a volume"),
}

# Extensions that carry a write in one of the forms above, plus the two files that are read as scripts without a suffix.
SUFFIXES = {".py", ".sh", ".ps1", ".yml", ".yaml"}


def scanned() -> list[Path]:
    found = []
    for name in ROOTS:
        base = ROOT / name
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in SUFFIXES:
                continue
            if any(part in SKIP_PARTS for part in path.relative_to(ROOT).parts):
                continue
            found.append(path)
    return found


def write_markers(path: Path, text: str) -> list[str]:
    patterns = WRITE_MARKERS.get(path.suffix, [])
    return [pattern for pattern in patterns if re.search(pattern, text, re.M)]


def gated(path: Path, text: str) -> bool:
    """Does this file really ask the gate, rather than only name it? A shell or a workflow cannot load a Python module."""
    if path.suffix != ".py":
        return False
    if not any(reference in text for reference in GATE_REFERENCES):
        return False
    return bool(GATE_CALL.search(text))


def classified(path: Path) -> tuple[bool, list[str], str]:
    """Is this file allowed to write a protected object, and why?"""
    text = path.read_text(encoding="utf-8", errors="replace")
    names_protected = any(marker in text for marker in PROTECTED_MARKERS)
    writes = write_markers(path, text)
    if not names_protected or not writes:
        return True, [], "does not both name a protected object and write"
    if gated(path, text):
        return True, [], "asks the gate"
    if path.name in ALLOWED:
        category, reason = ALLOWED[path.name]
        return True, [], f"{category}: {reason}"
    return False, sorted(set(writes)), ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true", help="show every file and how it was classified")
    args = parser.parse_args(argv)

    offenders = []
    checked = 0
    used = set()
    for path in scanned():
        checked += 1
        ok, writes, note = classified(path)
        if not ok:
            offenders.append((path.relative_to(ROOT).as_posix(), writes))
        else:
            if path.name in ALLOWED and "asks the gate" not in note:
                used.add(path.name)
            if args.list:
                print(f"ok   {path.relative_to(ROOT).as_posix():<54} {note}")

    # The allowlist has to describe the tree it is part of: a name that no longer exists is rot, and an exemption that suppresses
    # nothing is a reason nobody re-read.
    names = {path.name for path in scanned()}
    for name in sorted(ALLOWED):
        if name not in names:
            offenders.append((name, [f"the allowlist names {name}, which is not in the tree any more"]))
    unused = sorted(set(ALLOWED) - used)

    print(f"checked {checked} files under {', '.join(ROOTS)}")
    if args.list and unused:
        print(f"unused exemptions ({len(unused)}): {', '.join(unused[:8])}{' ...' if len(unused) > 8 else ''}")
    if offenders:
        print("\nWRITERS THAT BYPASS THE GATE:")
        for name, writes in offenders:
            print(f"  {name}: writes ({', '.join(writes)}) to a protected path without boot-chain-io")
        return 1
    print(f"every writer of a protected path goes through the gate, or is one of {len(ALLOWED)} allowed files with a written "
          f"reason")
    return 0


if __name__ == "__main__":
    sys.exit(main())
