"""Evidence contract for full merge reviews. A failed review is never promoted."""
import re
import subprocess

from ..repo_profile import clean_git_env
from .common import collect_changed_paths


MERGE_FINDINGS_VERSION = 2

MERGE_RULES = """병합 검수: 전체 diff와 기존 호출자·의존성·공유 정책·테스트의 상호작용을 모두 확인하라.
checked_sha는 후보 전체 SHA, evidence에는 changed_files의 각 변경 파일마다 별도 항목으로 해당 상대경로를 공백·문장부호·백틱으로 구분해 적고 실제 확인한 호출·검증 근거를 기록한다(한 항목당 최대 1개 변경 파일만 인정; 여러 변경 파일 경로를 함께 언급하면 항목 맨 앞의 대상 파일만 인정, 경로 제외 설명 10자 이상·서로 다른 문자 5개 이상).
읽기 전용 샌드박스 제약이나 선택 도구 부재 등 참고 사항은 evidence에만 적는다.
필수 검증 누락만 unverified_items에 기록하며, 하나라도 있으면 통과할 수 없다.
신규·회귀·악화·노출·상호작용 결함, 보안·권한·비용·데이터 무결성·필수 계약 위반, 관련성 불명은
항상 BLOCKER 또는 SHOULD_FIX로 보고하고 fail로 판정한다. 차단 항목마다 발생 원인과 영향 경로를 명시한다.
파일이 그대로라는 사실만으로 무관함을 추정하지 말 것. 기존의 독립적인 유지보수 부채만 FOLLOW_UP으로
기록할 수 있다. 이번 변경이 수정하지 않은 기존 형제 파일(base==head)에 원래부터 존재하던 정책 분산·중복 정리나
단일 소유자화 리팩터링은, 이번 변경으로 새로 깨지거나 계약이 모순·회귀하지 않는 한 SHOULD_FIX가 아니라 FOLLOW_UP으로 기록한다.
NIT는 단순 표현·스타일에 한한다. 항목당 한 줄, severity 접두사 필수.
FOLLOW_UP과 NIT만 있고 검수가 완료된 경우 pass가 가능하다. 판단 근거가 부족하면 차단한다."""

FINDER_RULES = """FOLLOW_UP 형식: FOLLOW_UP: 상대경로:행 | 기존 문제 | base에서 확인한 근거 | 변경 영향이 없는 호출·의존 경로 근거 | 후속 작업
base와 후보에서 파일 전체가 동일한 일반 텍스트 파일만 허용한다. 각 설명은 구체적인 10자 이상으로 쓴다."""

SYNTH_RULES = """두 Finder의 FOLLOW_UP을 하나씩 원본과 독립적으로 대조한다. 실패 판정에서도 확인한 항목은 중복도 각각 남긴다.
형식: FOLLOW_UP: finder1.2 | 별도로 확인한 상호작용 배제 근거 (10자 이상, Finder findings 배열의 1부터 시작하는 번호).
미확인·불일치·종합 단계에서 처음 발견한 결함은 차단한다. Finder의 실패나 차단 항목을 낮추거나 생략해 통과시킬 수 없다."""

_LINE_NUMBER = re.compile(r"[1-9]\d{0,7}", re.ASCII)
_LEVEL = r"(?:BLOCKER|CRITICAL|MUST[_ -]?FIX|SHOULD[_ -]?FIX)"
_NESTED_LEVEL = re.compile(
    rf"\[\s*{_LEVEL}\s*\]|\b{_LEVEL}\s*(?:[:：]|\[|\([^)\n]{{1,64}}\)\s*[:：])|\b{_LEVEL}\s+[-—]|^\s*(?-i:{_LEVEL})(?=\s|$)",
    re.I,
)
_BLOCKING_PREFIX = re.compile(r"^\s*(?:BLOCKER|SHOULD[_ -]?FIX)(?:\s*[:：]|\s*\[)", re.I)

# Match standalone observations about the previous run's downstream outcomes
# in strict O(n) time without nested-quantifier backtracking.
# A location, cause, or other description of a candidate defect remains review evidence.
_BLOCKING_LABEL_RE = re.compile(
    r"^(?:BLOCKER|SHOULD[_ -]?FIX)\s*(?:\[[\w -]{1,80}\]\s*[:：]?|[:：])\s*",
    re.I,
)
_TRAILING_DOT_RE = re.compile(r"\s*\.\s*$")

