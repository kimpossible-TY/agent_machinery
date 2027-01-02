"""Unit tests for eval-harbor (plan_bridge, compare_results, Harbor integration)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

EVAL_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = EVAL_ROOT / "src"
SCRIPTS_ROOT = EVAL_ROOT / "scripts"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

import compare_results  # noqa: E402
import extract_results  # noqa: E402
from omb_harbor import runtime, trial_summary  # noqa: E402
from omb_harbor.plan_bridge import (  # noqa: E402
    build_catalog_from_local,
    build_container_catalog,
    build_harbor_plan,
    build_omb_runner_command,
    select_review_fallback_profile,
    strip_provider_prefix,
)


class PlanBridgeTests(unittest.TestCase):
    def test_strip_provider_prefix(self) -> None:
        self.assertEqual(strip_provider_prefix("openai/gpt-6.3-astra"), "gpt-6.3-astra")
        self.assertEqual(strip_provider_prefix("gpt-6.3-astra"), "gpt-6.3-astra")
        self.assertEqual(strip_provider_prefix(None, default="gpt-6-luna"), "gpt-6-luna")

    def test_build_harbor_plan_has_required_v1_fields(self) -> None:
        plan = build_harbor_plan(
            instruction="Fix ZeroDivisionError in django/db/models/aggregates.py\nDetails here.",
            repo_path="/testbed",
            task_id="HARBOR-FIXED",
            requested_profile="codex-fixed",
        )
        self.assertEqual(plan["schema_version"], 1)
        self.assertEqual(plan["project_root"], "/testbed")
        self.assertEqual(len(plan["tasks"]), 1)
        task = plan["tasks"][0]
        self.assertEqual(task["task_id"], "HARBOR-FIXED")
        self.assertEqual(task["requested_profile"], "codex-fixed")
        self.assertEqual(task["write_paths"], ["."])
        self.assertIn("ZeroDivisionError", task["title"])
        self.assertIn("Details here.", task["goal"])

    def test_build_container_catalog_fixed_and_routed(self) -> None:
        cat_f, ready_f, req_f = build_container_catalog(
            arm="fixed", fixed_model="openai/gpt-6.3-astra", effort="high"
        )
        self.assertEqual(req_f, "codex-fixed")
        self.assertEqual(len(cat_f["profiles"]), 1)
        self.assertEqual(cat_f["profiles"][0]["model"], "gpt-6.3-astra")
        self.assertEqual(ready_f["profiles"]["codex-fixed"], {})
        self.assertEqual(cat_f["profiles"][0]["availability"], "available")

        cat_r, ready_r, req_r = build_container_catalog(
            arm="routed",
            tier1_model="gpt-6-luna",
            tier2_model="gpt-6.1-terra",
            tier3_model="gpt-6.3-astra",
        )
        self.assertIsNone(req_r)
        self.assertEqual([p["id"] for p in cat_r["profiles"]], ["codex-tier1", "codex-tier2", "codex-tier3"])
        self.assertEqual([p["capability_tier"] for p in cat_r["profiles"]], [1, 2, 3])
        self.assertEqual(set(ready_r["profiles"].keys()), {"codex-tier1", "codex-tier2", "codex-tier3"})

    def test_build_catalog_from_real_local_catalog_keeps_codex_and_opencode(self) -> None:
        local_cat = EVAL_ROOT.parent / "model-selector" / "config" / "catalog.local.json"
        cat, ready, req = build_catalog_from_local(
            catalog_path=local_cat,
            allowed_executors=("codex", "opencode"),
        )
        self.assertIsNone(req)
        executors = {p["executor"] for p in cat["profiles"]}
        self.assertEqual(executors, {"codex", "opencode"})
        self.assertNotIn("agy", executors)
        # All routing_preferences entries must refer only to kept profile IDs
        kept_ids = {p["id"] for p in cat["profiles"]}
        self.assertEqual(set(ready["profiles"].keys()), kept_ids)
        for role, ids in cat["routing_preferences"].items():
            self.assertTrue(ids, f"role {role} should retain at least one candidate")
            self.assertTrue(set(ids).issubset(kept_ids))
        self.assertIn("opencode-ember", cat["routing_preferences"]["implementation"])

    def test_catalog_projection_drops_unavailable_verifier_pools(self):
        sys.path.insert(0, str(EVAL_ROOT.parent / "model-selector/src"))
        self.addCleanup(sys.path.pop, 0)
        from model_selector.catalog_schema import validate_catalog

        source = EVAL_ROOT.parent / "model-selector/config/catalog.local.json"
        raw = json.loads(source.read_text())
        raw["routing_preferences"].update({
            "desktop": [next(p["id"] for p in raw["profiles"] if p["executor"] == "agy")],
            "local": ["opencode-ember"],
            "code-reviewer": ["opencode-ember"],
        })
        raw["verifier_routes"] = {
            "desktop": {"code-review-deep": {"default": "desktop"}},
            "code-reviewer": {
                "code-review-deep": {"default": "local", "math": "desktop"},
                "code-review-deep.finder1": {"default": "desktop", "math": "local"},
                "code-review-deep.finder2": {"default": "desktop"},
            },
        }
        validate_catalog(raw)
        with tempfile.TemporaryDirectory() as tmp:
            catalog_path = Path(tmp) / "catalog.json"
            catalog_path.write_text(json.dumps(raw))
            catalog, _, _ = build_catalog_from_local(catalog_path=catalog_path)
        validate_catalog(catalog)
        self.assertNotIn("desktop", catalog["routing_preferences"])
        self.assertEqual(catalog["verifier_routes"], {"code-reviewer": {
            "code-review-deep": {"default": "local"},
            "code-review-deep.finder1": {"default": "code-reviewer", "math": "local"},
        }})

    def test_overlay_preserves_operator_cooldown_and_excludes_run_ids(self):
        sys.path.insert(0, str(EVAL_ROOT.parent / "model-selector/src"))
        self.addCleanup(sys.path.pop, 0)
        from model_selector.readiness_schema import validate_readiness
        from model_selector.catalog_schema import validate_catalog

        path = EVAL_ROOT.parent / "model-selector/config/catalog.local.json"
        for arm in ("fixed", "routed"):
            catalog, ready, _ = build_container_catalog(arm=arm)
            validate_catalog(catalog)
            validate_readiness(ready)
        with tempfile.TemporaryDirectory() as tmp:
            overlay = Path(tmp) / "overlay.json"
            profile = build_catalog_from_local(catalog_path=path)[0]["profiles"][0]
            pid, group = profile["id"], profile["quota_group"]
            data = dict(schema_version=1, updated_at=100, profiles={pid: {"availability": "unavailable"}},
                        quota_groups={group: dict(blocked_until=1234, source_run_id="private", reason="private")})
            overlay.write_text(json.dumps(data))
            overlay.chmod(0o600)
            catalog, ready, _ = build_catalog_from_local(catalog_path=path, readiness_path=overlay)
            validate_catalog(catalog)
            validate_readiness(ready)
            self.assertEqual(ready["quota_groups"], {group: {"blocked_until": 1234}})
            self.assertEqual(ready["profiles"][pid]["availability"], "unavailable")
            self.assertEqual(catalog["profiles"][0]["availability"], profile["availability"])
            overlay.write_text("{}")
            with self.assertRaises(ValueError):
                build_catalog_from_local(catalog_path=path, readiness_path=overlay)

    def test_select_review_fallback_profile_prefers_available_non_fallback_tier3(self) -> None:
        source = EVAL_ROOT.parent / "model-selector/config/catalog.local.json"
        catalog, _, _ = build_catalog_from_local(catalog_path=source, allowed_executors=("codex", "opencode"))
        readiness = {
            "schema_version": 1,
            "updated_at": 100,
            "quota_groups": {},
            "profiles": {
                "codex-sol-62": {"availability": "available"},
                "codex-sol-62-deep": {"availability": "available"},
                "opencode-deepseek-eco": {"availability": "available"},
                "opencode-openai-sol": {"availability": "available"},
            },
        }
        self.assertEqual(select_review_fallback_profile(catalog, readiness), "codex-sol-62")

        # When only fallback_only and tier-2 are available, pick tier-2 instead of fallback_only
        readiness["profiles"]["codex-sol-62"]["availability"] = "unavailable"
        readiness["profiles"]["codex-sol-62-deep"]["availability"] = "unavailable"
        self.assertEqual(select_review_fallback_profile(catalog, readiness), "opencode-deepseek-eco")

        # When only fallback_only is available, return None
        readiness["profiles"]["opencode-deepseek-eco"]["availability"] = "unavailable"
        self.assertIsNone(select_review_fallback_profile(catalog, readiness))

        # Synthetic routed catalog selects codex-tier3
        syn_cat, syn_rd, _ = build_container_catalog(arm="routed")
        self.assertEqual(select_review_fallback_profile(syn_cat, syn_rd), "codex-tier3")

    def test_build_omb_runner_command_places_state_dir_before_start(self) -> None:
        cmd = build_omb_runner_command(
            plan_path="/tmp/plan.json",
            task_id="HARBOR-ROUTED",
            repo_path="/testbed",
            state_dir="/tmp/state",
            readiness_path="/tmp/readiness.json",
            catalog_path="/tmp/catalog.json",
            verify_deep_code=True,
            verify_code_test=True,
            live_selector=True,
            max_retries=1,
        )
        self.assertLess(cmd.index("--state-dir"), cmd.index("start"))
        self.assertIn("--authorize", cmd)
        self.assertIn("--verify-deep-code", cmd)
        self.assertIn("--verify-code-test", cmd)
        self.assertIn("--live-selector", cmd)
        idx = cmd.index("--max-retries")
        self.assertEqual(cmd[idx + 1], "1")


def _ensure_task_planner_root(tmp_dir: Path, *, force_fixture: bool = False) -> Path:
    """Return real task-planner root if available, else package runner/test/fixtures/task-planner."""
    if not force_fixture:
        resolved = runtime.resolve_task_planner_root(EVAL_ROOT.parent)
        if (resolved / "src" / "task_planner" / "cli.py").is_file():
            return resolved
    fixture_bin = EVAL_ROOT.parent / "runner" / "test" / "fixtures" / "task-planner"
    fixture = tmp_dir / "fixture-task-planner"
    pkg = fixture / "src" / "task_planner"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text(fixture_bin.read_text(encoding="utf-8"), encoding="utf-8")
    return fixture


class RuntimeTests(unittest.TestCase):
    def test_fixed_trial_with_real_staged_tools_and_fixture_executor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools = root / "tools"
            planner_root = _ensure_task_planner_root(root)
            runtime.stage(EVAL_ROOT.parent, tools, planner_root=planner_root)
            files = [p.relative_to(tools).as_posix() for p in tools.rglob("*") if p.is_file()]
            self.assertFalse(any(part in p for p in files for part in (
                "/state/", "/.state/", "/validation/", ".sqlite", "auth.json", ".env", "/.venv/")))
            repo = root / "bench"
            repo.mkdir()
            env = dict(PATH=os.environ["PATH"], HOME=str(root), OMB_IGNORE_HOST_ENV="1",
                       AGENT_MACHINERY_ROOT=str(tools), MODEL_SELECTOR_OPENGATEWAY_PRICING="0",
                       OMB_PYTHON_BIN=sys.executable, OMB_TASK_PLANNER_BIN=str(root / "planner"),
                       OMB_CODEX_BIN=str(root / "fixture-codex"), OMB_JSCPD_BIN=str(root / "missing"),
                       OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE="0")
            (root / "planner").write_text(
                '#!/bin/sh\nexport PYTHONPATH="$AGENT_MACHINERY_ROOT/task-planner/src"\n'
                'exec "$OMB_PYTHON_BIN" -B -P -m task_planner.cli "$@"\n')
            (root / "planner").chmod(0o700)
            (root / "fixture-codex").write_text(f"#!{sys.executable} -B\n" + """
