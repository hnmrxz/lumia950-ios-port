#!/usr/bin/env python3
"""One decision point for writing or deleting a protected boot-chain object.

`boot-chain-guard.py` knows *which* objects are protected; this module knows *what it takes* to touch one, and every writer in this
repository is meant to go through it. The rules are deliberately the same for all six classes and for both operations:

    replace a protected object   -> --replace-protected + --backup FILE (an existing file) + --reason TEXT + --verify TEXT
    delete it                    -> --delete-protected  + --backup FILE + --reason TEXT + --verify TEXT
    create it on a blank volume  -> nothing (there is nothing to destroy)

`--replace-protected` on its own is not authorisation for a file that already carries hand-off evidence: the caller has to say which
object, why, what the recovery file is and how the result will be verified. The strings are recorded in the output so a log shows
what was claimed.

    from boot_chain_io import Decision, authorise
    decision = authorise(destination, replace=True, backup=args.backup, reason=args.reason, verify=args.verify)
    if not decision.allowed: fail(decision.message)
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _guard():
    spec = importlib.util.spec_from_file_location("boot_chain_guard", _HERE / "boot-chain-guard.py")
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations through sys.modules[cls.__module__]; without the registration Python 3.12 raises
    # AttributeError: 'NoneType' object has no attribute '__dict__' when the dataclass in this module is created
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GUARD = _guard()


class Decision:
    """The outcome of one question. A plain class on purpose: this module is loaded through importlib by several scripts, and a
    dataclass makes the loader depend on sys.modules bookkeeping that Python 3.12 enforces and 3.15 does not."""

    __slots__ = ("allowed", "message", "protected")

    def __init__(self, allowed: bool, message: str, protected: str | None = None) -> None:
        self.allowed = allowed
        self.message = message
        self.protected = protected

    def __repr__(self) -> str:
        return f"Decision(allowed={self.allowed!r}, protected={self.protected!r})"


def digest(path: Path) -> str:
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def protected_object(path: Path) -> str | None:
    """The protected class this path belongs to, by suffix match on the volume-relative path."""
    text = path.as_posix().replace("\\", "/").casefold()
    for name in GUARD.PROTECTED:
        if text == name or text.endswith("/" + name):
            return name
    marker = "/" + GUARD.PROTECTED_TREE + "/"
    if marker in "/" + text or text == GUARD.PROTECTED_TREE:
        return GUARD.PROTECTED_TREE + "/**"
    return None


def authorise(destination: Path, *, replace: bool = False, delete: bool = False,
              backup: Path | None = None, backup_matches: Path | None = None,
              reason: str | None = None, verify: str | None = None,
              exists: bool | None = None) -> Decision:
    """Decide whether this write/delete may proceed.

    `exists` lets a caller say what the *volume* holds rather than what the local filesystem does, which matters when the destination
    path is the phone's but only reachable through a mount that may lag.

    `backup_matches` closes a hole the file-existence check could not: a backup that exists but holds something other than the object being
    replaced is not a recovery file. When it is given, the backup and that file must hash the same.
    """
    protected = protected_object(destination)
    if protected is None:
        return Decision(True, f"allowed: {destination} is not a protected boot-chain object")

    present = destination.exists() if exists is None else exists
    if not present and not delete:
        return Decision(True, f"allowed: {destination} is protected ({protected}) and does not exist yet", protected)

    if not (replace or delete):
        verb = "delete" if delete else "replace"
        return Decision(False, f"refused: {destination} is protected ({protected}); to {verb} it pass "
                               f"--{'delete' if delete else 'replace'}-protected together with --backup, --reason and --verify",
                        protected)

    missing = []
    if backup is None or not Path(backup).is_file():
        missing.append("--backup (an existing file that can restore this object)")
    if not reason:
        missing.append("--reason (what is being replaced and why)")
    if not verify:
        missing.append("--verify (how the result will be proven)")
    if missing:
        return Decision(False, f"refused: {destination} is protected ({protected}) and the request is incomplete: "
                               + "; ".join(missing), protected)

    if backup_matches is not None:
        if not Path(backup_matches).is_file():
            return Decision(False, f"refused: {destination} is protected ({protected}) and the file the backup must match "
                                   f"({backup_matches}) does not exist", protected)
        if digest(Path(backup)) != digest(Path(backup_matches)):
            return Decision(False, f"refused: {destination} is protected ({protected}) and --backup is not a copy of it "
                                   f"({digest(Path(backup))[:16]}... vs {digest(Path(backup_matches))[:16]}...)", protected)

    verb = "delete" if delete else "replace"
    detail = f"backup={backup}"
    if backup_matches is not None:
        detail += f" (matches {backup_matches})"
    return Decision(True, f"allowed: {verb} {destination} ({protected}); {detail}; reason={reason!r}; verify={verify!r}",
                    protected)


class WriteResult:
    """What one protected write did, so a caller can print it and a test can assert it."""

    __slots__ = ("allowed", "message", "destination", "backup", "written_sha", "previous_sha", "restored")

    def __init__(self, allowed, message, destination, backup=None, written_sha=None, previous_sha=None, restored=False):
        self.allowed = allowed
        self.message = message
        self.destination = destination
        self.backup = backup
        self.written_sha = written_sha
        self.previous_sha = previous_sha
        self.restored = restored

    def __repr__(self):
        return (f"WriteResult(allowed={self.allowed!r}, destination={self.destination!r}, backup={self.backup!r}, "
                f"written={self.written_sha!r}, restored={self.restored!r})")


def write_protected(destination: Path, source: Path, *, backup_dir: Path | None, reason: str | None,
                    verify: str | None, apply: bool = True, exists: bool | None = None,
                    writer=None) -> WriteResult:
    """Replace one protected object: back it up outside the volume, prove the backup, ask the gate, write, prove the write.

    Every protected object gets its own call, its own backup and its own decision. That is deliberate: a decision recorded for the kernel must
    never authorise the configuration, and a backup that is not a byte copy of the object being replaced is not a recovery file.

    `writer` exists for tests: a writer that corrupts the destination must be caught by the post-write hash and rolled back.
    """
    import shutil

    destination = Path(destination)
    source = Path(source)
    present = destination.exists() if exists is None else exists

    if not source.is_file():
        return WriteResult(False, f"refused: the source {source} does not exist", destination)

    if not apply:
        decision = authorise(destination, replace=present, exists=present,
                             backup=(backup_dir or Path(".")) if present else None,
                             reason=reason, verify=verify) if not present else Decision(
            True, f"dry run: would back {destination} up to {backup_dir} and write {source.name}", None)
        return WriteResult(decision.allowed, decision.message, destination)

    if present and backup_dir is None:
        return WriteResult(False, f"refused: replacing {destination} needs --backup-dir outside the volume", destination)

    backup = None
    previous_sha = None
    if present:
        previous_sha = digest(destination)
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"{destination.name}.{previous_sha[:12]}.before"
        try:
            shutil.copy2(destination, backup)
        except OSError as error:
            return WriteResult(False, f"refused: could not copy {destination} to {backup}: {error}", destination)
        if digest(backup) != previous_sha:
            return WriteResult(False, f"refused: the backup {backup} does not hash to {destination}", destination)

    decision = authorise(destination, replace=present, exists=present, backup=backup,
                         backup_matches=destination if present else None, reason=reason, verify=verify)
    if not decision.allowed:
        return WriteResult(False, decision.message, destination, backup=backup, previous_sha=previous_sha)

    wanted = digest(source)
    write = writer or shutil.copy2
    try:
        write(source, destination)
    except OSError as error:
        return WriteResult(False, f"FAILED: writing {destination} raised {error}", destination, backup=backup,
                           previous_sha=previous_sha)
    written = digest(destination)
    if written != wanted:
        # the write did not land as intended: put the previous object back rather than leave a half-replaced protected file
        restored = False
        if backup is not None and backup.is_file():
            try:
                shutil.copy2(backup, destination)
                restored = digest(destination) == previous_sha
            except OSError:
                restored = False
        return WriteResult(False, f"FAILED: {destination} hashed {written[:16]} after the write, wanted {wanted[:16]}"
                                  + ("; previous object restored" if restored else "; RESTORE FAILED"),
                           destination, backup=backup, written_sha=written, previous_sha=previous_sha, restored=restored)

    return WriteResult(True, f"allowed: wrote {destination} sha256 {written} (backup {backup})", destination,
                       backup=backup, written_sha=written, previous_sha=previous_sha)


def inventory_of(root: Path) -> dict:
    return GUARD.inventory(root)


def main(argv: list[str] | None = None) -> int:
    """Command line so a shell script can ask the same question."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", type=Path)
    parser.add_argument("--replace-protected", action="store_true")
    parser.add_argument("--delete-protected", action="store_true")
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--reason")
    parser.add_argument("--verify")
    args = parser.parse_args(argv)

    decision = authorise(args.path, replace=args.replace_protected, delete=args.delete_protected,
                         backup=args.backup, reason=args.reason, verify=args.verify)
    stream = sys.stdout if decision.allowed else sys.stderr
    print(decision.message, file=stream)
    return 0 if decision.allowed else 1


if __name__ == "__main__":
    sys.exit(main())
