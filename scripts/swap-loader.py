#!/usr/bin/env python3
"""Swap the file the firmware boots for the control mark, with a verified backup.

The control mark answers one question the kernel cannot answer about itself: is this panel writable at these
coordinates by our own code? To ask it on the handset, the firmware has to start our application instead of the
loader, so this replaces EFI/BOOT/BOOTAA64.EFI -- a file this port wrote, never the deployment tool's BootShim or
UEFI.elf -- and keeps the previous file next to it as BOOTAA64.EFI.before-control-mark.

    python scripts/swap-loader.py --efiesp R: --show
    python scripts/swap-loader.py --efiesp R: --control-mark out/control-mark-deploy/BOOTAA64.EFI --apply
    python scripts/swap-loader.py --efiesp R: --restore

Every step verifies SHA-256 in both directions, and --restore puts the backed-up loader back.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import re
import shutil
import sys
from pathlib import Path

LOADER = Path("EFI") / "BOOT" / "BOOTAA64.EFI"
BACKUP = Path("EFI") / "BOOT" / "BOOTAA64.EFI.before-control-mark"


def gate():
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


def describe(path: Path) -> str:
    if not path.is_file():
        return f"{path}: absent"
    return f"{path}: {path.stat().st_size} B  sha256 {digest(path)[:16]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--efiesp", default="R:", help="the EFIESP volume, for example R:")
    parser.add_argument("--control-mark", type=Path, help="the application to install as the boot option")
    parser.add_argument("--apply", action="store_true", help="install the control mark (needs --control-mark)")
    parser.add_argument("--restore", action="store_true", help="put the backed-up loader back")
    parser.add_argument("--show", action="store_true", help="report the current state and do nothing else")
    parser.add_argument("--backup-dir", type=Path, default=None,
                        help="outside the volume; required with --apply")
    parser.add_argument("--reason", default="install the control mark as the boot option")
    parser.add_argument("--verify", default="the panel shows the control mark after a power cycle")
    args = parser.parse_args(argv)

    # "R:" alone is a drive-relative path, not a directory; a POSIX path must be left exactly as given, which is what
    # the host tests use -- appending a separator unconditionally made every test on Linux take the "not mounted" path.
    volume = Path(args.efiesp)
    if re.fullmatch(r"[A-Za-z]:", str(volume)):
        volume = Path(str(volume) + "\\")
    if not volume.is_dir():
        print(f"error: EFIESP is not mounted at {volume}", file=sys.stderr)
        return 2
    loader = volume / LOADER
    backup = volume / BACKUP

    print(describe(loader))
    print(describe(backup))

    if args.show or (not args.apply and not args.restore):
        return 0

    if args.restore:
        if args.backup_dir is None or not Path(args.backup_dir).is_dir():
            print("error: --restore needs --backup-dir holding the hash-named backup", file=sys.stderr)
            return 1
        candidates = sorted(Path(args.backup_dir).glob(f"{loader.name}.*.before"))
        if not candidates:
            print(f"error: no {loader.name}.*.before in {args.backup_dir}", file=sys.stderr)
            return 1
        # the newest backup is the one this tool wrote last; restoring it is itself a protected replacement, so it goes through the gate
        source = candidates[-1]
        result = gate().write_protected(loader, source, backup_dir=Path(args.backup_dir) / "restore",
                                        reason="restore the loader from the backup taken before the control mark",
                                        verify="the phone boots the stock menu again", apply=True,
                                        volume_root=volume)
        print(("ok   " if result.allowed else "FAIL ") + result.message)
        if not result.allowed:
            return 1
        print(f"restored: {loader}  sha256 {result.written_sha[:16]}")
        return 0

    if not args.control_mark or not args.control_mark.is_file():
        print("error: --apply needs --control-mark pointing at an existing .efi", file=sys.stderr)
        return 2
    if args.backup_dir is None:
        print("error: --apply needs --backup-dir outside the volume", file=sys.stderr)
        return 1

    # One object, one decision: the loader is a protected boot-chain file, so its backup lives outside the volume and the gate checks that the
    # backup is a copy of the very object being replaced -- and that it is not on the volume the loader boots from.
    result = gate().write_protected(loader, args.control_mark, backup_dir=args.backup_dir,
                                    reason=args.reason, verify=args.verify, apply=True, volume_root=volume)
    print(("ok   " if result.allowed else "FAIL ") + result.message)
    if not result.allowed:
        return 1
    print(f"installed: {loader}  sha256 {result.written_sha[:16]}")
    print("boot the phone: two bars near the top mean the panel takes our writes; power-cycle afterwards, the")
    print("control mark holds the screen on purpose. Restore with --restore.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
