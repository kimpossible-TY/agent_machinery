"""Bounded read-only operations shared by OpenMausBots. Python standard library only."""
import argparse
import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

VERSION = '0.2.4'
ROOT = Path(__file__).resolve().parent


def _resolve_planner() -> Path:
    env_bin = os.environ.get('OMB_TASK_PLANNER_BIN') or os.environ.get('TASK_PLANNER_BIN')
    if env_bin:
        return Path(env_bin)
    found = shutil.which('task-planner')
    if found:
        return Path(found)
    for candidate in (
        ROOT.parent / 'task-planner' / 'bin' / 'task-planner',
        ROOT.parent.parent / 'task-planner' / 'bin' / 'task-planner',
    ):
        if candidate.exists():
            return candidate
    return ROOT.parent.parent / 'task-planner' / 'bin' / 'task-planner'


PLANNER = _resolve_planner()
MAX_BYTES = 16 * 1024 * 1024


class ToolError(Exception):
    pass


def read_bytes(path, limit=MAX_BYTES):
    # Reject special files before reading; nonblocking prevents FIFO hangs.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ToolError('expected_regular_file')
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ToolError('input_too_large')
    return data


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ToolError('duplicate_json_key')
        result[key] = value
    return result


def decode(data, *, exact_numbers=False):
    def bad_constant(value):
        raise ToolError('nonfinite_json_number')
    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ToolError('nonfinite_json_number')
        if exact_numbers:
            try:
                return Decimal(value)
            except InvalidOperation as exc:
                raise ToolError('invalid_json_number') from exc
        return number
    return json.loads(data, object_pairs_hook=unique_object, parse_constant=bad_constant, parse_float=finite_float)


def load(path):
    return decode(read_bytes(path))


def pointer(value, path):
    if path == '':
        return value
    if not path.startswith('/'):
        raise ToolError('expected_json_pointer')
    for part in path[1:].split('/'):
        if re.search(r'~(?![01])', part):
            raise ToolError('invalid_json_pointer_escape')
        key = part.replace('~1', '/').replace('~0', '~')
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and re.fullmatch(r'0|[1-9][0-9]*', key) and int(key) < len(value):
            value = value[int(key)]
        else:
            raise ToolError('missing_json_pointer')
    return value


def same_json(a, b):
    # Do not let Python equate True with 1, including inside arrays/objects.
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same_json(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same_json(x, y) for x, y in zip(a, b))
    return a == b


def capture(argv):
    # Spool child output to disk instead of growing Python RSS with a large git/log result.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        result = subprocess.run(argv, stdout=out, stderr=err, timeout=30, check=False,
                                env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'LC_ALL': 'C'})
        out.seek(0)
        data = out.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ToolError('command_output_too_large')
        return result.returncode, data


def run(argv):
    code, data = capture(argv)
    if code:
        raise ToolError('command_failed')
    return data


def git(repo, *args):
    return run(['git', '--no-optional-locks', '--no-replace-objects', '-C', str(repo), *args])


def repository(path):
    path = Path(path).resolve(strict=True)
    root = Path(os.fsdecode(git(path, 'rev-parse', '--show-toplevel').removesuffix(b'\n'))).resolve()
    if root != path:
        raise ToolError('repo_must_be_worktree_root')
    return root


def revision(repo, ref):
    return git(repo, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}').decode().strip()


def repo_status(args):
    repo = repository(args.repo)
    head = revision(repo, 'HEAD')
    expected = revision(repo, args.revision) if args.revision else None
    branch = git(repo, 'rev-parse', '--abbrev-ref', 'HEAD').decode().strip()
    raw = git(repo, 'status', '--porcelain=v1', '-z', '--untracked-files=all')
    entries, parts, i = [], raw.split(b'\0'), 0
    while i < len(parts) and parts[i]:
        part = parts[i]; i += 1
        row = {'status': part[:2].decode('ascii'), 'path': os.fsdecode(part[3:])}
        if 'R' in row['status'] or 'C' in row['status']:
            row['original_path'] = os.fsdecode(parts[i]); i += 1
        entries.append(row)
    stable = revision(repo, 'HEAD') == head
    ok = stable and (expected is None or head == expected)
    return {'repo': str(repo), 'head': head, 'branch': branch, 'expected_revision': expected,
            'revision_matches': head == expected if expected else None, 'head_stable': stable,
            'dirty': bool(entries), 'changes': entries,
            'note': 'Point-in-time observation; dirty is informational, not a test failure.'}, ok


