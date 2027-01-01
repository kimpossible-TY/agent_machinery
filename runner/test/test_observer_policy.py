"""Include the offline observer policy contract in protected merge preflight."""
from pathlib import Path
import unittest


def load_tests(loader, tests, pattern):
    # These tests live with the MCP and cover its projection of the writer's
    # schema. A separate loader keeps runner discovery rooted in runner/test.
    observer_tests = Path(__file__).resolve().parents[2] / "runner-observer-mcp" / "tests"
    child = unittest.TestLoader()
    child.testNamePatterns = loader.testNamePatterns
    suite = child.discover(str(observer_tests), top_level_dir=str(observer_tests))
    loader.errors.extend(child.errors)
    return suite
