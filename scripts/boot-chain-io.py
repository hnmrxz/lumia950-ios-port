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

Four properties make `write_protected` more than a copy with a hash, and each of them exists because its absence was a hole:

  * the backup is proved to be outside the target volume -- by the volume root the target lives on, or by both volume identities. A
    backup beside the object it protects dies with the volume, and a hash that matches proves only that two files agree;
  * the backup file is content-addressed and never overwritten: a hash-named backup that already exists is verified, not replaced, so
    re-running a deployment cannot destroy the recovery material of the first run;
  * the write is verified, and a write that does not land is rolled back from that backup and re-hashed. A target that did not exist
    before is removed instead, because an unverified object left at a protected path is worse than no object at all;
  * the authorisation is bound to the object -- its bytes and its volume -- not to its path. A decision taken for one kernel cannot
    authorise a different kernel that appears at the same name while the decision is in flight, and one writer per target at a time.

    from boot_chain_io import Decision, authorise, write_protected
    decision = authorise(destination, replace=True, backup=args.backup, reason=args.reason, verify=args.verify)
    if not decision.allowed: fail(decision.message)
    result = write_protected(destination, source, backup_dir=..., volume_root=volume, reason=..., verify=...)
    if not result.allowed: fail(result.message)
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import contextlib
import hashlib
import threading
import time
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

    __slots__ = ("allowed", "message", "protected", "object_sha")

    def __init__(self, allowed: bool, message: str, protected: str | None = None, object_sha: str | None = None) -> None:
        self.allowed = allowed
        self.message = message
        self.protected = protected
        # the bytes this decision covers, so it cannot be replayed against a different object at the same path
        self.object_sha = object_sha

    def __repr__(self) -> str:
        return f"Decision(allowed={self.allowed!r}, protected={self.protected!r})"


def digest(path: Path) -> str:
    import hashlib
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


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


# -------------------------------------------------------------------------------------------------------------------------------
# concurrency: one mutex per protected object
# -------------------------------------------------------------------------------------------------------------------------------

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def target_key(destination: Path) -> str:
    """The key two writers of "the same object" share: the real path, case-folded on a case-insensitive filesystem."""
    return os.path.normcase(os.path.realpath(str(Path(destination))))


_FILE_LOCKS: dict[str, object] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def lock_file(destination: Path) -> Path:
    """A lock file in the host's temporary directory, keyed by the resolved target path.

    Never inside a volume: the phone would then carry a lock object that nobody backed up. Two processes that name the same object through
    different links still contend on one file because the key is the real path.
    """
    import tempfile

    key = hashlib.sha256(target_key(destination).encode("utf-8")).hexdigest()[:32]
    directory = Path(tempfile.gettempdir()) / "dsh-protected-locks"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{key}.lock"


@contextlib.contextmanager
def cross_process_lock(destination: Path):
    """Hold an exclusive host-side lock for one object across processes."""
    path = lock_file(destination)
    handle = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield path
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def target_lock(destination: Path) -> threading.Lock:
    """The mutex for one protected object.

    Process-local on purpose: the deployment scripts are one process per run, and a lock file inside a FAT volume would be another
    unprotected object to keep. What it has to prevent is two threads of one process deciding about one object at the same time --
    a rehearsal that fans out over payload files, or a caller that re-enters through another function.
    """
    key = target_key(destination)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


# -------------------------------------------------------------------------------------------------------------------------------
# volume identity: the backup must be provably outside the volume being written
# -------------------------------------------------------------------------------------------------------------------------------

def real(path: Path) -> Path:
    """The path with every symlink and junction resolved, so `inside` cannot be dodged by a link."""
    return Path(os.path.realpath(str(Path(path))))


def volume_identity_of(path: Path) -> str | None:
    """The identity of the volume a path lives on, asked from the operating system.

    Callers used to pass two strings and the gate trusted that they differed. This asks instead: `st_dev` on POSIX, and the volume GUID on
    Windows when it can be read. None means "could not ask", and the caller then refuses rather than believing a claim.
    """
    target = real(path)
    try:
        device = os.stat(str(target)).st_dev
    except OSError:
        return None
    guid = None
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            mount = ctypes.create_unicode_buffer(261)
            if kernel32.GetVolumePathNameW(str(target), mount, 261):
                name = ctypes.create_unicode_buffer(261)
                if kernel32.GetVolumeNameForVolumeMountPointW(mount.value, name, 261):
                    guid = name.value.strip("\\")
        except Exception:            # noqa: BLE001 - the device number is still a proof
            guid = None
    return f"{guid or ''}|{device}"


