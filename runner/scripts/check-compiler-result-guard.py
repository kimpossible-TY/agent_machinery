"""Check the compiler availability guard precedes request body consumption."""
import ast
from pathlib import Path
import sys

path = Path('tools/flow-reader/flow_reader/server/http.py')
if path.is_file():
    tree = ast.parse(path.read_text(), filename=str(path))
    for func in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == 'do_POST'):
        # Inspect this handler only, never nested function definitions.
        def walk(node):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    continue
                yield child
                yield from walk(child)
        nodes = list(walk(func))
        if not any(isinstance(n, ast.Constant) and n.value == '/api/compiler/result' for n in nodes):
            continue
        reads = [n.lineno for n in nodes if isinstance(n, ast.Call) and (ast.unparse(n.func).endswith('read_json_body') or ast.unparse(n.func).endswith('rfile.read'))]
        if not reads:
            continue
        guards = []
        for stmt in func.body:
            if not isinstance(stmt, ast.If):
                continue
            condition = ast.unparse(stmt.test)
            returns_503 = any(isinstance(n, ast.Return) and isinstance(n.value, ast.Call) and any(isinstance(a, ast.Constant) and a.value == 503 for a in n.value.args) for n in stmt.body)
            if 'compiler_actions' in condition and 'not compiler_pool' in condition and returns_503:
                guards.append(stmt.lineno)
        if not guards or min(guards) >= min(reads):
            sys.exit(f'{path}: compiler_pool must be checked before reading /api/compiler/result body')
