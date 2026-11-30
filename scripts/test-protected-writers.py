#!/usr/bin/env python3
"""P0-B tests: one protected object, one backup, one decision -- and a rollback when the write does not land.

Every case runs against temporary volumes; nothing here touches a real one.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class ProtectedWriterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gate = load("boot_chain_io", "boot-chain-io.py")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.volume = base / "MainOS"
        self.payloads = self.volume / "EFI" / "UniXNU" / "Payloads"
        self.payloads.mkdir(parents=True)
        self.kernel = self.payloads / "kernel.macho"
        self.kernel.write_bytes(b"the kernel that is there")
        self.new = base / "artifact" / "kernel.macho"
        self.new.parent.mkdir()
        self.new.write_bytes(b"the new kernel")
        self.backups = base / "backups"

    def tearDown(self):
        self.temporary.cleanup()

    def write(self, **kwargs):
        arguments = {"backup_dir": self.backups, "reason": "test", "verify": "test"}
        arguments.update(kwargs)
        return self.gate.write_protected(self.kernel, self.new, **arguments)

    def test_a_protected_write_backs_up_asks_the_gate_and_verifies(self):
        result = self.write()
        self.assertTrue(result.allowed, result.message)
        self.assertEqual(self.kernel.read_bytes(), b"the new kernel")
        self.assertTrue(result.backup.is_file())
        self.assertEqual(result.backup.read_bytes(), b"the kernel that is there")
        self.assertEqual(result.written_sha, hashlib.sha256(b"the new kernel").hexdigest())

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
        second.write_bytes(b"args = \"-v\"")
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

    def test_each_write_gets_its_own_hash_named_backup(self):
        first = self.write()
        self.assertTrue(first.allowed, first.message)
        self.new.write_bytes(b"a third kernel")
        second = self.write()
        self.assertTrue(second.allowed, second.message)
        names = sorted(path.name for path in self.backups.glob("kernel.macho.*.before"))
        self.assertEqual(len(names), 2, "the first backup must survive the second write")
        self.assertNotEqual(first.backup.name, second.backup.name)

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


if __name__ == "__main__":
    unittest.main()