_EN_ARTICLE = r"(?:(?:the|this run's) )?"
_EN_PR = r"(?:PR|pull request)(?: #?\d+)?"
_EN_EXPLICIT_STEP = (
    rf"{_EN_ARTICLE}"
    r"(?:`?omb-runner/merge`? status(?: publication)?"
    r"|merge status(?: publication)?"
    r"|status publication"
    rf"|{_EN_PR}(?:'s merge| merge)"
    r"|final gate (?:verdict|decision))"
)
_EN_PR_ONLY_STEP = rf"{_EN_ARTICLE}{_EN_PR}"
_EN_GENERAL_PRED = (
    r"(?:(?:(?:is|was|are|were) (?:still )?)?(?:pending|incomplete|unverified|missing)"
    r"|(?:is|was|are|were|has|have) not (?:(?:yet )?(?:been )?(?:published|posted|merged|completed|verified|confirmed)"
    r"|(?:been )?(?:published|posted|merged|completed|verified|confirmed) yet))"
)
_EN_MERGE_PRED = (
    r"(?:(?:(?:is|was|are|were) (?:still )?)?unmerged"
    r"|(?:is|was|are|were|has|have) not (?:(?:yet )?(?:been )?merged|(?:been )?merged yet))"
)
_EN_RUN_SUFFIX = r"(?: (?:for|in) this (?:run|review))?"
_EN_JOIN_RE = re.compile(r"\s*;\s*|\s*,\s+and\s+|\s+and\s+|\s*,\s+", re.I)
_EN_EXPLICIT_STEP_RE = re.compile(_EN_EXPLICIT_STEP, re.I)
_EN_CLAUSE_RE = re.compile(
    rf"(?:{_EN_EXPLICIT_STEP} {_EN_GENERAL_PRED}|{_EN_PR_ONLY_STEP} {_EN_MERGE_PRED}){_EN_RUN_SUFFIX}",
    re.I,
)
_EN_SHARED_PRED_RE = re.compile(rf"^(.*?) ({_EN_GENERAL_PRED}){_EN_RUN_SUFFIX}$", re.I)
_EN_SHARED_MERGE_PRED_RE = re.compile(rf"^(.*?) ({_EN_MERGE_PRED}){_EN_RUN_SUFFIX}$", re.I)
_EN_ANY_STEP_RE = re.compile(rf"(?:{_EN_EXPLICIT_STEP}|{_EN_PR_ONLY_STEP})", re.I)
_EN_VERIFY_PREFIX_RE = re.compile(
    r"^(?:could not|unable to|failed to) (?:verify|confirm)(?: (whether|that))? ",
    re.I,
)
_EN_INSTRUCTION_RE = re.compile(r"^(?:confirm|verify|check|ensure|validate|report)(?: (whether|that))? ", re.I)
_EN_DELIVER_RE = re.compile(
    rf"(?:(?:deliver|ship|merge) {_EN_PR_ONLY_STEP}(?: (?:cleanly )?into [\w./-]+)?)",
    re.I,
)
_EN_COMPLETED_CLAUSE_RE = re.compile(
    rf"(?:{_EN_PR_ONLY_STEP} (?:is|was|has been) merged"
    rf"|{_EN_EXPLICIT_STEP} (?:is|was|has been) (?:published|posted|merged|completed)"
    rf"|(?:this|the current) (?:run|review) (?:has )?"
    rf"(?:(?:published|posted|completed) {_EN_EXPLICIT_STEP}|merged {_EN_PR_ONLY_STEP}))"
    rf"{_EN_RUN_SUFFIX}",
    re.I,
)


def _is_en_stale_outcome(text: str, *, instruction: bool) -> bool:
    if not text.isascii() and "`" not in text:
        return False
    if instruction and _EN_DELIVER_RE.fullmatch(text):
        return True
    m_prefix = _EN_VERIFY_PREFIX_RE.match(text) or (instruction and _EN_INSTRUCTION_RE.match(text))
    if m_prefix:
        rest = text[m_prefix.end():]
        tail_m = re.search(rf"{_EN_RUN_SUFFIX}$", rest, re.I)
        if tail_m and tail_m.start() < len(rest):
            rest = rest[:tail_m.start()]
        parts = _EN_JOIN_RE.split(rest)
        return all(
            _EN_EXPLICIT_STEP_RE.fullmatch(part)
            or ((instruction or m_prefix[1]) and (
                _EN_COMPLETED_CLAUSE_RE.fullmatch(part) or _EN_CLAUSE_RE.fullmatch(part)
            ))
            for part in parts
        )

    parts = _EN_JOIN_RE.split(text)
    if all(
        _EN_CLAUSE_RE.fullmatch(part) or (instruction and _EN_COMPLETED_CLAUSE_RE.fullmatch(part))
        for part in parts
    ):
        return True

    # Shared predicate form: "the X and the Y were not verified/merged".
    for pred_re, step_re in (
        (_EN_SHARED_PRED_RE, _EN_EXPLICIT_STEP_RE),
        (_EN_SHARED_MERGE_PRED_RE, _EN_ANY_STEP_RE),
    ):
        sm = pred_re.match(text)
        if sm:
            subj_parts = _EN_JOIN_RE.split(sm.group(1))
            if subj_parts and all(step_re.fullmatch(part) for part in subj_parts):
                return True
    return False


_KO_RUN_PREFIX_RE = re.compile(r"(?:아직\s+)?(?:(?:이|이번|현재|해당)\s+(?:실행|검수)(?:의|에서(?:는)?)\s+)?")
_KO_EXPLICIT_STEP_STR = (
    r"(?:`?omb-runner/merge`?\s+상태(?:\s*게시)?"
    r"|상태\s*게시"
    r"|PR(?:\s*#\d+)?\s+병합"
    r"|병합"
    r"|최종\s+게이트\s+판정)"
)
_KO_BARE_STATUS_STR = r"상태"
_KO_BARE_PR_STR = r"PR(?:\s*#\d+)?"
_KO_STEP_UNIT_RE = re.compile(rf"(?:{_KO_EXPLICIT_STEP_STR}|{_KO_BARE_PR_STR}|{_KO_BARE_STATUS_STR})")
_KO_SUBJ_JOIN_RE = re.compile(r"(?:와\s+|과\s+|,\s*|\s+및\s+)")
_KO_PARTICLE_RE = re.compile(r"[이가은는을를]?\s+")