def _identity(value) -> str:
    return str(value or "").strip().strip("{}").casefold()


def prove_backup_is_external(destination: Path, backup_dir: Path, *, volume_root: Path | None = None,
                             volume_identity: str | None = None, backup_identity: str | None = None) -> tuple[bool, str]:
    """Decide whether `backup_dir` is provably not on the volume that holds `destination`.

    Two proofs are accepted and either one is enough, because the callers differ: a deployment script knows the mount root it was
    given (`--mainos H:`), while a host that reads volume GUIDs knows identities. Both are resolved through real paths, so a
    symlink or a junction that points back into the volume is caught rather than believed; when neither proof is available the
    answer is a refusal, because "probably outside" is not a recovery file.
    """
    origin = real(destination)
    backup = real(backup_dir)
    proofs: list[str] = []

    if volume_root is not None:
        root = real(volume_root)
        if not (origin == root or root in origin.parents):
            return False, (f"refused: {destination} is not on the volume {volume_root} (it resolves to {origin}); the backup "
                           f"cannot be proved outside a volume the target is not on")
        if not root.is_dir():
            return False, (f"refused: the volume root {volume_root} is not a directory, so the backup cannot be proved outside "
                           f"the volume {destination} is on")
        if backup == root or root in backup.parents:
            return False, (f"refused: the backup directory {backup_dir} resolves to {backup}, inside the target volume {root}; "
                           f"a backup there is lost with the volume it exists to restore")
        proofs.append(f"backup {backup} is outside the volume {root}")

    if volume_identity is not None or backup_identity is not None:
        claimed = (_identity(volume_identity), _identity(backup_identity))
        actual_destination = _identity(volume_identity_of(destination))
        actual_backup = _identity(volume_identity_of(backup_dir))
        if not all(claimed):
            return False, (f"refused: a volume identity proves nothing on its own; pass both the target's ({volume_identity}) and "
                           f"the backup's ({backup_identity})")
        if not actual_destination or not actual_backup:
            return False, "refused: the system cannot report a volume identity for both paths, so the backup is not proved external"
        if claimed != (actual_destination, actual_backup):
            return False, (f"refused: the claimed identities ({volume_identity} vs {backup_identity}) are not what the system reports "
                           f"({actual_destination} vs {actual_backup}); a claim is not a proof")
        if actual_destination == actual_backup:
            return False, (f"refused: the backup {backup_dir} reports the same volume as {destination} ({actual_destination}); a "
                           f"recovery file has to survive that volume")
        proofs.append(f"distinct volume identities ({actual_destination} vs {actual_backup})")

    if not proofs:
        return False, (f"refused: cannot prove that the backup for {destination} is outside its volume; pass the volume root "
                       f"(--volume) or both volume identities, or nothing proves the recovery file survives the write")
    return True, "; ".join(proofs)


def authorise(destination: Path, *, replace: bool = False, delete: bool = False,
              backup: Path | None = None, backup_matches: Path | None = None,
              reason: str | None = None, verify: str | None = None,
              exists: bool | None = None, expect_sha: str | None = None) -> Decision:
    """Decide whether this write/delete may proceed.

    `exists` lets a caller say what the *volume* holds rather than what the local filesystem does, which matters when the destination
    path is the phone's but only reachable through a mount that may lag.

    `backup_matches` closes a hole the file-existence check could not: a backup that exists but holds something other than the object being
    replaced is not a recovery file. When it is given, the backup and that file must hash the same.

    `expect_sha` binds the decision to the object rather than to its name: the caller says which bytes it is asking about, and an
    object that has changed since is refused instead of being authorised by a decision taken for something else.
    """
    protected = protected_object(destination)
    if protected is None:
        return Decision(True, f"allowed: {destination} is not a protected boot-chain object")

    present = destination.exists() if exists is None else exists
    if not present:
        if expect_sha is not None:
            return Decision(False, f"refused: {destination} is protected ({protected}) and the object this decision is for "
                                   f"({str(expect_sha)[:16]}...) is not there any more", protected)
        if not delete:
            return Decision(True, f"allowed: {destination} is protected ({protected}) and does not exist yet", protected)

    object_sha = None
    if present:
        object_sha = digest(destination) if destination.is_file() else None
        if expect_sha is not None and object_sha != expect_sha:
            return Decision(False, f"refused: {destination} is protected ({protected}) and now holds "
                                   f"{str(object_sha)[:16]}..., not the {str(expect_sha)[:16]}... this decision is for; the "
                                   f"authorisation covers an object, not a path", protected)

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
    if object_sha is not None:
        detail += f"; object sha256 {object_sha}"
    return Decision(True, f"allowed: {verb} {destination} ({protected}); {detail}; reason={reason!r}; verify={verify!r}",
                    protected, object_sha)


