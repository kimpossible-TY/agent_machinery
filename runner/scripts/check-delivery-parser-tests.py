"""Audit delivery parser test evidence without executing the target test suite."""
import ast
from pathlib import Path
import re
import sys

source = Path('scripts/stage-native-reader-delivery.py')
if source.is_file() and any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == 'blob' for n in ast.walk(ast.parse(source.read_text()))):
    tests = []
    for path in Path('tests').rglob('test*.py') if Path('tests').is_dir() else []:
        text = path.read_text()
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        tests.extend(ast.get_source_segment(text, n) or '' for n in ast.walk(tree)
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith('test'))
    rejection = 'owner source must be one regular tracked file'
    cases = {
        'symlink': r'120000|symlink',
        'directory': r'absent\s*=\s*True|name\s+not\s+in\s+dirs|directory',
        'submodule': r'160000|submodule',
        'cat-file missing': r'cat.file|missing',
    }
    missing = [name for name, pattern in cases.items() if not any(rejection in test and re.search(r'assert|raises', test, re.I) and re.search(pattern, test, re.I) for test in tests)]
    if not any(re.search(r'\.poll\s*\(\s*\)\s+is\s+not\s+None|assertIsNotNone\s*\([^\n]*\.poll\s*\(', test) and 'integrated_sources' in test for test in tests):
        missing.append('cat-file child cleanup')
    if missing:
        sys.exit('delivery parser test coverage missing: ' + ', '.join(missing))
