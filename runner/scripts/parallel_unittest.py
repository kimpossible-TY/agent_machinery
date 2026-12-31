"""Run the Runner PR suite as one unittest command with two isolated workers.

The policy loads this driver from the base commit. Workers inherit the gate's
process group and deadline. Only the coordinator emits a unittest summary.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
import unittest


# Approximate module seconds from a serial run. Hints never select tests.
SECONDS = {
    "test_policy_comparison": 218, "test_merge_policy_gate": 148,
    "test_cli_runner": 68, "test_spec_successors": 59, "test_merge_gui": 39,
    "test_code_tester": 35, "test_gui_verifiers": 27, "test_reader_invariants": 16,
    "test_repo_profiles_and_push_gate": 14, "test_special_verifiers": 11,
    "test_verifying_phase2": 9, "test_check_dead_assets_css": 9,
}
EVENTS = ("errors", "failures", "skipped", "expectedFailures", "unexpectedSuccesses")


def partition(inventory):
    # Keep an entire span together when discovery re-exports another module's
    # tests. Filtering out an intervening class could otherwise join fixtures.
    last = {module: i for i, (module, _) in enumerate(inventory)}
    spans = []
    start = end = 0
    for i, (module, _) in enumerate(inventory):
        end = max(end, last[module])
        if i == end:
            modules = {mod for mod, _ in inventory[start:i + 1]}
            cost = sum(SECONDS.get(mod, 1) for mod in modules)
            spans.append((cost, start, end + 1))
            start = i + 1
    groups, costs = [[], []], [0, 0]
    for cost, start, stop in sorted(spans, reverse=True):
        slot = 0 if costs[0] <= costs[1] else 1
        groups[slot].extend(range(start, stop))
        costs[slot] += cost
    return [sorted(group) for group in groups]


def cases(suite):
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from cases(case)
        else:
            yield case


def worker(slot, output):
    sys.path[:0] = [str(Path.cwd()), str(Path("src").resolve())]
    loader = unittest.TestLoader()
    tests = list(cases(loader.discover("test")))
    if loader.errors or not tests:
        raise RuntimeError(loader.errors or "empty discovery")
    inventory = [[type(t).__module__, t.id()] for t in tests]
    indices = partition(inventory)[slot]
    completed = []

    class Trace(unittest.TestResult):
        def stopTest(self, test):
            super().stopTest(test)
            i = indices[len(completed)]
            if test is not tests[i] or test.id() != inventory[i][1]:
                raise RuntimeError("test order changed")
            completed.append(i)

    result = Trace()
    unittest.TestSuite(tests[i] for i in indices).run(result)
    events = {key: [[str(t), detail] for t, detail in getattr(result, key)] for key in EVENTS[:-1]}
    events["unexpectedSuccesses"] = [str(t) for t in result.unexpectedSuccesses]
    data = dict(inventory=inventory, completed=completed, count=result.testsRun, events=events)
    output.write_text(json.dumps(data), encoding="utf-8")


def combine(parts, result):
    inventory = parts[0]["inventory"]
    if not inventory or len(parts) != 2:
        raise ValueError("missing test inventory or worker")
    for data, expected in zip(parts, partition(inventory), strict=True):
        if (data["inventory"] != inventory or data["completed"] != expected
                or data["count"] != len(expected) or set(data["events"]) != set(EVENTS)):
            raise ValueError("inconsistent discovery or incomplete test run")
        for key in EVENTS:
            getattr(result, key).extend(data["events"][key])
        result.testsRun += data["count"]
    if result.testsRun != len(inventory) or len(result.skipped) >= result.testsRun:
        raise ValueError("missing or entirely skipped suite")


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def check_checkout(repo, revision):
    if (git("-C", str(repo), "rev-parse", "HEAD") != revision
            or git("-C", str(repo), "status", "--porcelain", "--untracked-files=all")):
        raise RuntimeError("candidate checkout changed")


def prepare(root, revision):
    home, tmp, repo = (root / name for name in ("home", "tmp", "repo"))
    home.mkdir(parents=True)
    tmp.mkdir()
    git("clone", "-q", "--template=", "--no-hardlinks", "--no-checkout", "..", str(repo))
    git("-C", str(repo), "checkout", "-q", "--detach", revision)
    check_checkout(repo, revision)
    env = dict(PATH=os.environ["PATH"], HOME=str(home), TMPDIR=str(tmp),
               PYTHONPATH="src", PYTHONDONTWRITEBYTECODE="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0", AGENT_MACHINERY_ROOT=str(repo),
               OMB_COMMON_BIN=str(repo / "common-tools/bin/omb-common"))
    for key in ("LANG", "LC_ALL", "ELAN_HOME", "OMB_EGM_PLUGIN_ROOT"):
        if key in os.environ:
            env[key] = os.environ[key]
    if (Path.home() / ".elan").is_dir():
        env.setdefault("ELAN_HOME", str(Path.home() / ".elan"))
    for version in ("0.1.1", "0.2.0"):
        plugin = Path.home() / ".codex/plugins/cache/openai-curated-remote/egm" / version
        if ((plugin / "agents/codebase_details.md").is_file()
                and (plugin / "resources/document_standards").is_dir()):
            env.setdefault("OMB_EGM_PLUGIN_ROOT", str(plugin))
    return repo / "runner", env


def run_workers(result):
    revision = git("rev-parse", "--verify", "HEAD")
    check_checkout("..", revision)
    with tempfile.TemporaryDirectory(prefix="pr-") as directory:
        roots = [Path(directory) / str(i) for i in range(2)]
        prepared = [prepare(root, revision) for root in roots]
        # Repeat the exact base driver (-c source) even if the candidate edits it.
        if "-c" in sys.orig_argv:
            driver = ["-c", sys.orig_argv[sys.orig_argv.index("-c") + 1]]
        else:
            driver = [str(Path(__file__).resolve())]
        children = []
        try:
            for i, (cwd, env) in enumerate(prepared):
                cmd = [sys.executable, "-I", "-B", *driver, str(i), str(roots[i] / "result.json")]
                with (roots[i] / "output").open("wb") as log:
                    children.append(subprocess.Popen(cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT))
            codes = [p.wait() for p in children]
        finally:
            for p in children:
                if p.poll() is None:
                    p.kill()
                    p.wait()
            for root in roots:
                log = root / "output"
                if log.exists():
                    print(log.read_text(errors="replace"), file=sys.stderr)
        if any(codes):
            raise RuntimeError(f"unconfirmed worker exits: {codes}")
        check_checkout("..", revision)
        parts = []
        for root in roots:
            check_checkout(root / "repo", revision)
            parts.append(json.loads((root / "result.json").read_text(encoding="utf-8")))
        combine(parts, result)
        for i, part in enumerate(parts):
            print(f"worker {i + 1}: {part['count']} tests at {revision}", file=sys.stderr)


class CombinedResult(unittest.TextTestResult):
    def getDescription(self, test):
        # Workers serialize the original descriptions and formatted tracebacks.
        return test


def main():
    if len(sys.argv) == 3:
        worker(int(sys.argv[1]), Path(sys.argv[2]))
        return 0
    # A normal local PR review can include uncommitted edits. Cloning HEAD
    # would silently omit them. Choose serial before starting either worker.
    if git("status", "--porcelain", "--untracked-files=all"):
        os.environ["PYTHONPATH"] = "src"
        os.execl(sys.executable, sys.executable, "-B", "-m", "unittest", "discover", "-s", "test")
    result = unittest.TextTestRunner(resultclass=CombinedResult).run(run_workers)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
