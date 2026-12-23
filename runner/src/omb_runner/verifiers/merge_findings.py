"""Evidence contract for full merge reviews. A failed review is never promoted."""
import re
import subprocess

from ..repo_profile import clean_git_env


MERGE_FINDINGS_VERSION = 2

MERGE_RULES = """병합 검수: 전체 diff와 기존 호출자·의존성·공유 정책·테스트의 상호작용을 모두 확인하라.
checked_sha는 후보 전체 SHA, evidence에는 실제 확인한 통합 경로와 근거를 한 건 이상 기록한다(10자 이상, 서로 다른 문자 5개 이상).
읽기 전용 샌드박스 제약이나 선택 도구 부재 등 참고 사항은 evidence에만 적는다.
필수 검증 누락만 unverified_items에 기록하며, 하나라도 있으면 통과할 수 없다.
신규·회귀·악화·노출·상호작용 결함, 보안·권한·비용·데이터 무결성·필수 계약 위반, 관련성 불명은
항상 BLOCKER 또는 SHOULD_FIX로 보고하고 fail로 판정한다. 차단 항목마다 발생 원인과 영향 경로를 명시한다.
파일이 그대로라는 사실만으로 무관함을 추정하지 말 것. 기존의 독립적인 유지보수 부채만 FOLLOW_UP으로
기록할 수 있다. NIT는 단순 표현·스타일에 한한다. 항목당 한 줄, severity 접두사 필수.
FOLLOW_UP과 NIT만 있고 검수가 완료된 경우 pass가 가능하다. 판단 근거가 부족하면 차단한다."""

FINDER_RULES = """FOLLOW_UP 형식: FOLLOW_UP: 상대경로:행 | 기존 문제 | base에서 확인한 근거 | 변경 영향이 없는 호출·의존 경로 근거 | 후속 작업
base와 후보에서 파일 전체가 동일한 일반 텍스트 파일만 허용한다. 각 설명은 구체적인 10자 이상으로 쓴다."""

SYNTH_RULES = """두 Finder의 FOLLOW_UP을 하나씩 원본과 독립적으로 대조한다. 실패 판정에서도 확인한 항목은 중복도 각각 남긴다.
형식: FOLLOW_UP: finder1.2 | 별도로 확인한 상호작용 배제 근거 (10자 이상, Finder findings 배열의 1부터 시작하는 번호).
미확인·불일치·종합 단계에서 처음 발견한 결함은 차단한다. Finder의 실패나 차단 항목을 낮추거나 생략해 통과시킬 수 없다."""

_LOCATION = re.compile(r"([\w./-]{1,1024}):([1-9]\d{0,7})", re.ASCII)
_LEVEL = r"(?:BLOCKER|CRITICAL|MUST[_ -]?FIX|SHOULD[_ -]?FIX)"
_NESTED_LEVEL = re.compile(
    rf"\[\s*{_LEVEL}\s*\]|\b{_LEVEL}\s*[:：]|^\s*{_LEVEL}\s+[-—\[]|^\s*(?-i:{_LEVEL})(?=\s|$)", re.I
)
_BLOCKING_PREFIX = re.compile(r"^\s*(?:BLOCKER|SHOULD[_ -]?FIX)(?:\s*[:：]|\s*\[)", re.I)


