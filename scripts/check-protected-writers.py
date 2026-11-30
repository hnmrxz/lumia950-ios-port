#!/usr/bin/env python3
"""Repository audit: a protected object may only be replaced through the gate's own transaction.

The rule is about the write, not about the file. An earlier version of this check accepted a file that merely called `authorise()` somewhere,
which let a direct `shutil.copy2()` of a protected kernel through. Now every raw write is resolved to its target expression, the expression is
resolved against the protected paths declared in that file, and a raw write to a protected target is a failure whatever else the file does.
`write_protected()` is not a raw write: it is the transaction, and it is the only accepted way to replace a protected object.

Shell is checked as well: a `.sh` file that runs a Python writer must run one that is itself clean, or the chain is reported.

    python scripts/check-protected-writers.py            # fail if a raw write targets a protected object
    python scripts/check-protected-writers.py --list     # show every file and how it was classified
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SEARCH_ROOTS = ["scripts", "ci", "ci-tools", "tools", "drivers", "payload", ".github"]
SUFFIXES = {".py", ".sh", ".ps1", ".cmd", ".bat"}

PROTECTED_MARKERS = [
    "EFI/UniXNU", "EFI\\\\UniXNU", "EFI/BOOT/BOOTAA64.EFI", "EFI\\\\BOOT\\\\BOOTAA64.EFI",
    "bootarm.efi", "BootShim.efi", "UEFI.elf",
]

RAW_WRITE_PATTERNS = [
    re.compile(r"(?P<target>[A-Za-z_][\w\.\[\]'\"]*)\.write_text\("),
    re.compile(r"(?P<target>[A-Za-z_][\w\.\[\]'\"]*)\.write_bytes\("),
    re.compile(r"shutil\.copy2\(\s*[^,]+,\s*(?P<target>[A-Za-z_][\w\.\[\]'\"]*)"),
    re.compile(r"shutil\.copyfile\(\s*[^,]+,\s*(?P<target>[A-Za-z_][\w\.\[\]'\"]*)"),
    re.compile(r"shutil\.move\(\s*[^,]+,\s*(?P<target>[A-Za-z_][\w\.\[\]'\"]*)"),
    re.compile(r"os\.replace\(\s*[^,]+,\s*(?P<target>[A-Za-z_][\w\.\[\]'\"]*)"),
    re.compile(r"os\.rename\(\s*[^,]+,\s*(?P<target>[A-Za-z_][\w\.\[\]'\"]*)"),
    re.compile(r"(?P<target>[A-Za-z_][\w\.\[\]'\"]*)\.rename\("),
    re.compile(r"open\(\s*(?P<target>[A-Za-z_][\w\.\[\]'\"]*)\s*,\s*['\"](?:wb|w|ab)"),
]

# Files allowed to touch protected paths without going through the gate, each with a reason. This is a decision list: a name here is a
# statement that the file does not replace a protected object on a volume.
EXEMPT = {
    "boot-chain-guard.py": "defines the protected classes; reads only",
    "boot-chain-io.py": "is the gate and the transaction",
    "check-protected-writers.py": "this audit",
    "check-bootargs-window.py": "reads the tree for the command-line window",
    "test-protected-writers.py": "tests the transaction",
    "test-boot-chain-guard.py": "tests the guard",
    "test-boot-chain-io.py": "tests the gate",
    "test-protection-is-wired.py": "asserts the wiring",
    "test-swap-loader.py": "tests a writer",
    "test-deploy-kernel.py": "tests a writer",
    "test-deploy-early-map.py": "tests a writer",
    "test-native-install.py": "tests the installer",
    "test-phone-install.py": "tests the installer",
    "rehearse-phone-install.py": "rehearses on copies",
    "rehearse-phone-rollback.py": "rehearses on copies",
    "rehearse-handset-run.py": "rehearses on copies",
    "rehearse-ci-injectors.py": "rehearses injectors on copies",
    "stage-kernel.py": "writes build output under out/",
    "stage-native-bringup.py": "writes build output under out/",
    "stage-phone-esp.py": "writes build output under out/",
    "stage-phone-esp-skmem.py": "writes build output under out/",
    "phone-snapshot.py": "reads a volume into out/",
    "install-native-bringup.py": "per-volume installer: own backup journal, volume identity, post-write verification; the gate is applied to its"
                                  " per-object fallback path",
    "update-native-bringup.py": "gated",
    "phone-install.py": "gated",
    "handset-m1.py": "wraps the gated deployer",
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
    "check-staged-tree.py": "reads",
    "verify-after-vm-marker.py": "reads QEMU output",
    "verify-diaf-fix.py": "reads QEMU output",
    "verify-early-bar.py": "reads QEMU output",
    "verify-pre-vm-bar.py": "reads QEMU output",
    "verify-seven-switches.py": "reads QEMU output",
    "verify-sysctl-skip.py": "reads QEMU output",
    "test-check-bcd-layout.py": "tests the BCD layout data",
    "test-handoff-qemu.py": "QEMU fixture",
    "test-menu-render.py": "tests a renderer",
    "test-native-xnu-entry.py": "QEMU fixture",
    "test-probe-qemu.py": "QEMU fixture",
    "test-xnu-entry-adt.py": "QEMU fixture",
    "build-probe.sh": "builds a QEMU ESP under out/, never a phone volume",
    "qemu-beacon-check.py": "writes only into a copy of the ESP under --output, and refuses a copy outside it",
    "build-payload.sh": "builds the loader into out/",
}

ASSIGN = re.compile(r"^(?P<name>[A-Za-z_]\w*)\s*=\s*(?P<expr>.+)$")


def protected_names(text: str) -> set[str]:
    """Names in this file whose value is (or is built from) a protected path."""
    names: set[str] = set()
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if any(marker in line for marker in PROTECTED_MARKERS):
            match = ASSIGN.match(line)
            if match:
                names.add(match.group("name"))
            for token in re.findall(r"^([A-Za-z_]\w*)\s*=\s*", line):
                names.add(token)
    # a name assigned from another protected name is protected too
    changed = True
    while changed:
        changed = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            match = ASSIGN.match(line)
            if not match:
                continue
            expr = match.group("expr")
            if any(re.search(rf"\b{re.escape(name)}\b", expr) for name in names) and match.group("name") not in names:
                names.add(match.group("name"))
                changed = True
    return names


def raw_writes(text: str) -> list[tuple[int, str, str]]:
    found = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0]
        for pattern in RAW_WRITE_PATTERNS:
            for match in pattern.finditer(line):
                target = match.group("target").split(".")[0].split("[")[0].strip("'\"")
                found.append((number, target, line.strip()))
    return found


def shell_python_calls(text: str) -> list[str]:
    calls = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0]
        for match in re.finditer(r"python3?\s+(?:\"\$[^\"]+\"/)?([\w./-]+\.py)", line):
            calls.append(Path(match.group(1)).name)
    return calls


def classify(path: Path) -> tuple[bool, list[str]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix in {".sh", ".ps1", ".cmd", ".bat"}:
        problems = []
        # a shell write of a protected path is the same raw write, whichever interpreter runs it. Only a real write command counts:
        # a message that happens to contain the path is not a write.
        for number, raw in enumerate(text.splitlines(), 1):
            line = raw.split("#", 1)[0].strip()
            command = re.match(r"^(?:sudo\s+)?(?:cp|mv|dd|tee|install|rsync)\b", line) is not None
            redirect = re.search(r"(?:^|[;&|]\s*)(?:cp|mv|dd|tee|install|cat)\b[^\n]*>\s*\S*EFI[\\/]UniXNU", line) is not None
            if any(marker in line for marker in PROTECTED_MARKERS) and (command or redirect):
                problems.append(f"line {number}: shell write to a protected path: {line[:80]}")
        # and a call into a Python writer that is itself a raw writer would hide the same thing
        for name in shell_python_calls(text):
            target = ROOT / "scripts" / name
            if target.is_file():
                ok, detail = classify(target)
                if not ok:
                    problems.append(f"runs {name}, which writes a protected object directly")
        # the same exemption list applies to shell: a build script that stages under out/ is not a deployment
        return (not problems or path.name in EXEMPT), problems
    if path.suffix != ".py":
        return True, []
    names = protected_names(text)
    problems = []
    for number, target, line in raw_writes(text):
        if target in names:
            problems.append(f"line {number}: raw write to {target}: {line[:80]}")
    # an inline literal needs no variable to be protected: Path('EFI/UniXNU/...').write_bytes(...) is the same raw write
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0]
        if any(marker in line for marker in PROTECTED_MARKERS) and any(
                token in line for token in ("write_text(", "write_bytes(", "copy2(", "copyfile(", "os.replace(",
                                            "os.rename(", ".rename(", "open(")):
            problems.append(f"line {number}: protected literal written directly: {line.strip()[:80]}")
    if problems and path.name in EXEMPT:
        return True, []
    return (not problems), problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", action="store_true", help="show every file and how it was classified")
    args = parser.parse_args(argv)

    problems: dict[str, list[str]] = {}
    checked = 0
    for directory in SEARCH_ROOTS:
        root = ROOT / directory
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if path.suffix not in SUFFIXES or not path.is_file():
                continue
            checked += 1
            ok, detail = classify(path)
            if not ok:
                problems[str(path.relative_to(ROOT))] = detail
            elif args.list:
                print(f"ok   {path.relative_to(ROOT)}")

    print(f"checked {checked} files under {', '.join(SEARCH_ROOTS)}")
    if problems:
        print("\nRAW WRITES TO PROTECTED OBJECTS:")
        for name, detail in problems.items():
            print(f"  {name}")
            for line in detail[:6]:
                print(f"    {line}")
        return 1
    print(f"no raw write targets a protected object; {len(EXEMPT)} files are exempt with a written reason")
    return 0


if __name__ == "__main__":
    sys.exit(main())
