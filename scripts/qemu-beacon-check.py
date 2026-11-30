#!/usr/bin/env python3
"""QEMU positive control for the B0/B1 entry beacons: does the linked image actually execute them?

The source can say the instructions exist, and the Mach-O audit can say the linker kept them. Neither says the CPU ran them. This boots the same
image under QEMU, stops where the kernel's own early path reaches arm_vm_init, reads the bytes the beacons were supposed to write, and compares them
with the colour that was injected.

What it cannot say: on the handset those rows are the panel at 0x00400000; in QEMU that address is ordinary RAM, so a pass here proves the
instruction executed and stored the expected value at the expected address. It does not prove the panel's identity mapping on a phone.

    python scripts/qemu-beacon-check.py --kernel image --sha256 <hash> --esp tree --firmware edk2-aarch64-code.fd --output out/qemu-beacon
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PANEL_PA = 0x400000
STRIDE = 4320
WIDTH = 1080
ROWS = {"B0": 200, "B1": 202}
COLOURS = {"B0": 0xFF0000FF, "B1": 0xFF00FFFF}
PIXELS = 16          # 64 bytes read back per row
EXPECTED_BYTES = {label: (colour).to_bytes(4, "little").hex() for label, colour in COLOURS.items()}


def read_size() -> int:
    return PIXELS * 4


def expected_hex(label: str) -> str:
    return EXPECTED_BYTES[label] * PIXELS


def check_read(read: str | None, label: str) -> dict:
    """Compare the bytes QEMU returned with the pixels the beacon should have written."""
    if not read or read.startswith("unreadable"):
        return {"label": label, "ok": False, "problem": f"the row could not be read: {read}"}
    expected = expected_hex(label)
    ok = read.lower() == expected
    result = {"label": label, "ok": ok, "bytes": read[:128], "pixels": len(read) // 8,
              "expected_pixel": EXPECTED_BYTES[label]}
    if not ok:
        # say how far the row matches instead of only "no"
        matching = 0
        for index in range(0, min(len(read), len(expected)), 8):
            if read[index:index + 8].lower() == EXPECTED_BYTES[label]:
                matching += 1
            else:
                break
        result["matching_pixels_from_the_start"] = matching
        result["problem"] = f"{matching} of {PIXELS} pixels match; the rest do not"
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--sha256", default=None, help="the kernel hash the QEMU run must match")
    parser.add_argument("--esp", required=True, type=Path)
    parser.add_argument("--firmware", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--qemu", default="qemu-system-aarch64")
    parser.add_argument("--timeout", type=float, default=240)
    parser.add_argument("--smp", type=int, default=2)
    args = parser.parse_args(argv)

    image = args.kernel.read_bytes()
    digest = hashlib.sha256(image).hexdigest()
    if args.sha256 and digest.lower() != args.sha256.lower():
        print(f"error: the kernel hashes {digest}, not the {args.sha256} this control is for", file=sys.stderr)
        return 2

    args.output.mkdir(parents=True, exist_ok=True)
    esp = args.output / "esp"
    if esp.exists():
        shutil.rmtree(esp)
    shutil.copytree(args.esp, esp)
    if not esp.resolve().is_relative_to(args.output.resolve()):
        print(f"error: the ESP copy {esp} is not under {args.output}; refusing to write into a tree that may be a volume",
              file=sys.stderr)
        return 2
    payload = esp / "EFI/UniXNU/Payloads/kernel.macho"
    payload.write_bytes(image)
    (args.output / "kernel.sha256").write_text(f"{digest}  {args.kernel.name}\n", encoding="utf-8")
    print(f"kernel  : {args.kernel} sha256 {digest}")

    reads = [f"0x{PANEL_PA + ROWS[label] * STRIDE:08x}:{read_size()}" for label in ROWS]
    command = [sys.executable, str(ROOT / "scripts" / "test-native-xnu-entry.py"),
               "--kernel", str(args.kernel), "--esp", str(esp), "--firmware", str(args.firmware),
               "--output", str(args.output / "run"), "--qemu", args.qemu,
               "--timeout", str(args.timeout), "--smp", str(args.smp),
               "--allow-prelinked", "--adt-profile", "qemu", "--dump-dmesg"]
    for spec in reads:
        command += ["--read-at", spec]
    (args.output / "command.txt").write_text(" ".join(command) + "\n", encoding="utf-8")
    print("run     :", " ".join(command))
    result = subprocess.run(command, capture_output=True, text=True)
    (args.output / "harness.stdout.txt").write_text(result.stdout, encoding="utf-8")
    (args.output / "harness.stderr.txt").write_text(result.stderr, encoding="utf-8")
    print(result.stdout[-2000:])

    report_path = args.output / "run" / "report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    seen = report.get("read", {})
    checks = {label: check_read(seen.get(f"0x{PANEL_PA + ROWS[label] * STRIDE:08x}:{read_size()}"), label)
              for label in ROWS}
    document = {
        "kernel": str(args.kernel),
        "sha256": digest,
        "emulator_only": True,
        "framebuffer_note": ("the handset writes these rows at physical 0x00400000 (GOP); in QEMU that address is ordinary RAM, so this "
                             "proves the instruction executed and stored the expected value, not that the phone's identity mapping holds"),
        "rows": {label: {"row": ROWS[label], "address": f"0x{PANEL_PA + ROWS[label] * STRIDE:08x}",
                         "colour": f"0x{COLOURS[label]:08x}"} for label in ROWS},
        "checks": checks,
        "harness_exit": result.returncode,
        "stop_symbols": report.get("stop_symbols"),
        "ok": result.returncode == 0 and all(item["ok"] for item in checks.values()),
    }
    (args.output / "beacon-qemu.json").write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    for label, item in checks.items():
        print(f"{label}: {'PASS' if item['ok'] else 'FAIL'} {item.get('problem', '')}")
    print("EMULATION ONLY: this is not a handset boot and says nothing about the phone's framebuffer mapping.")
    return 0 if document["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
