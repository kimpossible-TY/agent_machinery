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


if __name__ == "__main__":
    unittest.main()
