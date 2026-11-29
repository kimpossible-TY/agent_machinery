"""Flag unbounded per-revision recursive delivery tree caches."""
import ast
from pathlib import Path
import sys

path = Path('scripts/stage-native-reader-delivery.py')
if path.is_file():
    source = path.read_text()
    tree = ast.parse(source, filename=str(path))
    for func in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in ('blob', 'integrated_sources')):
        for call in (n for n in ast.walk(func) if isinstance(n, ast.Call)):
            literals = [n.value for n in ast.walk(call) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            if 'ls-tree' not in literals or '--' in literals or not any(x.startswith('-') and 'r' in x[1:] for x in literals):
                continue
            segment = ast.get_source_segment(source, func) or ''
            # A finite cache requires both a numerical threshold and eviction.
            bounded = any(isinstance(n, ast.Compare) and any(isinstance(x, ast.Constant) and type(x.value) is int for x in ast.walk(n)) and any(isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id == 'len' for x in ast.walk(n)) for n in ast.walk(func)) and any(isinstance(n, ast.Delete) or (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ('pop', 'popitem', 'clear')) for n in ast.walk(func))
            if not bounded and ('trees[' in segment or 'cache[' in segment or 'lru_cache' in segment):
                sys.exit(f'{path}:{call.lineno}: recursive delivery tree cache needs a bound and eviction')
