#!/usr/bin/env python3
"""P0-B/C/D tests: one protected object, one external backup, one decision bound to that object -- and a rollback when the write
does not land.

Every case runs against temporary volumes; nothing here touches a real one. The suites are separated by the question they answer:

  * B -- what happens when the write fails: an exception, a partial write, a restore that itself fails, a restore that lands the wrong
    bytes, and a create that must not leave an unverified object behind;
  * C -- how the backup is proved to be outside the volume: two mounts, a symlink into the volume, a destination on another volume,
    and no proof at all;
  * D -- how the decision is bound to the object: a hash-named backup is verified rather than overwritten, a changed object is refused,
    a decision for one object cannot authorise another, and two writers cannot interleave on one target.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ProtectedWriterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gate = load("boot_chain_io", "boot-chain-io.py")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.mainos = base / "MainOS"
        self.payloads = self.mainos / "EFI" / "UniXNU" / "Payloads"
        self.payloads.mkdir(parents=True)
        self.kernel = self.payloads / "kernel.macho"
        self.kernel.write_bytes(b"the kernel that is there")
        self.new = base / "artifact" / "kernel.macho"
        self.new.parent.mkdir()
        self.new.write_bytes(b"the new kernel")
        self.backups = base / "backups"

    def write(self, **kwargs):
        arguments = {"backup_dir": self.backups, "reason": "test", "verify": "test", "volume_root": self.mainos}
        arguments.update(kwargs)
        return self.gate.write_protected(self.kernel, self.new, **arguments)

    # -------------------------------------------------------------------------------------------------------------- the happy path
    def test_a_protected_write_backs_up_asks_the_gate_and_verifies(self):
        result = self.write()
        self.assertTrue(result.allowed, result.message)
        self.assertEqual(self.kernel.read_bytes(), b"the new kernel")
        self.assertTrue(result.backup.is_file())
        self.assertEqual(result.backup.read_bytes(), b"the kernel that is there")
        self.assertEqual(result.written_sha, sha(b"the new kernel"))
        self.assertIn("outside the volume", result.proof)

    def test_a_missing_backup_directory_is_refused(self):
        result = self.write(backup_dir=None)
        self.assertFalse(result.allowed)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there", "nothing may be written")

    def test_a_missing_reason_is_refused(self):
        result = self.write(reason=None)
        self.assertFalse(result.allowed)
        self.assertIn("--reason", result.message)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")

    def test_a_missing_verify_is_refused(self):
        result = self.write(verify=None)
        self.assertFalse(result.allowed)
        self.assertIn("--verify", result.message)

    def test_a_new_artifact_passed_as_the_backup_is_refused(self):
        """The gate has to reject a backup that is not a copy of the object being replaced."""
        decision = self.gate.authorise(self.kernel, replace=True, backup=self.new, backup_matches=self.kernel,
                                       reason="test", verify="test")
        self.assertFalse(decision.allowed)
        self.assertIn("not a copy of it", decision.message)

    def test_two_objects_need_two_decisions(self):
        """A decision recorded for the kernel must not carry over to the configuration: the gate is asked per destination."""
        second = self.payloads / "unixnu.toml"
        second.write_bytes(b'[boot]\ndefault = "exit"\n')
        kernel_backup = self.backups / "kernel.before"
        self.backups.mkdir(parents=True)
        kernel_backup.write_bytes(self.kernel.read_bytes())
        first = self.gate.authorise(self.kernel, replace=True, backup=kernel_backup, backup_matches=self.kernel,
                                    reason="kernel", verify="kernel")
        self.assertTrue(first.allowed, first.message)
        # the same backup used for a different object: the gate compares it against that object and refuses
        other = self.gate.authorise(second, replace=True, backup=kernel_backup, backup_matches=second,
                                    reason="kernel", verify="kernel")
        self.assertFalse(other.allowed, "a kernel backup is not a configuration backup")

    def test_a_write_that_does_not_land_is_rolled_back(self):
        def corrupting_writer(source, destination):
            Path(destination).write_bytes(b"half written")

        result = self.write(writer=corrupting_writer)
        self.assertFalse(result.allowed)
        self.assertIn("hashed", result.message)
        self.assertTrue(result.restored, "the previous object must come back")
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")

    def test_a_dry_run_writes_nothing_and_keeps_no_backup(self):
        result = self.write(apply=False)
        self.assertTrue(result.allowed, result.message)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")
        self.assertFalse(self.backups.exists())
        self.assertIn("dry run", result.message)

    def test_each_write_gets_its_own_hash_named_backup(self):
        first = self.write()
        self.assertTrue(first.allowed, first.message)
        self.new.write_bytes(b"a third kernel")
        second = self.write()
        self.assertTrue(second.allowed, second.message)
        names = sorted(path.name for path in self.backups.glob("kernel.macho.*.before"))
        self.assertEqual(len(names), 2, "the first backup must survive the second write")
        self.assertNotEqual(first.backup.name, second.backup.name)

    # ---------------------------------------------------------------------------------- B: the write fails, in each way it can
    def test_a_writer_that_raises_before_writing_restores_the_previous_object(self):
        def raising_writer(source, destination):
            raise OSError(28, "No space left on device")

        result = self.write(writer=raising_writer)
        self.assertFalse(result.allowed)
        self.assertIn("No space left on device", result.message)
        self.assertIn("raised", result.message)
        self.assertTrue(result.restored, "an exception before any byte landed still has to leave the old object")
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")
        self.assertEqual(result.previous_sha, sha(b"the kernel that is there"))

    def test_a_partial_write_that_then_raises_is_restored(self):
        """The case that matters on a FAT volume: some bytes land, then the write fails."""
        def partial_writer(source, destination):
            with open(destination, "wb") as handle:
                handle.write(b"the new")
                handle.flush()
            raise OSError(5, "Input/output error")

        result = self.write(writer=partial_writer)
        self.assertFalse(result.allowed)
        self.assertTrue(result.restored)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")
        self.assertIn(str(result.backup), result.message, "the report names the recovery file it used")

    def test_a_partial_write_without_an_exception_is_restored(self):
        """A short write that returns normally is caught by the hash, not by the exception handler."""
        def short_writer(source, destination):
            Path(destination).write_bytes(Path(source).read_bytes()[:4])

        result = self.write(writer=short_writer)
        self.assertFalse(result.allowed)
        self.assertIn("hashed", result.message)
        self.assertTrue(result.restored)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")

    def test_a_restore_that_raises_reports_restore_failed_with_both_paths(self):
        """The rollback itself can fail; the report then has to say so, and say where the recovery file is."""
        def corrupting_writer(source, destination):
            Path(destination).write_bytes(b"half written")

        real_copy2 = shutil.copy2

        def failing_restore(source, destination, *args, **kwargs):
            if Path(destination) == self.kernel:
                raise OSError(13, "Permission denied")
            return real_copy2(source, destination, *args, **kwargs)

        with mock.patch.object(self.gate.shutil, "copy2", failing_restore):
            result = self.write(writer=corrupting_writer)

        self.assertFalse(result.allowed)
        self.assertFalse(result.restored)
        self.assertIn("RESTORE FAILED", result.message)
        self.assertIn("Permission denied", result.message, "the error that stopped the restore")
        self.assertIn(str(result.backup), result.message, "the backup path")
        self.assertIn(str(self.kernel), result.message, "the target path")
        self.assertIsNotNone(result.restore_error)
        self.assertEqual(self.kernel.read_bytes(), b"half written",
                         "the report must not pretend the object is back when it is not")

    def test_a_restore_that_lands_the_wrong_bytes_reports_restore_failed(self):
        def corrupting_writer(source, destination):
            Path(destination).write_bytes(b"half written")

        real_copy2 = shutil.copy2

        def wrong_bytes(source, destination, *args, **kwargs):
            if Path(destination) == self.kernel:
                Path(destination).write_bytes(b"not the backup's bytes")
                return destination
            return real_copy2(source, destination, *args, **kwargs)

        with mock.patch.object(self.gate.shutil, "copy2", wrong_bytes):
            result = self.write(writer=corrupting_writer)

        self.assertFalse(result.allowed)
        self.assertFalse(result.restored)
        self.assertIn("RESTORE FAILED", result.message)
        self.assertIn("after the restore", result.message, "the hash check after the rollback is what failed")
        self.assertIn(str(result.backup), result.message)

    def test_a_failed_create_leaves_nothing_behind(self):
        """A target that did not exist: a failed write must not leave an unverified protected object in its place."""
        fresh = self.payloads / "kernel.macho.adt"
        self.assertFalse(fresh.exists())

        def raising_writer(source, destination):
            Path(destination).write_bytes(b"a fragment")
            raise OSError(5, "Input/output error")

        result = self.gate.write_protected(fresh, self.new, backup_dir=self.backups, reason="test", verify="test",
                                           volume_root=self.mainos, writer=raising_writer)
        self.assertFalse(result.allowed)
        self.assertTrue(result.restored, "removing the fragment is the rollback for a create")
        self.assertFalse(fresh.exists(), "nothing may be left at a protected path this run did not verify")
        self.assertIn("nothing unverified is left", result.message)
        self.assertIsNone(result.backup, "a create has nothing to back up")

    def test_a_create_whose_fragment_cannot_be_removed_reports_restore_failed(self):
        """The entry point only ever writes files, so a directory at the target is a stand-in for an undeletable fragment."""
        fresh = self.payloads / "kernel.macho.trustcache"
        self.assertFalse(fresh.exists())

        def directory_writer(source, destination):
            Path(destination).mkdir()
            raise OSError(5, "Input/output error")

        result = self.gate.write_protected(fresh, self.new, backup_dir=self.backups, reason="test", verify="test",
                                           volume_root=self.mainos, writer=directory_writer)
        self.assertFalse(result.allowed)
        self.assertFalse(result.restored)
        self.assertIn("RESTORE FAILED", result.message)
        self.assertIn(str(fresh), result.message)
        self.assertTrue(fresh.exists(), "the report has to be about the object that really is there")
        fresh.rmdir()

    # ------------------------------------------------------------------------- C: the backup has to be provably outside the volume
    def test_a_backup_inside_the_mainos_volume_is_refused(self):
        result = self.write(backup_dir=self.payloads / "backups")
        self.assertFalse(result.allowed)
        self.assertIn("inside the target volume", result.message)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")
        self.assertFalse((self.payloads / "backups").exists(), "nothing may be created inside the volume either")

    def test_a_backup_inside_the_efiesp_volume_is_refused(self):
        efiesp = Path(self.temporary.name) / "EFIESP"
        (efiesp / "EFI" / "BOOT").mkdir(parents=True)
        loader = efiesp / "EFI" / "BOOT" / "BOOTAA64.EFI"
        loader.write_bytes(b"the loader that is there")
        result = self.gate.write_protected(loader, self.new, backup_dir=efiesp / "EFI" / "backups",
                                           reason="test", verify="test", volume_root=efiesp)
        self.assertFalse(result.allowed)
        self.assertIn("inside the target volume", result.message)
        self.assertEqual(loader.read_bytes(), b"the loader that is there")

    def test_a_backup_reached_through_a_symlink_into_the_volume_is_refused(self):
        """A link is not a different volume, and resolving it is the only way to know."""
        outside = Path(self.temporary.name) / "elsewhere"
        outside.mkdir()
        link = outside / "backups"
        if not self._link(link, self.mainos):
            self.skipTest("this host cannot create a directory symlink or junction")
        result = self.write(backup_dir=link)
        self.assertFalse(result.allowed)
        self.assertIn("inside the target volume", result.message)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")

    def test_a_destination_that_is_not_on_the_given_volume_is_refused(self):
        result = self.write(volume_root=Path(self.temporary.name) / "EFIESP")
        self.assertFalse(result.allowed)
        self.assertIn("is not on the volume", result.message)

    def test_a_replacement_with_no_way_to_prove_the_backup_is_external_is_refused(self):
        result = self.write(volume_root=None)
        self.assertFalse(result.allowed)
        self.assertIn("cannot prove", result.message)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")

    def test_volume_identities_must_be_what_the_system_reports(self):
        """P0-4: two caller strings are not a proof. The identity mode has to match what the OS says for both paths."""
        self.backups.mkdir(parents=True, exist_ok=True)
        destination_identity = self.gate.volume_identity_of(self.kernel)
        backup_identity = self.gate.volume_identity_of(self.backups)
        self.assertIsNotNone(destination_identity)
        self.assertIsNotNone(backup_identity)
        if destination_identity == backup_identity:
            # one filesystem holds both temp paths: the identity mode must refuse, because it is the same volume
            same = self.write(volume_root=None, volume_identity=destination_identity, backup_identity=backup_identity)
            self.assertFalse(same.allowed)
            self.assertIn("same volume", same.message)
        forged = self.write(volume_root=None, volume_identity="volume-A", backup_identity="volume-B")
        self.assertFalse(forged.allowed, "a claimed pair of strings is not evidence")
        self.assertIn("not what the system reports", forged.message)

    def test_the_volume_is_proved_again_before_the_write(self):
        """A mount can move between the first proof and the write, so the proof is repeated while the lock is held."""
        real = self.gate.prove_backup_is_external
        calls = []

        def moving_volume(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                return real(*args, **kwargs)
            return False, "refused: the backup directory is now inside the target volume"

        with mock.patch.object(self.gate, "prove_backup_is_external", moving_volume):
            result = self.write()
        self.assertFalse(result.allowed)
        self.assertIn("now inside the target volume", result.message)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")
        self.assertEqual(len(calls), 2, "the proof has to be made twice: once to plan, once to write")

    def test_half_identities_are_refused(self):
        half = self.write(volume_root=None, volume_identity="volume-A")
        self.assertFalse(half.allowed)
        self.assertIn("pass both", half.message)

    def _link(self, link: Path, target: Path) -> bool:
        try:
            link.symlink_to(target, target_is_directory=True)
            return True
        except (OSError, NotImplementedError):
            pass
        if os.name == "nt":
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                    capture_output=True, text=True, errors="replace")
            return result.returncode == 0
        return False

    # --------------------------------------------------------------------- D: the decision is bound to the object, one at a time
    def test_an_existing_hash_named_backup_is_verified_and_reused(self):
        """Re-running a deployment must not overwrite the recovery file the first run left."""
        first = self.write()
        self.assertTrue(first.allowed, first.message)
        self.assertFalse(first.backup_reused)
        kept = first.backup.read_bytes()
        self.new.write_bytes(b"a third kernel")
        # put the object back the way it was, so the same hash-named backup is the right one again
        self.kernel.write_bytes(b"the kernel that is there")
        second = self.write()
        self.assertTrue(second.allowed, second.message)
        self.assertTrue(second.backup_reused, "the existing backup has to be reused, not replaced")
        self.assertEqual(second.backup, first.backup)
        self.assertEqual(second.backup.read_bytes(), kept)
        self.assertEqual(len(list(self.backups.glob("kernel.macho.*.before"))), 1)

    def test_an_existing_hash_named_backup_with_other_content_is_refused(self):
        """A file whose name claims a hash it does not have is not recovery material."""
        self.backups.mkdir()
        wrong = self.backups / f"kernel.macho.{sha(b'the kernel that is there')[:12]}.before"
        wrong.write_bytes(b"something else entirely")
        result = self.write()
        self.assertFalse(result.allowed)
        self.assertIn("refusing to overwrite recovery material", result.message)
        self.assertEqual(wrong.read_bytes(), b"something else entirely", "the file is left exactly as it was")
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there")

    def test_a_decision_is_bound_to_the_object_not_to_the_path(self):
        before = sha(self.kernel.read_bytes())
        self.kernel.write_bytes(b"someone replaced the kernel")
        decision = self.gate.authorise(self.kernel, replace=True, backup=self.new, backup_matches=self.kernel,
                                       reason="test", verify="test", expect_sha=before)
        self.assertFalse(decision.allowed)
        self.assertIn("covers an object, not a path", decision.message)

    def test_a_decision_for_an_object_that_is_gone_is_refused(self):
        decision = self.gate.authorise(self.payloads / "absent.macho", replace=True, backup=self.new,
                                       reason="test", verify="test", expect_sha=sha(b"gone"))
        self.assertFalse(decision.allowed)
        self.assertIn("is not there any more", decision.message)

    def test_an_object_that_changes_after_the_decision_is_refused(self):
        """The last check before the write: the bytes must still be the ones the decision covers."""
        real_authorise = self.gate.authorise

        def authorise_then_swap(*args, **kwargs):
            decision = real_authorise(*args, **kwargs)
            Path(args[0]).write_bytes(b"swapped while the decision was being made")
            return decision

        with mock.patch.object(self.gate, "authorise", authorise_then_swap):
            result = self.write()
        self.assertFalse(result.allowed)
        self.assertIn("changed after the decision was made", result.message)
        self.assertEqual(self.kernel.read_bytes(), b"swapped while the decision was being made",
                         "nothing was written over the object this run did not decide about")

    def test_an_unconfirmable_state_is_refused(self):
        self.kernel.unlink()
        contradictory = self.gate.write_protected(self.kernel, self.new, backup_dir=self.backups, reason="test",
                                                  verify="test", volume_root=self.mainos, exists=True)
        self.assertFalse(contradictory.allowed)
        self.assertIn("cannot confirm the state", contradictory.message)
        self.assertFalse(self.kernel.exists(), "and it must not create the object it was told already existed")

    def test_two_writers_on_one_target_do_not_interleave(self):
        """One mutex per target: the second write starts only after the first one has finished and released."""
        events = []
        lock = threading.Lock()
        barrier = threading.Barrier(2)

        def writer(name):
            def write(source, destination):
                with lock:
                    events.append(f"enter {name}")
                time.sleep(0.05)
                shutil.copy2(source, destination)
                with lock:
                    events.append(f"leave {name}")
            return write

        results = {}

        def run(name):
            barrier.wait()
            results[name] = self.write(writer=writer(name))

        threads = [threading.Thread(target=run, args=(name,)) for name in ("first", "second")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(len(results), 2, "both writes must finish")
        self.assertTrue(all(result.allowed for result in results.values()),
                        {name: result.message for name, result in results.items()})
        self.assertEqual(events[1], events[0].replace("enter", "leave"),
                         f"the two writes interleaved: {events}")
        self.assertEqual(len(list(self.backups.glob("kernel.macho.*.before"))), 2,
                         "each write keeps the object it replaced")

    # ------------------------------------------------------------------------------------------------ the repository-wide audit
    def test_a_target_that_is_not_a_regular_file_is_refused(self):
        self.kernel.unlink()
        self.kernel.mkdir()
        result = self.write()
        self.assertFalse(result.allowed)
        self.assertIn("not a regular file", result.message)
        self.assertTrue(self.kernel.is_dir(), "the object is left exactly as it was found")
        self.kernel.rmdir()

    def test_the_repository_audit_catches_an_ungated_writer(self):
        """A script that writes a protected path without the gate must be reported, and the audit must pass the tree as it stands."""
        audit = load("check_protected_writers", "check-protected-writers.py")
        self.assertEqual(audit.main([]), 0, "the tree must be clean before the synthetic case")
        synthetic = ROOT / "scripts" / "zz-synthetic-ungated-writer.py"
        synthetic.write_text(
            "from pathlib import Path\n"
            "Path('EFI/UniXNU/Payloads/kernel.macho').write_bytes(b'x')\n",
            encoding="utf-8")
        try:
            self.assertEqual(audit.main([]), 1, "an ungated writer must fail the audit")
        finally:
            synthetic.unlink()
        self.assertEqual(audit.main([]), 0, "and the tree must pass again once it is gone")

    def test_the_repository_audit_reads_shell_and_rename_writers(self):
        """Beyond scripts/*.py: a shell copy and a rename-based replacement are writes too."""
        audit = load("check_protected_writers_shell", "check-protected-writers.py")
        for name, body in (("zz-synthetic-shell-writer.sh", "cp new.efi \"$1/EFI/UniXNU/UniXNU.efi\"\n"),
                           ("zz-synthetic-rename-writer.py",
                            "import os\nos.replace('a', 'EFI/BOOT/BOOTAA64.EFI')\n")):
            synthetic = ROOT / "scripts" / name
            synthetic.write_text(body, encoding="utf-8")
            try:
                self.assertEqual(audit.main([]), 1, f"{name} writes a protected path and must fail the audit")
            finally:
                synthetic.unlink()
        self.assertEqual(audit.main([]), 0)


    def _run_audit_with(self, name: str, body: str) -> int:
        """Drop one synthetic file into scripts/ and audit the tree; the file is always removed."""
        audit = load("check_protected_writers", "check-protected-writers.py")
        synthetic = ROOT / "scripts" / name
        synthetic.write_text(body, encoding="utf-8")
        try:
            return audit.main([])
        finally:
            synthetic.unlink()

    def test_authorise_alone_does_not_make_a_direct_write_acceptable(self):
        """P0-2: a file that calls authorise() and then copies a protected object itself must fail."""
        code = self._run_audit_with(
            "zz-synthetic-authorise-then-copy.py",
            "import shutil\n"
            "from pathlib import Path\n"
            "KERNEL = 'EFI/UniXNU/Payloads/kernel.macho'\n"
            "def go(volume, source):\n"
            "    target = volume / KERNEL\n"
            "    gate().authorise(target, replace=True, backup='x', reason='r', verify='v')\n"
            "    shutil.copy2(source, target)\n")
        self.assertEqual(code, 1, "authorise() is not the transaction")

    def test_one_gated_object_does_not_cover_another(self):
        """P0-2: write_protected for one object, a raw write_text for another protected object, must fail."""
        code = self._run_audit_with(
            "zz-synthetic-half-gated.py",
            "from pathlib import Path\n"
            "CONFIG = 'EFI/UniXNU/unixnu.toml'\n"
            "KERNEL = 'EFI/UniXNU/Payloads/kernel.macho'\n"
            "def go(volume, source, text):\n"
            "    kernel = volume / KERNEL\n"
            "    config = volume / CONFIG\n"
            "    gate().write_protected(kernel, source, backup_dir=None, reason='r', verify='v')\n"
            "    config.write_text(text, encoding='utf-8')\n")
        self.assertEqual(code, 1, "each protected object needs its own transaction")

    def test_a_path_built_through_a_variable_is_still_caught(self):
        """P0-2: building the target through variables must not hide it from the audit."""
        code = self._run_audit_with(
            "zz-synthetic-indirect-path.py",
            "from pathlib import Path\n"
            "payload = 'EFI/UniXNU/Payloads'\n"
            "name = 'kernel.macho'\n"
            "def go(volume, source):\n"
            "    folder = volume / payload\n"
            "    target = folder / name\n"
            "    import shutil\n"
            "    shutil.copy2(source, target)\n")
        self.assertEqual(code, 1, "a variable-built protected path is still a protected write")

    def test_a_shell_script_running_an_ungated_writer_is_caught(self):
        """P0-2: a shell script must not smuggle the write in by calling an ungated Python writer."""
        ungated = ROOT / "scripts" / "zz-synthetic-ungated-deployer.py"
        ungated.write_text(
            "from pathlib import Path\n"
            "KERNEL = 'EFI/UniXNU/Payloads/kernel.macho'\n"
            "def go(volume, source):\n"
            "    target = volume / KERNEL\n"
            "    target.write_bytes(Path(source).read_bytes())\n",
            encoding="utf-8")
        try:
            code = self._run_audit_with(
                "zz-synthetic-shell-writer.sh",
                "#!/bin/sh\npython3 scripts/zz-synthetic-ungated-deployer.py\n")
            self.assertEqual(code, 1, "the shell call chain has to be checked too")
        finally:
            ungated.unlink()

    def test_an_interrupt_whose_restore_fails_is_reported_not_swallowed(self):
        """P0-3: a BaseException leaves through the same rollback path, and a failed restore must not disappear with it."""
        original = self.gate._rollback
        calls = []

        def failing_rollback(*args, **kwargs):
            calls.append(1)
            return False, "the volume refused the restore"

        def interrupting_writer(source, destination):
            raise KeyboardInterrupt("operator stopped the run")

        self.gate._rollback = failing_rollback
        try:
            with self.assertRaises(RuntimeError) as caught:
                self.write(writer=interrupting_writer)
        finally:
            self.gate._rollback = original
        self.assertTrue(calls, "the rollback must be attempted")
        message = str(caught.exception)
        self.assertIn("RESTORE FAILED", message)
        self.assertIn("the volume refused the restore", message)
        self.assertIsInstance(caught.exception.__cause__, KeyboardInterrupt, "the original exception is kept")

    def test_an_interrupt_whose_restore_succeeds_propagates(self):
        def interrupting_writer(source, destination):
            raise KeyboardInterrupt("operator stopped the run")

        with self.assertRaises(KeyboardInterrupt):
            self.write(writer=interrupting_writer)
        self.assertEqual(self.kernel.read_bytes(), b"the kernel that is there", "the previous object came back")

    def test_two_processes_writing_one_target_do_not_interleave(self):
        """P0-3: the lock is cross-process, so two runs cannot write half of one object each."""
        import subprocess
        import sys
        import textwrap

        helper = Path(self.temporary.name) / "race_writer.py"
        helper.write_text(textwrap.dedent(f"""
            import importlib.util, sys, time
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("boot_chain_io", r"{ROOT / 'scripts' / 'boot-chain-io.py'}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            target = Path(sys.argv[1])
            letter = sys.argv[2]
            with module.cross_process_lock(target):
                with open(target, "wb") as handle:
                    for _ in range(40):
                        handle.write(letter.encode())
                        handle.flush()
                        time.sleep(0.01)
            """), encoding="utf-8")
        target = Path(self.temporary.name) / "raced.bin"
        first = subprocess.Popen([sys.executable, str(helper), str(target), "A"])
        second = subprocess.Popen([sys.executable, str(helper), str(target), "B"])
        self.assertEqual(first.wait(timeout=60), 0)
        self.assertEqual(second.wait(timeout=60), 0)
        data = target.read_bytes()
        self.assertEqual(len(data), 40, "one writer's whole payload survives")
        self.assertIn(data, (b"A" * 40, b"B" * 40), "the file is one writer's work, not an interleaving")

    def test_the_lock_file_is_never_on_a_volume(self):
        path = self.gate.lock_file(self.kernel)
        volume = self.kernel.parents[3]          # <temp>/MainOS
        self.assertNotIn(str(volume), str(path.parent), "a lock inside the volume would be an unprotected object")
        with self.gate.cross_process_lock(self.kernel) as held:
            self.assertEqual(held, path)
            self.assertTrue(path.is_file(), "the lock exists while it is held")

    def test_the_installer_takes_the_cross_process_lock_for_replace_and_delete(self):
        """P0 review: the installer has its own write path, so its replace and delete must use the gate's cross-process lock too."""
        source = (ROOT / "scripts" / "install-native-bringup.py").read_text(encoding="utf-8")
        write_body = source.split("def write_authorised(", 1)[1].split("def ", 1)[0]
        self.assertIn("GATE.cross_process_lock(", write_body,
                      "the replacement path must not stop at the thread lock")
        self.assertIn("decision.object_sha", write_body, "and it re-checks the bytes under that lock")
        delete_body = source.split('entry["action"] == "delete"', 1)[1].split("continue", 1)[0]
        self.assertIn("GATE.cross_process_lock(", delete_body, "the delete path takes the same lock")
        self.assertIn("removal.object_sha", delete_body, "and re-checks what it removes under it")


if __name__ == "__main__":
    unittest.main()
