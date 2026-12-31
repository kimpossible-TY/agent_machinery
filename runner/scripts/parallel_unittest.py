"""Run the Runner PR suite as one unittest command with two isolated workers.

The policy loads this driver from the base commit. Workers inherit the gate's
process group and deadline. Only the coordinator emits a unittest summary.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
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
MAX_LOG_BYTES = 16 * 1024 * 1024
_LOG_CHUNK_BYTES = 65536
_FIXTURE_PREFIXES = ("setUpClass (", "setUpModule (")
_TERMINATION_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGINT", "SIGHUP") if hasattr(signal, name)
)


class Terminated(BaseException):
    def __init__(self, signum):
        super().__init__(f"terminated by signal {signum}")
        self.signum = signum


@contextmanager
def handle_termination():
    previous = {sig: signal.getsignal(sig) for sig in _TERMINATION_SIGNALS}

    def _on_signal(signum, _frame):
        for sig in _TERMINATION_SIGNALS:
            signal.signal(sig, signal.SIG_IGN)
        raise Terminated(signum)

    for sig in _TERMINATION_SIGNALS:
        signal.signal(sig, _on_signal)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def partition(inventory):
    # Keep an entire span together when discovery re-exports another module's
    # tests or a custom suite spans modules. Filtering out an intervening
    # class could otherwise join unrelated fixtures.
    last = {}
    for i, entry in enumerate(inventory):
        for module in entry[0]:
            last[module] = i
    spans = []
    start = end = 0
    for i, entry in enumerate(inventory):
        for module in entry[0]:
            end = max(end, last[module])
        if i == end:
            modules = {mod for item in inventory[start:i + 1] for mod in item[0]}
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


def collect_units(suite):
    # Unwrap only plain TestSuite containers so custom TestSuite subclasses
    # returned by load_tests keep their overridden run() behavior intact.
    for item in suite:
        if type(item) is unittest.TestSuite:
            yield from collect_units(item)
        else:
            yield item


def describe_unit(unit):
    if isinstance(unit, unittest.TestSuite):
        leaf_cases = list(cases(unit))
        modules = sorted({type(unit).__module__, *(type(t).__module__ for t in leaf_cases)})
        key = f"suite:{type(unit).__module__}.{type(unit).__qualname__}:" + ",".join(
            t.id() for t in leaf_cases
        )
        return [modules, key, True]
    return [[type(unit).__module__], unit.id(), False]


class Trace(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.active_test = None
        self.active_id = None
        self.saw_start = False
        self.saw_stop = False
        self.fixture_events = {}

    def startTest(self, test):
        if self.active_test is not None:
            if test is not self.active_test or test.id() != self.active_id:
                raise RuntimeError("test order changed")
            self.saw_start = True
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        if self.active_test is not None:
            if test is not self.active_test or test.id() != self.active_id:
                raise RuntimeError("test order changed")
            self.saw_stop = True

    def addError(self, test, err):
        super().addError(test, err)
        if isinstance(test, unittest.suite._ErrorHolder):
            self.fixture_events[test.id()] = "error"

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        if isinstance(test, unittest.suite._ErrorHolder):
            self.fixture_events[test.id()] = "skip"


class TracingSuite(unittest.TestSuite):
    def __init__(self, items, indices, inventory, completed, fixture_skipped):
        super().__init__(items)
        self._indices = indices
        self._inventory = inventory
        self._completed = completed
        self._fixture_skipped = fixture_skipped

    def run(self, result, debug=False):
        top_level = False
        if getattr(result, "_testRunEntered", False) is False:
            result._testRunEntered = top_level = True

        for i, test in zip(self._indices, self):
            if result.shouldStop:
                break
            if unittest.suite._isnotsuite(test):
                self._tearDownPreviousClass(test, result)
                self._handleModuleFixture(test, result)
                self._handleClassSetUp(test, result)
                result._previousTestClass = test.__class__

                module_failed = getattr(result, "_moduleSetUpFailed", False)
                class_failed = getattr(test.__class__, "_classSetupFailed", False)
                if module_failed or class_failed:
                    key = (
                        f"setUpModule ({test.__class__.__module__})"
                        if module_failed
                        else f"setUpClass ({unittest.util.strclass(test.__class__)})"
                    )
                    if key not in result.fixture_events:
                        raise RuntimeError(f"test skipped without fixture outcome: {test.id()}")
                    self._fixture_skipped.append([i, key])
                    continue

                result.active_test = test
                result.active_id = self._inventory[i][1]
                result.saw_start = False
                result.saw_stop = False
                try:
                    test(result)
                finally:
                    result.active_test = None
                    result.active_id = None
                if not (result.saw_start and result.saw_stop):
                    raise RuntimeError(f"incomplete test execution: {self._inventory[i][1]}")
                self._completed.append(i)
            else:
                before = result.testsRun
                test(result)
                if result.testsRun < before:
                    raise RuntimeError(f"invalid suite run count: {self._inventory[i][1]}")
                self._completed.append(i)

        if top_level:
            self._tearDownPreviousClass(None, result)
            self._handleModuleTearDown(result)
            result._testRunEntered = False
        return result


def worker(slot, output):
    sys.path[:0] = [str(Path.cwd()), str(Path("src").resolve())]
    loader = unittest.TestLoader()
    units = list(collect_units(loader.discover("test")))
    if loader.errors or not units:
        raise RuntimeError(loader.errors or "empty discovery")
    inventory = [describe_unit(u) for u in units]
    indices = partition(inventory)[slot]
    completed = []
    fixture_skipped = []
    result = Trace()
    TracingSuite([units[i] for i in indices], indices, inventory, completed, fixture_skipped).run(result)
    events = {key: [[str(t), detail] for t, detail in getattr(result, key)] for key in EVENTS[:-1]}
    events["unexpectedSuccesses"] = [str(t) for t in result.unexpectedSuccesses]
    data = dict(
        inventory=inventory,
        completed=completed,
        fixture_skipped=fixture_skipped,
        count=result.testsRun,
        events=events,
    )
    output.write_text(json.dumps(data), encoding="utf-8")


def _strict_increasing_ints(values):
    return (
        isinstance(values, list)
        and all(type(x) is int for x in values)
        and all(a < b for a, b in zip(values, values[1:]))
    )


def combine(parts, result):
    inventory = parts[0]["inventory"]
    if not inventory or len(parts) != 2:
        raise ValueError("missing test inventory or worker")
    for data, expected in zip(parts, partition(inventory), strict=True):
        if data["inventory"] != inventory or set(data["events"]) != set(EVENTS):
            raise ValueError("inconsistent discovery or incomplete test run")
        completed = data.get("completed")
        fixture_skipped = data.get("fixture_skipped", [])
        if not _strict_increasing_ints(completed) or not isinstance(fixture_skipped, list):
            raise ValueError("invalid worker completion records")
        recorded_fixture_names = {
            entry[0]
            for key in ("skipped", "errors")
            for entry in data["events"][key]
            if isinstance(entry, list) and len(entry) >= 1 and isinstance(entry[0], str)
        }
        skipped_indices = []
        for item in fixture_skipped:
            if (not isinstance(item, list) or len(item) != 2
                    or type(item[0]) is not int or not isinstance(item[1], str)):
                raise ValueError("invalid fixture skip record")
            idx, name = item
            if not name.startswith(_FIXTURE_PREFIXES) or name not in recorded_fixture_names:
                raise ValueError(f"missing fixture outcome for skipped test: {name}")
            skipped_indices.append(idx)
        if not _strict_increasing_ints(skipped_indices):
            raise ValueError("invalid fixture skip order")
        completed_set = set(completed)
        skipped_set = set(skipped_indices)
        if not completed_set.isdisjoint(skipped_set) or sorted(completed_set | skipped_set) != expected:
            raise ValueError("incomplete or duplicate test run")
        count = data.get("count")
        if type(count) is not int or count < 0:
            raise ValueError("invalid test count")
        has_custom_suite = any(inventory[i][2] for i in expected)
        if has_custom_suite:
            if count < sum(1 for i in completed if not inventory[i][2]):
                raise ValueError("invalid custom suite test count")
        elif count != len(completed):
            raise ValueError("inconsistent test count")
        for key in EVENTS:
            getattr(result, key).extend(data["events"][key])
        result.testsRun += count
    has_non_pass = bool(result.errors or result.failures or result.unexpectedSuccesses)
    if not has_non_pass and (result.testsRun == 0 or len(result.skipped) >= result.testsRun):
        raise ValueError("missing or entirely skipped suite")


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], text=True).strip()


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
    cwd = Path.cwd().resolve()
    if len(cwd.parents) > 1:
        sibling_lean = cwd.parents[1] / "lean"
        if (sibling_lean / "bin/lean").is_file():
            (root / "lean").symlink_to(sibling_lean)
    env = dict(PATH=os.environ["PATH"], HOME=str(home), TMPDIR=str(tmp),
               PYTHONPATH="src", PYTHONDONTWRITEBYTECODE="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0", AGENT_MACHINERY_ROOT=str(repo),
               OMB_COMMON_BIN=str(repo / "common-tools/bin/omb-common"))
    for key in ("LANG", "LC_ALL", "ELAN_HOME", "OMB_EGM_PLUGIN_ROOT"):
        if key in os.environ:
            env[key] = os.environ[key]
    for key in ("OMB_TASK_PLANNER_BIN", "TASK_PLANNER_BIN"):
        value = os.environ.get(key)
        if value:
            path = Path(value)
            if not path.is_absolute() and path.exists():
                value = str(path.resolve())
            env[key] = value
    if (Path.home() / ".elan").is_dir():
        env.setdefault("ELAN_HOME", str(Path.home() / ".elan"))
    for version in ("0.1.1", "0.2.0"):
        plugin = Path.home() / ".codex/plugins/cache/openai-curated-remote/egm" / version
        if ((plugin / "agents/codebase_details.md").is_file()
                and (plugin / "resources/document_standards").is_dir()):
            env.setdefault("OMB_EGM_PLUGIN_ROOT", str(plugin))
    return repo / "runner", env


def stream_log(path, remaining):
    if not path.exists():
        return remaining, False
    buffer = getattr(sys.stderr, "buffer", None)
    sys.stderr.flush()
    overflowed = False
    with path.open("rb") as stream:
        while remaining > 0:
            chunk = stream.read(min(_LOG_CHUNK_BYTES, remaining))
            if not chunk:
                break
            if buffer is not None:
                buffer.write(chunk)
            else:
                sys.stderr.write(chunk.decode("utf-8", errors="replace"))
            remaining -= len(chunk)
        if remaining == 0 and stream.read(1):
            overflowed = True
    if buffer is not None:
        buffer.flush()
    else:
        sys.stderr.flush()
    return remaining, overflowed


def read_limited_json(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_LOG_BYTES + 1)
    if len(raw) > MAX_LOG_BYTES:
        raise ValueError("worker result exceeded size limit")
    return json.loads(raw.decode("utf-8"))


def run_workers(result):
    revision = git("rev-parse", "--verify", "HEAD")
    check_checkout("..", revision)
    with handle_termination(), tempfile.TemporaryDirectory(prefix="pr-") as directory:
        roots = [Path(directory) / str(i) for i in range(2)]
        prepared = [prepare(root, revision) for root in roots]
        # Repeat the exact base driver (-c source) even if the candidate edits it.
        if "-c" in sys.orig_argv:
            driver = ["-c", sys.orig_argv[sys.orig_argv.index("-c") + 1]]
        else:
            driver = [str(Path(__file__).resolve())]
        children = []
        terminated = False
        log_overflow = False
        try:
            for i, (cwd, env) in enumerate(prepared):
                cmd = [sys.executable, "-I", "-B", *driver, str(i), str(roots[i] / "result.json")]
                with (roots[i] / "output").open("wb") as log:
                    children.append(subprocess.Popen(cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT))
            codes = [p.wait() for p in children]
        except Terminated:
            terminated = True
            raise
        finally:
            for p in children:
                if p.poll() is None:
                    p.kill()
                    p.wait()
            if not terminated:
                remaining = MAX_LOG_BYTES
                for root in roots:
                    remaining, overflowed = stream_log(root / "output", remaining)
                    if overflowed:
                        log_overflow = True
                        break
        if log_overflow:
            raise RuntimeError("worker output exceeded 16 MiB limit")
        if any(codes):
            raise RuntimeError(f"unconfirmed worker exits: {codes}")
        check_checkout("..", revision)
        parts = []
        for root in roots:
            check_checkout(root / "repo", revision)
            parts.append(read_limited_json(root / "result.json"))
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
    except Terminated as exc:
        signal.signal(exc.signum, signal.SIG_DFL)
        os.kill(os.getpid(), exc.signum)
    except Exception:
        traceback.print_exc()
        sys.exit(2)
