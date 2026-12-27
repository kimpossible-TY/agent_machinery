import importlib.util
import io
import json
import os
import shlex
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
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
                    with redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
            self.assertIn("expected Lean 4.25.0", str(caught.exception))
            self.assertEqual(log.read_text().splitlines(), ["--version"])

    def _prepare_generator_binding(
        self,
        base,
        *,
        tamper_generator,
        oracle_prefix,
        kernel_prefix="trusted",
        runtime_prefix="trusted",
    ):
        root = base / "candidate"
        trusted = base / "trusted"
        tmp = base / "compile"
        fake_bin = base / "bin"
        shutil.copytree(VERIFICATION, root)
        trusted.mkdir()
        tmp.mkdir()
        fake_bin.mkdir()
        for name in ("review-theorems.json", "lean-toolchain", "GenerateReview.lean"):
            shutil.copyfile(VERIFICATION / name, trusted / name)
        if tamper_generator:
            with (root / "GenerateReview.lean").open("a") as handle:
                handle.write("\n-- CANDIDATE_GENERATOR_MARKER\n")
        (root / "oracle" / "eligibility.csv").write_bytes(
            f"{oracle_prefix}-eligibility\n".encode() * check_review.TABLES["eligibility.csv"]
        )
        (root / "oracle" / "repair_traces.jsonl").write_bytes(
            f"{oracle_prefix}-repair_traces\n".encode() * check_review.TABLES["repair_traces.jsonl"]
        )
        log = base / "lean.log"
        audit_lines = "\n".join(
            f"printf '%s\\n' \"'Review.{name}' does not depend on any axioms\""
            for names in check_review.EXPECTED.values()
            for name in names
        )
        lean = fake_bin / "lean"
        lean.write_text(
            "#!/bin/sh\n"
            f"printf '%s|%s\\n' \"${{REVIEW_ORACLE_TABLE:-}}\" \"$*\" >> {shlex.quote(str(log))}\n"
            "if [ \"$1\" = \"--version\" ]; then\n"
            "  echo 'Lean (version 4.24.0, fake, commit 0)'\n"
            "  exit 0\n"
            "fi\n"
            "for a in \"$@\"; do last=$a; done\n"
            "case \"$*\" in\n"
            "  *Audit.lean*)\n"
            f"{audit_lines}\n"
            "    ;;\n"
            "  *GenerateReview.lean*)\n"
            "    if [ -n \"${REVIEW_ORACLE_TABLE:-}\" ]; then\n"
            f"      prefix={kernel_prefix}\n"
            "      last=\"$REVIEW_ORACLE_TABLE\"\n"
            "    else\n"
            f"      prefix={runtime_prefix}\n"
            "    fi\n"
            "    if [ \"$last\" = eligibility ]; then n=257; else n=3124; fi\n"
            "    i=0\n"
            "    while [ \"$i\" -lt \"$n\" ]; do printf '%s\\n' \"$prefix-$last\"; i=$((i + 1)); done\n"
            "    ;;\n"
            "esac\n"
            "exit 0\n"
        )
        lean.chmod(0o755)
        path = f"{fake_bin}{os.pathsep}{os.environ['PATH']}"
        return root, trusted, tmp, log, path

    def test_candidate_generator_and_fixed_output_are_never_executed(self):
        # Before the fix the checker copied the candidate generator, so a
        # candidate-supplied generator emitting fixed bytes matching its own
        # oracle tables passed without the trusted generator being bound.
        with tempfile.TemporaryDirectory() as temp:
            root, trusted, tmp, log, path = self._prepare_generator_binding(
                Path(temp), tamper_generator=True, oracle_prefix="candidate"
            )
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with self.assertRaises(ValueError) as caught:
                    with redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
            self.assertIn("GenerateReview.lean differs", str(caught.exception))
            self.assertNotIn("GenerateReview.lean", log.read_text())

    def test_differing_candidate_generator_is_not_silently_verified(self):
        # Even when the candidate tables match the trusted generator output,
        # a differing (checker-owned) generator must fail explicitly rather
        # than pass silently.
        with tempfile.TemporaryDirectory() as temp:
            root, trusted, tmp, log, path = self._prepare_generator_binding(
                Path(temp), tamper_generator=True, oracle_prefix="trusted"
            )
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with self.assertRaises(ValueError) as caught:
                    with redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
            self.assertIn("GenerateReview.lean differs", str(caught.exception))
            self.assertNotIn("GenerateReview.lean", log.read_text())

    def test_trusted_generator_reproduces_candidate_tables(self):
        # Success boundary: identical trusted generator + tables reproduced
        # by it from the candidate Model/Proofs compiled above passes. The
        # fake runtime path deliberately differs, so accepting the candidate
        # proves the checker used kernel reduction rather than executing the
        # compiled candidate implementation.
        with tempfile.TemporaryDirectory() as temp:
            root, trusted, tmp, log, path = self._prepare_generator_binding(
                Path(temp),
                tamper_generator=False,
                oracle_prefix="trusted",
                kernel_prefix="trusted",
                runtime_prefix="runtime",
            )
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with redirect_stdout(io.StringIO()):
                    check_review.check(root, tmp)
            logged = log.read_text()
            self.assertIn("eligibility|-DwarningAsError=true GenerateReview.lean", logged)
            self.assertIn("repair_traces|-DwarningAsError=true GenerateReview.lean", logged)
            self.assertNotIn("--run", logged)

    def test_kernel_reduction_ignores_runtime_implementation_override(self):
        # A candidate can give a definition a different compiled runtime
        # implementation (for example with @[implemented_by]) while the kernel
        # definition proved by the theorems stays correct. The reference table
        # must follow the kernel definition, not the runtime implementation.
        # Before the fix the checker ran `--run` and accepted candidate tables
        # matching the runtime implementation; now kernel reduction disagrees
        # and verification fails.
        with tempfile.TemporaryDirectory() as temp:
            root, trusted, tmp, log, path = self._prepare_generator_binding(
                Path(temp),
                tamper_generator=False,
                oracle_prefix="runtime",
                kernel_prefix="kernel",
                runtime_prefix="runtime",
            )
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with self.assertRaises(ValueError) as caught:
                    with redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
            self.assertIn("reference mismatch: eligibility.csv", str(caught.exception))
            logged = log.read_text()
            self.assertIn("eligibility|-DwarningAsError=true GenerateReview.lean", logged)
            self.assertNotIn("--run", logged)

    def test_oracle_content_mismatch_with_matching_row_count_fails(self):
        # The generator and the candidate table have identical line counts;
        # only the bytes differ. Verification must still fail. Removing the
        # byte comparison and keeping the row-count check would let this pass.
        for file, stem in (("eligibility.csv", "eligibility"), ("repair_traces.jsonl", "repair_traces")):
            with self.subTest(file=file), tempfile.TemporaryDirectory() as temp:
                root, trusted, tmp, log, path = self._prepare_generator_binding(
                    Path(temp),
                    tamper_generator=False,
                    oracle_prefix="trusted",
                    kernel_prefix="trusted",
                )
                (root / "oracle" / file).write_bytes(
                    f"candidate-{stem}\n".encode() * check_review.TABLES[file]
                )
                with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                    with self.assertRaises(ValueError) as caught:
                        with redirect_stdout(io.StringIO()):
                            check_review.check(root, tmp)
                self.assertIn(f"reference mismatch: {file}", str(caught.exception))
                self.assertIn(f"{stem}|-DwarningAsError=true GenerateReview.lean", log.read_text())


if __name__ == "__main__":
    unittest.main()