def verify_files(args):
    repo = repository(args.repo)
    sha = revision(repo, args.revision)
    rows = []
    for value in args.path:
        rel = Path(value)
        if rel.is_absolute() or '..' in rel.parts or not rel.parts or rel.as_posix() != value:
            raise ToolError('expected_normalized_relative_file')
        local = repo / rel
        if any(p.is_symlink() for p in [local, *local.parents] if p != repo and repo in p.parents):
            raise ToolError('symlink_not_supported')
        if not local.resolve().is_relative_to(repo):
            raise ToolError('path_outside_repo')
        # Only compare regular tracked blobs, not trees, submodules or symlink targets.
        info = git(repo, '--literal-pathspecs', 'ls-tree', '-z', sha, '--', value).split(b'\0')[0]
        meta, _, name = info.partition(b'\t')
        if name != os.fsencode(value) or meta.split(b' ', 1)[0] not in (b'100644', b'100755'):
            raise ToolError('expected_regular_tracked_file')
        committed = git(repo, 'cat-file', 'blob', meta.split()[-1].decode('ascii'))
        actual = read_bytes(local)
        rows.append({'path': value, 'matches': actual == committed,
                     'actual_sha256': hashlib.sha256(actual).hexdigest(),
                     'committed_sha256': hashlib.sha256(committed).hexdigest()})
    return {'repo': str(repo), 'revision': sha, 'files': rows,
            'note': 'Bytes only; no mode or whole-worktree equivalence claim.'}, all(r['matches'] for r in rows)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ToolError('redirect_not_allowed')


def status_document(args):
    if args.file:
        return decode(read_bytes(args.file), exact_numbers=True), {'file': str(Path(args.file).resolve())}
    url = urllib.parse.urlsplit(args.url)
    # Local status-only GETs. Never use ambient proxy settings, cookies or credentials.
    if (url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port
            or url.username or url.password or url.query or url.fragment
            or not re.fullmatch(r'/(?:api/(?:state|health)|d/[A-Za-z0-9_-]+/api/state)', url.path)):
        raise ToolError('expected_loopback_status_url')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(args.url, timeout=5) as response:
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ToolError('input_too_large')
        return decode(data, exact_numbers=True), {'url': args.url}


def _observation_json(value):
    """Keep decimal selections numeric without rounding them through binary floats."""
    if isinstance(value, Decimal):
        number = str(value)
        return number if '.' in number or 'E' in number else number + '.0'
    if isinstance(value, list):
        return '[' + ', '.join(_observation_json(item) for item in value) + ']'
    if isinstance(value, dict):
        return '{' + ', '.join(json.dumps(k) + ': ' + _observation_json(v) for k, v in value.items()) + '}'
    return json.dumps(value, allow_nan=False)


def json_check(args):
    value, source = status_document(args)
    expected = decode(read_bytes(args.expect), exact_numbers=True) if args.expect else {}
    if not isinstance(expected, dict) or not all(isinstance(k, str) for k in expected):
        raise ToolError('expect_must_map_json_pointers_to_values')
    if not args.select and not expected:
        raise ToolError('provide_select_or_expect')
    checks = []
    for key, wanted in expected.items():
        try:
            actual = pointer(value, key)
            checks.append({'pointer': key, 'present': True, 'matches': same_json(actual, wanted)})
        except ToolError as exc:
            if str(exc) != 'missing_json_pointer':
                raise
            checks.append({'pointer': key, 'present': False, 'matches': False})
    selected = {key: pointer(value, key) for key in args.select}
    return {**source, 'selected': selected, 'checks': checks,
            'note': 'Field observation/equality only; not proof of successful work or provenance.'}, all(c['matches'] for c in checks)


def _strip_ansi(text):
    return re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', text)


def _only_trailing_node_warnings(tail):
    for line in tail.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not (re.match(r'^\(node:\d+\)\s+.*Warning:', stripped)
                or re.match(r'^\(Use `node --trace-', stripped)):
            return False
    return True


