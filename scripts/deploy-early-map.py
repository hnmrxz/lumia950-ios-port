#!/usr/bin/env python3
"""Deploy the early-map kernel to the handset: two volumes, real backups, a gate that is asked about the real object.

The chain does not live on one partition. Measured on the handset and recorded in docs/hardware/:

    EFIESP (R:)  EFI/UniXNU/unixnu.toml            the configuration whose args carry the boot argument
    MainOS (H:)  EFI/UniXNU/Payloads/kernel.macho  the kernel the loader starts
    MainOS (H:)  EFI/UniXNU/Payloads/kernel.macho.adt

An earlier version of this script looked for the kernel under --efiesp and called the boot-chain gate with `--boot-chain-gate`, which the
rehearsal satisfied by pointing at the *new* kernel. The gate only checked that the path was a file, so it authorised nothing. The order is now
the one that can be defended:

    1. read the object that is about to be replaced, from the volume it lives on;
    2. copy it outside the phone and prove the copy hashes the same;
    3. ask the gate about that object with that copy, and require the two to match;
    4. only now write, and re-hash what was written;
    5. do 1-4 again, separately, for the configuration.

Any refusal at any step stops the run before the next write. Dry run is the default.

    python scripts/deploy-early-map.py --efiesp R: --mainos H: --kernel out/earlymap/mach.development.bcm2837.unstripped --backup-dir out/handset-backup
    python scripts/deploy-early-map.py ... --apply
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import bootargs  # noqa: E402  (the pinned command-line window the configuration has to fit)

CONFIG = "EFI/UniXNU/unixnu.toml"
KERNEL = "EFI/UniXNU/Payloads/kernel.macho"
ADT = "EFI/UniXNU/Payloads/kernel.macho.adt"
TOKEN = "lumia-early-map"


def gate():
    spec = importlib.util.spec_from_file_location("boot_chain_io", ROOT / "scripts" / "boot-chain-io.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def add_token(text: str, token: str) -> str:
    """Append the token to the default entry's args, once.

    The line it produces is what the loader copies into DARWIN_BOOT_ARGS.CommandLine, so it is measured against the pinned window
    before the configuration is written: appending a token to an already-long line would otherwise push the text past 607 bytes and
    the loader would have nothing left to cut, or would cut where start.s reads bootFlags.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.strip().startswith("args") and "=" in line:
            if token in line:
                return text
            quote = '"' if '"' in line else "'"
            head, _, tail = line.partition("=")
            value = tail.strip()
            if not (value.startswith(quote) and value.endswith(quote)):
                raise ValueError(f"cannot parse the args line: {line!r}")
            inner = value[1:-1]
            new_inner = (inner + " " + token).strip() if inner else token
            ok, why = bootargs.validate_command_line(new_inner)
            if not ok:
                raise ValueError(f"adding {token!r} would not fit the loader's command-line window: {why}")
            lines[index] = f"{head}= {quote}{new_inner}{quote}"
            return "\n".join(lines) + "\n"
    raise ValueError("no args line in the configuration")


def verify_backup(original: Path, backup: Path) -> tuple[bool, str]:
    """Read-only: confirm a backup this run already took still hashes to the object it was taken from.

    There is no copy here on purpose. Backups are made by write_protected(), which also proves the copy before it writes anything; a second
    copy path in this script would be a second, weaker way to touch a protected object.
    """
    if not backup.is_file():
        return False, f"the backup {backup} is missing"
    if digest(backup) != digest(original):
        return False, f"the backup {backup} does not hash to {original}"
    return True, f"backup {backup} matches {original} sha256 {digest(backup)}"