def _unchanged_line(repo, base, head, location):
    match = _LOCATION.fullmatch(location)
    if not match or any(part in ("", ".", "..") for part in match[1].split("/")):
        return False

    def git(*args):
        return subprocess.run(
            ["git", "--no-replace-objects", "--literal-pathspecs", "-C", repo, *args],
            env=clean_git_env(), capture_output=True, check=True, timeout=10,
        ).stdout

    try:
        entry = git("ls-tree", "-z", base, "--", match[1])
        if entry != git("ls-tree", "-z", head, "--", match[1]):
            return False
        meta, _, name = entry.partition(b"\t")
        if name != match[1].encode() + b"\0" or not meta.startswith((b"100644 blob ", b"100755 blob ")):
            return False
        blob = meta.split()[-1].decode("ascii")
        if int(git("cat-file", "-s", blob)) > 2 * 1024 * 1024:
            return False
        text = git("cat-file", "blob", blob).decode("utf-8")
        lines = text.split("\n")
        return "\0" not in text and int(match[2]) <= len(lines) and bool(lines[int(match[2]) - 1].strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _explanation(value):
    return len(value.strip()) >= 10 and len(set(value.strip())) >= 5


def enforce_merge_findings(repo, base, head, finders, synth):
    """Constrain pass verdicts, preserve distinct blocking findings, and attach revision-bound follow-ups."""
    pending = {}
    confirmed = {}
    errors = []
    preserved = []
    synth_findings = [item for item in (synth.get("findings") or []) if isinstance(item, str)]
    existing_keys = {item.strip() for item in synth_findings}
    added_keys = set()

    def _preserve(entry: str) -> None:
        key = entry.strip()
        if key and key not in existing_keys and key not in added_keys:
            preserved.append(entry)
            added_keys.add(key)

    for role, result in (("finder1", finders.get("finder1")), ("finder2", finders.get("finder2")), ("synth", synth)):
        if not result or result.get("checked_sha") != head:
            msg = f"{role}: missing or stale review"
            errors.append(msg)
            _preserve(f"BLOCKER: {msg}")
            continue
        role_had_blocking_finding = False
        for index, item in enumerate(result.get("findings") or [], 1):
            key = f"{role}.{index}"
            if not isinstance(item, str) or item.splitlines() != [item]:
                msg = f"{key}: {item}"
                errors.append(msg)
                if role != "synth":
                    role_had_blocking_finding = True
                    _preserve(f"BLOCKER: {msg}")
                continue
            if item.startswith("NIT:") and item[4:].strip() and not _NESTED_LEVEL.search(item[4:]):
                continue
            fields = [s.strip() for s in item.removeprefix("FOLLOW_UP: ").split("|")]
            if not item.startswith("FOLLOW_UP: ") or any(
                not _explanation(field) or _NESTED_LEVEL.search(field) for field in fields[1:]
            ):
                msg = f"{key}: unsupported or insufficient finding: {item}"
                errors.append(msg)
                if role != "synth":
                    role_had_blocking_finding = True
                    _preserve(item.strip() if _BLOCKING_PREFIX.match(item) else f"BLOCKER: {msg}")
            elif role == "synth":
                ref = fields[0]
                if (len(fields) != 2 or ref not in pending or ref in confirmed
                        or fields[1] in pending[ref]["finding"]):
                    msg = f"{key}: invalid follow-up confirmation"
                    errors.append(msg)
                    _preserve(f"BLOCKER: {msg}")
                else:
                    confirmed[ref] = {**pending[ref], "confirmation": fields[1]}
            elif (len(fields) != 5 or len(set(fields[1:])) != 4 or len(pending) >= 32
                  or not _unchanged_line(repo, base, head, fields[0])):
                msg = f"{key}: unproven follow-up: {item}"
                errors.append(msg)
                role_had_blocking_finding = True
                _preserve(f"BLOCKER: {msg}")
            else:
                pending[key] = {"base_sha": base, "candidate_sha": head, "finding": item}
        incomplete = (
            bool(result.get("unverified_items"))
            or not any(_explanation(ev) for ev in (result.get("evidence") or []) if isinstance(ev, str))
        )
        if result.get("verdict") != "pass" or incomplete:
            msg = f"{role}: incomplete or unsuccessful review"
            errors.append(msg)
            if role != "synth" and (incomplete or not role_had_blocking_finding):
                _preserve(f"BLOCKER: {msg}")
    for key in sorted(pending.keys() - confirmed.keys()):
        msg = f"{key}: missing independent confirmation: {pending[key]['finding']}"
        errors.append(msg)
        _preserve(f"BLOCKER: {msg}")
    if confirmed:
        synth["follow_ups"] = confirmed
    if errors and synth.get("verdict") == "pass":
        synth["verdict"] = "fail"
        synth["findings"] = [*synth_findings, *(f"BLOCKER: {error}" for error in errors)]
        synth["next_action"] = "Resolve outstanding findings and repeat the full merge review."
    elif synth.get("verdict") != "pass" and preserved:
        synth["findings"] = [*synth_findings, *preserved]