class WriteResult:
    """What one protected write did, so a caller can print it and a test can assert it."""

    __slots__ = ("allowed", "message", "destination", "backup", "written_sha", "previous_sha", "restored", "restore_error",
                 "proof", "backup_reused")

    def __init__(self, allowed, message, destination, backup=None, written_sha=None, previous_sha=None, restored=False,
                 restore_error=None, proof=None, backup_reused=False):
        self.allowed = allowed
        self.message = message
        self.destination = destination
        self.backup = backup
        self.written_sha = written_sha
        self.previous_sha = previous_sha
        self.restored = restored
        self.restore_error = restore_error
        self.proof = proof
        self.backup_reused = backup_reused

    def __repr__(self):
        return (f"WriteResult(allowed={self.allowed!r}, destination={self.destination!r}, backup={self.backup!r}, "
                f"written={self.written_sha!r}, restored={self.restored!r})")


def _rollback(destination: Path, backup: Path | None, previous_sha: str | None, present: bool) -> tuple[bool, str]:
    """Put the previous object back -- or remove the partial object this call created -- and prove the result.

    Both halves matter. A restore that quietly writes the wrong bytes is worse than a reported failure, and a created object that
    stays behind after a failed write is an unverified protected file that looks like a deployment.
    """
    if present:
        if backup is None or not Path(backup).is_file():
            return False, f"there is no verified backup to restore from ({backup})"
        try:
            shutil.copy2(backup, destination)
        except Exception as error:      # noqa: BLE001 - the reason is the report
            return False, f"copying {backup} back to {destination} raised {type(error).__name__}: {error}"
        if not destination.is_file():
            return False, f"{destination} is not a file after the restore"
        actual = digest(destination)
        if actual != previous_sha:
            return False, f"{destination} hashes {actual[:16]}... after the restore, not {str(previous_sha)[:16]}..."
        return True, f"{destination} restored from {backup} sha256 {previous_sha}"
    try:
        destination.unlink(missing_ok=True)
    except Exception as error:          # noqa: BLE001 - the reason is the report
        return False, f"removing the partial {destination} raised {type(error).__name__}: {error}"
    if destination.exists():
        return False, f"{destination} still exists after the removal"
    return True, f"the partial {destination} was removed; nothing unverified is left"


def _failed(reason: str, destination: Path, backup: Path | None, previous_sha: str | None, written_sha: str | None,
            present: bool, rollback: tuple[bool, str]) -> WriteResult:
    """The report for a write that did not land, with the restore outcome spelled out."""
    restored, detail = rollback
    if restored:
        message = f"FAILED: {reason}; {detail}"
        return WriteResult(False, message, destination, backup=backup, written_sha=written_sha,
                           previous_sha=previous_sha, restored=True)
    where = f"backup={backup}; target={destination}"
    if previous_sha is not None:
        where += f"; previous sha256 {previous_sha}"
    message = (f"FAILED: {reason}; RESTORE FAILED: {detail}; {where}; the volume is holding an object this run did not verify")
    return WriteResult(False, message, destination, backup=backup, written_sha=written_sha, previous_sha=previous_sha,
                       restored=False, restore_error=detail)


