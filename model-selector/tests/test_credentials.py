import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from model_selector.cli import recommend
from model_selector.credentials import read_api_key

ROOT = Path(__file__).resolve().parents[1]


class CredentialTests(unittest.TestCase):
    def test_assignment_connections_close_on_return_and_error(self):
        task = json.loads((ROOT / "examples/task.json").read_text())
        catalog = json.loads((ROOT / "examples/catalog.json").read_text())
        response = json.loads((ROOT / "examples/decision.json").read_text())
        connect = sqlite3.connect
        connections = []

        def tracked_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connections.append(connection)
            return connection

        with tempfile.TemporaryDirectory() as directory, \
             patch("model_selector.cli.sqlite3.connect", side_effect=tracked_connect):
            state = Path(directory) / "state"
            recommend(task, catalog, response, state)
            recommend(task, catalog, None, state)
            task["goal"] = "changed task"
            with self.assertRaises(ValueError):
                recommend(task, catalog, None, state)
        self.assertEqual(len(connections), 3)
        for connection in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def test_environment_precedes_file(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake-env-key"}):
            self.assertEqual(read_api_key("/missing"), "fake-env-key")

    def test_private_file(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / "key"
            path.write_text("fake-file-key\n")
            path.chmod(0o600)
            self.assertEqual(read_api_key(path), "fake-file-key")

    def test_shared_file_rejected(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / "key"
            path.write_text("fake-file-key")
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "permissions"):
                read_api_key(path)

    def test_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / "key"
            path.write_text("fake-file-key")
            path.chmod(0o600)
            link = Path(directory) / "link"
            link.symlink_to(path)
            with self.assertRaisesRegex(ValueError, "unavailable"):
                read_api_key(link)

    def test_invalid_key_is_not_echoed(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake-secret\ninvalid"}):
            with self.assertRaises(ValueError) as raised:
                read_api_key()
            self.assertNotIn("fake-secret", str(raised.exception))

    def test_explicit_selection_does_not_read_key(self):
        task = json.loads((ROOT / "examples/task.json").read_text())
        catalog = json.loads((ROOT / "examples/catalog.json").read_text())
        task["requested_profile"] = "standard"
        with tempfile.TemporaryDirectory() as directory, \
             patch("model_selector.cli.read_api_key") as credentials, \
             patch("model_selector.cli.evaluate") as provider:
            result = recommend(task, catalog, None, Path(directory) / "state", True)
            credentials.assert_not_called()
            provider.assert_not_called()
            self.assertEqual(result["status"], "assigned")

    def test_uncertain_live_result_retains_usage_without_assignment(self):
        task = json.loads((ROOT / "examples/task.json").read_text())
        catalog = json.loads((ROOT / "examples/catalog.json").read_text())
        response = json.loads((ROOT / "examples/decision.json").read_text())
        response["answers"]["complexity"]["confidence"] = 0.39
        response["usage"] = {"total_input_tokens": 495, "total_output_tokens": 0}
        with tempfile.TemporaryDirectory() as directory, \
             patch("model_selector.cli.read_api_key", return_value="fake-key"), \
             patch("model_selector.cli.evaluate", return_value=response):
            result = recommend(task, catalog, None, Path(directory) / "state", True)
            self.assertEqual(result["status"], "needs_review")
            self.assertEqual(result["decision_source"], "gemini_api")
            self.assertEqual(result["decision_usage"]["total_input_tokens"], 495)
            self.assertNotIn("selection", result)

    def test_live_route_and_resume_without_second_request(self):
        task = json.loads((ROOT / "examples/task.json").read_text())
        catalog = json.loads((ROOT / "examples/catalog.json").read_text())
        response = json.loads((ROOT / "examples/decision.json").read_text())
        response["usage"] = {"total_input_tokens": 364, "total_output_tokens": 0,
                             "total_tokens": 364, "unexpected": "not-recorded"}
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            with patch("model_selector.cli.read_api_key", return_value="fake-key") as credentials, \
                 patch("model_selector.cli.evaluate", return_value=response) as provider:
                result = recommend(task, catalog, None, state, True)
                resumed = recommend(task, catalog, None, state, True)
                credentials.assert_called_once_with(None)
                provider.assert_called_once_with(task, "fake-key")
            self.assertEqual(result["decision_source"], "gemini_api")
            self.assertEqual(result["decision_usage"]["total_tokens"], 364)
            self.assertNotIn("unexpected", result["decision_usage"])
            self.assertTrue(resumed["reused"])
