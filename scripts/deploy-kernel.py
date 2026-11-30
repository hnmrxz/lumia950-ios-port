#!/usr/bin/env python3
"""Put one chosen kernel on the handset and record which one is there.

The A/B that answers "did the kernel start" needs two images on the same phone (the source-built kernel and the
prelinked one), and every trip to mass-storage mode has to say afterwards which image was actually booted. A
directory of files cannot say that once the phone is unplugged, so this writes a manifest next to the kernel:

    EFI/UniXNU/Payloads/DEPLOYED.txt   what was written, when, and from which hashes

The previous kernel is kept as `kernel.macho.prev`, so a wrong choice costs one copy and not a re-stage.

    python scripts/deploy-kernel.py --efiesp R: --mainos H: --kernel out/handset-mainos-src --dry-run
    python scripts/deploy-kernel.py --efiesp R: --mainos H: --kernel out/handset-mainos-src --apply

It writes only inside EFI/UniXNU/Payloads on MainOS and verifies every write by SHA-256.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import shutil
import sys
from pathlib import Path

PAYLOAD_DIR = Path("EFI") / "UniXNU" / "Payloads"
KERNEL = "kernel.macho"
SIDECAR = "kernel.macho.adt"
MANIFEST = "DEPLOYED.txt"
PREVIOUS = "kernel.macho.prev"


def gate():
    """The one place protected replacements are authorised, backed up and verified."""
    spec = importlib.util.spec_from_file_location("boot_chain_io", Path(__file__).resolve().parent / "boot-chain-io.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def payload_dir(mainos: Path) -> Path:
    """Find the payload directory in a staged tree or on the mounted volume."""
    direct = mainos / PAYLOAD_DIR
    if direct.is_dir():
        return direct
    nested = mainos / "EFI" / "UniXNU" / "Payloads"
    return nested


def source_files(kernel_dir: Path) -> tuple[Path, Path | None]:
    kernel = kernel_dir / KERNEL
    if not kernel.is_file():
        # A staged tree keeps the kernel under EFI/UniXNU/Payloads/.
        alt = kernel_dir / PAYLOAD_DIR / KERNEL
        if alt.is_file():
            kernel = alt
    sidecar = kernel.with_name(SIDECAR)
    if not sidecar.is_file():
        alt = kernel_dir / PAYLOAD_DIR / SIDECAR
        sidecar = alt if alt.is_file() else None
    return kernel, sidecar


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--efiesp", required=True, help="EFIESP mount, for example R: (unused, kept for symmetry)")
    parser.add_argument("--mainos", required=True, help="MainOS mount, for example H:")
    parser.add_argument("--kernel", required=True, type=Path,
                        help="directory holding kernel.macho, or a staged EFI/UniXNU/Payloads tree")
    parser.add_argument("--apply", action="store_true", help="actually write")
    parser.add_argument("--dry-run", action="store_true", help="report only (the default)")
    parser.add_argument("--backup-dir", type=Path, default=None,
                        help="outside the volume; required with --apply (one backup per replaced object)")
    parser.add_argument("--reason", default="put a chosen kernel on the handset for the A/B run")
    parser.add_argument("--verify", default="the next boot reports the kernel hash this script wrote")
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run contradict each other")
    args.apply = args.apply and not args.dry_run

    mainos = Path(args.mainos.rstrip("\\/"))
    if not mainos.is_dir():
        print(f"error: MainOS is not mounted at {mainos}", file=sys.stderr)
        return 2

    kernel, sidecar = source_files(args.kernel)
    if not kernel.is_file():
        print(f"error: no {KERNEL} in {args.kernel}", file=sys.stderr)
        return 2
    kernel_sha = digest(kernel)
    sidecar_sha = digest(sidecar) if sidecar else "(none)"
    print(f"kernel   {kernel.name}  {kernel.stat().st_size} B  sha256 {kernel_sha[:16]}")
    print(f"sidecar  {sidecar.name if sidecar else '(none)'}  {sidecar_sha[:16] if sidecar else ''}")

    target = payload_dir(mainos)
    print(f"target   {target}")
    if not args.apply:
        print()
        print("dry run only; pass --apply to write")
        print("what would be written:")
        print(f"  {target / PREVIOUS}        <- the kernel that is there now, if any")
        print(f"  {target / KERNEL}          <- {kernel_sha[:16]}")
        if sidecar:
            print(f"  {target / SIDECAR}         <- {sidecar_sha[:16]}")
        print(f"  {target / MANIFEST}        <- which build this phone is running")
        return 0

    target.mkdir(parents=True, exist_ok=True)
    if args.backup_dir is None:
        print("error: --apply needs --backup-dir outside the volume", file=sys.stderr)
        return 1
    current = target / KERNEL
    previous_note = "(none)"
    # The volume root is passed with the destination: the gate proves the backup is outside *this* volume, and refuses when it cannot.
    result = gate().write_protected(current, kernel, backup_dir=args.backup_dir, reason=args.reason,
                                    verify=args.verify, apply=True, volume_root=mainos)
    print(("ok   " if result.allowed else "FAIL ") + result.message)
    if not result.allowed:
        return 1
    if result.previous_sha:
        previous_note = f"{result.previous_sha} kept as {result.backup}"
        print(f"previous {result.previous_sha[:16]}")
    written_sha = digest(current)
    if written_sha != kernel_sha:
        print(f"error: {current} hashes {written_sha}, expected {kernel_sha}", file=sys.stderr)
        return 1

    if sidecar:
        # the sidecar belongs to the kernel: its own backup, its own decision, never the kernel's
        sidecar_result = gate().write_protected(target / SIDECAR, sidecar, backup_dir=args.backup_dir,
                                                reason=args.reason + " (sidecar)", verify=args.verify, apply=True,
                                                volume_root=mainos)
        print(("ok   " if sidecar_result.allowed else "FAIL ") + sidecar_result.message)
        if not sidecar_result.allowed:
            return 1

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = target / MANIFEST
    manifest_text = (
        f"deployed   {stamp}\n"
        f"kernel     {kernel_sha}\n"
        f"sidecar    {sidecar_sha}\n"
        f"source     {args.kernel}\n"
        f"previous   {previous_note}\n"
        f"reason     {args.reason}\n"
        f"verify     {args.verify}\n")
    # the manifest is inside the protected tree as well; write it to a temporary file and let the gate place it
    staged = Path(args.backup_dir) / f"{MANIFEST}.staged"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(manifest_text, encoding="utf-8")
    manifest_result = gate().write_protected(manifest, staged, backup_dir=args.backup_dir,
                                             reason=args.reason + " (manifest)", verify=args.verify, apply=True,
                                             volume_root=mainos)
    print(("ok   " if manifest_result.allowed else "FAIL ") + manifest_result.message)
    if not manifest_result.allowed:
        return 1

    print()
    print("written and verified:")
    print(f"  {current}  {written_sha[:16]}")
    if sidecar:
        print(f"  {target / SIDECAR}")
    print(f"  {target / MANIFEST}   (read this after the boot to say which image ran)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