def write_protected(destination: Path, source: Path, *, backup_dir: Path | None, reason: str | None,
                    verify: str | None, apply: bool = True, exists: bool | None = None,
                    writer=None, volume_root: Path | None = None, volume_identity: str | None = None,
                    backup_identity: str | None = None) -> WriteResult:
    """Replace one protected object: back it up outside the volume, prove the backup, ask the gate, write, prove the write.

    Every protected object gets its own call, its own backup and its own decision. That is deliberate: a decision recorded for the kernel must
    never authorise the configuration, and a backup that is not a byte copy of the object being replaced is not a recovery file.

    `volume_root` (the mounted volume the destination lives on) or the pair `volume_identity`/`backup_identity` is required to prove the
    backup survives the write; without one of them a replacement is refused.

    `writer` exists for tests: a writer that raises, or that writes fewer bytes than it was given, must be caught and rolled back.
    """
    destination = Path(destination)
    source = Path(source)

    if not source.is_file():
        return WriteResult(False, f"refused: the source {source} does not exist", destination)

    on_disk = destination.exists()
    present = on_disk if exists is None else bool(exists)
    if present != on_disk:
        return WriteResult(False, f"refused: cannot confirm the state of {destination}: the request says "
                                  f"{'present' if present else 'absent'} and the filesystem says "
                                  f"{'present' if on_disk else 'absent'}; nothing was written", destination)

    if not apply:
        missing = []
        if present and backup_dir is None:
            missing.append("--backup-dir outside the volume")
        if not reason:
            missing.append("--reason")
        if not verify:
            missing.append("--verify")
        if missing:
            return WriteResult(False, f"refused: the dry run of {destination} is an incomplete request: " + "; ".join(missing),
                               destination)
        proof = "a new object has nothing to lose, so no backup is needed"
        if present:
            ok, proof = prove_backup_is_external(destination, backup_dir, volume_root=volume_root,
                                                 volume_identity=volume_identity, backup_identity=backup_identity)
            if not ok:
                return WriteResult(False, proof, destination)
        return WriteResult(True, f"dry run: would back {destination} up to {backup_dir}, prove the copy, ask the gate for this "
                                 f"object, write {source.name} and verify the hash; {proof}", destination, proof=proof)

    if present and backup_dir is None:
        return WriteResult(False, f"refused: replacing {destination} needs --backup-dir outside the volume", destination)

    with cross_process_lock(destination):
        return _write_protected_locked(destination, source, backup_dir=backup_dir, reason=reason, verify=verify,
                                       present=present, volume_root=volume_root, volume_identity=volume_identity,
                                       backup_identity=backup_identity, writer=writer, apply=apply)


