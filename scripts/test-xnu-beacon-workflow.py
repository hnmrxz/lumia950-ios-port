#!/usr/bin/env python3
"""Static checks for .github/workflows/xnu-beacon.yml: it must build XNU and nothing else, and inject before it compiles.

Phase 2 is a controlled XNU compile. The workflow is the execution record, so its shape is asserted here rather than trusted: dispatch-only, no
payload/EFI steps, the beacons applied and checked before the compile, the artifacts and hashes kept.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "xnu-beacon.yml"


class XnuBeaconWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        cls.data = yaml.safe_load(cls.text)

    def steps(self):
        return self.data["jobs"]["kernel"]["steps"]

    def test_it_is_dispatch_only(self):
        triggers = self.data[True] if True in self.data else self.data["on"]
        self.assertIn("workflow_dispatch", triggers, "a build this expensive is started on purpose")
        self.assertNotIn("push", triggers, "a push must not start a macOS build")

    def test_it_builds_no_efi_and_no_payload(self):
        for forbidden in ("build-payload.sh", "--target payload", "unixnu build efi", "build-probe.sh",
                          "unixnu build payload", "lumia950-payload", "EFI/UniXNU/UniXNU.efi"):
            self.assertNotIn(forbidden, self.text, f"the XNU beacon workflow must not build EFI: found {forbidden}")

    def test_the_beacons_are_applied_and_checked_before_the_compile(self):
        names = [step.get("name", "") for step in self.steps()]
        inject = next(index for index, name in enumerate(names) if "beacon" in name.lower())
        compile_index = next(index for index, name in enumerate(names) if name == "Compile and link the kernel")
        self.assertLess(inject, compile_index, "injection has to happen before the compile")
        body = "\n".join(str(step.get("run", "")) for step in self.steps()[:compile_index])
        self.assertIn("entry-beacon.py", body)
        self.assertIn("--apply", body)
        self.assertIn("--check", body, "the injection is verified, not assumed")

    def test_the_artifact_keeps_the_evidence(self):
        upload = next(step for step in self.steps() if "upload-artifact" in str(step.get("uses", "")))
        path = upload["with"]["path"]
        for expected in ("kernel.sha256", "kernel.log", "start-before.sha256", "start-after.sha256",
                         "mach.development.bcm2837.unstripped"):
            self.assertIn(expected, path, f"the run must keep {expected}")

    def test_it_never_touches_a_phone(self):
        for forbidden in ("hdc ", "adb ", "fastboot", "/Volumes/EFIESP", "deploy-kernel", "deploy-early-map",
                          "install-native-bringup", "swap-loader"):
            self.assertNotIn(forbidden, self.text, f"a build workflow must not reach a device: found {forbidden}")

    def test_the_macho_gate_is_hard(self):
        """P1: the audit must decide the job, not a grep that tolerates a miss."""
        gate = next(step for step in self.steps() if "Prove the linked image" in step.get("name", ""))
        body = str(gate.get("run", ""))
        self.assertIn("check-beacon-macho.py", body)
        self.assertIn("--expect", body)
        self.assertNotIn("|| true", body, "a tolerated failure is not a gate")
        self.assertNotIn("continue-on-error", str(gate), "and the step may not be allowed to fail")
        disasm = next(step for step in self.steps() if "Disassemble the linked image" in step.get("name", ""))
        disasm_body = str(disasm.get("run", ""))
        self.assertIn("llvm-objdump", disasm_body)
        self.assertIn("set -o pipefail", disasm_body)
        self.assertNotIn("|| true", disasm_body.replace('head -10 || true', ''))

    def test_the_record_step_keeps_the_source_identity(self):
        names = [step.get("name", "") for step in self.steps()]
        self.assertIn("Record what is being built", names)
        record = next(step for step in self.steps() if step.get("name") == "Record what is being built")
        body = str(record.get("run", ""))
        for expected in ("git rev-parse HEAD", "xcodebuild -version", "sw_vers"):
            self.assertIn(expected, body)


if __name__ == "__main__":
    sys.exit(unittest.main())