import json, sys
from pathlib import Path
prompt = sys.stdin.read()
if 'worker-result' in sys.argv[sys.argv.index('--output-schema')+1]:
    Path('example.txt').write_text('two\\n')
    result = dict(status='completed', changed_files=['example.txt'], commit_sha=None,
                  test_summary='fixture', remaining_issues=[], question=None)
else:
    role = 'code-tester' if '독립 코드 테스터' in prompt else 'code-reviewer'
    result = dict(role=role, verdict='pass', findings=[], checked_sha=None, evidence=['fixture'],
                  unverified_items=[], next_action=None)
Path(sys.argv[sys.argv.index('-o')+1]).write_text(json.dumps(result))
print(json.dumps({'type':'turn.completed'}))
""")
            (root / "fixture-codex").chmod(0o700)
            (repo / "example.txt").write_text("one\n")
            for cmd in (["init", "-q"], ["add", "."], ["-c", "user.name=Fixture", "-c",
                        "user.email=test@example.org", "commit", "-qm", "base"]):
                subprocess.run(["git", *cmd], cwd=repo, env=env, check=True)
            cat, ready, profile = build_container_catalog(arm="fixed")
            plan = build_harbor_plan(instruction="Set example.txt to two.", repo_path=str(repo),
                                     requested_profile=profile)
            for name, data in (("plan", plan), ("catalog", cat), ("readiness", ready)):
                (root / name).write_text(json.dumps(data))
                (root / name).chmod(0o600)
            cmd = build_omb_runner_command(plan_path=str(root / "plan"), task_id="HARBOR-001",
                                            repo_path=str(repo), state_dir=str(root / "state"),
                                            readiness_path=str(root / "readiness"), catalog_path=str(root / "catalog"))
            res = subprocess.run([sys.executable, "-I", str(tools / "runner/bin/omb-runner"), *cmd[1:],
                                  "--max-retries", "0"], cwd=repo, env=env, capture_output=True, text=True, timeout=90)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            summary = trial_summary.summarize(root / "state", "fixed", "fixture", res.returncode)
            self.assertEqual(summary["omb_state"], "DONE")
            self.assertEqual(summary["selected_profile"], profile)
            self.assertEqual((repo / "example.txt").read_text(), "two\n")
            self.assertEqual(set(json.loads(res.stdout)["verification_results"]), {"code-reviewer", "code-tester"})

    def test_cloud_plan_is_opt_in_and_rejects_unsafe_shell_values(self):
        script = str(SCRIPTS_ROOT / "run_on_gcp_vm.sh")
        cmd = ["bash", script, "smoke", "--project", "example-project", "--dry-run"]
        result = subprocess.run(cmd, check=True, capture_output=True, text=True)
        self.assertIn("OpenCode Auth: disabled", result.stdout)
        for key in ("--zone", "--name", "--n-concurrent"):
            self.assertEqual(subprocess.run([*cmd, key, "a'; exit 0"], capture_output=True).returncode, 2)

    def test_job_archive_rejects_links_and_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, typ in [("run/link", tarfile.SYMTYPE), ("run/../bad", tarfile.REGTYPE),
                              ("other/file", tarfile.REGTYPE)]:
                with tarfile.open(root / "bad.tar.gz", "w:gz") as tf:
                    info = tarfile.TarInfo(name)
                    info.type = typ
                    tf.addfile(info)
                with self.assertRaises(ValueError):
                    extract_results.extract(root / "bad.tar.gz", root / "run")
                self.assertFalse((root / "run").exists())
            with tarfile.open(root / "good.tar.gz", "w:gz") as tf:
                tf.addfile(tarfile.TarInfo("run/task/result.json"))
            extract_results.extract(root / "good.tar.gz", root / "run")
            self.assertTrue((root / "run/task/result.json").is_file())

    def test_trial_summary_falls_back_to_step_attempts_profile_id(self):
        from contextlib import closing
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            db = state_dir / "runner.sqlite3"
            with closing(sqlite3.connect(db)) as conn:
                with conn:
                    conn.executescript("""
                        CREATE TABLE runs (
                            run_id TEXT PRIMARY KEY,
                            state TEXT NOT NULL,
                            retry_count INTEGER NOT NULL,
                            pause_reason TEXT,
                            context_json TEXT,
                            created_at INTEGER NOT NULL
                        );
                        CREATE TABLE step_attempts (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            run_id TEXT NOT NULL,
                            profile_id TEXT
                        );
                        INSERT INTO runs VALUES ('run-1', 'BLOCKED', 2, NULL, '', 100);
                        INSERT INTO step_attempts (run_id, profile_id) VALUES ('run-1', 'codex-fixed');
                    """)
            summary = trial_summary.summarize(state_dir, "fixed", "openai/gpt-6.3-astra", 1)
            self.assertEqual(summary["run_id"], "run-1")
            self.assertEqual(summary["omb_state"], "BLOCKED")
            self.assertEqual(summary["retry_count"], 2)
            self.assertEqual(summary["selected_profile"], "codex-fixed")
            self.assertFalse(summary["auth_error"])

            # Verify transition_events all_candidates_auth_error sets auth_error=True even when pause_reason is NULL
            with closing(sqlite3.connect(db)) as conn:
                with conn:
                    conn.executescript("""
                        CREATE TABLE transition_events (
                            seq INTEGER PRIMARY KEY AUTOINCREMENT,
                            run_id TEXT NOT NULL,
                            reason TEXT NOT NULL
                        );
                        INSERT INTO transition_events (run_id, reason)
                        VALUES ('run-1', 'all_candidates_auth_error');
                    """)
            auth_summary = trial_summary.summarize(state_dir, "fixed", "openai/gpt-6.3-astra", 1)
            self.assertTrue(auth_summary["auth_error"])
            self.assertEqual(auth_summary["last_transition_reason"], "all_candidates_auth_error")

    def test_runtime_stage_includes_decision_engine_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            staged = root / "bundle"
            planner_root = _ensure_task_planner_root(root)
            runtime.stage(EVAL_ROOT.parent, staged, include_harbor=False, planner_root=planner_root)
            self.assertTrue((staged / "model-selector/src/decision_engine/__init__.py").is_file())
            self.assertTrue((staged / "model-selector/src/decision_engine/ordinal.py").is_file())
            res = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import sys; sys.path.insert(0, sys.argv[1]); import decision_engine, model_selector.routing",
                 str(staged / "model-selector/src")],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            harbor_bundle = root / "harbor-bundle"
            runtime.stage(EVAL_ROOT.parent, harbor_bundle, include_harbor=True, planner_root=planner_root)
            self.assertTrue((harbor_bundle / "eval-harbor/scripts/sync_to_gcp_vm.sh").is_file())
            self.assertTrue((harbor_bundle / "eval-harbor/scripts/run_on_gcp_vm.sh").is_file())

    def test_resolve_task_planner_root_via_env_and_path_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            isolated_repo = root / "isolated" / "agent_machinery"
            isolated_repo.mkdir(parents=True)
            planner = root / "custom-planner"
            (planner / "src" / "task_planner").mkdir(parents=True)
            (planner / "src" / "task_planner" / "cli.py").write_text("# cli\n", encoding="utf-8")
            (planner / "bin").mkdir()
            real_bin = planner / "bin" / "task-planner"
            real_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            real_bin.chmod(0o700)

            with patch.dict(os.environ, {"OMB_TASK_PLANNER_ROOT": str(planner)}, clear=True):
                self.assertEqual(runtime.resolve_task_planner_root(isolated_repo), planner)

            with patch.dict(os.environ, {"OMB_TASK_PLANNER_BIN": str(real_bin)}, clear=True):
                self.assertEqual(runtime.resolve_task_planner_root(isolated_repo), planner)

            wrapper_dir = root / "bin"
            wrapper_dir.mkdir()
            wrapper = wrapper_dir / "task-planner"
            wrapper.write_text(f"#!/bin/sh\nexec {real_bin} \"$@\"\n", encoding="utf-8")
            wrapper.chmod(0o700)
            with patch.dict(os.environ, {"PATH": str(wrapper_dir)}, clear=True):
                self.assertEqual(runtime.resolve_task_planner_root(isolated_repo), planner)

    def test_gcp_scripts_require_compose_umask_022_uv_tool_dir_and_gemini_key(self):
        setup_text = (SCRIPTS_ROOT / "setup_gcp_vm.sh").read_text(encoding="utf-8")
        self.assertIn("umask 022", setup_text)
        self.assertIn("docker-compose-v2", setup_text)
        self.assertIn("docker compose version", setup_text)
        self.assertIn('$(uv tool dir)/harbor/bin/python', setup_text)
        self.assertNotIn('${HOME}/.local/share/uv/tools/harbor/bin/python', setup_text)

        run_script = str(SCRIPTS_ROOT / "run_on_gcp_vm.sh")
        run_text = Path(run_script).read_text(encoding="utf-8")
        self.assertLess(run_text.index("VM_CREATE_ATTEMPTED=1"), run_text.index("gcloud compute instances create"))
        env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
        env["OPENAI_API_KEY"] = "sk-test-only"
        res = subprocess.run(
            ["bash", run_script, "smoke", "--project", "example-project"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("GEMINI_API_KEY", res.stderr)

    def test_run_on_gcp_vm_validates_auth_before_vm_and_never_deletes_existing_vm(self):
        run_script = str(SCRIPTS_ROOT / "run_on_gcp_vm.sh")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            gcloud_log = root / "gcloud.log"
            fake_gcloud = fake_bin / "gcloud"
            fake_gcloud.write_text(
                "#!/bin/sh\n"
                f"echo \"$*\" >> {gcloud_log}\n"
                "case \"$*\" in\n"
                "  *'instances describe'*) exit 0 ;;\n"
                "  *'instances create'*) echo 'ERROR: already exists' >&2; exit 1 ;;\n"
                "esac\n"
                "exit 0\n",
                encoding="utf-8",
            )
            fake_gcloud.chmod(0o700)
            planner_root = _ensure_task_planner_root(root)

            # 1) Invalid OMB_HARBOR_AUTH_DIR must fail with exit 2 at step [0/5] before calling gcloud at all
            empty_auth = root / "empty-auth"
            empty_auth.mkdir()
            env_bad_auth = dict(
                os.environ,
                PATH=f"{fake_bin}:{os.environ['PATH']}",
                OPENAI_API_KEY="sk-test",
                GEMINI_API_KEY="gem-test",
                OMB_HARBOR_AUTH_DIR=str(empty_auth),
                OMB_TASK_PLANNER_ROOT=str(planner_root),
            )
            res_auth = subprocess.run(
                ["bash", run_script, "smoke", "--project", "example-project", "--with-opencode-auth"],
                env=env_bad_auth, capture_output=True, text=True,
            )
            self.assertEqual(res_auth.returncode, 2, res_auth.stderr)
            self.assertFalse(gcloud_log.exists(), "gcloud must not be invoked when local auth staging fails")

            # 2) Existing VM name collision must exit without calling `instances delete`
            env_collision = dict(
                os.environ,
                PATH=f"{fake_bin}:{os.environ['PATH']}",
                OPENAI_API_KEY="sk-test",
                GEMINI_API_KEY="gem-test",
                OMB_TASK_PLANNER_ROOT=str(planner_root),
            )
            res_col = subprocess.run(
                ["bash", run_script, "smoke", "--project", "example-project", "--name", "existing-vm"],
                env=env_collision, capture_output=True, text=True,
            )
            self.assertEqual(res_col.returncode, 2)
            self.assertIn("already exists", res_col.stderr)
            logged = gcloud_log.read_text(encoding="utf-8")
            self.assertIn("instances describe existing-vm", logged)
            self.assertNotIn("instances create", logged)
            self.assertNotIn("instances delete", logged)

            # 3) Transient describe failure (not 'was not found') must abort before create/delete
            gcloud_log2 = root / "gcloud-err.log"
            fake_gcloud.write_text(
                "#!/bin/sh\n"
                f"echo \"$*\" >> {gcloud_log2}\n"
                "case \"$*\" in\n"
                "  *'instances describe'*) echo 'ERROR: network timeout' >&2; exit 1 ;;\n"
                "esac\n"
                "exit 0\n",
                encoding="utf-8",
            )
            res_err = subprocess.run(
                ["bash", run_script, "smoke", "--project", "example-project", "--name", "neterr-vm"],
                env=env_collision, capture_output=True, text=True,
            )
            self.assertEqual(res_err.returncode, 1)
            logged2 = gcloud_log2.read_text(encoding="utf-8")
            self.assertNotIn("instances create", logged2)
            self.assertNotIn("instances delete", logged2)

            # 4) Failed create when another run owns the VM (token mismatch) must NEVER delete that VM
            gcloud_log3 = root / "gcloud-race.log"
            state_file = root / "race.state"
            fake_gcloud.write_text(
                "#!/bin/sh\n"
                f"echo \"$*\" >> {gcloud_log3}\n"
                "case \"$*\" in\n"
                "  *'instances describe'*)\n"
                f"    if [ ! -f {state_file} ]; then echo 'ERROR: was not found' >&2; exit 1; fi\n"
                "    echo 'other-run-token'\n"
                "    exit 0\n"
                "    ;;\n"
                "  *'instances create'*)\n"
                f"    touch {state_file}\n"
                "    echo 'ERROR: connection reset' >&2\n"
                "    exit 1\n"
                "    ;;\n"
                "esac\n"
                "exit 0\n",
                encoding="utf-8",
            )
            res_race = subprocess.run(
                ["bash", run_script, "smoke", "--project", "example-project", "--name", "race-vm"],
                env=env_collision, capture_output=True, text=True,
            )
            self.assertEqual(res_race.returncode, 1)
            logged3 = gcloud_log3.read_text(encoding="utf-8")
            self.assertIn("instances create race-vm", logged3)
            self.assertNotIn("instances delete", logged3)
            self.assertIn("token mismatch", res_race.stderr)

            # 5) YAML truthy live_selector variants (True / yes / "true") inside a staged include_harbor=True bundle
            staged_bundle = root / "staged-bundle"
            runtime.stage(EVAL_ROOT.parent, staged_bundle, include_harbor=True, planner_root=planner_root)
            env_no_gem = {k: v for k, v in env_collision.items() if k != "GEMINI_API_KEY"}
            for idx, val in enumerate(("True", "yes", '"true"')):
                cap_job = staged_bundle / "eval-harbor" / "jobs" / f"tmp_case_check_{idx}.yaml"
                cap_job.write_text(f"agents:\n  - kwargs:\n      live_selector: {val}\n", encoding="utf-8")
                res_cap = subprocess.run(
                    ["bash", str(staged_bundle / "eval-harbor/scripts/run_on_gcp_vm.sh"),
                     str(cap_job), "--project", "example-project"],
                    env=env_no_gem, capture_output=True, text=True,
                )
                self.assertEqual(res_cap.returncode, 2, f"val={val}: {res_cap.stderr}")
                self.assertIn("GEMINI_API_KEY", res_cap.stderr)

            # 6) Verify staged include_harbor=True bundle itself passes critical tests (no missing fixture files)
            bundle_test_env = dict(
                os.environ,
                PYTHONPATH=f"{staged_bundle}/eval-harbor/src:{staged_bundle}/model-selector/src",
            )
            bundle_test_env.pop("OMB_TASK_PLANNER_ROOT", None)
            bundle_test_env.pop("OMB_TASK_PLANNER_BIN", None)
            res_bundle = subprocess.run(
                [sys.executable, "-B", "-m", "unittest",
                 "test_omb_harbor.RuntimeTests.test_fixed_trial_with_real_staged_tools_and_fixture_executor"],
                cwd=str(staged_bundle / "eval-harbor" / "test"),
                env=bundle_test_env, capture_output=True, text=True,
            )
            self.assertEqual(res_bundle.returncode, 0, res_bundle.stderr + res_bundle.stdout)

    def test_run_on_gcp_vm_with_codex_auth_allows_omitting_openai_api_key(self):
        run_script = str(SCRIPTS_ROOT / "run_on_gcp_vm.sh")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            gcloud_log = root / "gcloud.log"
            fake_gcloud = fake_bin / "gcloud"
            fake_gcloud.write_text(
                "#!/bin/sh\n"
                f"echo \"$*\" >> {gcloud_log}\n"
                "case \"$*\" in\n"
                "  *'instances describe'*) exit 0 ;;\n"
                "esac\n"
                "exit 0\n",
                encoding="utf-8",
            )
            fake_gcloud.chmod(0o700)
            planner_root = _ensure_task_planner_root(root)
            codex_auth = root / "codex-auth.json"
            codex_auth.write_text('{"tokens": {"access_token": "sub-tok"}}', encoding="utf-8")

            env_sub = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}
            env_sub.update({
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "GEMINI_API_KEY": "gem-test",
                "OMB_HARBOR_CODEX_AUTH_FILE": str(codex_auth),
                "OMB_TASK_PLANNER_ROOT": str(planner_root),
            })

            # Dry-run shows subscription mode and requires no OPENAI_API_KEY
            dry = subprocess.run(
                ["bash", run_script, "smoke", "--project", "example-project", "--with-codex-auth", "--dry-run"],
                env=env_sub, capture_output=True, text=True, check=True,
            )
            self.assertIn("Codex Auth   : enabled", dry.stdout)
            self.assertIn("not-required (codex-auth)", dry.stdout)

            # Invalid codex auth file fails locally at [0/5] before gcloud is called
            bad_auth = root / "bad-auth.json"
            bad_auth.write_text("not-json", encoding="utf-8")
            env_bad = dict(env_sub, OMB_HARBOR_CODEX_AUTH_FILE=str(bad_auth))
            res_bad = subprocess.run(
                ["bash", run_script, "smoke", "--project", "example-project", "--with-codex-auth"],
                env=env_bad, capture_output=True, text=True,
            )
            self.assertEqual(res_bad.returncode, 2)
            self.assertFalse(gcloud_log.exists())

            # Valid codex auth file passes local bundling without OPENAI_API_KEY and reaches VM describe check
            res_ok_pack = subprocess.run(
                ["bash", run_script, "smoke", "--project", "example-project", "--with-codex-auth", "--name", "existing-vm"],
                env=env_sub, capture_output=True, text=True,
            )
            self.assertEqual(res_ok_pack.returncode, 2)
            self.assertIn("already exists", res_ok_pack.stderr)
            self.assertTrue(gcloud_log.exists())

    def test_streamed_job_import_rejects_oversized_or_failed_transfer(self):
        from omb_runner import archive
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "results.tar.gz"
            with tarfile.open(source, "w:gz") as tf:
                tf.addfile(tarfile.TarInfo("run/task/result.json"))
            job = root / "run"
            payload = f"import sys; sys.stdout.buffer.write({source.read_bytes()!r})"
            with patch.object(archive, "MAX_ARCHIVE_BYTES", source.stat().st_size - 1):
                with self.assertRaisesRegex(ValueError, "compressed archive too large"):
                    extract_results.download(job, [sys.executable, "-c", payload])
            self.assertFalse(job.exists())
            with self.assertRaises(subprocess.CalledProcessError):
                extract_results.download(job, [sys.executable, "-c", payload + "; sys.exit(7)"])
            self.assertFalse(job.exists())
            extract_results.download(job, [sys.executable, "-c", payload])
            self.assertTrue((job / "task/result.json").is_file())
            with self.assertRaisesRegex(ValueError, "require a new job"):
                extract_results.download(job, ["missing-transfer-command"])


class CompareResultsTests(unittest.TestCase):
    def _write_trial(
        self,
        root: Path,
        trial_dir_name: str,
        *,
        task_name: str,
        agent_name: str,
        model_name: str,
        reward: float,
        cost_usd: float | None = None,
        omb_summary: dict | None = None,
    ) -> None:
        tdir = root / trial_dir_name
        tdir.mkdir(parents=True, exist_ok=True)
        result = {
            "task_name": task_name,
            "started_at": "2026-12-14T10:00:00Z",
            "finished_at": "2026-12-14T10:02:00Z",
            "agent_info": {"name": agent_name, "model_info": {"name": model_name}},
            "agent_result": {"cost_usd": cost_usd, "metadata": {}},
            "verifier_result": {"rewards": {"reward": reward}},
            "exception_info": None,
        }
        (tdir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        if omb_summary is not None:
            adir = tdir / "agent"
            adir.mkdir(exist_ok=True)
            (adir / "omb-harbor-summary.json").write_text(
                json.dumps(omb_summary), encoding="utf-8"
            )

    def test_early_failures_are_grouped_by_configured_arm(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            for arm in ("fixed", "routed"):
                target = job / arm / "result.json"
                target.parent.mkdir()
                target.write_text(json.dumps({
                    "task_name": "same_task", "config": {"agent": {"kwargs": {"arm": arm}}},
                    "agent_info": {"name": "omb-runner", "model_info": {"name": "same_model"}},
                    "exception_info": {"exception_type": "SetupError"},
                }))
            records = compare_results.load_trial_records(job)
            rows = compare_results.summarize_by_arm(records)
            self.assertEqual([(r["arm"], r["tasks"], r["pass_rate"]) for r in rows],
                             [("omb-runner:fixed", 1, 0.0), ("omb-runner:routed", 1, 0.0)])
            pair = ("omb-runner:fixed", "omb-runner:routed")
            self.assertEqual(compare_results.compute_paired_discordant(records, *pair)["both_fail"], 1)

    def test_duplicate_trials_are_rejected_in_both_aggregations(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            for index, reward in enumerate((0.0, 1.0)):
                self._write_trial(job, f"retry-{index}", task_name="same_task", agent_name="omb-runner",
                                  model_name="same_model", reward=reward, omb_summary={"arm": "fixed"})
            records = compare_results.load_trial_records(job)
            with self.assertRaisesRegex(ValueError, "duplicate benchmark sample"):
                compare_results.format_markdown_report(records)
            with self.assertRaisesRegex(ValueError, "duplicate benchmark sample"):
                compare_results.compute_paired_discordant(records, "omb-runner:fixed", "omb-runner:routed")

    def test_summary_and_paired_discordant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            # Task 1: Baseline false-done (failed), omb-fixed recovered via fix loop (passed)
            self._write_trial(
                job, "t1_a", task_name="django__1", agent_name="codex",
                model_name="gpt-6.3-astra", reward=0.0, cost_usd=1.20,
            )
            self._write_trial(
                job, "t1_b", task_name="django__1", agent_name="omb-runner",
                model_name="gpt-6.3-astra", reward=1.0, cost_usd=1.50,
                omb_summary={"arm": "fixed", "omb_state": "DONE", "retry_count": 1},
            )
            # Task 2: Both pass; omb-routed blocked (not reported done -> 0% false-done)
            self._write_trial(
                job, "t2_a", task_name="django__2", agent_name="codex",
                model_name="gpt-6.3-astra", reward=1.0, cost_usd=0.80,
            )
            self._write_trial(
                job, "t2_b", task_name="django__2", agent_name="omb-runner",
                model_name="gpt-6.3-astra", reward=1.0, cost_usd=0.90,
                omb_summary={"arm": "fixed", "omb_state": "DONE", "retry_count": 0},
            )
            self._write_trial(
                job, "t2_c", task_name="django__2", agent_name="omb-runner",
                model_name="gpt-6.3-astra", reward=0.0, cost_usd=0.30,
                omb_summary={"arm": "routed", "omb_state": "BLOCKED", "retry_count": 2},
            )

            records = compare_results.load_trial_records(job)
            summary = {row["arm"]: row for row in compare_results.summarize_by_arm(records)}
            self.assertAlmostEqual(summary["codex:gpt-6.3-astra"]["pass_rate"], 50.0)
            self.assertAlmostEqual(summary["codex:gpt-6.3-astra"]["false_done_rate"], 50.0)
            self.assertAlmostEqual(summary["omb-runner:fixed"]["pass_rate"], 100.0)
            self.assertAlmostEqual(summary["omb-runner:fixed"]["false_done_rate"], 0.0)
            self.assertEqual(summary["omb-runner:fixed"]["fix_loop_recovered"], 1)
            self.assertAlmostEqual(summary["omb-runner:routed"]["false_done_rate"], 0.0)

            paired = compare_results.compute_paired_discordant(
                records, "codex:gpt-6.3-astra", "omb-runner:fixed"
            )
            self.assertEqual(paired, {"paired_tasks": 2, "both_pass": 1, "both_fail": 0, "a_only": 0, "b_only": 1})
            report = compare_results.format_markdown_report(records)
            self.assertIn("Paired Discordant Counts", report)

    def test_invalid_reward_and_config_arm_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            # Harbor marked reward_valid=false despite reward=1.0 (e.g. ApiConnectionError)
            invalid_dir = job / "t_invalid"
            invalid_dir.mkdir()
            (invalid_dir / "result.json").write_text(json.dumps({
                "task_name": "django__1",
                "reward_valid": False,
                "config": {"agent": {"kwargs": {"arm": "fixed"}}},
                "agent_info": {"name": "omb-runner", "model_info": {"name": "gpt-6.3-astra"}},
                "agent_result": {"metadata": {"arm": "routed", "omb_state": "DONE"}},
                "verifier_result": {"rewards": {"reward": 1.0}},
                "exception_info": {
                    "exception_type": "ApiConnectionError",
                    "policy": {"has_valid_reward": False},
                },
            }), encoding="utf-8")
            (invalid_dir / "agent").mkdir()
            # Conflicting agent-writable summary claims 'routed', but Harbor config says 'fixed'
            (invalid_dir / "agent" / "omb-harbor-summary.json").write_text(json.dumps({
                "arm": "routed", "omb_state": "DONE", "retry_count": 0,
            }), encoding="utf-8")

            records = compare_results.load_trial_records(job)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].arm_label, "omb-runner:fixed")
            self.assertFalse(records[0].passed)
            self.assertFalse(records[0].reward_valid)
            rows = compare_results.summarize_by_arm(records)
            self.assertEqual(rows[0]["arm"], "omb-runner:fixed")
            self.assertEqual(rows[0]["invalid_rewards"], 1)
            self.assertEqual(rows[0]["scored_tasks"], 0)
            self.assertAlmostEqual(rows[0]["pass_rate"], 0.0)

            # Paired comparison must exclude pairs where either arm has reward_valid=False
            self._write_trial(
                job, "t_baseline", task_name="django__1", agent_name="codex",
                model_name="gpt-6.3-astra", reward=1.0, cost_usd=1.0,
            )
            records2 = compare_results.load_trial_records(job)
            paired = compare_results.compute_paired_discordant(
                records2, "codex:gpt-6.3-astra", "omb-runner:fixed"
            )
            self.assertEqual(paired["paired_tasks"], 0)

    def test_corrupt_result_fails_closed_and_untrusted_summary_types_are_validated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            # Valid result.json with boolean cost_usd and corrupt/non-dict agent summary
            tdir = job / "t_bad_summary"
            tdir.mkdir()
            (tdir / "result.json").write_text(json.dumps({
                "task_name": "sympy__1",
                "config": {"agent": {"kwargs": {"arm": "fixed"}}},
                "agent_info": {"name": "omb-runner", "model_info": {"name": "gpt-6.3-astra"}},
                "agent_result": {"cost_usd": True, "metadata": {"arm": "fixed", "omb_state": "DONE", "retry_count": "not-an-int"}},
                "verifier_result": {"rewards": {"reward": 1.0}},
            }), encoding="utf-8")
            (tdir / "agent").mkdir()
            (tdir / "agent" / "omb-harbor-summary.json").write_text('["not", "a", "dict"]', encoding="utf-8")
            records = compare_results.load_trial_records(job)
            self.assertEqual(len(records), 1)
            self.assertIsNone(records[0].cost_usd)
            self.assertEqual(records[0].retry_count, 0)

            # Corrupt result.json must raise ValueError instead of being silently dropped
            bad_dir = job / "t_corrupt"
            bad_dir.mkdir()
            (bad_dir / "result.json").write_text("{not valid json", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unreadable trial result"):
                compare_results.load_trial_records(job)

    def test_baseline_codex_cannot_be_reclassified_by_rogue_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            tdir = job / "t_codex"
            tdir.mkdir()
            (tdir / "result.json").write_text(json.dumps({
                "task_name": "django__1",
                "config": {"agent": {"name": "codex", "model_name": "openai/gpt-6.3-astra"}},
                "agent_info": {"name": "codex", "model_info": {"name": "gpt-6.3-astra"}},
                "agent_result": {"cost_usd": 1.0, "metadata": {"arm": "fixed", "omb_state": "DONE"}},
                "verifier_result": {"rewards": {"reward": 1.0}},
            }), encoding="utf-8")
            (tdir / "agent").mkdir()
            (tdir / "agent" / "omb-harbor-summary.json").write_text(json.dumps({
                "arm": "routed", "omb_state": "DONE", "retry_count": 3,
            }), encoding="utf-8")

            records = compare_results.load_trial_records(job)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].arm_label, "codex:gpt-6.3-astra")
            self.assertIsNone(records[0].omb_state)
            self.assertEqual(records[0].retry_count, 0)

    def test_unified_agent_import_path_size_cap_and_zero_scored_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            # Harbor 0.28 unified --agent stores import path in config.agent.name with import_path=None
            tdir = job / "t_unified"
            tdir.mkdir()
            (tdir / "result.json").write_text(json.dumps({
                "task_name": "django__1",
                "reward_valid": False,
                "config": {"agent": {"name": "omb_harbor.agent:OmbRunnerRoutedAgent", "import_path": None}},
                "agent_info": {"name": "omb-runner-routed", "model_info": {"name": "gpt-6.3-astra"}},
                "verifier_result": {"rewards": {"reward": 1.0}},
            }), encoding="utf-8")
            (tdir / "agent").mkdir()
            (tdir / "agent" / "omb-harbor-summary.json").write_text(json.dumps({
                "arm": "routed", "omb_state": "DONE", "retry_count": 1,
            }), encoding="utf-8")

            records = compare_results.load_trial_records(job)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].arm_label, "omb-runner:routed")
            self.assertEqual(records[0].omb_state, "DONE")
            self.assertEqual(records[0].retry_count, 1)

            # CLI must exit non-zero when all trials have reward_valid=False (0 scored trials)
            cli_res = subprocess.run(
                [sys.executable, "-I", str(SCRIPTS_ROOT / "compare_results.py"), str(job)],
                capture_output=True, text=True,
            )
            self.assertEqual(cli_res.returncode, 1)
            self.assertIn("zero valid scored trials", cli_res.stderr)

            # Oversized result.json must fail closed
            with patch.object(compare_results, "MAX_JSON_BYTES", 32):
                with self.assertRaisesRegex(ValueError, "unreadable trial result"):
                    compare_results.load_trial_records(job)


@unittest.skipUnless(importlib.util.find_spec("harbor") is not None, "harbor not installed in this python")
class HarborIntegrationTests(unittest.TestCase):
    def test_routed_agent_never_reads_home_credentials_by_default(self):
        from omb_harbor.agent import OmbRunnerAgent, OmbRunnerOptions

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp}, clear=True):
            path = Path(tmp) / ".local/share/opencode/auth.json"
            path.parent.mkdir(parents=True)
            path.write_text("{}")
            agent = SimpleNamespace(options=OmbRunnerOptions(arm="routed", enable_opencode=True),
                                    exec_as_root=AsyncMock(), _get_env=lambda key: key)
            environment = AsyncMock()
            asyncio.run(OmbRunnerAgent.configure(agent, environment))
            environment.upload_file.assert_not_awaited()
            environment.upload_dir.assert_not_awaited()
            env = OmbRunnerAgent._runtime_env(agent)
            self.assertNotIn("OPENGATEWAY_API_KEY", env)
            self.assertNotIn("GEMINI_API_KEY", env)
            self.assertNotIn("AWS_ACCESS_KEY_ID", env)
            self.assertEqual(env["CODEX_HOME"], "/tmp/omb-harbor/codex-home")
            self.assertEqual(env["OMB_RUNNER_STATE_DIR"], "/tmp/omb-harbor/state")
            self.assertEqual(env["OMB_IGNORE_HOST_ENV"], "1")
            self.assertEqual(env["CODEX_API_KEY"], env["OPENAI_API_KEY"])
            os.environ["OMB_HARBOR_AUTH_DIR"] = str(path.parent)
            asyncio.run(OmbRunnerAgent.configure(agent, environment))
            environment.upload_file.assert_awaited_once_with(path, "/root/.local/share/opencode/auth.json")

    def test_codex_home_files_configure_non_interactive_container_access(self):
        from omb_harbor.agent import _build_codex_home_files

        minimal = _build_codex_home_files({})
        self.assertEqual(set(minimal.keys()), {"config.toml"})
        self.assertIn('approval_policy = "never"', minimal["config.toml"])
        self.assertIn('sandbox_mode = "danger-full-access"', minimal["config.toml"])
        self.assertNotIn("openai_base_url", minimal["config.toml"])

        with_key = _build_codex_home_files({
            "OPENAI_API_KEY": "sk-test-token",
            "OPENAI_BASE_URL": "https://api.example.test/v1",
        })
        self.assertEqual(set(with_key.keys()), {"config.toml", "auth.json"})
        self.assertIn('openai_base_url = "https://api.example.test/v1"', with_key["config.toml"])
        self.assertEqual(json.loads(with_key["auth.json"]), {"OPENAI_API_KEY": "sk-test-token"})

    def test_codex_subscription_auth_json_overrides_api_key_in_runtime_env(self):
        from harbor.agents.installed.base import AgentAuthenticationError
        from omb_harbor.agent import OmbRunnerAgent, OmbRunnerOptions, _build_codex_home_files, _resolve_codex_auth_file

        with tempfile.TemporaryDirectory() as tmp:
            auth_path = Path(tmp) / "auth.json"
            payload = '{"tokens": {"access_token": "chatgpt-pro-token"}}'
            auth_path.write_text(payload, encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_AUTH_JSON_PATH": str(auth_path)}, clear=True):
                agent = SimpleNamespace(
                    options=OmbRunnerOptions(arm="fixed"),
                    _get_env=lambda key: "sk-should-not-forward" if key == "OPENAI_API_KEY" else None,
                )
                env = OmbRunnerAgent._runtime_env(agent)
                self.assertNotIn("OPENAI_API_KEY", env)
                self.assertNotIn("CODEX_API_KEY", env)
                self.assertEqual(_resolve_codex_auth_file(agent.options), auth_path)
                files = _build_codex_home_files(env, codex_auth_json=auth_path.read_text(encoding="utf-8"))
                self.assertEqual(json.loads(files["auth.json"]), {"tokens": {"access_token": "chatgpt-pro-token"}})

            link_path = Path(tmp) / "link.json"
            link_path.symlink_to(auth_path)
            with patch.dict(os.environ, {"CODEX_AUTH_JSON_PATH": str(link_path)}, clear=True):
                with self.assertRaises(AgentAuthenticationError):
                    _resolve_codex_auth_file(OmbRunnerOptions(arm="fixed"))
            with self.assertRaises(AgentAuthenticationError):
                _build_codex_home_files({}, codex_auth_json="[]")

    def test_routed_requires_live_selector_and_scrubs_credentials(self):
        from pathlib import PurePosixPath
        from harbor.agents.installed.base import AgentAuthenticationError
        from harbor.models.agent.context import AgentContext
        from omb_harbor.agent import OmbRunnerAgent, OmbRunnerOptions

        exec_as_root = AsyncMock()
        environment = AsyncMock()
        environment.exec = AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="/testbed\n"))
        agent = SimpleNamespace(
            options=OmbRunnerOptions(arm="routed", catalog_mode="synthetic", enable_opencode=True, live_selector=False),
            model_name="openai/gpt-6.3-astra",
            environment_logs_dir=PurePosixPath("/logs/agent"),
            render_instruction=lambda s: s,
            exec_as_agent=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="/testbed\n")),
            exec_as_root=exec_as_root,
            _get_env=lambda key: "sk-test" if key == "OPENAI_API_KEY" else None,
            _staged_opencode_paths=["/root/.local/share/opencode/auth.json"],
        )
        agent._runtime_env = lambda: OmbRunnerAgent._runtime_env(agent)
        agent._scrub_credentials = lambda env, **kw: OmbRunnerAgent._scrub_credentials(agent, env, **kw)
        with self.assertRaisesRegex(AgentAuthenticationError, "live_selector=True"):
            asyncio.run(OmbRunnerAgent.run(agent, "fix bug", environment, AgentContext()))
        scrub_cmds = [call.kwargs["command"] for call in exec_as_root.await_args_list]
        self.assertTrue(any("/root/.local/share/opencode/auth.json" in c for c in scrub_cmds))

    def test_run_maps_quota_auth_and_blocked_exits_and_kills_on_cancel(self):
        from pathlib import PurePosixPath
        from harbor.agents.installed.base import (
            AgentAuthenticationError,
            ApiRateLimitError,
            NonZeroAgentExitCodeError,
        )
        from harbor.models.agent.context import AgentContext
        from omb_harbor.agent import OmbRunnerAgent, OmbRunnerOptions

        for exit_code, summary_obj, expected_exc in (
            (10, {"arm": "fixed", "omb_state": "PAUSED_QUOTA", "pause_reason": "quota_exhausted"}, ApiRateLimitError),
            (1, {"arm": "fixed", "omb_state": "BLOCKED", "pause_reason": None,
                 "last_transition_reason": "all_candidates_auth_error", "auth_error": True}, AgentAuthenticationError),
            (11, {"arm": "fixed", "omb_state": "PAUSED_APPROVAL", "pause_reason": "awaiting_authorization",
                  "auth_error": False}, NonZeroAgentExitCodeError),
            (1, {"arm": "fixed", "omb_state": "BLOCKED", "pause_reason": None, "auth_error": False}, NonZeroAgentExitCodeError),
        ):
            async def fake_exec(command="", env=None):
                if "trial_summary.py" in command:
                    return SimpleNamespace(return_code=0, stdout=json.dumps(summary_obj))
                if "omb-runner" in command:
                    return SimpleNamespace(return_code=exit_code, stdout="")
                return SimpleNamespace(return_code=0, stdout="")

            environment = AsyncMock()
            environment.exec = AsyncMock(side_effect=fake_exec)
            agent = SimpleNamespace(
                options=OmbRunnerOptions(arm="fixed", enable_opencode=False),
                model_name="openai/gpt-6.3-astra",
                environment_logs_dir=PurePosixPath("/logs/agent"),
                render_instruction=lambda s: s,
                exec_as_agent=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="/testbed\n")),
                exec_as_root=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="")),
                _get_env=lambda key: "sk-test" if key == "OPENAI_API_KEY" else None,
                _staged_opencode_paths=[],
            )
            agent._runtime_env = lambda: OmbRunnerAgent._runtime_env(agent)
            agent._scrub_credentials = lambda env, **kw: OmbRunnerAgent._scrub_credentials(agent, env, **kw)
            with self.assertRaises(expected_exc):
                asyncio.run(OmbRunnerAgent.run(agent, "fix bug", environment, AgentContext()))

        # Cancellation mid-exec must terminate the recorded /tmp/omb-harbor/runner.pid process group
        cancel_root_cmds = []

        async def cancel_exec(command="", env=None):
            if "omb-runner" in command and "runner.pid" in command:
                raise asyncio.CancelledError("timeout")
            return SimpleNamespace(return_code=0, stdout="")

        async def capture_cancel_root(env, *, command):
            cancel_root_cmds.append(command)
            return SimpleNamespace(return_code=0, stdout="")

        env_cancel = AsyncMock()
        env_cancel.exec = AsyncMock(side_effect=cancel_exec)
        agent_cancel = SimpleNamespace(
            options=OmbRunnerOptions(arm="fixed", enable_opencode=False),
            model_name="openai/gpt-6.3-astra",
            environment_logs_dir=PurePosixPath("/logs/agent"),
            render_instruction=lambda s: s,
            exec_as_agent=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="/testbed\n")),
            exec_as_root=capture_cancel_root,
            _get_env=lambda key: "sk-test" if key == "OPENAI_API_KEY" else None,
            _staged_opencode_paths=[],
        )
        agent_cancel._runtime_env = lambda: OmbRunnerAgent._runtime_env(agent_cancel)
        agent_cancel._scrub_credentials = lambda env, **kw: OmbRunnerAgent._scrub_credentials(agent_cancel, env, **kw)
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(OmbRunnerAgent.run(agent_cancel, "fix bug", env_cancel, AgentContext()))
        self.assertTrue(any("runner.pid" in c and "kill -TERM" in c for c in cancel_root_cmds))

    def test_configure_and_early_run_failures_scrub_only_staged_opencode_credentials(self):
        from pathlib import PurePosixPath
        from harbor.models.agent.context import AgentContext
        from omb_harbor.agent import OmbRunnerAgent, OmbRunnerOptions

        with tempfile.TemporaryDirectory() as tmp:
            auth_dir = Path(tmp)
            (auth_dir / "opencode.json").write_text("{}", encoding="utf-8")
            (auth_dir / "auth.json").write_text('{"key": "secret"}', encoding="utf-8")

            calls = []

            async def cancel_on_auth_chmod(env, *, command):
                calls.append(command)
                if command.startswith("chmod 600 /root/.local/share/opencode/auth.json"):
                    raise asyncio.CancelledError("cancelled during configure")
                return SimpleNamespace(return_code=0, stdout="")

            agent = SimpleNamespace(
                options=OmbRunnerOptions(
                    arm="routed",
                    enable_opencode=True,
                    opencode_config_dir=str(auth_dir),
                    opencode_auth_file=str(auth_dir / "auth.json"),
                ),
                exec_as_root=cancel_on_auth_chmod,
            )
            agent._scrub_credentials = lambda env, **kw: OmbRunnerAgent._scrub_credentials(agent, env, **kw)
            environment = AsyncMock()
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(OmbRunnerAgent.configure(agent, environment))
            self.assertTrue(any("opencode auth import --standalone /root/.local/share/opencode/auth.json" in c for c in calls))
            self.assertTrue(any(
                "/root/.local/share/opencode/auth.json" in c
                and "/root/.local/share/opencode/opencode.db" in c
                and "/root/.config/opencode/opencode.json" in c
                for c in calls
            ))

        # When configure() staged NO OpenCode credentials, run() failure must NOT delete pre-existing OpenCode paths
        early_calls = []

        async def record_root(env, *, command):
            early_calls.append(command)
            return SimpleNamespace(return_code=0, stdout="")

        agent_early = SimpleNamespace(
            options=OmbRunnerOptions(arm="fixed", enable_opencode=True),
            model_name="openai/gpt-6.3-astra",
            environment_logs_dir=PurePosixPath("/logs/agent"),
            render_instruction=lambda s: s,
            exec_as_agent=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="relative/path\n")),
            exec_as_root=record_root,
            _get_env=lambda key: "sk-test" if key == "OPENAI_API_KEY" else None,
            _staged_opencode_paths=[],
        )
        agent_early._runtime_env = lambda: OmbRunnerAgent._runtime_env(agent_early)
        agent_early._scrub_credentials = lambda env, **kw: OmbRunnerAgent._scrub_credentials(agent_early, env, **kw)
        with self.assertRaisesRegex(RuntimeError, "invalid benchmark checkout"):
            asyncio.run(OmbRunnerAgent.run(agent_early, "fix bug", AsyncMock(), AgentContext()))
        self.assertFalse(any("/root/.local/share/opencode/auth.json" in c for c in early_calls))

    def test_run_scrubs_credentials_on_post_upload_setup_failure(self):
        from pathlib import PurePosixPath
        from harbor.models.agent.context import AgentContext
        from omb_harbor.agent import OmbRunnerAgent, OmbRunnerOptions

        calls = []

        async def fake_exec_as_root(env, *, command):
            calls.append(command)
            if command.startswith("chmod 700 /tmp/omb-harbor/codex-home"):
                raise RuntimeError("chmod failed")
            return SimpleNamespace(return_code=0, stdout="")

        environment = AsyncMock()
        environment.exec = AsyncMock(return_value=SimpleNamespace(return_code=0, stdout=""))
        agent = SimpleNamespace(
            options=OmbRunnerOptions(arm="fixed", enable_opencode=True),
            model_name="openai/gpt-6.3-astra",
            environment_logs_dir=PurePosixPath("/logs/agent"),
            render_instruction=lambda s: s,
            exec_as_agent=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="/testbed\n")),
            exec_as_root=fake_exec_as_root,
            _get_env=lambda key: "sk-test" if key == "OPENAI_API_KEY" else None,
            _staged_opencode_paths=["/root/.local/share/opencode/auth.json"],
        )
        agent._runtime_env = lambda: OmbRunnerAgent._runtime_env(agent)
        agent._scrub_credentials = lambda env, **kw: OmbRunnerAgent._scrub_credentials(agent, env, **kw)
        with self.assertRaisesRegex(RuntimeError, "chmod failed"):
            asyncio.run(OmbRunnerAgent.run(agent, "fix bug", environment, AgentContext()))
        self.assertTrue(any("chown -R 0:0 /tmp/omb-harbor" in c for c in calls))
        self.assertTrue(any("/tmp/omb-harbor/codex-home/auth.json" in c and "/root/.local/share/opencode/auth.json" in c for c in calls))

    def test_routed_review_fallback_and_target_python_probe(self):
        from pathlib import PurePosixPath
        from harbor.models.agent.context import AgentContext
        from omb_harbor.agent import OmbRunnerAgent, OmbRunnerOptions

        exec_cmds: list[tuple[str, dict | None]] = []
        uploaded: dict[str, str] = {}

        async def fake_upload_file(src, dst):
            uploaded[str(dst)] = Path(src).read_text(encoding="utf-8")

        async def fake_exec(command="", env=None):
            exec_cmds.append((command, env))
            if "for p in /opt/miniconda3/envs/testbed/bin/python" in command:
                return SimpleNamespace(return_code=0, stdout="/opt/miniconda3/envs/testbed/bin/python\n")
            if "trial_summary.py" in command:
                if " 11" in command:
                    return SimpleNamespace(
                        return_code=0,
                        stdout=json.dumps({
                            "arm": "routed",
                            "omb_state": "PAUSED_APPROVAL",
                            "last_transition_reason": "selector_needs_review",
                            "pause_reason": "needs_review",
                            "exit_code": 11,
                        }),
                    )
                return SimpleNamespace(
                    return_code=0,
                    stdout=json.dumps({
                        "arm": "routed",
                        "omb_state": "DONE",
                        "last_transition_reason": "gate_passed",
                        "selected_profile": "codex-tier3",
                        "exit_code": 0,
                    }),
                )
            if "plan-fallback.json" in command:
                return SimpleNamespace(return_code=0, stdout="")
            if "omb-runner" in command and "--live-selector" in command:
                return SimpleNamespace(return_code=11, stdout="")
            return SimpleNamespace(return_code=0, stdout="")

        environment = AsyncMock()
        environment.exec = AsyncMock(side_effect=fake_exec)
        environment.upload_dir = AsyncMock()
        environment.upload_file = AsyncMock(side_effect=fake_upload_file)
        ctx = AgentContext()
        agent = SimpleNamespace(
            options=OmbRunnerOptions(arm="routed", catalog_mode="synthetic", enable_opencode=False, live_selector=True),
            model_name="openai/gpt-6.3-astra",
            environment_logs_dir=PurePosixPath("/logs/agent"),
            render_instruction=lambda s: s,
            exec_as_agent=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="/testbed\n")),
            exec_as_root=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="")),
            _get_env=lambda key: "gem-test" if key == "GEMINI_API_KEY" else ("sk-test" if key == "OPENAI_API_KEY" else None),
            _staged_opencode_paths=[],
        )
        agent._runtime_env = lambda: OmbRunnerAgent._runtime_env(agent)
        agent._scrub_credentials = lambda env, **kw: OmbRunnerAgent._scrub_credentials(agent, env, **kw)
        asyncio.run(OmbRunnerAgent.run(agent, "fix bug", environment, ctx))

        self.assertIn("/tmp/omb-harbor/plan-fallback.json", uploaded)
        fb_plan = json.loads(uploaded["/tmp/omb-harbor/plan-fallback.json"])
        self.assertEqual(fb_plan["tasks"][0]["requested_profile"], "codex-tier3")

        fb_calls = [(c, e) for c, e in exec_cmds if "plan-fallback.json" in c]
        self.assertEqual(len(fb_calls), 1)
        self.assertNotIn("--live-selector", fb_calls[0][0])
        self.assertEqual(fb_calls[0][1]["OMB_TARGET_PYTHON_BIN"], "/opt/miniconda3/envs/testbed/bin/python")
        self.assertEqual(fb_calls[0][1]["OMB_CODEX_NO_SANDBOX"], "1")
        self.assertEqual(fb_calls[0][1]["OMB_MAX_PARALLEL_VERIFIERS"], "3")

        self.assertTrue(ctx.metadata["selector_review_fallback"])
        self.assertEqual(ctx.metadata["selector_review_reason"], "selector_needs_review")
        self.assertEqual(ctx.metadata["selector_review_fallback_profile"], "codex-tier3")
        self.assertTrue(any("omb-harbor-summary.json" in c and "selector_review_fallback" in c for c, _ in exec_cmds))

        # Ignore /opt/omb-python/bin/python and non-python paths from probe
        for bad_out in ("/opt/omb-python/bin/python\n", "/testbed\n"):
            seen_env = {}

            async def bad_probe_exec(command="", env=None, _out=bad_out):
                if "for p in /opt/miniconda3/envs/testbed/bin/python" in command:
                    return SimpleNamespace(return_code=0, stdout=_out)
                if "omb-runner" in command:
                    seen_env.update(env or {})
                    return SimpleNamespace(return_code=0, stdout="")
                if "trial_summary.py" in command:
                    return SimpleNamespace(return_code=0, stdout=json.dumps({"omb_state": "DONE"}))
                return SimpleNamespace(return_code=0, stdout="")

            env2 = AsyncMock()
            env2.exec = AsyncMock(side_effect=bad_probe_exec)
            agent2 = SimpleNamespace(
                options=OmbRunnerOptions(arm="fixed", enable_opencode=False),
                model_name="openai/gpt-6.3-astra",
                environment_logs_dir=PurePosixPath("/logs/agent"),
                render_instruction=lambda s: s,
                exec_as_agent=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="/testbed\n")),
                exec_as_root=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="")),
                _get_env=lambda key: "sk-test" if key == "OPENAI_API_KEY" else None,
                _staged_opencode_paths=[],
            )
            agent2._runtime_env = lambda: OmbRunnerAgent._runtime_env(agent2)
            agent2._scrub_credentials = lambda env, **kw: OmbRunnerAgent._scrub_credentials(agent2, env, **kw)
            asyncio.run(OmbRunnerAgent.run(agent2, "fix bug", env2, AgentContext()))
            self.assertNotIn("OMB_TARGET_PYTHON_BIN", seen_env)

    def test_install_symlinks_codex_and_opencode_unconditionally_and_avoids_pythonpath_leak(self):
        from omb_harbor.agent import OmbRunnerAgent, OmbRunnerOptions

        root_cmds = []

        async def capture_root(env, *, command):
            root_cmds.append(command)
            return SimpleNamespace(return_code=0, stdout="")

        with tempfile.TemporaryDirectory() as tmp:
            planner_root = _ensure_task_planner_root(Path(tmp))
            with patch.dict(os.environ, {"OMB_TASK_PLANNER_ROOT": str(planner_root)}):
                agent = SimpleNamespace(
                    options=OmbRunnerOptions(arm="routed", enable_opencode=True, machinery_root=str(EVAL_ROOT.parent)),
                    ensure_system_dependencies=AsyncMock(),
                    exec_as_root=capture_root,
                )
                environment = AsyncMock()
                asyncio.run(OmbRunnerAgent.install(agent, environment))
        codex_step = next(c for c in root_cmds if "@openai/codex@latest" in c)
        self.assertIn("CODEX_BIN=", codex_step)
        self.assertIn("/usr/local/bin/codex --version", codex_step)
        self.assertLess(codex_step.index("fi; CODEX_BIN="), codex_step.index("ln -sf \"$CODEX_BIN\" /usr/local/bin/codex"))

        opencode_step = next(c for c in root_cmds if "opencode-ai@latest" in c)
        self.assertIn("https://opencode.ai/v2/install", opencode_step)
        self.assertIn("nvm.sh", opencode_step)
        self.assertIn("npm prefix -g", opencode_step)
        self.assertLess(opencode_step.index("fi; OPENCODE_BIN="), opencode_step.index("ln -sf \"$OPENCODE_BIN\" /usr/local/bin/opencode"))
        self.assertIn("/usr/local/bin/opencode --version", opencode_step)
        for flag in ("--standalone", "--archived", "--auto"):
            self.assertIn(flag, opencode_step)

        wrapper_step = next(c for c in root_cmds if "/usr/local/bin/omb-runner" in c)
        self.assertIn("chown -R 0:0 /opt/agent_machinery", wrapper_step)
        self.assertNotIn("export PYTHONPATH", wrapper_step)
        self.assertIn("/opt/agent_machinery/runner/bin/omb-runner", wrapper_step)

    def test_job_configs_validate_against_harbor_schema(self) -> None:
        import yaml
        from harbor.agents.factory import AgentFactory
        from harbor.models.job.config import JobConfig
        from omb_harbor.agent import OmbRunnerAgent, OmbRunnerFixedAgent, OmbRunnerRoutedAgent

        self.assertEqual(OmbRunnerAgent.name(), "omb-runner")
        self.assertEqual(OmbRunnerFixedAgent.name(), "omb-runner-fixed")
        self.assertEqual(OmbRunnerRoutedAgent.name(), "omb-runner-routed")
        # Arm-specific subclasses lock arm defaults and reject mismatches
        from pydantic import ValidationError
        self.assertEqual(OmbRunnerFixedAgent.options_model().arm, "fixed")
        self.assertEqual(OmbRunnerRoutedAgent.options_model().arm, "routed")
        with self.assertRaises(ValidationError):
            OmbRunnerFixedAgent.options_model(arm="routed")
        with self.assertRaises(ValidationError):
            OmbRunnerRoutedAgent.options_model(arm="fixed")
        with tempfile.TemporaryDirectory() as tmp:
            for cfg_name in ("pilot_swebench_3arm.yaml", "smoke_swebench_1task.yaml"):
                raw = yaml.safe_load((EVAL_ROOT / "jobs" / cfg_name).read_text(encoding="utf-8"))
                cfg = JobConfig.model_validate(raw)
                self.assertEqual(len(cfg.agents), 3)
                self.assertEqual(cfg.datasets[0].name, "swebench-verified")
                self.assertEqual(cfg.datasets[0].version, "1.0")
                custom_names = []
                for agent_cfg in cfg.agents:
                    if agent_cfg.import_path:
                        agent = AgentFactory.create_agent_from_config(agent_cfg, logs_dir=Path(tmp))
                        custom_names.append(agent.name())
                self.assertEqual(custom_names, ["omb-runner-fixed", "omb-runner-routed"])
            for cfg_name in ("smoke_swebenchpro_1task.yaml", "pilot_swebenchpro_2arm.yaml"):
                raw = yaml.safe_load((EVAL_ROOT / "jobs" / cfg_name).read_text(encoding="utf-8"))
                cfg = JobConfig.model_validate(raw)
                self.assertEqual(len(cfg.agents), 2)
                self.assertEqual(cfg.datasets[0].name, "swebenchpro")
                self.assertEqual(cfg.datasets[0].version, "1.0")
                custom_names = []
                for agent_cfg in cfg.agents:
                    if agent_cfg.import_path:
                        agent = AgentFactory.create_agent_from_config(agent_cfg, logs_dir=Path(tmp))
                        custom_names.append(agent.name())
                        self.assertEqual(agent_cfg.override_timeout_sec, 4800)
                self.assertEqual(custom_names, ["omb-runner-routed"])
                if cfg_name == "pilot_swebenchpro_2arm.yaml":
                    self.assertEqual(len(cfg.datasets[0].task_names), 15)


if __name__ == "__main__":
    unittest.main()
