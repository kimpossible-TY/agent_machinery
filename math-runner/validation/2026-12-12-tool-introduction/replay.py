"""Replay preregistered advisory cases on isolated copies using the actual reader-check."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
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
    book = archive.contained_study_path(study, 'Partial_Differential_Equations')
    inputs = archive.load_json(data, history, 'inputs.json')
    for key, variants in [('difference', ['old', 'latest']), ('kernel', ['old', 'edited'])]:
        item = inputs[key]
        source = archive.load_gz_text(data, item['file'], history)
        for variant in variants:
            yield (key, variant, variant == 'old', book,
                   archive.variant_candidate(source, item, variant),
                   archive.validate_line_number(item['first_line'], 'first_line'))
    for task in archive.load_json(data, '2026-12-12-tool-introduction', 'held-out.json'):
        source, book = archive.read_study_source(study, task['book'], task['file'])
        if archive.sha256_text(source) != task['source_sha256']:
            raise ValueError(f"Source changed: {task['file']}")
        for variant in task['variants']:
            lines = source.splitlines(keepends=True)
            first, last = archive.validate_line_range(task['range'])
            if 'text' in variant:
                lines[first-1:last] = [variant['text'] + '\n']
            offset = variant.get('target_offset', 0)
            if isinstance(offset, bool) or not isinstance(offset, int):
                raise archive.ArchiveError(
                    f"Invalid archive: target_offset must be an integer: {offset!r}")
            yield (task['topic'], variant['name'], variant['expect_warning'], book,
                   ''.join(lines),
                   archive.validate_line_number(first + offset, 'target_line'))


def run(job):
    rep, (topic, variant, expected, book, source, line) = job
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'source.typ'
        path.write_text(source, encoding='utf-8')
        # Use a line scope; no adjacent paragraphs are additional evaluation targets.
        result = subprocess.run([archive.linter_bin(), 'reader-check', str(path), '--repo-root',
                                 str(book), '--lines', f'{line}:{line}', '--no-cache', '--json'],
                                text=True, encoding='utf-8', capture_output=True, timeout=240)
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--study', type=Path, required=True)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--live', action='store_true', help='Run the actual reader-check (may incur charges)')
    args = parser.parse_args(argv)
    if args.live and not args.output:
        parser.error('--live requires --output')
    try:
        if args.live:
            archive.validate_output_file(args.output)
        cases = list(read_cases(args.study, args.data))
        records = archive.load_json(
            args.data, '2026-12-12-tool-introduction', 'results.json')
        if (not isinstance(records, list) or len(records) != 2 * len(cases)
                or len({(case[0], case[1]) for case in cases}) != len(cases)):
            parser.error('Expected two results for each distinct replay case')
        for topic, variant, expected, _, source, line in cases:
            rows = [r for r in records if (r['topic'], r['variant']) == (topic, variant)]
            if (len(rows) != 2 or any(type(r['repeat']) is not int for r in rows)
                    or {r['repeat'] for r in rows} != {1, 2}):
                parser.error('Expected repeats 1 and 2 for each replay case')
            if any(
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
        return 0
    jobs = [(rep, case) for rep in (1, 2) for case in cases]
    random.Random(43).shuffle(jobs)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, jobs))
    try:
        archive.write_output_text(
            args.output, json.dumps(results, ensure_ascii=False, indent=2) + '\n')
    except archive.ArchiveError as error:
        parser.error(str(error))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