def _serial_successes_cover_run(progress, total, skipped):
    """A fixture skip contributes to skipped, but not to unittest.testsRun."""
    lines = progress.strip('\r\n').splitlines()
    if len(lines) == 1 and re.fullmatch(r'[.s]+', lines[0]):
        return lines[0].count('.') == total and lines[0].count('s') == skipped
    if len(lines) != total + skipped:
        return False
    passed = sum(bool(re.fullmatch(r'\S+ \(.+\) \.\.\. ok', line)) for line in lines)
    fixtures = sum(bool(re.fullmatch(r'(?:setUp|tearDown)(?:Class|Module) \(.+\) \.\.\. skipped .+', line))
                   for line in lines)
    return passed == total and fixtures == skipped


def unittest_log(args):
    text = _strip_ansi(read_bytes(args.file).decode('utf-8', errors='replace'))
    # Require terminal summary, not a stray OK from an individual test or earlier run.
    # The parallel Runner may report whole-test skips separately from fixture/subTest
    # skip events directly before the terminal summary.
    pattern = (
        r'(?:^unittest-test-skips=(0|[1-9][0-9]{0,17})\r?\n)?'
        r'(?:^-{70}\r?\n)?'
        r'^Ran ([0-9]{1,18}) tests? in [0-9]+(?:\.[0-9]+)?s\r?\n[ \t]*\r?\n'
        r'(OK|FAILED)(?: \(([^()\r\n]+)\))?\s*\Z'
    )
    match = re.search(pattern, text, re.M)
    all_runs = list(re.finditer(r'^Ran (\d+) tests? in ', text, re.M))
    terminal = match and not text[match.end():].strip() and len(all_runs) == 1
    evidence = 'unverified'
    counts = {}
    metadata = {}
    total_tests = None
    if terminal:
        total_tests = int(match.group(2))
        # An invalid or detached marker must not fall through to the serial rules.
        has_marker = match.group(1) is not None
        metadata_ok = text.count('unittest-test-skips') == int(has_marker)
        if not has_marker and re.search(r'^worker [12]: [0-9]+ tests at [0-9a-f]+$', text, re.M):
            metadata_ok = False
        for item in match.group(4).split(', ') if match.group(4) else ():
            field = re.fullmatch(
                r'(failures|errors|skipped|expected failures|unexpected successes)=([0-9]{1,18})', item)
            if not field or field.group(1) in counts:
                metadata_ok = False
                break
            counts[field.group(1)] = int(field.group(2))
        skipped_tests = counts.get('skipped', 0)
        if has_marker:
            skipped_tests = int(match.group(1))
            metadata_ok = metadata_ok and skipped_tests <= min(counts.get('skipped', 0), total_tests)
            if metadata_ok:
                metadata['test_skips'] = skipped_tests
        elif (metadata_ok and 0 < total_tests <= skipped_tests
              and text.startswith('-' * 70, match.start())
              and _serial_successes_cover_run(text[:match.start()], total_tests, skipped_tests)):
            # Quiet output alone cannot distinguish a fixture from a skipped test.
            skipped_tests = metadata['test_skips'] = 0
        if match.group(3) == 'FAILED' or args.exit_code not in (None, 0):
            evidence = 'failed'
        elif (args.exit_code == 0 and metadata_ok and total_tests > 0 and total_tests > skipped_tests
              and not any(counts.get(k, 0) for k in ('failures', 'errors', 'unexpected successes'))):
            evidence = 'passed'
    elif args.exit_code not in (None, 0):
        evidence = 'failed'
    return {'file': str(Path(args.file).resolve()), 'format': 'unittest',
            'test_status': evidence, 'exit_code': args.exit_code,
            'tests': total_tests, 'counts': counts, **metadata,
            'note': 'One complete unittest run required. Supply its actual exit code; absent/truncated/multiple summaries are unverified.'}, evidence == 'passed'