_KO_TERM_END = r"(?:았(?:습니다|음|다)|습니다|음|다|는다)"
_KO_CONN_END = r"(?:았(?:고,?|으며|어서|으므로|으니까|어|아)|고,?|으며|어서|으므로|으니까|어|아서|아)"
_KO_COULD_NOT_TERM = r"못(?:함|합니다|한다|했(?:습니다|음|다)?)"
_KO_COULD_NOT_CONN = r"못(?:해(?:서)?|하(?:고|며|여|여서)|했(?:고|으며|어서|어))"
_KO_CANNOT_TERM = r"없(?:습니다|음|다|었(?:습니다|음|다))"
_KO_CANNOT_CONN = r"없(?:고|으며|어서|어|었(?:고|으며|어서|어))"


def _ko_pred_re(verb: str, *, terminal: bool) -> re.Pattern[str]:
    prefix = r"(?:(?:완료(?:\s+여부)?|여부)(?:[를을이가은는])?\s*)?"
    if terminal:
        return re.compile(
            rf"(?:{prefix}(?:미완료|미확인|미검증)"
            rf"|{prefix}(?:확인|검증)(?:하지\s*{_KO_COULD_NOT_TERM}|할\s*수\s*{_KO_CANNOT_TERM})"
            rf"|(?:아직\s+|실제로\s+)?{prefix}(?:{verb})\s*되지\s*(?:않{_KO_TERM_END}|{_KO_COULD_NOT_TERM}))"
        )
    return re.compile(
        rf"(?:{prefix}(?:미완료|미확인|미검증)(?:이며|이고|,|\s*;)"
        rf"|{prefix}(?:확인|검증)(?:하지\s*{_KO_COULD_NOT_CONN}|할\s*수\s*{_KO_CANNOT_CONN})"
        rf"|(?:아직\s+|실제로\s+)?{prefix}(?:{verb})\s*되지\s*(?:않{_KO_CONN_END}|{_KO_COULD_NOT_CONN}))"
    )


def _ko_restricted_pred_re(verb: str, *, terminal: bool) -> re.Pattern[str]:
    if terminal:
        return re.compile(rf"(?:아직\s+|실제로\s+)?(?:{verb})\s*되지\s*(?:않{_KO_TERM_END}|{_KO_COULD_NOT_TERM})")
    return re.compile(rf"(?:아직\s+|실제로\s+)?(?:{verb})\s*되지\s*(?:않{_KO_CONN_END}|{_KO_COULD_NOT_CONN})")


_KO_EXPLICIT_TERM_RE = _ko_pred_re(r"게시|병합|완료|확인|검증", terminal=True)
_KO_EXPLICIT_CONN_RE = _ko_pred_re(r"게시|병합|완료|확인|검증", terminal=False)
_KO_MERGE_TERM_RE = _ko_restricted_pred_re(r"병합", terminal=True)
_KO_MERGE_CONN_RE = _ko_restricted_pred_re(r"병합", terminal=False)
_KO_PUBLISH_TERM_RE = _ko_restricted_pred_re(r"게시", terminal=True)
_KO_PUBLISH_CONN_RE = _ko_restricted_pred_re(r"게시", terminal=False)
_KO_INTER_CLAUSE_WS_RE = re.compile(r"\s+")
_KO_CONFIRM_INSTRUCTION = r"(?:확인|검증)(?:해\s*주세요|하라|한다|하세요|할\s*것)?"
_KO_INSTRUCTION_RE = {
    kind: re.compile(rf"{predicate}{_KO_CONFIRM_INSTRUCTION}")
    for kind, predicate in (
        ("explicit", r"(?:(?:완료(?:\s+여부)?|여부)[를을이가은는]?\s*)?"),
        ("merge", r"병합\s*(?:됐는지|되었는지|되었는지를)\s*"),
        ("publish", r"게시\s*(?:됐는지|되었는지|되었는지를)\s*"),
    )
}


def _match_ko_subjects(text: str, pos: int) -> tuple[int, str] | None:
    """Parse one or more Korean delivery steps and return (end_pos, requirement_kind)."""
    needs: set[str] = set()
    cur = pos
    count = 0
    while cur < len(text):
        m = _KO_STEP_UNIT_RE.match(text, cur)
        if not m:
            return None
        token = m.group(0)
        if token == "상태":
            needs.add("publish")
        elif re.fullmatch(_KO_BARE_PR_STR, token):
            needs.add("merge")
        else:
            needs.add("explicit")
        cur = m.end()
        count += 1
        jm = _KO_SUBJ_JOIN_RE.match(text, cur)
        if jm and _KO_STEP_UNIT_RE.match(text, jm.end()):
            cur = jm.end()
            continue
        break
    if count == 0:
        return None
    pm = _KO_PARTICLE_RE.match(text, cur)
    if not pm:
        return None
    cur = pm.end()
    # A mixed subject list with a bare step requires the predicate to name that
    # bare step's downstream action; multiple different bare kinds cannot share one.
    bare = needs - {"explicit"}
    if len(bare) > 1:
        return None
    return cur, (next(iter(bare)) if bare else "explicit")


