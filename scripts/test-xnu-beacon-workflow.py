#!/usr/bin/env python3
"""Static checks for .github/workflows/xnu-beacon.yml: it builds XNU and nothing else, and injects before it compiles.

Phase 2 is a controlled XNU compile. The workflow is the execution record, so its shape is asserted here rather than trusted: dispatch-only, no
payload/EFI steps, the beacons applied and checked before the compile, the artifacts and hashes kept. The checks read the workflow as text so the
validate job needs no YAML parser (it has none, and a test that cannot import is not a test).
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "xnu-beacon.yml"


class XnuBeaconWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def step_body(self, name: str) -> str:
        """The text between one step's name and the next step or the end."""
        start = self.text.index(f"- name: {name}")
        following = self.text.find("\n      - name:", start)
        return self.text[start:following if following > 0 else len(self.text)]

    def test_it_is_dispatch_only(self):
        self.assertIn("workflow_dispatch:", self.text, "a build this expensive is started on purpose")
        self.assertNotIn("\n  push:", self.text, "a push must not start a macOS build")

    def test_it_builds_no_efi_and_no_payload(self):
        for forbidden in ("build-payload.sh", "unixnu build efi", "build-probe.sh",
                          "unixnu build payload", "lumia950-payload", "EFI/UniXNU/UniXNU.efi"):
            self.assertNotIn(forbidden, self.text, f"the XNU beacon workflow must not build EFI: found {forbidden}")

    def test_the_beacons_are_applied_and_checked_before_the_compile(self):
        self.assertLess(self.text.index("- name: Inject the B0/B1 entry beacons"),
                        self.text.index("- name: Compile and link the kernel"),
                        "injection has to happen before the compile")
        body = self.step_body("Inject the B0/B1 entry beacons")
        self.assertIn("entry-beacon.py", body)
        self.assertIn("--apply", body)
        self.assertIn("--check", body, "the injection is verified, not assumed")
        self.assertIn("start-after.sha256", body)

    def test_the_arm_init_band_is_added_before_the_compile(self):
        self.assertLess(self.text.index("- name: Add the arm_init band"),
                        self.text.index("- name: Compile and link the kernel"),
                        "the band has to be in the source before it is compiled")
        body = self.step_body("Add the arm_init band, below the green block")
        self.assertIn("boot-progress.py", body)
        self.assertIn("--band-row 300", body)
        self.assertIn("--pre-vm-cover", body)
        self.assertIn("--check", body)
        self.assertIn("row = 300", body)
        self.assertIn("lumia_band_entry_ttbr0", body)

    def test_the_artifact_keeps_the_evidence(self):
        body = self.step_body("Keep the phase-2 evidence")
        for expected in ("kernel.sha256", "kernel.log", "start-before.sha256", "start-after.sha256",
                         "mach.development.bcm2837.unstripped", "beacon-macho.json", "beacon-macho.txt"):
            self.assertIn(expected, body, f"the run must keep {expected}")

    def test_the_macho_gate_is_hard(self):
        """P1: the audit decides the job, not a grep that tolerates a miss."""
        gate = self.step_body("Prove the linked image carries the requested beacons")
        self.assertIn("check-beacon-macho.py", gate)
        self.assertIn("--expect", gate)
        self.assertNotIn("|| true", gate, "a tolerated failure is not a gate")
        self.assertNotIn("continue-on-error", self.text, "no step of this workflow may be allowed to fail")
        disasm = self.step_body("Disassemble the linked image and keep the version that made it")
        self.assertIn("llvm-objdump", disasm)
        self.assertNotIn("|| true", disasm)

    def test_the_record_step_keeps_the_source_identity(self):
        body = self.step_body("Record what is being built")
        for expected in ("git rev-parse HEAD", "xcodebuild -version", "sw_vers"):
            self.assertIn(expected, body)

    def test_it_never_touches_a_phone(self):
        for forbidden in ("hdc ", "adb ", "fastboot", "/Volumes/EFIESP", "deploy-kernel", "deploy-early-map",
                          "install-native-bringup", "swap-loader"):
            self.assertNotIn(forbidden, self.text, f"a build workflow must not reach a device: found {forbidden}")

    def test_every_run_block_is_valid_shell(self):
        """A stray quote in a run block stops the job before any command executes; bash -n catches it here.

        The check runs where the shell is a POSIX one (the validate job); on a Windows host `bash` may be the WSL stub, which is not the shell that
        runs these blocks and answers in another encoding.
        """
        import shutil
        import subprocess
        import sys

        if sys.platform.startswith("win"):
            self.skipTest("no POSIX shell on this host; the validate job runs this check on Linux")
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash is not installed")

        blocks = []
        current = None
        for line in self.text.splitlines():
            if line.strip() == "run: |":
                current = []
                blocks.append(current)
                continue
            if current is not None:
                if line.strip() and not line.startswith("          "):
                    current = None
                    continue
                current.append(line[10:] if line.startswith("          ") else "")
        self.assertTrue(blocks, "no run blocks were found to check")
        for index, block in enumerate(blocks):
            script = "\n".join(block) + "\n"
            result = subprocess.run([bash, "-n"], input=script.encode("utf-8"), capture_output=True)
            self.assertEqual(result.returncode, 0,
                             f"run block {index + 1} is not valid shell: {result.stderr.decode('utf-8', 'replace')[:300]}")

    def test_the_bootstrap_build_reports_its_own_exit_code(self):
        body = self.step_body("Build the records and the pthread component out of band")
        self.assertIn("bootstrap-kernel.log", body)
        self.assertIn("bootstrap_status=$?", body, "the command's own exit code is captured")
        self.assertNotIn("| tail -12", body, "a tail's exit code is not the build's")
        self.assertIn("PTHREAD_ARCHIVE", body, "only the missing archive may stop the bootstrap build")
        self.assertIn("pthread builder exit", body)
        self.assertIn("libpthread*.a", body)
        self.assertIn("-size +0", body, "the archive must be non-empty, not merely present")

    def test_the_band_does_not_depend_on_the_gpt_parser(self):
        """The arm_init experiment must not fail to link over an instrument it does not need."""
        self.assertNotIn("inject-gpt-parser", self.text)
        self.assertIn("--band-row 300", self.step_body("Add the arm_init band, below the green block"))


if __name__ == "__main__":
    sys.exit(unittest.main())
