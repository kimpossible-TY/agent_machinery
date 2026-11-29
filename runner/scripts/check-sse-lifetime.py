"""Check EventSource retry lifetime in production session sources."""
from pathlib import Path
import re
import sys

root = Path('tools/flow-reader/web/features/session')
errors = []
for path in root.rglob('*') if root.is_dir() else ():
    if path.suffix not in ('.js', '.mjs', '.ts', '.tsx') or {'tests', 'test', 'vendor', 'node_modules'} & set(path.parts):
        continue
    s = path.read_text()
    if not re.search(r'\.onerror\s*=', s) or not re.search(r'eventsFailures\s*(?:\+\+|\+=|=\s*[^;\n]*\+)', s):
        continue
    opened = re.search(r'(\w+)\.onopen\s*=\s*(?:\([^)]*\)|\w+)\s*=>\s*\{([^}]*)\}', s, re.S)
    if not opened or not all(re.search(r'\b' + name + r'\s*=\s*0\b', opened.group(2)) for name in ('eventsFailures', 'eventsRetryAt')):
        errors.append(f'{path}: SSE lifetime must reset failures and retry time on open')
    rotate = re.search(r'addEventListener\??\.\s*\(\s*[\'"]rotate[\'"]([^;]*);', s, re.S)
    calls = re.findall(r'\bthis\.(\w+)\s*\(', rotate.group(1)) if rotate else []
    methods = [re.search(r'\b' + re.escape(name) + r'\s*\([^)]*\)\s*\{([^}]*)\}', s, re.S) for name in calls]
    safe = any(method and re.search(r'\b(?:connectEvents|request)\s*\(', method.group(1)) and not re.search(r'eventsFailures\s*(?:\+\+|\+=)|failEvents\s*\(', method.group(1)) for method in methods)
    if not safe:
        errors.append(f'{path}: SSE lifetime must not count rotation as eventsFailures')
if errors:
    sys.exit('\n'.join(errors))
