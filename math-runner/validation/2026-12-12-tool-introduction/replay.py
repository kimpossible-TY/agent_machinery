"""Replay preregistered advisory cases on isolated copies using the actual reader-check."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import random
import subprocess
import tempfile


def _load_archive_module():
    path = Path(__file__).resolve().parent.parent / "_replay_archive.py"
    spec = importlib.util.spec_from_file_location("math_runner_replay_archive", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


archive = _load_archive_module()


def read_cases(study, data):
    history = '2026-12-12-editorial-feedback'
    inputs = archive.load_json(data, history, 'inputs.json')
    for key, variants in [('difference', ['old', 'latest']), ('kernel', ['old', 'edited'])]:
        item = inputs[key]
        source = archive.load_gz_text(data, item['file'], history)
        if source.count(item['old']) != 1:
            raise ValueError('Expected a unique source passage')
        for variant in variants:
            yield (key, variant, variant == 'old',
                   Path(study).resolve() / 'Partial_Differential_Equations',
                   source.replace(item['old'], item['variants'][variant]), item['first_line'])
    for task in archive.load_json(data, '2026-12-12-tool-introduction', 'held-out.json'):
        source, book = archive.read_study_source(study, task['book'], task['file'])
        if archive.sha256_text(source) != task['source_sha256']:
            raise ValueError(f"Source changed: {task['file']}")
        for variant in task['variants']:
            lines = source.splitlines(keepends=True)
            first, last = task['range']
            if 'text' in variant:
                lines[first-1:last] = [variant['text'] + '\n']
            yield (task['topic'], variant['name'], variant['expect_warning'], book,
                   ''.join(lines), first + variant.get('target_offset', 0))


def run(job):
    rep, (topic, variant, expected, book, source, line) = job
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'source.typ'
        path.write_text(source, encoding='utf-8')
        # Use a line scope; no adjacent paragraphs are additional evaluation targets.
        result = subprocess.run([archive.linter_bin(), 'reader-check', str(path), '--repo-root',
                                 str(book), '--lines', f'{line}:{line}', '--no-cache', '--json'],
                                text=True, capture_output=True, timeout=240)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr)
    report = json.loads(result.stdout)
    advisory = report['reader_tool_advisory']
    rows = advisory['paragraphs']
    if advisory['error'] or len(rows) != 1:
        raise ValueError((topic, variant, line, rows, advisory['error']))
    return dict(topic=topic, variant=variant, repeat=rep, expect_warning=expected,
                input_sha256=archive.sha256_text(source), target_line=line,
                advisory=rows[0], core_passed=report['scoped_passed'],
                advisory_cache=advisory['cache_stats'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--study', type=Path, required=True)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--live', action='store_true', help='Run the actual reader-check (may incur charges)')
    args = parser.parse_args()
    if args.live and not args.output:
        parser.error('--live requires --output')
    if args.live:
        parent = args.output.parent if str(args.output.parent) else Path('.')
        if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
            parser.error(f'--output parent must be an existing writable directory: {parent}')
        if args.output.is_dir():
            parser.error(f'--output must be a file, not a directory: {args.output}')
    try:
        cases = list(read_cases(args.study, args.data))
        records = archive.load_json(
            args.data, '2026-12-12-tool-introduction', 'results.json')
        for topic, variant, expected, _, source, line in cases:
            rows = [r for r in records if (r['topic'], r['variant']) == (topic, variant)]
            if len(rows) != 2 or any(
                r['input_sha256'] != archive.sha256_text(source)
                or (r['target_line'], r['expect_warning']) != (line, expected) for r in rows
            ):
                parser.error('Replay inputs differ from archived inputs')
    except archive.ArchiveError as error:
        parser.error(str(error))
    except (KeyError, TypeError, ValueError) as error:
        parser.error(f'Invalid archive: {error}')
    if not args.live:
        print(json.dumps({'matched_cases': len(cases), 'api_calls': 0}))
        raise SystemExit(0)
    jobs = [(rep, case) for rep in (1, 2) for case in cases]
    random.Random(43).shuffle(jobs)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, jobs))
    args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n',
                           encoding='utf-8')
