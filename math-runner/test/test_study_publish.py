"""Exclusive publication keeps existing study directories immutable under races."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from math_runner.study import _publish, behavior, concepts, corpus, learning, paths
from math_runner.study.active import plans


class PublicationRace(unittest.TestCase):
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
                original = _publish._rename_exclusive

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
                                patch.object(_publish, "_rename_exclusive", side_effect=race))
                            with self.assertRaises(ValueError):
                                operation(dest)
                        self.assertEqual(list(dest.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