def volume_root(value: Path) -> Path:
    """A mounted volume root as a real path, in the caller's own path flavour.

    A bare drive is a drive-relative path: joining "H:" to "EFI/UniXNU/..." gives "H:EFI/...", which resolves against that drive's current
    directory, so the gate hashes one spelling and the filesystem answers for another. Turning the drive into its root fixes that. The result is
    built with the caller's path type, not the host's: a PureWindowsPath must stay Windows-shaped even when the tests run on Linux, or the drive
    semantics are lost and the test proves nothing about the deployment.
    """
    flavour = type(value)
    text = str(value)
    if len(text) == 2 and text[1] == ":":          # "H:"
        return flavour(text + "\\")
    if text.endswith(":\\") or text.endswith(":/"):
        return flavour(text)
    return flavour(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--efiesp", required=True, type=Path, help="the EFIESP volume root (holds the configuration)")
    parser.add_argument("--mainos", required=True, type=Path, help="the MainOS volume root (holds the kernel and its adt)")
    parser.add_argument("--kernel", required=True, type=Path, help="the artifact to write")
    parser.add_argument("--adt", type=Path, default=None, help="the artifact's ADT, if it has one")
    parser.add_argument("--no-adt", action="store_true",
                        help="leave the phone's ADT untouched: for a run that only replaces the kernel, where the ADT already "
                             "describes this handset and rewriting it would be a second protected write")
    parser.add_argument("--expect-sha256", default=None)
    parser.add_argument("--backup-dir", type=Path, default=None, help="outside the phone; required with --apply")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    args.efiesp = volume_root(args.efiesp)
    args.mainos = volume_root(args.mainos)

    if not args.kernel.is_file():
        print(f"error: {args.kernel} does not exist", file=sys.stderr)
        return 2
    if not args.efiesp.is_dir() or not args.mainos.is_dir():
        print("error: both volumes must be mounted (--efiesp and --mainos)", file=sys.stderr)
        return 2
    config = args.efiesp / CONFIG
    target = args.mainos / KERNEL
    adt_target = args.mainos / ADT
    if not config.is_file():
        print(f"error: {config} is missing; EFIESP is not the chain this script expects", file=sys.stderr)
        return 2
    if adt_target.is_file() and args.adt is None and not args.no_adt:
        print("error: the phone carries an adt beside the kernel; pass --adt, or --no-adt to leave it untouched",
              file=sys.stderr)
        return 2
    if args.no_adt and args.adt is not None:
        print("error: --no-adt and --adt contradict each other", file=sys.stderr)
        return 2
    if args.adt is not None and not args.adt.is_file():
        print(f"error: {args.adt} does not exist", file=sys.stderr)
        return 2

    artifact = digest(args.kernel)
    if args.expect_sha256 and args.expect_sha256.lower() != artifact:
        print(f"error: artifact hash {artifact} does not match --expect-sha256", file=sys.stderr)
        return 1

    existing = digest(target) if target.is_file() else None
    text = config.read_text(encoding="utf-8")
    try:
        updated = add_token(text, TOKEN)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    print(f"artifact  : {args.kernel} sha256 {artifact}")
    print(f"kernel    : {target} (current sha256 {existing or 'absent'})")
    print(f"adt       : {args.adt if args.adt else 'none'}")
    print(f"config    : {config} ({'change needed' if updated != text else 'argument already present'})")
    print(f"volumes   : efiesp={args.efiesp} mainos={args.mainos}")

    if not args.apply:
        print(f"dry run: would copy {target} to {args.backup_dir or '<--backup-dir>'}/, then ask the gate, then write")
        print("nothing was written. pass --apply (and --backup-dir) to do it")
        return 0

    if args.backup_dir is None:
        print("error: --apply needs --backup-dir, outside the phone", file=sys.stderr)
        return 1

    gate_module = gate()

    # Preparation before any write, in this order:
    #   1. prove the backup directory is outside BOTH volumes, using the same proof write_protected() will use;
    #   2. create it, and stage the configuration that is going to be written.
    # Doing that first is what stops the failure the review found: a --backup-dir that points at a phone volume used to be created --
    # and the staged configuration written into it -- before the gate refused, leaving files on the phone that no decision covered.
    for destination, volume in ((target, args.mainos), (adt_target, args.mainos), (config, args.efiesp)):
        ok, why = gate_module.prove_backup_is_external(destination, args.backup_dir, volume_root=volume)
        if not ok:
            print(f"error: the backup directory is refused before anything is written: {why}", file=sys.stderr)
            return 1
        print(f"ok   backup outside the volume holding {destination.name}: {why}")

    try:
        args.backup_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"error: the backup directory {args.backup_dir} cannot be created ({error}); nothing was written",
              file=sys.stderr)
        return 1
    staged = None
    if updated != text:
        staged = args.backup_dir / "unixnu.toml.staged"
        try:
            # bytes, not text: the write must land exactly the bytes the hash is compared against, without newline translation
            staged.write_bytes(updated.encode("utf-8"))
        except OSError as error:
            print(f"error: the configuration cannot be staged at {staged} ({error}); nothing was written", file=sys.stderr)
            return 1
        if digest(staged) != hashlib.sha256(updated.encode("utf-8")).hexdigest():
            print(f"error: the staged configuration {staged} does not match the text it was built from", file=sys.stderr)
            return 1
        print(f"ok   staged the configuration outside the phone: {staged}")

    reason_kernel = "deploy the early-map kernel for the M1 pre-VM observation"
    reason_adt = "keep the adt beside the kernel it belongs to"
    reason_config = "add the early-map boot argument for the M1 run"
    verify_kernel = "the boot shows the marker's bar, or the state code through the console after the VM work"
    verify_config = "the loader log and the panel show the marker, and removing the token restores the previous boot"

    done: list[tuple[str, str]] = []   # (object, recovery material) for everything already written

    def run(objects, **kwargs):
        result = gate_module.write_protected(**kwargs)
        print(("ok   " if result.allowed else "FAIL ") + result.message)
        return result

    # 1. the kernel, on MainOS
    result = run(None, destination=target, source=args.kernel, backup_dir=args.backup_dir, reason=reason_kernel,
                 verify=verify_kernel, apply=True, volume_root=args.mainos)
    if not result.allowed:
        print(f"stopped: nothing else was written; {len(done)} object(s) already written this run and their recovery is listed below",
              file=sys.stderr)
        return 1
    done.append(("kernel", str(result.backup)))
    if result.previous_sha:
        print(f"previous kernel {result.previous_sha}")

    # 2. the adt, on MainOS, as its own object with its own decision (skipped when this run only replaces the kernel)
    if args.adt is not None and not args.no_adt:
        result = run(None, destination=adt_target, source=args.adt, backup_dir=args.backup_dir, reason=reason_adt,
                     verify=verify_kernel, apply=True, volume_root=args.mainos)
        if not result.allowed:
            print("stopped: the kernel is written and its recovery is listed; the adt and the configuration were not touched",
                  file=sys.stderr)
            return 1
        done.append(("adt", str(result.backup)))

    # 3. the configuration, on EFIESP, from the file staged before the first write
    if staged is not None:
        result = run(None, destination=config, source=staged, backup_dir=args.backup_dir, reason=reason_config,
                     verify=verify_config, apply=True, volume_root=args.efiesp)
        if not result.allowed:
            print("stopped: the kernel and adt are written and their recovery is listed; the configuration was not changed",
                  file=sys.stderr)
            return 1
        done.append(("config", str(result.backup)))
        if TOKEN not in config.read_text(encoding="utf-8"):
            print("error: the configuration does not carry the token after the write", file=sys.stderr)
            return 1

    print(f"wrote kernel {target}")
    for name, backup in done:
        print(f"  {name}: recovery {backup}")

    runbook = args.backup_dir / "handset-run.txt"
    runbook.write_text(
        "handset run of the early-map kernel\n"
        f"artifact        : {args.kernel}\n"
        f"artifact sha256 : {artifact}\n"
        f"previous kernel : {existing or 'absent'}\n"
        + "".join(f"recovery        : {name} {path}\n" for name, path in done)
        + f"volumes         : efiesp={args.efiesp} mainos={args.mainos}\n"
        f"boot argument   : {TOKEN}\n",
        encoding="utf-8")
    print(f"runbook written to {runbook}")
    print("next: unplug, power cycle once, wait 120 s, photograph the whole screen "
          "(expect the blue band at row 200, the cyan at row 202, and the red at rows 300-307)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
