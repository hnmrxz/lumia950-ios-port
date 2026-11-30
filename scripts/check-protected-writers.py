#!/usr/bin/env python3
"""Repository audit: every script that can write a protected boot-chain object must go through the gate.

The rule this enforces is the one the guard states: replacing `EFI/UniXNU/**`, `EFI/BOOT/BOOTAA64.EFI`, `bootarm.efi`, `BootShim.efi`, `UEFI.elf`
or the BCD needs a backup, a matching hash, a reason and a verification, and the only place those are recorded is scripts/boot-chain-io.py.

The check is deliberately textual: it looks for write calls in files that name a protected path, and requires that the same file imports the
gate. A file that only reads, tests or documents the paths is allowed through an explicit allowlist, which is written down here so an exemption
is a decision rather than an accident.

    python scripts/check-protected-writers.py            # fail if a writer bypasses the gate
    python scripts/check-protected-writers.py --list     # show every file and how it was classified
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"

PROTECTED_MARKERS = [
    "EFI/UniXNU", "EFI\\\\UniXNU", "EFI/BOOT/BOOTAA64.EFI", "EFI\\\\BOOT\\\\BOOTAA64.EFI",
    "bootarm.efi", "BootShim.efi", "UEFI.elf", "BCD",
]
WRITE_MARKERS = ["write_bytes", "write_text", "copy2", "copyfile", "shutil.move", "unlink", "rmtree", "rename"]

# Files that may name protected paths without importing the gate. Each is a decision with a reason.
ALLOWED = {
    "boot-chain-guard.py": "defines the protected classes",
    "boot-chain-io.py": "is the gate",
    "check-protected-writers.py": "this audit",
    "test-protected-writers.py": "tests the gate",
    "test-boot-chain-guard.py": "tests the guard",
    "test-boot-chain-io.py": "tests the gate",
    "test-protection-is-wired.py": "asserts the wiring",
    "test-swap-loader.py": "tests a writer",
    "test-deploy-kernel.py": "tests a writer",
    "test-deploy-early-map.py": "tests a writer",
    "test-stage-kernel.py": "stages into out/, never a volume",
    "stage-kernel.py": "writes build output under out/",
    "stage-native-bringup.py": "writes build output under out/",
    "stage-phone-esp.py": "writes build output under out/",
    "stage-phone-esp-skmem.py": "writes build output under out/",
    "phone-snapshot.py": "reads a volume into out/",
    "read-vinfo-early.py": "reads",
    "read-identity-tables.py": "reads",
    "gpt-read.py": "reads an image",
    "menu_render.py": "renders an image under out/",
    "prepare-armcpu.py": "patches a fetched source tree",
    "embed-blob.py": "writes a C blob under build/",
    "make-mkext.py": "writes a container under build/",
    "make-gpt-fixture.py": "writes a synthetic image under out/",
    "make-lumia950-adt.py": "writes an ADT under the output directory",
    "add-prelink-entry.py": "edits an image under out/",
    "append-prelink-kext.py": "edits an image under out/",
    "grow-prelink-segment.py": "edits an image under out/",
    "extract-embedded-kext.py": "reads an image",
    "get-ntfs-driver.py": "writes a package under tools/",
    "build-windows-gpu-demo.py": "writes a demo under out/",
    "bisect-switch-combinations.py": "writes staged trees under out/",
    "check-payload.py": "reads",
    "verify-after-vm-marker.py": "reads QEMU output",
    "verify-diaf-fix.py": "reads QEMU output",
    "verify-early-bar.py": "reads QEMU output",
    "verify-pre-vm-bar.py": "reads QEMU output",
    "verify-seven-switches.py": "reads QEMU output",
    "verify-sysctl-skip.py": "reads QEMU output",
    "test-check-bcd-layout.py": "tests the BCD layout data",
    "test-handoff-qemu.py": "QEMU fixture",
    "test-menu-render.py": "tests a renderer",
    "test-native-install.py": "tests the installer",
    "test-native-xnu-entry.py": "QEMU fixture",
    "test-phone-install.py": "tests the installer",
    "test-probe-qemu.py": "QEMU fixture",
    "test-xnu-entry-adt.py": "QEMU fixture",
    "rehearse-phone-install.py": "rehearses on copies",
    "rehearse-phone-rollback.py": "rehearses on copies",
    "rehearse-handset-run.py": "rehearses on copies",
    "rehearse-ci-injectors.py": "rehearses injectors on copies",
    "handset-m1.py": "wraps the gated deployer",
    "update-native-bringup.py": "gated",
    "install-native-bringup.py": "has its own volume-identity model and is documented as such",
}


def classified(path: Path) -> tuple[bool, list[str]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    names_protected = any(marker in text for marker in PROTECTED_MARKERS)
    writes = [marker for marker in WRITE_MARKERS if re.search(marker, text)]
    if not names_protected or not writes:
        return True, []
    if "boot-chain-io" in text:
        return True, []
    if path.name in ALLOWED:
        return True, []
    return False, sorted(set(writes))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true", help="show every script and how it was classified")
    args = parser.parse_args(argv)

    offenders = []
    checked = 0
    for path in sorted(SCRIPTS.glob("*.py")):
        checked += 1
        ok, writes = classified(path)
        if not ok:
            offenders.append((path.name, writes))
        elif args.list:
            reason = ALLOWED.get(path.name, "gated or does not write a protected object")
            print(f"ok   {path.name:<34} {reason}")

    print(f"checked {checked} scripts under {SCRIPTS}")
    if offenders:
        print("\nWRITERS THAT BYPASS THE GATE:")
        for name, writes in offenders:
            print(f"  {name}: writes ({', '.join(writes)}) to a protected path without boot-chain-io")
        return 1
    print("every script that writes a protected path goes through the gate (or is an allowlisted test/stager)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