def node_test_log(args):
    text = _strip_ansi(read_bytes(args.file).decode('utf-8', errors='replace')).replace('\r\n', '\n')
    pattern = (
        r'^(?:ℹ|#) tests ([0-9]{1,18})\n'
        r'(?:ℹ|#) suites ([0-9]{1,18})\n'
        r'(?:ℹ|#) pass ([0-9]{1,18})\n'
        r'(?:ℹ|#) fail ([0-9]{1,18})\n'
        r'(?:ℹ|#) cancelled ([0-9]{1,18})\n'
        r'(?:ℹ|#) skipped ([0-9]{1,18})\n'
        r'(?:ℹ|#) todo ([0-9]{1,18})\n'
        r'(?:ℹ|#) duration_ms [0-9]+(?:\.[0-9]+)?[ \t]*$'
    )
    match = re.search(pattern, text, re.M)
    all_runs = list(re.finditer(r'^(?:ℹ|#) tests (\d+)[ \t]*$', text, re.M))
    terminal = bool(match) and len(all_runs) == 1 and _only_trailing_node_warnings(text[match.end():])
    evidence = 'unverified'
    counts = {}
    total_tests = None
    if terminal:
        total_tests = int(match.group(1))
        counts = {
            'suites': int(match.group(2)),
            'pass': int(match.group(3)),
            'fail': int(match.group(4)),
            'cancelled': int(match.group(5)),
            'skipped': int(match.group(6)),
            'todo': int(match.group(7)),
        }
        if counts['fail'] > 0 or counts['cancelled'] > 0 or args.exit_code not in (None, 0):
            evidence = 'failed'
        elif (args.exit_code == 0 and total_tests > 0 and counts['pass'] > 0
              and total_tests == counts['pass'] + counts['skipped'] + counts['todo']):
            evidence = 'passed'
    elif args.exit_code not in (None, 0):
        evidence = 'failed'
    return {'file': str(Path(args.file).resolve()), 'format': 'node-test',
            'test_status': evidence, 'exit_code': args.exit_code,
            'tests': total_tests, 'counts': counts,
            'note': 'One complete node --test run required. Supply its actual exit code; absent/truncated/multiple summaries are unverified.'}, evidence == 'passed'


def _vitest_counts(line):
    """Keep only complete, non-duplicated categories with a matching total."""
    total_match = re.search(r'\(([0-9]{1,18})\)$', line.rstrip())
    if not total_match or not line[:total_match.start()].endswith((' ', '\t')):
        return {}, None
    counts = {}
    for entry in line[:total_match.start()].split('|'):
        field = re.fullmatch(r'([0-9]{1,18})\s+(passed|failed|skipped|todo|errors)', entry.strip())
        if not field or field.group(2) in counts:
            return counts, None
        counts[field.group(2)] = int(field.group(1))
    total = int(total_match.group(1))
    return counts, total if sum(counts.values()) == total else None


def vitest_log(args):
    text = _strip_ansi(read_bytes(args.file).decode('utf-8', errors='replace'))
    pattern = (
        r'^[ \t]*Test Files[ \t]+([^\r\n]+)\r?\n'
        r'[ \t]*Tests[ \t]+([^\r\n]+)\r?\n'
        r'(?:[ \t]*Errors[ \t]+([^\r\n]+)\r?\n)?'
        r'[ \t]*Start at[ \t]+[^\r\n]+\r?\n'
        r'[ \t]*Duration[ \t]+[^\r\n]+'
    )
    match = re.search(pattern, text, re.M)
    all_runs = list(re.finditer(r'^[ \t]*Test Files[ \t]+', text, re.M))
    terminal = bool(match) and len(all_runs) == 1 and _only_trailing_node_warnings(text[match.end():])
    evidence = 'unverified'
    counts = {}
    total_tests = None
    if terminal:
        files_line, tests_line, errors_line = match.group(1), match.group(2), match.group(3) or ''
        counts, total_tests = _vitest_counts(tests_line)
        file_counts, total_files = _vitest_counts(files_line)
        err_match = re.fullmatch(r'\s*([0-9]{1,18})\s+errors?\s*', errors_line)
        errors_count = int(err_match.group(1)) if err_match else 0
        if file_counts.get('failed', 0):
            counts['files_failed'] = file_counts['failed']
        if errors_count:
            counts['errors'] = counts.get('errors', 0) + errors_count
        has_failures = (counts.get('failed', 0) > 0 or counts.get('errors', 0) > 0
                        or file_counts.get('failed', 0) > 0 or file_counts.get('errors', 0) > 0)
        if has_failures or args.exit_code not in (None, 0):
            evidence = 'failed'
        elif (args.exit_code == 0 and total_tests is not None and total_tests > 0
              and total_files is not None and file_counts.get('passed', 0) > 0
              and (not errors_line or err_match is not None)
              and counts.get('passed', 0) > 0
              and total_tests > counts.get('skipped', 0) + counts.get('todo', 0)):
            evidence = 'passed'
    elif args.exit_code not in (None, 0):
        evidence = 'failed'
    return {'file': str(Path(args.file).resolve()), 'format': 'vitest',
            'test_status': evidence, 'exit_code': args.exit_code,
            'tests': total_tests, 'counts': counts,
            'note': 'One complete vitest run required. Supply its actual exit code; absent/truncated/multiple summaries are unverified.'}, evidence == 'passed'


