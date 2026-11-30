#!/usr/bin/env python3
"""Tests for scripts/swap-loader.py: the boot option can always be put back."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load():
    spec = importlib.util.spec_from_file_location("swap_loader", ROOT / "scripts" / "swap-loader.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class SwapLoaderTests(unittest.TestCase):
    def setUp(self):
        self.module = load()
        self.temporary = tempfile.TemporaryDirectory()
        # The volume is a directory of its own: a backup written beside it is outside the volume, and one written inside is not.
        self.volume = Path(self.temporary.name) / "EFIESP"
        (self.volume / "EFI" / "BOOT").mkdir(parents=True)
        self.loader = self.volume / "EFI" / "BOOT" / "BOOTAA64.EFI"
        self.loader_bytes = b"loader" * 40
        self.loader.write_bytes(self.loader_bytes)
        self.mark = Path(self.temporary.name) / "LumiaControlMark.efi"
        self.mark_bytes = b"control-mark" * 8
        self.mark.write_bytes(self.mark_bytes)

    def tearDown(self):
        self.temporary.cleanup()

    def run_script(self, *arguments):
        return self.module.main(["--efiesp", str(self.volume), *arguments])

    def test_show_changes_nothing(self):
        self.assertEqual(self.run_script("--show"), 0)
        self.assertEqual(self.loader.read_bytes(), self.loader_bytes)

    def test_install_backs_up_the_loader_and_installs_the_mark(self):
        """P0-B: the replacement is authorised, backed up outside the volume, and written in that order."""
        backups = Path(self.temporary.name) / "backups"
        self.assertEqual(self.run_script("--control-mark", str(self.mark), "--apply", "--backup-dir", str(backups)), 0)
        kept = list(backups.glob("BOOTAA64.EFI.*.before"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_bytes(), self.loader_bytes, "the backup must be the object being replaced")
        self.assertEqual(self.loader.read_bytes(), self.mark_bytes)
        self.assertFalse((self.volume / "EFI" / "BOOT" / "BOOTAA64.EFI.before-control-mark").exists(),
                         "the backup must not live on the volume it protects")

    def test_restore_puts_the_loader_back(self):
        backups = Path(self.temporary.name) / "backups"
        self.assertEqual(self.run_script("--control-mark", str(self.mark), "--apply", "--backup-dir", str(backups)), 0)
        self.assertEqual(self.run_script("--restore", "--backup-dir", str(backups)), 0)
        self.assertEqual(self.loader.read_bytes(), self.loader_bytes)

    def test_restore_without_a_backup_is_refused(self):
        self.assertEqual(self.run_script("--restore"), 1)

    def test_apply_without_a_backup_directory_is_refused(self):
        self.assertEqual(self.run_script("--control-mark", str(self.mark), "--apply"), 1)
        self.assertEqual(self.loader.read_bytes(), self.loader_bytes, "nothing may be written without a backup")

    def test_a_backup_that_is_not_the_loader_is_refused(self):
        """A file that exists but is not a copy of the object must not authorise the replacement."""
        backups = Path(self.temporary.name) / "backups"
        backups.mkdir()
        wrong = backups / "BOOTAA64.EFI.000000000000.before"
        wrong.write_bytes(b"something else")
        gate = self.module.gate()
        decision = gate.authorise(self.loader, replace=True, backup=wrong, backup_matches=self.loader,
                                  reason="test", verify="test")
        self.assertFalse(decision.allowed)
        self.assertIn("not a copy of it", decision.message)

    def test_apply_without_a_mark_is_refused(self):
        self.assertEqual(self.run_script("--apply"), 2)

    def test_a_backup_inside_the_efiesp_volume_is_refused(self):
        """The gate proves the backup is outside the volume it protects; a backup on EFIESP dies with EFIESP."""
        inside = self.volume / "EFI" / "backups"
        self.assertEqual(self.run_script("--control-mark", str(self.mark), "--apply", "--backup-dir", str(inside)), 1)
        self.assertEqual(self.loader.read_bytes(), self.loader_bytes)
        self.assertFalse(inside.exists(), "nothing may be created inside the volume either")

    def test_missing_volume_is_refused(self):
        self.assertEqual(self.module.main(["--efiesp", str(Path(self.temporary.name) / "absent"), "--show"]), 2)

    def test_a_second_install_keeps_the_original_loader_recoverable(self):
        """P0-C: backups are hash-named, so a second run cannot overwrite the first one's recovery file."""
        backups = Path(self.temporary.name) / "backups"
        self.assertEqual(self.run_script("--control-mark", str(self.mark), "--apply", "--backup-dir", str(backups)), 0)
        first = sorted(backups.glob("BOOTAA64.EFI.*.before"))
        self.assertEqual(len(first), 1)
        original_sha = hashlib.sha256(self.loader_bytes).hexdigest()
        self.assertEqual(hashlib.sha256(first[0].read_bytes()).hexdigest(), original_sha)
        self.assertEqual(self.run_script("--control-mark", str(self.mark), "--apply", "--backup-dir", str(backups)), 0)
        after = sorted(backups.glob("BOOTAA64.EFI.*.before"))
        self.assertGreaterEqual(len(after), 1, "the first backup must still be there")
        hashes = {hashlib.sha256(path.read_bytes()).hexdigest() for path in after}
        self.assertIn(original_sha, hashes, "a recovery file for the original loader must survive the second run")


if __name__ == "__main__":
    unittest.main()
