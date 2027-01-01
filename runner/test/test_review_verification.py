import hashlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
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

    def test_ready_drift_returns_to_reviewing_preserving_both_figures(self):
        manifest = json.loads((VERIFICATION / "review-theorems.json").read_text())
        self.assertEqual(
            manifest["RepairBudget"].get("ready_drift_reviews"),
            "∀ (b : Budget), b.phase = .ready → (step b .drift).phase = .reviewing ∧ "
            "(step b .drift).remaining = b.remaining ∧ (step b .drift).used = b.used",
        )
        self.assertEqual(
            manifest["RepairBudget"].get("clean_drift_repair_spends"),
            "replay (initialBudget 1 1) [.clean, .drift, .repair] = ⟨0, 1, .reviewing⟩",
        )
        proof = (VERIFICATION / "Proofs" / "RepairBudget.lean").read_text()
        self.assertRegex(proof, r"\btheorem\s+ready_drift_reviews\b")
        self.assertRegex(proof, r"\btheorem\s+clean_drift_repair_spends\b")
        for name in ("ready_drift_reviews", "clean_drift_repair_spends"):
            self.assertIn(name, check_review.EXPECTED["RepairBudget"])
        self.assertEqual(len(check_review.EXPECTED["RepairBudget"]), 11)

    def test_resolved_toolchain_executable_version_is_checked_before_compiling(self):
        # The PATH shim reports the pinned version, but --print-prefix resolves
        # to a separate toolchain used for compilation and replay. Verification
        # must check the resolved executable's version before compiling with it.
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root, trusted, tmp, log, path = self._prepare_generator_binding(
                base, tamper_generator=False, oracle_prefix="trusted",
            )
            prefix = base / "prefix"
            prefix_bin = prefix / "bin"
            prefix_bin.mkdir(parents=True)
            shim = base / "bin" / "lean"
            shim_text = shim.read_text().replace(
                f"  printf '%s\\n' {shlex.quote(str(base))}\n",
                f"  printf '%s\\n' {shlex.quote(str(prefix))}\n",
            )
            shim.write_text(shim_text)
            resolved_log = base / "resolved-lean.log"
            resolved = prefix_bin / "lean"
            resolved.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$*\" >> {shlex.quote(str(resolved_log))}\n"
                "if [ \"$1\" = \"--version\" ]; then\n"
                "  echo 'Lean (version 4.25.0, fake, commit 0)'\n"
                "fi\n"
                "exit 0\n"
            )
            resolved.chmod(0o755)
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with self.assertRaises(ValueError) as caught:
                    with redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
            self.assertIn("expected Lean 4.24.0", str(caught.exception))
            self.assertEqual(resolved_log.read_text().splitlines(), ["--version"])

    def test_review_document_matches_ready_phase_contract(self):
        rows = {
            (row["initial"], tuple(row["events"])): row
            for row in map(json.loads, (VERIFICATION / "oracle" / "repair_traces.jsonl").read_text().splitlines())
        }
        self.assertEqual(rows[(1, ("clean", "unverified"))]["phase"], "ready")
        self.assertEqual(rows[(1, ("clean", "resume", "repair"))]["phase"], "ready")
        self.assertEqual(rows[(1, ("clean", "drift"))]["phase"], "reviewing")
        review = (VERIFICATION / "REVIEW.md").read_text()
        self.assertIn("게시 전 재확인 상태에서 `drift`가 아닌 사건은 상태와 두 수치를 유지", review)
        self.assertIn(
            "게시 전 재확인 상태 뒤에 후속 사건이 없거나 `drift`가 아닌 사건만 남으면 이력은 `ready`로 끝난다.",
            review,
        )
        self.assertNotIn("이후 사건이 없을 때만", review)

    def test_toolchain_pin_comes_from_trusted_baseline_before_compiling(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / "candidate"
            trusted = base / "trusted"
            tmp = base / "compile"
            fake_bin = base / "bin"
            shutil.copytree(VERIFICATION, root)
            shutil.copytree(VERIFICATION, trusted)
            tmp.mkdir()
            fake_bin.mkdir()
            for side in (root, trusted):
                (side / "lean-toolchain").write_text("leanprover/lean4:v4.25.0\n")
            hashes = {
                **check_review.TRUSTED_HASHES,
                "lean-toolchain": hashlib.sha256((trusted / "lean-toolchain").read_bytes()).hexdigest(),
            }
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
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.object(
                check_review, "TRUSTED_HASHES", hashes
            ), mock.patch.dict(os.environ, {"PATH": path}):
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
        for rel in check_review.SOURCE_FILES:
            target = trusted / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(VERIFICATION / rel, target)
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
            f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
            "if [ \"$1\" = \"--version\" ]; then\n"
            "  echo 'Lean (version 4.24.0, fake, commit 0)'\n"
            "  exit 0\n"
            "fi\n"
            "if [ \"$1\" = \"--print-prefix\" ]; then\n"
            f"  printf '%s\\n' {shlex.quote(str(base))}\n"
            "  exit 0\n"
            "fi\n"
            "case \"$*\" in *--stdin)\n"
            "  cat >/dev/null\n"
            f"  printf '%s\\n' \"REVIEW_MODULES=$REVIEW_MODULES\" >> {shlex.quote(str(log))}\n"
            "  ;;\n"
            "*) exit 0 ;;\n"
            "esac\n"
            f"{audit_lines}\n"
            "for table in eligibility repair_traces; do\n"
            "  if [ \"$table\" = eligibility ]; then n=257; else n=3124; fi\n"
            "  i=0\n"
            "  while [ \"$i\" -lt \"$n\" ]; do printf '%s\\n' \"trusted-$table\"; i=$((i + 1)); done\n"
            "done\n"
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
                Path(temp).resolve(), tamper_generator=True, oracle_prefix="candidate"
            )
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with self.assertRaises(ValueError) as caught:
                    with redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
            self.assertIn("GenerateReview.lean differs", str(caught.exception))
            self.assertFalse(log.exists())

    def test_differing_candidate_generator_is_not_silently_verified(self):
        # Even when the candidate tables match the trusted generator output,
        # a differing (checker-owned) generator must fail explicitly rather
        # than pass silently.
        with tempfile.TemporaryDirectory() as temp:
            root, trusted, tmp, log, path = self._prepare_generator_binding(
                Path(temp).resolve(), tamper_generator=True, oracle_prefix="trusted"
            )
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with self.assertRaises(ValueError) as caught:
                    with redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
            self.assertIn("GenerateReview.lean differs", str(caught.exception))
            self.assertFalse(log.exists())

    def test_trusted_generator_reproduces_candidate_tables(self):
        with tempfile.TemporaryDirectory() as temp:
            root, trusted, tmp, log, path = self._prepare_generator_binding(
                Path(temp).resolve(),
                tamper_generator=False,
                oracle_prefix="trusted",
            )
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with redirect_stdout(io.StringIO()):
                    check_review.check(root, tmp)
            self.assertEqual(log.read_text().splitlines().count("-DwarningAsError=true --stdin"), 1)

    def test_oracle_content_mismatch_with_matching_row_count_fails(self):
        # The generator and the candidate table have identical line counts;
        # only the bytes differ. Verification must still fail. Removing the
        # byte comparison and keeping the row-count check would let this pass.
        for file, stem in (("eligibility.csv", "eligibility"), ("repair_traces.jsonl", "repair_traces")):
            with self.subTest(file=file), tempfile.TemporaryDirectory() as temp:
                root, trusted, tmp, log, path = self._prepare_generator_binding(
                    Path(temp).resolve(),
                    tamper_generator=False,
                    oracle_prefix="trusted",
                )
                (root / "oracle" / file).write_bytes(
                    f"candidate-{stem}\n".encode() * check_review.TABLES[file]
                )
                with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                    with self.assertRaises(ValueError) as caught:
                        with redirect_stdout(io.StringIO()):
                            check_review.check(root, tmp)
                self.assertIn(f"reference mismatch: {file}", str(caught.exception))
                self.assertIn("-DwarningAsError=true --stdin", log.read_text())

    def test_changed_manifest_is_rejected_by_hash_before_parsing(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / "candidate"
            trusted = base / "trusted"
            tmp = base / "compile"
            shutil.copytree(VERIFICATION, root)
            shutil.copytree(VERIFICATION, trusted)
            tmp.mkdir()
            for side in (root, trusted):
                (side / "review-theorems.json").write_text("not json\n")
            with mock.patch.object(check_review, "HERE", trusted):
                with self.assertRaises(ValueError) as caught:
                    with redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
            self.assertIn("trusted baseline hash mismatch: review-theorems.json", str(caught.exception))

    def test_untrusted_toolchain_pin_is_rejected_before_any_lean_invocation(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / "candidate"
            trusted = base / "trusted"
            tmp = base / "compile"
            fake_bin = base / "bin"
            shutil.copytree(VERIFICATION, root)
            shutil.copytree(VERIFICATION, trusted)
            tmp.mkdir()
            fake_bin.mkdir()
            for side in (root, trusted):
                (side / "lean-toolchain").write_text("leanprover/lean4:v4.25.0\n")
            log = base / "lean.log"
            lean = fake_bin / "lean"
            lean.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
                "if [ \"$1\" = \"--version\" ]; then\n"
                "  echo 'Lean (version 4.25.0, fake, commit 0)'\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"$1\" = \"--print-prefix\" ]; then\n"
                f"  printf '%s\\n' {shlex.quote(str(base))}\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n"
            )
            lean.chmod(0o755)
            path = f"{fake_bin}{os.pathsep}{os.environ['PATH']}"
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                with self.assertRaises(ValueError) as caught:
                    with redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
            self.assertIn("trusted baseline hash mismatch: lean-toolchain", str(caught.exception))
            self.assertFalse(log.exists())

    def test_trusted_baseline_files_are_read_once_from_verified_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root, trusted, tmp, log, path = self._prepare_generator_binding(
                Path(temp).resolve(),
                tamper_generator=False,
                oracle_prefix="trusted",
            )
            original = Path.read_bytes
            counts = {}

            def counting(target):
                try:
                    rel = target.relative_to(trusted).as_posix()
                except ValueError:
                    rel = None
                if rel is not None:
                    counts[rel] = counts.get(rel, 0) + 1
                return original(target)

            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}), \
                    mock.patch.object(Path, "read_bytes", counting), \
                    mock.patch.object(Path, "read_text", side_effect=AssertionError("baseline read twice")):
                with redirect_stdout(io.StringIO()):
                    check_review.check(root, tmp)
            self.assertEqual(counts, {rel: 1 for rel in check_review.TRUSTED_HASHES})

    def test_module_inventory_is_shared_by_candidate_compile_and_replay(self):
        modules = [
            "Specs/Eligibility",
            "Specs/RepairBudget",
            "Model/Eligibility",
            "Model/RepairBudget",
            "Proofs/Eligibility",
            "Proofs/RepairBudget",
        ]
        with tempfile.TemporaryDirectory() as temp:
            root, trusted, tmp, log, path = self._prepare_generator_binding(
                Path(temp).resolve(),
                tamper_generator=False,
                oracle_prefix="trusted",
            )
            with mock.patch.object(check_review, "HERE", trusted), \
                    mock.patch.dict(os.environ, {"PATH": path}):
                with redirect_stdout(io.StringIO()):
                    check_review.check(root, tmp)
            lines = log.read_text().splitlines()
            compiled = [line.split()[-1] for line in lines if line.endswith(".lean")]
            self.assertEqual(compiled, [f"{module}.lean" for module in modules])
            module_logs = [line.split("=", 1)[1] for line in lines if line.startswith("REVIEW_MODULES=")]
            self.assertEqual(module_logs, [",".join(modules)])

    def test_candidate_symlinks_outside_root_are_rejected_before_compilation(self):
        paths = (
            "Proofs/Eligibility.lean",
            "GenerateReview.lean",
            "review-theorems.json",
            "lean-toolchain",
            "oracle/eligibility.csv",
        )
        for rel in paths:
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as temp:
                base = Path(temp).resolve()
                root, trusted, tmp, log, path = self._prepare_generator_binding(
                    base,
                    tamper_generator=False,
                    oracle_prefix="trusted",
                )
                target = root / rel
                external = base / "external"
                external.write_bytes(target.read_bytes())
                target.unlink()
                target.symlink_to(external)
                with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                    with self.assertRaises(ValueError) as caught:
                        with redirect_stdout(io.StringIO()):
                            check_review.check(root, tmp)
                self.assertIn(rel, str(caught.exception))
                self.assertIn("regular file", str(caught.exception))
                self.assertFalse(log.exists())

    def test_cli_rejects_symlink_in_candidate_root_path_before_compilation(self):
        for rel in ("source", "source/verification"):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as temp:
                base = Path(temp).resolve()
                root, _, _, log, path = self._prepare_generator_binding(
                    base, tamper_generator=False, oracle_prefix="trusted",
                )
                if rel == "source/verification":
                    external = base / "external"
                    external.mkdir()
                    root.rename(external / "verification")
                    root = external
                (base / "source").symlink_to(root, target_is_directory=True)
                result = subprocess.run(
                    [sys.executable, "-I", "-B", str(VERIFICATION / "check_review.py"), "--source", rel],
                    cwd=base, env={**os.environ, "PATH": path}, capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("candidate root", result.stderr)
                self.assertFalse(log.exists())

    def test_symlinked_candidate_subdirectories_are_rejected_before_compilation(self):
        for rel in ("Specs", "Model", "Proofs", "oracle"):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as temp:
                base = Path(temp).resolve()
                root, trusted, tmp, log, path = self._prepare_generator_binding(
                    base, tamper_generator=False, oracle_prefix="trusted",
                )
                target = root / rel
                external = base / "external"
                target.rename(external)
                target.symlink_to(external, target_is_directory=True)
                with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                    with self.assertRaisesRegex(ValueError, rf"{rel}/.*regular file"):
                        check_review.check(root, tmp)
                self.assertFalse(log.exists())

    def test_open_candidate_file_keeps_directories_bound_during_path_replacement(self):
        for rel in ("lean-toolchain", "Specs/RepairBudget.lean", "oracle/repair_traces.jsonl"):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as temp:
                base = Path(temp).resolve()
                root, trusted, tmp, log, path = self._prepare_generator_binding(
                    base, tamper_generator=False, oracle_prefix="trusted",
                )
                target = root / rel
                replacement = base / "replacement"
                replacement.mkdir()
                original_open = os.open
                swapped = False

                def open_after_swap(file, flags, *args, **kwargs):
                    nonlocal swapped
                    if not swapped and Path(file).name == target.name:
                        target.parent.rename(base / "original")
                        target.parent.symlink_to(replacement, target_is_directory=True)
                        swapped = True
                    return original_open(file, flags, *args, **kwargs)

                with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                    with mock.patch.object(os, "open", side_effect=open_after_swap), redirect_stdout(io.StringIO()):
                        check_review.check(root, tmp)
                self.assertTrue(swapped)
                self.assertIn("-DwarningAsError=true --stdin", log.read_text())

    def test_oversized_candidate_files_are_rejected_before_compilation(self):
        for rel in ("Proofs/Eligibility.lean", "oracle/eligibility.csv"):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as temp:
                root, trusted, tmp, log, path = self._prepare_generator_binding(
                    Path(temp).resolve(),
                    tamper_generator=False,
                    oracle_prefix="trusted",
                )
                (root / rel).write_bytes(b"x" * (2 * 1024 * 1024))
                with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                    with self.assertRaises(ValueError) as caught:
                        with redirect_stdout(io.StringIO()):
                            check_review.check(root, tmp)
                self.assertIn("size limit", str(caught.exception))
                self.assertIn(rel, str(caught.exception))
                self.assertFalse(log.exists())

    def test_non_regular_candidate_files_are_rejected_before_compilation(self):
        for rel in ("Proofs/Eligibility.lean", "oracle/eligibility.csv"):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as temp:
                root, trusted, tmp, log, path = self._prepare_generator_binding(
                    Path(temp).resolve(),
                    tamper_generator=False,
                    oracle_prefix="trusted",
                )
                target = root / rel
                target.unlink()
                target.mkdir()
                with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, {"PATH": path}):
                    with self.assertRaises(ValueError) as caught:
                        with redirect_stdout(io.StringIO()):
                            check_review.check(root, tmp)
                self.assertIn("regular file", str(caught.exception))
                self.assertIn(rel, str(caught.exception))
                self.assertFalse(log.exists())


