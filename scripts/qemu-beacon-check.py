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
import re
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



def serial_geometry(serial_log: str) -> dict:
    """The base addresses DarwinBoot printed, which turn a link-time symbol into the physical address this run used."""
    geometry = {}
    kernel = re.search(r"kernel\s+va\s+(0x[0-9a-fA-F]+)\s+pa\s+(0x[0-9a-fA-F]+)", serial_log)
    entry = re.search(r"entry\s+pa\s+(0x[0-9a-fA-F]+)", serial_log)
    if kernel:
        geometry["va_base"] = int(kernel.group(1), 16)
        geometry["pa_base"] = int(kernel.group(2), 16)
    if entry:
        geometry["entry_pa"] = int(entry.group(1), 16)
    return geometry


def symbol_addresses(disasm: Path) -> dict:
    """__start and common_start as the linker laid them out."""
    text = disasm.read_text(encoding="utf-8", errors="replace")
    found = {}
    for name, label in (("start", "__start"), ("common_start", "common_start")):
        match = re.search(rf"(?m)^([0-9a-f]{{6,16}})\s+<{re.escape(label)}>:", text)
        if match:
            found[name] = int(match.group(1), 16)
    return found


def probe_registers(args, digest: str) -> dict:
    """Stop at each beacon's store and read the registers: where it writes and what.

    The absolute row address is a handset framebuffer address; in QEMU it is not RAM, so the store itself cannot be observed in memory. What can be
    observed is the instruction being about to execute with exactly the target address in x9 and exactly the colour in w10 -- which is what proves
    the beacon ran, without claiming anything about the phone's mapping.
    """
    if not args.disasm or not args.disasm.is_file():
        return {"skipped": "no --disasm text; the store addresses are not known"}
    symbols = symbol_addresses(args.disasm)
    if "start" not in symbols or "common_start" not in symbols:
        return {"skipped": f"the disassembly names {sorted(symbols)} but not both symbols"}
    serial = (args.output / "run" / "serial.log")
    geometry = serial_geometry(serial.read_text(encoding="utf-8", errors="replace") if serial.is_file() else "")
    if "pa_base" not in geometry or "va_base" not in geometry:
        return {"skipped": f"the loader log did not print the base addresses: {geometry}"}
    slide = geometry["pa_base"] - geometry["va_base"]
    targets = {"B0": symbols["start"] + 0x14, "B1": symbols["common_start"] + 0x14}
    results = {}
    for label, link in targets.items():
        physical = link + slide
        output = args.output / f"probe-{label.lower()}"
        command = [sys.executable, str(ROOT / "scripts" / "test-native-xnu-entry.py"),
                   "--kernel", str(args.kernel), "--esp", str(args.output / "esp"), "--firmware", str(args.firmware),
                   "--output", str(output), "--qemu", args.qemu, "--timeout", str(args.timeout), "--smp", str(args.smp),
                   "--allow-prelinked", "--adt-profile", "qemu", "--break-at", f"0x{physical:x}"]
        run = subprocess.run(command, capture_output=True, text=True)
        (output.with_suffix(".stdout.txt")).write_text(run.stdout, encoding="utf-8")
        report = output / "report.json"
        if not report.is_file():
            results[label] = {"ok": False, "problem": f"no report from the probe: {run.stderr.strip()[:200]}"}
            continue
        data = json.loads(report.read_text(encoding="utf-8"))
        registers = data.get("registers", {})
        x9 = int(registers.get("x9", "0"), 16)
        w10 = int(registers.get("x10", "0"), 16) & 0xFFFFFFFF
        expected_address = PANEL_PA + ROWS[label] * STRIDE
        ok = x9 == expected_address and w10 == COLOURS[label]
        results[label] = {"ok": ok, "break_at": f"0x{physical:x}", "stop": data.get("stop_symbols"),
                          "x9": f"0x{x9:x}", "x10": f"0x{w10:08x}", "expected_address": f"0x{expected_address:x}",
                          "expected_colour": f"0x{COLOURS[label]:08x}", "kernel_sha256": data.get("kernel_sha256")}
        if not ok:
            results[label]["problem"] = "the registers at the store are not the injected operation"
    return results

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--sha256", default=None, help="the kernel hash the QEMU run must match")
    parser.add_argument("--esp", required=True, type=Path)
    parser.add_argument("--firmware", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--qemu", default="qemu-system-aarch64")
    parser.add_argument("--ram-base", default="0x40000000",
                        help="where the emulated machine's RAM starts; a row address below it is not RAM in QEMU and its bytes prove nothing")
    parser.add_argument("--disasm", type=Path, default=None,
                        help="the llvm-objdump text of the same image, used to locate __start and common_start")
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
    (esp / "EFI/UniXNU/Payloads").mkdir(parents=True, exist_ok=True)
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
        # pmemsave: the GDB stub's virtual reads fault on an address the current tables do not map, and a store made with the MMU off
        # is a physical store, so the physical dump is the honest one
        command += ["--read-physical", spec]
    (args.output / "command.txt").write_text(" ".join(command) + "\n", encoding="utf-8")
    print("run     :", " ".join(command))
    result = subprocess.run(command, capture_output=True, text=True)
    (args.output / "harness.stdout.txt").write_text(result.stdout, encoding="utf-8")
    (args.output / "harness.stderr.txt").write_text(result.stderr, encoding="utf-8")
    print(result.stdout[-2000:])

    probes = probe_registers(args, digest)
    report_path = args.output / "run" / "report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    seen = report.get("read_physical", {})
    checks = {label: check_read(seen.get(f"0x{PANEL_PA + ROWS[label] * STRIDE:08x}:{read_size()}"), label)
              for label in ROWS}
    ram_base = int(str(args.ram_base), 0)
    row_addresses = {label: PANEL_PA + ROWS[label] * STRIDE for label in ROWS}
    memory_observable = all(address >= ram_base for address in row_addresses.values())
    memory_observed = memory_observable and any("bytes" in item for item in checks.values())
    registers_ok = bool(probes) and all(item.get("ok") for item in probes.values()) if isinstance(probes, dict) and "skipped" not in probes else False
    document = {
        "kernel": str(args.kernel),
        "sha256": digest,
        "emulator_only": True,
        "framebuffer_note": ("the handset writes these rows at physical 0x00400000 (GOP); QEMU's RAM starts at the --ram-base and the row "
                             "addresses are below it, so they are not RAM in the emulator, the read-back is not the panel, and the execution "
                             "evidence is the register state at each store: x9 holds the row address and w10 the colour. A pass here does not "
                             "prove the phone's identity mapping"),
        "ram_base": f"0x{ram_base:x}",
        "memory_row_observable": memory_observable,
        "memory_row_observed": memory_observed,
        "registers_at_the_store_ok": registers_ok,
        "rows": {label: {"row": ROWS[label], "address": f"0x{PANEL_PA + ROWS[label] * STRIDE:08x}",
                         "colour": f"0x{COLOURS[label]:08x}"} for label in ROWS},
        "checks": checks,
        "register_probes": probes,
        "harness_exit": result.returncode,
        "stop_symbols": report.get("stop_symbols"),
        # the memory row is only observable where the address is RAM: when it is not, the register state at the store is the evidence
        "ok": result.returncode == 0 and registers_ok and (all(item["ok"] for item in checks.values()) or not memory_observed),
    }
    (args.output / "beacon-qemu.json").write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    for label, item in checks.items():
        if memory_observable:
            print(f"{label}: memory row {'PASS' if item['ok'] else 'FAIL'} {item.get('problem', '')}")
        else:
            print(f"{label}: memory row not observable: 0x{row_addresses[label]:x} is below the emulator's RAM base 0x{ram_base:x}")
    if isinstance(probes, dict) and "skipped" not in probes:
        for label, item in probes.items():
            print(f"{label}: store at {item.get('break_at', '?')}; x9={item.get('x9')} w10={item.get('x10')} "
                  f"-> {'PASS' if item.get('ok') else 'FAIL'}")
    print("EMULATION ONLY: this is not a handset boot and says nothing about the phone's framebuffer mapping.")
    return 0 if document["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