def test_log(args):
    fmt = getattr(args, 'format', 'unittest')
    if fmt == 'unittest':
        return unittest_log(args)
    if fmt == 'vitest':
        return vitest_log(args)
    if fmt == 'node-test':
        return node_test_log(args)
    raise ToolError('unsupported_test_log_format')


def pm_packet(args):
    # Preserve the existing Planner contract and its simulation/error semantics.
    argv = [str(PLANNER), 'pm-packet', '--plan', args.plan, '--handoff', args.handoff, '--results', args.results]
    if args.allow_simulation:
        argv.append('--allow-simulation')
    code, data = capture(argv)
    return {'delegate': str(PLANNER), 'exit_code': code, 'packet': decode(data)}, code == 0


ACCEPTANCE_MODES = {'native_interaction', 'browser_interaction', 'headless_interaction',
                    'native_visual', 'web_visual', 'automated_test', 'code_review', 'document_review'}


def acceptance_contract_sha256(plan, case):
    contract = {key: plan.get(key) for key in ('project_id', 'plan_id', 'task_id', 'revision', 'artifact_id', 'target_surface')}
    contract['case'] = {key: case.get(key) for key in ('id', 'task_ref', 'feature_id', 'role', 'owner', 'mode', 'steps', 'expected', 'preconditions')}
    contract['case']['required'] = case.get('required', True)
    return hashlib.sha256(json.dumps(contract, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def acceptance_check(args):
    """Check declared coverage and report consistency; never execute or certify evidence."""
    plan = load(args.plan)
    reports = load(args.results) if args.results else None
    issues = []

    def issue(code, path):
        issues.append({'code': code, 'path': path})

    def text(value):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= 4096

    def texts(value):
        return isinstance(value, list) and 0 < len(value) <= 100 and all(text(v) for v in value)

    def rows(value, path):
        if not isinstance(value, list) or len(value) > 5000:
            raise ToolError('invalid_acceptance_list:' + path)
        seen, result = set(), {}
        for i, row in enumerate(value):
            if not isinstance(row, dict):
                raise ToolError('expected_acceptance_object:' + path + '/' + str(i))
            key = row.get('id')
            if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}', key):
                raise ToolError('invalid_acceptance_id:' + path + '/' + str(i))
            if key in seen:
                raise ToolError('duplicate_acceptance_id:' + path + '/' + key)
            seen.add(key); result[key] = row
        return result

    def header(value, label, bound=True):
        if not isinstance(value, dict) or type(value.get('schema_version')) is not int or value['schema_version'] != 1:
            raise ToolError('invalid_acceptance_schema:' + label)
        for key in ('project_id', 'plan_id', 'task_id'):
            if not text(value.get(key)):
                issue('missing_identity', label + '/' + key)
        if not bound:
            return
        if not text(value.get('artifact_id')):
            issue('missing_identity', label + '/artifact_id')
        if not isinstance(value.get('revision'), str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value['revision']):
            issue('expected_full_commit_revision', label + '/revision')
        artifact = value.get('artifact_id')
        if not isinstance(artifact, str) or not re.fullmatch(r'(?:sha256:[0-9a-f]{64}|git:(?:[0-9a-f]{40}|[0-9a-f]{64}))', artifact):
            issue('expected_immutable_artifact_id', label + '/artifact_id')
        elif plan.get('target_surface') in ('native', 'browser', 'mixed') and not artifact.startswith('sha256:'):
            issue('gui_artifact_requires_sha256', label + '/artifact_id')

    if not isinstance(plan, dict):
        raise ToolError('invalid_acceptance_schema:plan')
    stage = plan.get('stage', 'bound')
    if stage not in ('design', 'bound'):
        issue('invalid_plan_stage', 'plan/stage')
    if stage == 'design' and args.results:
        raise ToolError('acceptance_results_require_bound_stage')
    header(plan, 'plan', stage != 'design')
    features = rows(plan.get('features'), 'plan/features')
    cases = rows(plan.get('cases'), 'plan/cases')
    if not features or not cases:
        issue('empty_acceptance_scope', 'plan')
    surface = plan.get('target_surface')
    if surface not in ('native', 'browser', 'files', 'mixed'):
        issue('invalid_target_surface', 'plan/target_surface')
    coverage = set()
    required = []
    for cid, case in cases.items():
        path = 'plan/cases/' + cid
        if type(case.get('required', True)) is not bool:
            raise ToolError('expected_acceptance_boolean:' + path + '/required')
        if case.get('required', True):
            required.append(cid)
        if not isinstance(case.get('feature_id'), str) or case['feature_id'] not in features:
            issue('unknown_feature', path + '/feature_id')
        if not text(case.get('task_ref')):
            issue('missing_task_ref', path + '/task_ref')
        if stage == 'design' and not text(case.get('role')):
            issue('missing_required_role', path + '/role')
        if stage != 'design' and not text(case.get('owner')):
            issue('missing_owner', path + '/owner')
        for key in ('steps', 'expected', 'preconditions'):
            if not texts(case.get(key)):
                issue('missing_' + key, path + '/' + key)
        mode = case.get('mode')
        if not isinstance(mode, str) or mode not in ACCEPTANCE_MODES:
            issue('invalid_evidence_mode', path + '/mode')
        if ((surface == 'native' and mode in ('browser_interaction', 'headless_interaction', 'web_visual'))
                or (surface == 'browser' and mode in ('native_interaction', 'native_visual'))
                or (surface == 'files' and mode in ('native_interaction', 'native_visual', 'browser_interaction', 'headless_interaction', 'web_visual'))):
            issue('surface_evidence_mismatch', path + '/mode')
        if case.get('required', True) and isinstance(mode, str) and isinstance(case.get('feature_id'), str):
            coverage.add((case['feature_id'], mode))
    for fid, feature in features.items():
        modes = feature.get('required_modes')
        if not texts(modes) or any(m not in ACCEPTANCE_MODES for m in modes) or len(set(modes)) != len(modes):
            issue('invalid_required_modes', 'plan/features/' + fid + '/required_modes')
            continue
        for mode in modes:
            if (fid, mode) not in coverage:
                issue('missing_feature_coverage', 'plan/features/' + fid + '/' + mode)
    passed = 0
    statuses = {}
    if args.results:
        header(reports, 'results')
        for key in ('project_id', 'plan_id', 'task_id', 'revision', 'artifact_id'):
            if not same_json(plan.get(key), reports.get(key)):
                issue('identity_mismatch', 'results/' + key)
        reported = rows(reports.get('cases'), 'results/cases')
        for cid in reported.keys() - cases.keys():
            issue('unexpected_case', 'results/cases/' + cid)
        for cid, case in cases.items():
            path = 'results/cases/' + cid
            row = reported.get(cid)
            if row is None:
                if cid in required:
                    issue('missing_result', path)
                    statuses['missing'] = statuses.get('missing', 0) + 1
                continue
            status = row.get('status')
            if not isinstance(status, str) or status not in ('passed', 'failed', 'blocked', 'unverified', 'not_run'):
                issue('invalid_case_status', path + '/status'); status = 'invalid'
            statuses[status] = statuses.get(status, 0) + 1
            for key, expected in (('owner', case.get('owner')), ('mode', case.get('mode')),
                                  ('revision', plan.get('revision')), ('artifact_id', plan.get('artifact_id'))):
                if not same_json(row.get(key), expected):
                    issue('case_identity_mismatch', path + '/' + key)
            if status != 'passed':
                if cid in required:
                    issue('required_case_not_passed', path + '/status')
                blocker = row.get('blocker')
                if not isinstance(blocker, dict) or not all(text(blocker.get(k)) for k in ('reason', 'owner', 'next_action')):
                    issue('missing_blocker_followup', path + '/blocker')
                continue
            for key in ('assignment_ref', 'result_ref'):
                if not text(row.get(key)):
                    issue('missing_' + key, path + '/' + key)
            if row.get('contract_sha256') != acceptance_contract_sha256(plan, case):
                issue('case_contract_mismatch', path + '/contract_sha256')
            if not texts(row.get('evidence')):
                issue('missing_evidence', path + '/evidence')
            if not text(row.get('observed')):
                issue('missing_observed_result', path + '/observed')
            stamp = row.get('observed_at')
            try:
                dt = datetime.datetime.fromisoformat(stamp.replace('Z', '+00:00')) if isinstance(stamp, str) else None
                if dt is None or dt.utcoffset() is None:
                    raise ValueError()
            except ValueError:
                issue('missing_zoned_observation_time', path + '/observed_at')
            passed += 1
    return {'project_id': plan.get('project_id'), 'plan_id': plan.get('plan_id'), 'task_id': plan.get('task_id'),
            'revision': plan.get('revision'), 'artifact_id': plan.get('artifact_id'),
            'phase': 'reported_results' if args.results else stage,
            'features': len(features), 'cases': len(cases), 'required_cases': len(required),
            'reported_passed_cases': passed, 'reported_status_counts': statuses, 'issues': issues,
            'case_contract_sha256': {cid: acceptance_contract_sha256(plan, case) for cid, case in cases.items()},
            'evidence_verified': False, 'product_verified': False, 'execution_authorized': False,
            'note': 'Declared coverage and report consistency only. References are not opened; no GUI, tests, dispatch or approval is performed. PM verifies original scope and actual evidence.'}, not issues


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--version', action='version', version=VERSION)
    subs = p.add_subparsers(dest='command', required=True)
    subs.add_parser('catalog')
    q = subs.add_parser('repo-status'); q.add_argument('--repo', required=True); q.add_argument('--revision')
    q = subs.add_parser('verify-files'); q.add_argument('--repo', required=True); q.add_argument('--revision', required=True); q.add_argument('--path', action='append', required=True)
    q = subs.add_parser('json-check'); source = q.add_mutually_exclusive_group(required=True); source.add_argument('--file'); source.add_argument('--url'); q.add_argument('--select', action='append', default=[]); q.add_argument('--expect')
    q = subs.add_parser('test-log'); q.add_argument('--file', required=True); q.add_argument('--format', choices=['unittest', 'vitest', 'node-test'], required=True); q.add_argument('--exit-code', type=int)
    q = subs.add_parser('pm-packet'); q.add_argument('--plan', required=True); q.add_argument('--handoff', required=True); q.add_argument('--results', required=True); q.add_argument('--allow-simulation', action='store_true')
    q = subs.add_parser('acceptance-check', help='Check declared feature coverage and optional final reports without executing work'); q.add_argument('--plan', required=True); q.add_argument('--results')
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    envelope = {'schema_version': 1, 'tool_version': VERSION, 'command': args.command,
                'observed_at': datetime.datetime.now(datetime.timezone.utc).isoformat()}
    try:
        if args.command == 'catalog':
            result, ok = load(ROOT / 'catalog.json'), True
        else:
            fn = {'repo-status': repo_status, 'verify-files': verify_files, 'json-check': json_check,
                  'test-log': test_log, 'pm-packet': pm_packet, 'acceptance-check': acceptance_check}[args.command]
            result, ok = fn(args)
        envelope.update(status='ok' if ok else 'check_failed', result=result)
        code = 0 if ok else 1
        output = _observation_json(envelope) if args.command == 'json-check' else json.dumps(envelope, allow_nan=False)
    except (ToolError, OSError, ValueError, subprocess.SubprocessError, RecursionError) as exc:
        envelope.pop('result', None)
        envelope.update(status='error', error=str(exc) if isinstance(exc, ToolError) else type(exc).__name__)
        output = json.dumps(envelope, allow_nan=False)
        code = 2
    print(output)
    return code


if __name__ == '__main__':
    sys.exit(main())