def _is_ko_stale_outcome(text: str, *, instruction: bool) -> bool:
    pos = 0
    n = len(text)
    clauses = 0
    while pos < n:
        prev = pos
        rm = _KO_RUN_PREFIX_RE.match(text, pos)
        if rm:
            pos = rm.end()
        subj = _match_ko_subjects(text, pos)
        if subj is None:
            return False
        pos, kind = subj
        if kind == "merge":
            term_re, conn_re = _KO_MERGE_TERM_RE, _KO_MERGE_CONN_RE
        elif kind == "publish":
            term_re, conn_re = _KO_PUBLISH_TERM_RE, _KO_PUBLISH_CONN_RE
        else:
            term_re, conn_re = _KO_EXPLICIT_TERM_RE, _KO_EXPLICIT_CONN_RE

        cm = conn_re.match(text, pos)
        if cm:
            next_pos = cm.end()
            ws = _KO_INTER_CLAUSE_WS_RE.match(text, next_pos)
            if not ws or ws.end() >= n:
                return False
            pos = ws.end()
            clauses += 1
            if pos <= prev:
                return False
            continue

        tm = term_re.match(text, pos)
        if tm and tm.end() == n:
            return True
        return instruction and _KO_INSTRUCTION_RE[kind].fullmatch(text, pos) is not None
    return clauses > 0


_PR_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])(?:PR|pull request)\s*#?\s*(\d+)(?!\d)", re.I)