@unittest.skipUnless(shutil.which("lean"), "requires the pinned Lean toolchain")
class ReviewVerificationWithLean(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.candidate = base / "candidate"
        self.trusted = base / "trusted"
        self.tmp = base / "check"
        shutil.copytree(VERIFICATION, self.candidate)
        shutil.copytree(VERIFICATION, self.trusted)
        self.tmp.mkdir()
        self._hash_overrides = {}

    def _check(self):
        # An approved synthetic fixture becomes the reviewed baseline for this
        # run only, by updating files on both sides together with the checker
        # hash table. The product code itself has no test bypass and the
        # external --source binding stays fully in force.
        hashes = {**check_review.TRUSTED_HASHES, **self._hash_overrides}
        output = io.StringIO()
        with mock.patch.object(check_review, "HERE", self.trusted), mock.patch.object(
            check_review, "TRUSTED_HASHES", hashes
        ), redirect_stdout(output):
            check_review.check(self.candidate, self.tmp)
        self.assertEqual(output.getvalue().splitlines(), [
            "14 theorem contracts and axiom lists checked",
            "eligibility.csv reproduced",
            "repair_traces.jsonl reproduced",
        ])

    def _modify_baseline(self, rel, transform):
        for root in (self.trusted, self.candidate):
            path = root / rel
            path.write_bytes(transform(path.read_bytes()))
        self._hash_overrides[rel] = hashlib.sha256((self.trusted / rel).read_bytes()).hexdigest()

    def _compiled_probe(self, source):
        build = self.tmp / "build"
        env = {"PATH": os.environ["PATH"], "HOME": str(Path.home()), "LEAN_PATH": str(build)}
        if "ELAN_HOME" in os.environ:
            env["ELAN_HOME"] = os.environ["ELAN_HOME"]
        probe = subprocess.run(
            ["lean", "-DwarningAsError=true", "--stdin"],
            input=source, text=True, capture_output=True, check=False, timeout=120,
            cwd=build, env=env,
        )
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
        return probe.stdout.splitlines()

    def test_proof_initializer_runs_on_normal_import_only(self):
        self._modify_baseline(
            "Proofs/RepairBudget.lean",
            lambda data: data + b'\ninitialize IO.println "proof initializer executed"\n',
        )

        self._check()
        self.assertIn("proof initializer executed", self._compiled_probe("import Proofs.RepairBudget\n"))

    def test_either_limit_bounds_the_replay(self):
        self._check()
        self._compiled_probe(
            "import Proofs.RepairBudget\n"
            "open Review\n"
            "example : (replay (initialBudget 0 1) [.repair]).phase = .blocked := rfl\n"
            "example : (replay (initialBudget 1 0) [.repair]).phase = .blocked := rfl\n"
            "example : (replay (initialBudget 1 3) [.repair, .repair]).used ≤ 1 := "
            "repairs_bounded 1 3 [.repair, .repair]\n"
            "example : (replay (initialBudget 3 1) [.repair, .repair]).used ≤ 1 := "
            "repairs_bounded 3 1 [.repair, .repair]\n"
        )

    def test_oracles_follow_kernel_with_distinct_compiled_implementations(self):
        self._modify_baseline(
            "Model/Eligibility.lean",
            lambda data: data.replace(
                b"def eligible",
                b"def runtimeEligible (_ : Evidence) : Bool := true\n\n@[implemented_by runtimeEligible]\ndef eligible",
            ),
        )
        self._modify_baseline(
            "Model/RepairBudget.lean",
            lambda data: data.replace(
                b"def replay",
                b"def runtimeReplay (b : Budget) (_ : List Event) : Budget := b\n\n@[implemented_by runtimeReplay]\ndef replay",
            ),
        )

        self._check()
        self.assertEqual(self._compiled_probe(
            "import Model.Eligibility\n"
            "import Model.RepairBudget\n"
            "open Review\n"
            "#eval eligible ⟨false, false, false, false, false, false, false, false⟩\n"
            "#eval (replay ⟨1, 0, .reviewing⟩ [.repair]).used\n"
        ), ["true", "0"])
        self.assertIn(
            "false,false,false,false,false,false,false,false,false",
            (self.candidate / "oracle" / "eligibility.csv").read_text().splitlines(),
        )
        self.assertIn(
            '{"initial":1,"events":["repair"],"remaining":0,"used":1,"phase":"reviewing"}',
            (self.candidate / "oracle" / "repair_traces.jsonl").read_text().splitlines(),
        )

    def test_benign_comment_words_verify_with_real_lean(self):
        # Words in a comment are not a proof judgement. Only the compiler
        # diagnostics and the axiom audit decide completeness.
        self._modify_baseline(
            "Proofs/Eligibility.lean",
            lambda data: data + b"\n-- This proof uses no axiom. sorry admit\n",
        )
        self._check()

    def test_unfinished_proof_fails_compiler_diagnostics(self):
        self._modify_baseline(
            "Proofs/Eligibility.lean",
            lambda data: data.replace(b"  decide\n", b"  sorry\n"),
        )
        with self.assertRaises(ValueError) as caught:
            self._check()
        self.assertIn("sorry", str(caught.exception))

    def test_unapproved_axiom_fails_axiom_audit(self):
        def transform(data):
            data = data.replace(
                b"theorem all_clear",
                b"axiom fixtureBadAxiom : False\n\ntheorem all_clear",
            )
            return data.replace(b"  decide\n", b"  exact False.elim fixtureBadAxiom\n")

        self._modify_baseline("Proofs/Eligibility.lean", transform)
        with self.assertRaises(ValueError) as caught:
            self._check()
        self.assertIn("unapproved axioms", str(caught.exception))
        self.assertIn("fixtureBadAxiom", str(caught.exception))

    def test_external_source_comment_is_trust_rejection_not_proof_judgement(self):
        # The same benign comment arriving only through --source is rejected
        # by the byte binding before any compilation, with the file named.
        proof = self.candidate / "Proofs" / "Eligibility.lean"
        with proof.open("a") as handle:
            handle.write("\n-- This proof uses no axiom.\n")
        with self.assertRaises(ValueError) as caught:
            self._check()
        self.assertIn("Proofs/Eligibility.lean", str(caught.exception))
        self.assertTrue(
            any(word in str(caught.exception) for word in ("differ", "trusted", "baseline", "match"))
        )
        self.assertFalse((self.tmp / "build").exists())


if __name__ == "__main__":
    unittest.main()
