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
        self.assertIn("--check", body)
        self.assertIn("row = 300", body)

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


if __name__ == "__main__":
    sys.exit(unittest.main())