def _write_protected_locked(destination: Path, source: Path, *, backup_dir, reason, verify, present, volume_root,
                            volume_identity, backup_identity, writer, apply) -> WriteResult:

    proof = "a new object has nothing to lose, so no backup is needed"
    if present:
        ok, proof = prove_backup_is_external(destination, backup_dir, volume_root=volume_root,
                                            volume_identity=volume_identity, backup_identity=backup_identity)
        if not ok:
            return WriteResult(False, proof, destination)

    with target_lock(destination):
        # Re-read the object under the lock. A decision taken before another writer touched it is not a decision about this object.
        if destination.exists() != present:
            return WriteResult(False, f"refused: the state of {destination} changed while the request was being prepared "
                                      f"(it is now {'present' if destination.exists() else 'absent'}); nothing was written",
                               destination, proof=proof)
        if present:
            # ...and re-prove the volume while the lock is held: a mount can move between the first proof and this write, and the
            # proof is about where the bytes are going, not about what the caller believed earlier.
            again, why = prove_backup_is_external(destination, backup_dir, volume_root=volume_root,
                                                  volume_identity=volume_identity, backup_identity=backup_identity)
            if not again:
                return WriteResult(False, why, destination, proof=proof)
            proof = why

        backup = None
        previous_sha = None
        backup_reused = False
        if present:
            if not destination.is_file():
                return WriteResult(False, f"refused: {destination} is not a regular file; it cannot be backed up or written",
                                   destination)
            previous_sha = digest(destination)
            backup_dir = Path(backup_dir)
            try:
                backup_dir.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                return WriteResult(False, f"refused: could not create the backup directory {backup_dir}: {error}", destination)
            backup = backup_dir / f"{destination.name}.{previous_sha[:12]}.before"
            if backup.exists():
                # Recovery material is content-addressed. If the name already exists, it either is this object (reuse it) or it is
                # something else wearing the same hash (refuse, because overwriting it would destroy a recovery file).
                kept = digest(backup)
                if kept != previous_sha:
                    return WriteResult(False, f"refused: the backup {backup} already exists and hashes {kept[:16]}..., not the "
                                              f"{previous_sha[:16]}... its name claims; refusing to overwrite recovery material",
                                       destination, backup=backup, previous_sha=previous_sha, proof=proof)
                backup_reused = True
            else:
                try:
                    shutil.copy2(destination, backup)
                except OSError as error:
                    return WriteResult(False, f"refused: could not copy {destination} to {backup}: {error}", destination,
                                       previous_sha=previous_sha, proof=proof)
                if digest(backup) != previous_sha:
                    return WriteResult(False, f"refused: the backup {backup} does not hash to {destination}", destination,
                                       backup=backup, previous_sha=previous_sha, proof=proof)

        decision = authorise(destination, replace=present, exists=present, backup=backup,
                             backup_matches=destination if present else None, reason=reason, verify=verify,
                             expect_sha=previous_sha)
        if not decision.allowed:
            return WriteResult(False, decision.message, destination, backup=backup, previous_sha=previous_sha, proof=proof)

        # The last check before the write: the object must still be the one the decision covers. A file that changed between the
        # decision and the write would be replaced under an authorisation granted for different bytes.
        if present:
            try:
                now = digest(destination)
            except OSError as error:
                return WriteResult(False, f"refused: {destination} could not be re-read after the decision ({error}); nothing "
                                          f"was written", destination, backup=backup, previous_sha=previous_sha, proof=proof)
            if now != previous_sha or now != decision.object_sha:
                return WriteResult(False, f"refused: {destination} changed after the decision was made ({now[:16]}..., the "
                                          f"decision covers {str(decision.object_sha)[:16]}...); nothing was written",
                                   destination, backup=backup, previous_sha=previous_sha, proof=proof)

        wanted = digest(source)
        write = writer or shutil.copy2
        try:
            write(source, destination)
        except Exception as error:       # noqa: BLE001 - every failure has to roll back
            return _failed(f"writing {destination} raised {type(error).__name__}: {error}", destination, backup,
                           previous_sha, None, present, _rollback(destination, backup, previous_sha, present))
        except BaseException as interrupted:
            # A KeyboardInterrupt or a SystemExit leaves the same half-written object behind. Restore it, and if the restore itself fails say
            # so loudly: the control flow is leaving, so a quiet rollback failure would be the last word and it would be wrong.
            rollback = _rollback(destination, backup, previous_sha, present)
            restored, detail = rollback
            if not restored:
                failure = _failed(f"interrupted while writing {destination} ({type(interrupted).__name__}: {interrupted})",
                                  destination, backup, previous_sha, None, present, rollback)
                raise RuntimeError(failure.message) from interrupted
            raise

        written = digest(destination) if destination.is_file() else None
        if written != wanted:
            return _failed(f"{destination} hashed {str(written)[:16]}... after the write, wanted {wanted[:16]}...", destination,
                           backup, previous_sha, written, present, _rollback(destination, backup, previous_sha, present))

        return WriteResult(True, f"allowed: wrote {destination} sha256 {written} (backup {backup}); {proof}", destination,
                           backup=backup, written_sha=written, previous_sha=previous_sha, proof=proof,
                           backup_reused=backup_reused)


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
    parser.add_argument("--expect-sha256", default=None,
                        help="the object this decision is for; a different object at that path is refused")
    args = parser.parse_args(argv)

    decision = authorise(args.path, replace=args.replace_protected, delete=args.delete_protected,
                         backup=args.backup, reason=args.reason, verify=args.verify, expect_sha=args.expect_sha256)
    stream = sys.stdout if decision.allowed else sys.stderr
    print(decision.message, file=stream)
    return 0 if decision.allowed else 1


if __name__ == "__main__":
    sys.exit(main())
