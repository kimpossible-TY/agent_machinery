"""Exclusive publication keeps existing study directories immutable under races."""
from __future__ import annotations

from contextlib import ExitStack
import json
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from math_runner import _publish, study
from math_runner.study import behavior, concepts, corpus, learning, paths, search
from math_runner.study import active
from math_runner.study.active import plans


class PublicationRace(unittest.TestCase):
    def _live_pair(self, root, on_second):
        from math_runner.study import experiment
        files = [root / "first.typ", root / "second.typ"]
        for f in files:
            f.write_text("= Example\n")
        args = SimpleNamespace(
            study_command="compare", files=files, bundle=None, seed=1, repeats=1,
            show_input=False, decision_file=None, live=True, expect_request_sha256="req",
            ledger=root / "ledger", max_calls=2, cost_per_call_usd=None, max_cost_usd=None,
            output=root / "out.json",
        )
        plan = {"model": "m", "request_sha256": "req", "request_count": 2, "call_count": 0,
                "packets": [{"request_sha256": key} for key in ("a", "b")]}

        def respond(batch, **_kw):
            key = batch[0]["expected"]
            if key == "b":
                on_second(args.output)
            return [{"model": "m", "request_sha256": key, "status": "evaluated", "call_count": 1,
                     "decision_source": "gemini_api", "answers": [key]}]

        with patch.object(experiment, "prepare", return_value=(plan, [{}, {}])), \
             patch.object(experiment, "review", side_effect=respond) as calls, \
             patch.object(experiment, "validate"):
            with self.assertRaises(OSError):
                experiment.evaluate(args)
            self.assertEqual(calls.call_count, 2)
        self.assertEqual(json.loads(args.ledger.read_text())["reserved_total"], 2)
        self.assertEqual(set(root.iterdir()), {*files, args.ledger, args.output})
        return args.output

    def test_interrupted_live_checkpoint_keeps_last_decision(self):
        dump = json.dump

        def interrupt(report, stream, **kwargs):
            if report["call_count"] == 2:
                stream.write("broken")
                raise OSError("disk full")
            dump(report, stream, **kwargs)

        with TemporaryDirectory() as tmp, patch.object(json, "dump", side_effect=interrupt):
            path = self._live_pair(Path(tmp), lambda _: None)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["status"], "incomplete")
            self.assertEqual(saved["results"], [["a"]])
            self.assertEqual(saved["call_count"], 1)

    def test_live_checkpoint_respects_replaced_output(self):
        def replace(path):
            other = path.with_suffix(".new")
            other.write_text("another result")
            other.replace(path)

        with TemporaryDirectory() as tmp:
            self.assertEqual(self._live_pair(Path(tmp), replace).read_text(), "another result")

    def test_interrupted_search_serialization_leaves_output_available_for_retry(self):
        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / "report.json"
            result, summary = {"details": [1, 2]}, {"status": "measured"}
            args = SimpleNamespace(study_command="search-compare", output=dest)

            def interrupted(*args, **kwargs):
                yield '{"details":'
                raise KeyboardInterrupt

            with patch.object(search, "command", return_value=(result, summary)):
                with patch.object(json.JSONEncoder, "iterencode", interrupted), self.assertRaises(KeyboardInterrupt):
                    study.run(args, None)
                self.assertFalse(dest.exists())
                self.assertEqual(list(dest.parent.iterdir()), [])
                self.assertEqual(study.run(args, None), summary)
                self.assertEqual(json.loads(dest.read_text()), result)
                self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(FileExistsError):
                    study.run(args, None)
                self.assertEqual(json.loads(dest.read_text()), result)

    def test_observation_report_retries_after_fsync_failure(self):
        with TemporaryDirectory() as tmp:
            validation = Path(tmp).resolve()
            state = validation / "replay" / "state"
            state.mkdir(parents=True)
            report = state / "result.json"
            args = SimpleNamespace(study_command="active-observe", output=report,
                                   step=state / "step.json", expect_step_sha256="pin",
                                   rehearsal=False, events=state / "events.json")
            data = {"fingerprint": "result-pin", "complete_topics": 2, "settings": {"origin": "reader"},
                    "remaining_seconds": 40, "state": {"history": [{"axes_used": ["mental"]}]},
                    "status": "observed"}
            with (patch.object(corpus, "VALIDATION", validation),
                  patch.object(active.trials, "replay", return_value=(None, None)),
                  patch.object(active.trials, "observe", return_value=data)):
                with patch.object(_publish.os, "fsync", side_effect=OSError("write interrupted")):
                    with self.assertRaisesRegex(OSError, "write interrupted"):
                        active._command(args)
                self.assertEqual(list(state.iterdir()), [])
                self.assertEqual(active._command(args)["status"], "observed")
                self.assertEqual(json.loads(report.read_bytes()), data)

    def test_nested_corpus_artifacts_are_durable_before_publication(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            sources, dest = base / "notes", base / "dataset"
            sources.mkdir()
            fsync = _publish.os.fsync
            rename = _publish.rename_exclusive
            synced = set()

            def record(fd):
                result = _publish.os.fstat(fd)
                synced.add((result.st_dev, result.st_ino))
                return fsync(fd)

            def verify(stage, target):
                for path in (stage, *stage.rglob("*")):
                    st = path.stat()
                    self.assertTrue(stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode))
                    self.assertIn((st.st_dev, st.st_ino), synced)
                return rename(stage, target)

            def extract(_root, _syntax, stage, *_args):
                corpus._write(stage, "graphs/nested.json", {"value": 1}, {})
                return {"status": "built"}

            with (patch.object(corpus, "_extract", side_effect=extract),
                  patch.object(_publish.os, "fsync", side_effect=record),
                  patch.object(_publish, "rename_exclusive", side_effect=verify) as publish):
                self.assertEqual(corpus.build(sources, Path("/unused"), dest)["status"], "built")
                publish.assert_called_once()
            self.assertEqual(json.loads((dest / "graphs/nested.json").read_bytes()), {"value": 1})

    def test_all_study_publishers_refuse_a_destination_created_before_rename(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            notes = base / "notes"
            notes.mkdir()
            state = base / "validation" / "race" / "state"
            state.mkdir(parents=True)
            with patch.object(corpus, "VALIDATION", base / "validation"):
                plan, html = paths.materialize()
                operations = [
                    ("paths", lambda dest: paths._publish(plan, html, dest)),
                    ("active", lambda dest: plans.publish(dest, {"a": b"x"})),
                    ("concepts", lambda dest: concepts._commit(
                        dest, dict.fromkeys(concepts.FILES, {"x": 1}), "fp", {"p": 1})),
                    ("learning", lambda dest: learning._commit(
                        dest, dict.fromkeys(learning.FILES, {"x": 1}), "fp", {"p": 1})),
                    ("behavior", lambda dest: behavior._command(SimpleNamespace(
                        study_command="behavior-plan", run=dest, output=None,
                        seed=1, form=0, replay=False))),
                    ("corpus", lambda dest: corpus.build(notes, Path("/nonexistent"), dest)),
                ]
                original = _publish.rename_exclusive

                def race(src, dest):
                    Path(dest).mkdir()
                    return original(src, dest)

                for name, operation in operations:
                    with self.subTest(publisher=name):
                        dest = state / name
                        with ExitStack() as stack:
                            if name == "behavior":
                                stack.enter_context(patch.object(
                                    behavior, "materialize",
                                    return_value=({"protocol": behavior.protocol(),
                                                   "fingerprint": "x"}, b"html")))
                            if name == "corpus":
                                stack.enter_context(patch.object(
                                    corpus, "_extract", return_value={"status": "built"}))
                            stack.enter_context(
                                patch.object(_publish, "rename_exclusive", side_effect=race))
                            with self.assertRaises(ValueError):
                                operation(dest)
                        self.assertEqual(list(dest.iterdir()), [])

    def test_post_rename_fsync_failure_raises_post_publish_sync_error_and_collector_handles_status(self):
        """Regression for publication-outcome: distinguish FileExistsError, pre-rename I/O error, and post-rename fsync."""
        from math_runner.study.behavior import collector

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            src = base / "stage.json"
            dest = base / "published.json"
            src.write_bytes(b'{"ok":true}\n')
            with patch.object(_publish.os, "fsync", side_effect=OSError("dir fsync failed")):
                with self.assertRaises(_publish.PostPublishSyncError):
                    _publish.rename_exclusive(src, dest)
            self.assertTrue(dest.is_file())
            self.assertEqual(dest.read_bytes(), b'{"ok":true}\n')

        # Verify collector durability contract:
        # - 409 on pre-existing FileExistsError
        # - 500 on pre-rename OSError
        # - 500 on PostPublishSyncError (never confirm 200 before dir fsync succeeds!)
        # - Retry of the exact same payload after PostPublishSyncError re-syncs dir -> 200 on success, 500 if sync still fails
        # - Retry with a DIFFERENT payload after PostPublishSyncError -> 409
        with TemporaryDirectory() as tmp:
            target = Path(tmp).resolve() / "receipt.json"
            session = {"origin": "reader", "events": []}
            other_session = {"origin": "reader", "events": ["other"]}
            payload = _publish.json_bytes(session)
            other_payload = _publish.json_bytes(other_session)
            server = SimpleNamespace(
                route="/receipt",
                host="127.0.0.1:8000",
                origin="reader",
                target=target,
                plan={},
                saved=None,
                _pending_sync_sha=None,
                check_session=lambda _plan, _sess: 1,
            )

            def invoke(publish_side_effect, body=payload, sync_side_effect=None):
                from email.message import Message

                replies = []
                handler = object.__new__(collector._Receipt)
                handler.path = "/receipt"
                headers = Message()
                headers["Host"] = "127.0.0.1:8000"
                headers["Origin"] = "http://127.0.0.1:8000"
                headers["Content-Type"] = "application/json"
                headers["Content-length"] = str(len(body))
                handler.headers = headers
                handler.rfile = SimpleNamespace(read=lambda n: body)
                handler._expired = lambda: False
                handler.reply = lambda code, resp=b"": replies.append((code, resp))
                handler.server = server
                with patch.object(collector, "publish_bytes", side_effect=publish_side_effect), \
                     patch.object(collector, "sync_directory", side_effect=sync_side_effect):
                    handler.do_POST()
                return replies, server.saved

            replies_409, saved_409 = invoke(FileExistsError("exists"))
            self.assertEqual(replies_409[0][0], 409)
            self.assertIsNone(saved_409)

            replies_500, saved_500 = invoke(OSError("disk full"))
            self.assertEqual(replies_500[0][0], 500)
            self.assertIsNone(saved_500)

            def publish_then_fsync_fail(dest, data, **_kw):
                Path(dest).write_bytes(data)
                raise _publish.PostPublishSyncError("post-rename fsync failed")

            # First attempt: rename succeeded, dir fsync failed -> MUST return 500 and NOT mark saved!
            replies_sync_fail, saved_sync_fail = invoke(publish_then_fsync_fail)
            self.assertEqual(replies_sync_fail[0][0], 500)
            self.assertIsNone(saved_sync_fail)

            # Retry with different payload -> 409 conflict.
            replies_diff, saved_diff = invoke(FileExistsError("exists"), body=other_payload)
            self.assertEqual(replies_diff[0][0], 409)
            self.assertIsNone(saved_diff)

            # Retry with same payload while sync still fails -> 500, still not saved.
            replies_retry_fail, saved_retry_fail = invoke(
                FileExistsError("exists"), body=payload, sync_side_effect=OSError("still failing")
            )
            self.assertEqual(replies_retry_fail[0][0], 500)
            self.assertIsNone(saved_retry_fail)

            # Retry with same payload once dir sync succeeds -> 200 saved!
            replies_200, saved_200 = invoke(FileExistsError("exists"), body=payload)
            self.assertEqual(replies_200[0][0], 200)
            self.assertIsNotNone(saved_200)
            self.assertEqual(saved_200["status"], "saved")

    def test_search_and_personalize_create_private_parent_dirs_and_compat_has_no_dead_hashes(self):
        """Regressions for publish-policy-inconsistency, streaming _subprocess caps, and dead-compat-hashes."""
        import sys
        from math_runner import _subprocess
        from math_runner.personalize import storage as pstorage
        from math_runner.study import _compat

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            dest = root / "fresh-exp" / "state" / "decision.json"
            with patch.object(pstorage, "VALIDATION", root):
                pstorage.publish_json(dest, {"ok": True})
            self.assertTrue(dest.is_file())
            self.assertEqual(dest.parent.stat().st_mode & 0o777, 0o700)

            search_dest = root / "fresh-search" / "state" / "report.json"
            args = SimpleNamespace(study_command="search-compare", output=search_dest)
            with patch.object(search, "command", return_value=({"k": 1}, {"status": "ok", "output": str(search_dest)})):
                out = study.run(args, None)
            self.assertEqual(out["status"], "ok")
            self.assertTrue(search_dest.is_file())
            self.assertEqual(search_dest.parent.stat().st_mode & 0o777, 0o700)

        # Streaming bounded subprocess kills & reaps children exceeding stdout or stderr caps incrementally.
        with self.assertRaises(ValueError):
            _subprocess.run(
                [sys.executable, "-c", "import sys\nwhile True:\n sys.stdout.buffer.write(b'x'*4096); sys.stdout.buffer.flush()"],
                b"",
                "stdout too large",
                timeout=5,
                limit=8192,
            )
        with self.assertRaises(ValueError):
            _subprocess.run(
                [sys.executable, "-c", "import sys\nwhile True:\n sys.stderr.buffer.write(b'e'*4096); sys.stderr.buffer.flush()"],
                b"",
                "stderr too large",
                timeout=5,
                limit=8192,
                stderr_limit=8192,
            )

        # Every _compat hash must be live (zero dead intermediate PR constants).
        self.assertFalse(hasattr(_compat, "ADAPTED"))
        self.assertFalse(hasattr(_compat, "DEADLINE_ADAPTED"))
        self.assertFalse(hasattr(_compat, "PUBLICATION_ADAPTED"))
        self.assertEqual(len(_compat._PRESERVED_CODE), 7)

        # CLI disables flag abbreviation so root parser and _json_by_default agree.
        from math_runner import cli
        with self.assertRaises(ValueError):
            cli.build_arg_parser().parse_args(["--state-d", "/tmp", "study", "design"])

        # study.experiment live mode opens output BEFORE reserving budget in ledger.
        from math_runner.study import experiment
        with TemporaryDirectory() as tmp:
            troot = Path(tmp).resolve()
            f1, f2 = troot / "a.typ", troot / "b.typ"
            f1.write_text("= A\n\nText A.\n")
            f2.write_text("= B\n\nText B.\n")
            ledger = troot / "ledger.json"
            missing_out = troot / "missing-parent" / "out.json"
            fake_report = {"request_sha256": "req-sha", "packets": [], "call_count": 0, "model": "m", "protocol": "p"}
            with patch.object(experiment, "prepare", return_value=(dict(fake_report), [])):
                with self.assertRaises(FileNotFoundError):
                    experiment.evaluate(SimpleNamespace(
                        study_command="compare", files=[f1, f2], bundle=None, seed=1, repeats=1,
                        show_input=False, decision_file=None, live=True,
                        expect_request_sha256="req-sha", ledger=ledger,
                        max_calls=10, cost_per_call_usd=None, max_cost_usd=None, output=missing_out,
                    ))
            self.assertFalse(ledger.exists())

            # Ownership-checked cleanup on reserve failure does NOT unlink a concurrent replacement at output path.
            out_file = troot / "shared_out.json"
            def replace_then_fail(*_a, **_kw):
                out_file.unlink()
                out_file.write_text('{"other":"owner"}\n')
                raise ValueError("budget exceeded")
            with patch.object(experiment, "prepare", return_value=(dict(fake_report), [])), \
                 patch.object(experiment, "reserve", side_effect=replace_then_fail):
                with self.assertRaisesRegex(ValueError, "budget exceeded"):
                    experiment.evaluate(SimpleNamespace(
                        study_command="compare", files=[f1, f2], bundle=None, seed=1, repeats=1,
                        show_input=False, decision_file=None, live=True,
                        expect_request_sha256="req-sha", ledger=ledger,
                        max_calls=10, cost_per_call_usd=None, max_cost_usd=None, output=out_file,
                    ))
            self.assertEqual(out_file.read_text(), '{"other":"owner"}\n')

            # v1.0 behavior plan must reject legacy HTML in restore().
            from math_runner.study import behavior
            from math_runner.study import corpus as study_corpus
            plan_dir = troot / "beh-plan"
            plan_dir.mkdir()
            plan, _ = behavior.materialize(17, 0)
            (plan_dir / "plan.json").write_bytes(_publish.json_bytes(plan))
            (plan_dir / "reader.html").write_bytes(behavior.reader_page(plan, legacy=True))
            with patch.object(study_corpus, "_directory", return_value=plan_dir):
                with self.assertRaisesRegex(ValueError, "Modified tasks, order, scores or reader"):
                    behavior.restore(plan_dir, plan["fingerprint"])


if __name__ == "__main__":
    unittest.main()
