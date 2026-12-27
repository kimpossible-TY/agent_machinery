import importlib.util
import json
import os
import shlex
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

VERIFICATION = Path(__file__).resolve().parents[1] / "verification"
SPEC = importlib.util.spec_from_file_location("check_review", VERIFICATION / "check_review.py")
check_review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_review)


class ReviewVerification(unittest.TestCase):
    def test_non_repair_transitions_preserve_budget_in_manifest_and_proof(self):
        manifest = json.loads((VERIFICATION / "review-theorems.json").read_text())
        self.assertEqual(
            manifest["RepairBudget"].get("non_repair_preserves"),
            "∀ (b : Budget) (e : Event), ¬ (b.phase = .reviewing ∧ e = .repair ∧ b.remaining > 0) "
            "→ (step b e).remaining = b.remaining ∧ (step b e).used = b.used",
        )
        proof = (VERIFICATION / "Proofs" / "RepairBudget.lean").read_text()
        self.assertRegex(proof, r"\btheorem\s+non_repair_preserves\b")
        self.assertIn("non_repair_preserves", check_review.EXPECTED["RepairBudget"])

    def test_toolchain_pin_comes_from_trusted_baseline_before_compiling(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "candidate"
            trusted = base / "trusted"
            tmp = base / "compile"
            fake_bin = base / "bin"
            shutil.copytree(VERIFICATION, root)
            trusted.mkdir()
            tmp.mkdir()
            fake_bin.mkdir()
            shutil.copyfile(VERIFICATION / "review-theorems.json", trusted / "review-theorems.json")
            (trusted / "lean-toolchain").write_text("leanprover/lean4:v4.25.0\n")
            (root / "lean-toolchain").write_text("leanprover/lean4:v4.25.0\n")
            log = base / "lean.log"
            lean = fake_bin / "lean"
            lean.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
                "if [ \"$1\" = \"--version\" ]; then\n"
                "  echo 'Lean (version 4.24.0, fake, commit 0)'\n"
                "fi\n"
                "exit 0\n"
            )
            lean.chmod(0o755)
            path = f"{fake_bin}{os.pathsep}{os.environ['PATH']}"
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with self.assertRaises(ValueError) as caught:
                    check_review.check(root, tmp)
            self.assertIn("expected Lean 4.25.0", str(caught.exception))
            self.assertEqual(log.read_text().splitlines(), ["--version"])


if __name__ == "__main__":
    unittest.main()