def _normalize_pr_number(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number > 0 else None
    return None


def current_pr_number(ctx) -> int | None:
    """Return the PR number this run belongs to when the context identifies one."""
    if not isinstance(ctx, dict):
        return None
    for key in ("deliver_pr", "pr_number", "pull_request"):
        direct = _normalize_pr_number(ctx.get(key))
        if direct is not None:
            return direct
    task = ctx.get("task_snapshot")
    task = task if isinstance(task, dict) else {}
    for value in (task.get("task_id"), ctx.get("task_id"), ctx.get("work_item_id")):
        if isinstance(value, str):
            match = re.search(r"(?:^|-)pr-(\d+)(?:$|-)", value, re.I)
            if match:
                return int(match.group(1))
    acceptance = task.get("acceptance")
    if not isinstance(acceptance, list):
        acceptance = []
    values = [task.get("title"), task.get("task_ref"), *acceptance, task.get("goal")]
    for value in values:
        if not isinstance(value, str):
            continue
        match = _PR_NUMBER_RE.search(value)
        if match:
            return int(match.group(1))
    return None


def _pr_numbers_match(text: str, pr_number: int | None) -> bool:
    expected = _normalize_pr_number(pr_number)
    if expected is None:
        return True
    return all(int(found) == expected for found in _PR_NUMBER_RE.findall(text))


def is_stale_delivery_outcome_finding(item, *, pr_number: int | None = None) -> bool:
    """Recognize an old finding limited to the execution's own gate, status, or merge."""
    if not isinstance(item, str) or item.splitlines() != [item]:
        return False
    stripped = item.strip()
    m = _BLOCKING_LABEL_RE.match(stripped)
    if not m:
        return False
    return is_stale_delivery_outcome_text(stripped[m.end():], pr_number=pr_number)


def is_stale_delivery_outcome_text(
    item, *, pr_number: int | None = None, instruction: bool = False,
) -> bool:
    """Recognize a pure downstream outcome in evidence or in a verifier instruction."""
    if not isinstance(item, str) or item.splitlines() != [item]:
        return False
    text = _TRAILING_DOT_RE.sub("", item.strip())
    if not text:
        return False
    if not _pr_numbers_match(text, pr_number):
        return False
    return _is_en_stale_outcome(text, instruction=instruction) or _is_ko_stale_outcome(text, instruction=instruction)


def _parse_location(location: str) -> tuple[str, int] | None:
    path, sep, line_str = location.rpartition(":")
    if not sep or not _LINE_NUMBER.fullmatch(line_str) or not path:
        return None
    try:
        encoded = path.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if len(encoded) > 1024:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return None
    if any(part in ("", ".", "..") for part in path.split("/")):
        return None
    return path, int(line_str)


def _unchanged_line(repo, base, head, location):
    parsed = _parse_location(location)
    if not parsed:
        return False
    path, line_no = parsed

    def git(*args):
        return subprocess.run(
            ["git", "--no-replace-objects", "--literal-pathspecs", "-c", "core.quotePath=false", "-C", repo, *args],
            env=clean_git_env(), capture_output=True, check=True, timeout=10,
        ).stdout

    try:
        entry = git("ls-tree", "-z", base, "--", path)
        if entry != git("ls-tree", "-z", head, "--", path):
            return False
        meta, _, name = entry.partition(b"\t")
        if name != path.encode("utf-8") + b"\0" or not meta.startswith((b"100644 blob ", b"100755 blob ")):
            return False
        blob = meta.split()[-1].decode("ascii")
        if int(git("cat-file", "-s", blob)) > 2 * 1024 * 1024:
            return False
        text = git("cat-file", "blob", blob).decode("utf-8")
        lines = text.split("\n")
        return "\0" not in text and line_no <= len(lines) and bool(lines[line_no - 1].strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _explanation(value):
    return len(value.strip()) >= 10 and len(set(value.strip())) >= 5


_LINE_SUFFIX = re.compile(r":[1-9]\d{0,7}(?:-[1-9]\d{0,7})?$")
_DELIMITED_SPAN = re.compile(r"`([^`\n]+)`|\"([^\"\n]+)\"|(?<!\w)'([^'\n]+)'(?!\w)")
_LEAD_WRAPPERS = "`\"'([{<「『（【"
_TRAIL_WRAPPERS = "`\"')]} >」』）】".replace(" ", "")
_TRAIL_PUNCT = ",;:."
_TRAIL_CHARS = _TRAIL_WRAPPERS + _TRAIL_PUNCT
_SPACED_LEFT = re.escape(_LEAD_WRAPPERS)
_SPACED_RIGHT = re.escape(_TRAIL_CHARS)


_LEADING_BULLET = re.compile(r"^\s*(?:[-•*]|\d+[.)])?\s*[`\"'([{<「『（【]*$")
_SUBJECT_SEPARATORS = (":", "：", "|", "—", "–", "- ")


def _match_target_path(candidate: str, target_paths: set[str]) -> str | None:
    if not candidate:
        return None
    if candidate in target_paths:
        return candidate
    stripped = _LINE_SUFFIX.sub("", candidate)
    if stripped != candidate and stripped in target_paths:
        return stripped
    return None


def _match_token_path_span(token: str, target_paths: set[str]) -> tuple[int, int, str] | None:
    matched = _match_target_path(token, target_paths)
    if matched is not None:
        return 0, len(token), matched
    left = 0
    right = len(token)
    while left < right:
        if token[left] in _LEAD_WRAPPERS:
            while left < right and token[left] in _LEAD_WRAPPERS:
                left += 1
            matched = _match_target_path(token[left:right], target_paths)
            if matched is not None:
                return left, right, matched
            continue
        if token[right - 1] in _TRAIL_CHARS:
            right -= 1
            matched = _match_target_path(token[left:right], target_paths)
            if matched is not None:
                return left, right, matched
            continue
        break
    return None


def _compile_spaced_path_matchers(target_paths: set[str]) -> list[tuple[str, re.Pattern[str]]]:
    spaced = [path for path in target_paths if any(ch.isspace() for ch in path)]
    return [
        (
            path,
            re.compile(
                rf"(?<![^\s{_SPACED_LEFT}])"
                rf"{re.escape(path)}(?::[1-9]\d{{0,7}}(?:-[1-9]\d{{0,7}})?)?"
                rf"(?=$|\s|[{_SPACED_RIGHT}]+(?=$|\s))"
            ),
        )
        for path in sorted(spaced, key=len, reverse=True)
    ]


def _extract_cited_paths(
    ev: str,
    target_paths: set[str],
    spaced_matchers: list[tuple[str, re.Pattern[str]]],
) -> tuple[list[tuple[int, int, str]], str]:
    spans: list[tuple[int, int, str]] = []
    scan_buf = list(ev)
    rem_buf = list(ev)

    def _blank(buf: list[str], start: int, end: int) -> None:
        for idx in range(start, end):
            buf[idx] = " "

    for match in _DELIMITED_SPAN.finditer(ev):
        inner = match.group(1) or match.group(2) or match.group(3) or ""
        hit = _match_target_path(inner, target_paths)
        _blank(scan_buf, match.start(), match.end())
        if hit is not None:
            spans.append((match.start(), match.end(), hit))
            _blank(rem_buf, match.start(), match.end())

    if spaced_matchers:
        cur = "".join(scan_buf)
        for path, pattern in spaced_matchers:
            for match in pattern.finditer(cur):
                spans.append((match.start(), match.end(), path))
                _blank(scan_buf, match.start(), match.end())
                _blank(rem_buf, match.start(), match.end())
            cur = "".join(scan_buf)

    cur = "".join(scan_buf)
    for match in re.finditer(r"\S+", cur):
        hit = _match_token_path_span(match.group(0), target_paths)
        if hit is not None:
            rel_start, rel_end, path = hit
            abs_start = match.start() + rel_start
            abs_end = match.start() + rel_end
            spans.append((abs_start, abs_end, path))
            _blank(scan_buf, abs_start, abs_end)
            _blank(rem_buf, abs_start, abs_end)

    spans.sort(key=lambda item: item[0])
    return spans, "".join(rem_buf)


def _covered_path_for_entry(
    ev: str,
    spans: list[tuple[int, int, str]],
    remainder: str,
) -> str | None:
    """Credit at most one changed path per evidence entry with grounded explanation."""
    if not spans or not _explanation(remainder):
        return None
    unique_paths = {path for _, _, path in spans}
    if len(unique_paths) == 1:
        return spans[0][2]
    first_start, first_end, first_path = spans[0]
    if not _LEADING_BULLET.fullmatch(ev[:first_start]):
        return None
    next_other_start = next(start for start, _, path in spans if path != first_path)
    between_chars = list(ev[first_end:next_other_start])
    for start, end, path in spans[1:]:
        if start >= next_other_start:
            break
        if path == first_path:
            for idx in range(max(0, start - first_end), min(len(between_chars), end - first_end)):
                between_chars[idx] = " "
    between = "".join(between_chars)
    after_wrappers = between.lstrip(" `\"')]}」』）】")
    if after_wrappers.startswith(_SUBJECT_SEPARATORS) or _explanation(between):
        return first_path
    return None


def _missing_evidence_paths(
    evidence_items,
    target_paths: set[str],
    spaced_matchers: list[tuple[str, re.Pattern[str]]] | None = None,
) -> list[str]:
    if not target_paths:
        return ["<changed_files>"]
    if not isinstance(evidence_items, list):
        return sorted(target_paths)
    if spaced_matchers is None:
        spaced_matchers = _compile_spaced_path_matchers(target_paths)
    covered: set[str] = set()
    for ev in evidence_items:
        if not isinstance(ev, str) or not ev.strip():
            continue
        spans, remainder = _extract_cited_paths(ev, target_paths, spaced_matchers)
        hit = _covered_path_for_entry(ev, spans, remainder)
        if hit is not None:
            covered.add(hit)
    return sorted(path for path in target_paths if path not in covered)


def _classify_finding(item, *, role: str) -> tuple[str, list[str] | None]:
    """Classify a finding item identically across stale, incomplete, and synth-enforced paths.

    Returns one of:
    - ("malformed", None): non-string, empty, or multiline item (always BLOCKER)
    - ("nit", None): single-line advisory NIT without nested blocking severity
    - ("follow_up", fields): syntactically valid FOLLOW_UP meeting role's field contract
    - ("unproven_follow_up", fields): FOLLOW_UP failing Finder's 5-field/distinct/location contract
    - ("blocking", None): explicit blocking or unsupported finding
    """
    if not isinstance(item, str) or not item or item.splitlines() != [item]:
        return "malformed", None
    if item.startswith("NIT:") and item[4:].strip() and not _NESTED_LEVEL.search(item[4:]):
        return "nit", None
    if item.startswith("FOLLOW_UP: "):
        fields = [s.strip() for s in item.removeprefix("FOLLOW_UP: ").split("|")]
        if any(not _explanation(field) or _NESTED_LEVEL.search(field) for field in fields[1:]):
            return "blocking", None
        if role == "synth":
            return "follow_up", fields
        if len(fields) == 5 and len(set(fields[1:])) == 4 and _parse_location(fields[0]) is not None:
            return "follow_up", fields
        return "unproven_follow_up", fields
    return "blocking", None


def _format_finder_blocking_entry(role: str, index: int, item, *, sha_label: str | None = None) -> str | None:
    kind, _ = _classify_finding(item, role=role)
    if kind in ("nit", "follow_up"):
        return None
    suffix = f" (from {role}, checked_sha={sha_label})" if sha_label is not None else ""
    if kind == "blocking" and isinstance(item, str) and _BLOCKING_PREFIX.match(item):
        return f"{item.strip()}{suffix}"
    sha_tag = f" (checked_sha={sha_label})" if sha_label is not None else ""
    return f"BLOCKER: {role}.{index}{sha_tag}: {item}"


def _format_stale_finding(role: str, index: int, item, sha_label: str) -> str | None:
    return _format_finder_blocking_entry(role, index, item, sha_label=sha_label)


def collect_blocking_findings(
    finders: dict, *, expected_sha: str | None = None, discard_stale_delivery_outcomes: bool = False,
    pr_number: int | None = None,
) -> list[str]:
    """Return deduplicated non-advisory findings from completed Finders in original severity."""
    preserved: list[str] = []
    seen: set[str] = set()
    for role in ("finder1", "finder2"):
        result = finders.get(role) if isinstance(finders, dict) else None
        if not isinstance(result, dict):
            continue
        stale = expected_sha is not None and result.get("checked_sha") != expected_sha
        raw_sha = result.get("checked_sha")
        sha_label = (
            (raw_sha.strip() if isinstance(raw_sha, str) and raw_sha.strip() else "missing")
            if stale else None
        )
        for index, item in enumerate(result.get("findings") or [], 1):
            if discard_stale_delivery_outcomes and is_stale_delivery_outcome_finding(item, pr_number=pr_number):
                continue
            entry = _format_finder_blocking_entry(role, index, item, sha_label=sha_label)
            if not entry or entry in seen:
                continue
            seen.add(entry)
            preserved.append(entry)
    return preserved


def _incomplete_review_message(role: str) -> str:
    return f"{role}: incomplete or unsuccessful review"


def collect_synth_blocking_findings(
    result, *, expected_sha: str | None = None, pr_number: int | None = None,
) -> list[str]:
    """Return a synthesizer result's blocking findings in original severity.

    Used when an old-scope synthesizer result is discarded: defects only the
    synthesizer reported must survive in the stale-finder audit so an
    interrupted re-review preserves them. Runner-generated status markers
    provide no independent evidence of a candidate defect.
    """
    if not isinstance(result, dict):
        return []
    stale = expected_sha is not None and result.get("checked_sha") != expected_sha
    raw_sha = result.get("checked_sha")
    sha_label = (
        (raw_sha.strip() if isinstance(raw_sha, str) and raw_sha.strip() else "missing")
        if stale else None
    )
    preserved: list[str] = []
    seen: set[str] = set()
    verdict_markers = tuple(f"BLOCKER: {_incomplete_review_message(role)}"
                            for role in ("finder1", "finder2", "synth"))
    for index, item in enumerate(result.get("findings") or [], 1):
        if item == "merge_review_diff_incomplete" or item in verdict_markers:
            continue
        if not stale and is_stale_delivery_outcome_finding(item, pr_number=pr_number):
            continue
        if isinstance(item, str) and item.startswith("review_status=incomplete: "):
            continue
        entry = _format_finder_blocking_entry("synth", index, item, sha_label=sha_label)
        if not entry or entry in seen:
            continue
        seen.add(entry)
        preserved.append(entry)
    return preserved


def collect_unverified_items(results_by_role) -> list[str]:
    """Collect deduplicated concrete unverified_items across reviewer outputs."""
    items: list[str] = []
    seen: set[str] = set()
    for role, result in results_by_role:
        if not isinstance(result, dict):
            continue
        raw = result.get("unverified_items")
        if not raw:
            continue
        entries = raw if isinstance(raw, list) else [raw]
        for entry in entries:
            text = entry.strip() if isinstance(entry, str) else f"{role}: {entry}"
            if not text:
                text = f"{role}: unverified"
            if text not in seen:
                seen.add(text)
                items.append(text)
    return items


def _is_runner_unverified_marker(text: str) -> bool:
    if text == "merge_review_diff_incomplete" or text.startswith("review_status=incomplete:"):
        return True
    prefix, sep, suffix = text.rpartition(":")
    return bool(sep and suffix in ("finder1", "finder2", "synth")
                and re.fullmatch(r"[A-Za-z0-9_.-]+", prefix))


def collect_preserved_unverified_items(results_by_role, *, pr_number: int | None = None) -> list[str]:
    """Collect concrete old-review unverified omissions, dropping stale runner/outcome markers."""
    return [
        item for item in collect_unverified_items(results_by_role)
        if not _is_runner_unverified_marker(item)
        and not is_stale_delivery_outcome_text(item, pr_number=pr_number)
    ]


def collect_merge_finder_defects(
    finders: dict,
    *,
    expected_sha: str | None,
    changed_files: list[str] | None,
    include_verdict: bool = True,
) -> tuple[list[str], list[str]]:
    """Return Finder SHA/evidence defects and optionally unsuccessful verdicts."""
    findings: list[str] = []
    unverified: list[str] = []
    target_paths = {p for p in (changed_files or []) if isinstance(p, str) and p}
    spaced_matchers = _compile_spaced_path_matchers(target_paths) if target_paths else None

    for role in ("finder1", "finder2"):
        result = finders.get(role) if isinstance(finders, dict) else None
        if not isinstance(result, dict):
            continue
        if expected_sha is not None and result.get("checked_sha") != expected_sha:
            raw_sha = result.get("checked_sha")
            sha_label = raw_sha.strip() if isinstance(raw_sha, str) and raw_sha.strip() else "missing"
            msg = f"{role}: missing or stale review (checked_sha={sha_label}, expected={expected_sha})"
            entry = f"BLOCKER: {msg}"
            if entry not in findings:
                findings.append(entry)
            if msg not in unverified:
                unverified.append(msg)
            continue
        if changed_files is not None:
            missing_paths = _missing_evidence_paths(result.get("evidence"), target_paths, spaced_matchers)
            if missing_paths:
                entry = f"BLOCKER: {role}: missing grounded evidence for {', '.join(missing_paths)}"
                if entry not in findings:
                    findings.append(entry)
                for path in missing_paths:
                    u_item = f"{role}: missing grounded evidence for {path}"
                    if u_item not in unverified:
                        unverified.append(u_item)
        if include_verdict and result.get("verdict") != "pass" and not collect_blocking_findings({role: result}, expected_sha=expected_sha):
            msg = _incomplete_review_message(role)
            entry = f"BLOCKER: {msg}"
            if entry not in findings:
                findings.append(entry)
            if msg not in unverified:
                unverified.append(msg)
    return findings, unverified


def collect_stale_merge_finder_defects(
    finders: dict, *, expected_sha: str | None, changed_files: list[str],
    pr_number: int | None = None,
) -> tuple[list[str], list[str]]:
    """Keep old-scope defects that are independent of the former review prompt."""
    if not isinstance(finders, dict):
        return [], []
    defects, omissions = collect_merge_finder_defects(
        finders, expected_sha=expected_sha, changed_files=changed_files, include_verdict=False,
    )
    blocking = collect_blocking_findings(
        finders, expected_sha=expected_sha, discard_stale_delivery_outcomes=True,
        pr_number=pr_number,
    )
    unverified = collect_preserved_unverified_items(
        ((key, finders.get(key)) for key in ("finder1", "finder2")), pr_number=pr_number,
    )
    return [*blocking, *defects], [*unverified, *omissions]


def enforce_merge_findings(repo, base, head, finders, synth, changed_files=None):
    """Constrain pass verdicts, preserve distinct blocking findings, and attach revision-bound follow-ups."""
    if changed_files is None:
        try:
            target_paths = collect_changed_paths(repo, base, head, merge=True)
        except (OSError, ValueError, subprocess.SubprocessError):
            target_paths = []
    else:
        target_paths = [p for p in changed_files if isinstance(p, str) and p]
    target_path_set = set(target_paths)
    spaced_matchers = _compile_spaced_path_matchers(target_path_set)

    pending = {}
    confirmed = {}
    errors = []
    preserved = []
    missing_evidence_items: list[str] = []
    synth_findings = [item for item in (synth.get("findings") or []) if isinstance(item, str)]
    existing_keys = {item.strip() for item in synth_findings}
    added_keys = set()

    def _preserve(entry: str) -> None:
        key = entry.strip()
        if key and key not in existing_keys and key not in added_keys:
            preserved.append(entry)
            added_keys.add(key)

    for role, result in (("finder1", finders.get("finder1")), ("finder2", finders.get("finder2")), ("synth", synth)):
        if not isinstance(result, dict) or not result or result.get("checked_sha") != head:
            if isinstance(result, dict) and result:
                raw_sha = result.get("checked_sha")
                sha_label = raw_sha.strip() if isinstance(raw_sha, str) and raw_sha.strip() else "missing"
                msg = f"{role}: missing or stale review (checked_sha={sha_label}, expected={head})"
            else:
                sha_label = None
                msg = f"{role}: missing or stale review"
            errors.append(msg)
            _preserve(f"BLOCKER: {msg}")
            if role != "synth" and isinstance(result, dict) and sha_label is not None:
                for index, item in enumerate(result.get("findings") or [], 1):
                    formatted = _format_stale_finding(role, index, item, sha_label)
                    if formatted is not None:
                        _preserve(formatted)
            continue
        role_had_blocking_finding = False
        for index, item in enumerate(result.get("findings") or [], 1):
            key = f"{role}.{index}"
            kind, fields = _classify_finding(item, role=role)
            if kind == "malformed":
                msg = f"{key}: {item}"
                errors.append(msg)
                if role != "synth":
                    role_had_blocking_finding = True
                _preserve(f"BLOCKER: {msg}")
                continue
            if kind == "nit":
                continue
            if kind == "blocking":
                msg = f"{key}: unsupported or insufficient finding: {item}"
                errors.append(msg)
                if role != "synth":
                    role_had_blocking_finding = True
                    _preserve(item.strip() if _BLOCKING_PREFIX.match(item) else f"BLOCKER: {msg}")
                elif not _BLOCKING_PREFIX.match(item):
                    _preserve(f"BLOCKER: {msg}")
            elif role == "synth":
                ref = fields[0] if fields else ""
                if (not fields or len(fields) != 2 or ref not in pending or ref in confirmed
                        or fields[1] in pending[ref]["finding"]):
                    msg = f"{key}: invalid follow-up confirmation"
                    errors.append(msg)
                    _preserve(f"BLOCKER: {msg}")
                else:
                    confirmed[ref] = {**pending[ref], "confirmation": fields[1]}
            elif (kind != "follow_up" or not fields or len(pending) >= 32
                  or not _unchanged_line(repo, base, head, fields[0])):
                msg = f"{key}: unproven follow-up: {item}"
                errors.append(msg)
                role_had_blocking_finding = True
                _preserve(f"BLOCKER: {msg}")
            else:
                pending[key] = {"base_sha": base, "candidate_sha": head, "finding": item}
        missing_paths = _missing_evidence_paths(result.get("evidence"), target_path_set, spaced_matchers)
        incomplete = bool(result.get("unverified_items")) or bool(missing_paths)
        for path in missing_paths:
            item = f"{role}: missing grounded evidence for {path}"
            if item not in missing_evidence_items:
                missing_evidence_items.append(item)
        if result.get("verdict") != "pass" or incomplete:
            if missing_paths:
                msg = f"{role}: missing grounded evidence for {', '.join(missing_paths)}"
            else:
                msg = _incomplete_review_message(role)
            errors.append(msg)
            if role != "synth":
                if incomplete or not role_had_blocking_finding:
                    _preserve(f"BLOCKER: {msg}")
            elif incomplete:
                _preserve(f"BLOCKER: {msg}")
    for key in sorted(pending.keys() - confirmed.keys()):
        msg = f"{key}: missing independent confirmation: {pending[key]['finding']}"
        errors.append(msg)
        _preserve(f"BLOCKER: {msg}")
    propagated_unverified = collect_unverified_items((
        ("synth", synth),
        ("finder1", finders.get("finder1")),
        ("finder2", finders.get("finder2")),
    ))
    for item in missing_evidence_items:
        if item not in propagated_unverified:
            propagated_unverified.append(item)
    if propagated_unverified:
        synth["unverified_items"] = propagated_unverified
    if confirmed:
        synth["follow_ups"] = confirmed
    if errors and synth.get("verdict") == "pass":
        synth["verdict"] = "fail"
        if preserved:
            synth["findings"] = [*synth_findings, *preserved]
        elif not any(_BLOCKING_PREFIX.match(item) for item in synth_findings):
            synth["findings"] = [*synth_findings, f"BLOCKER: {errors[0]}"]
        synth["next_action"] = "Resolve outstanding findings and repeat the full merge review."
    elif synth.get("verdict") != "pass" and preserved:
        synth["findings"] = [*synth_findings, *preserved]
