"""Deterministic bilingual floors for automatic assignments. No predictions or labels."""
import re
import unicodedata

VERSION = "selector-context-3"
# Use word boundaries for English. Korean nouns take particles without spaces.
RULES = (
    ("authentication", 3,
     r"\b(?:auth|reauth|(?:re)?authenticat(?:e[ds]?|ing|ion)|oauth2?|oidc|sso|mfa|"
     r"sign (?:in|out)|signed (?:in|out)|log ?(?:in|out)|credentials?|passwords?|"
     r"(?:access|auth|session|bearer|refresh|id) ?tokens?|api ?keys?)\b|"
     r"인증|로그인|로그아웃|비밀번호|암호 재설정|자격 증명|세션 (?:키|토큰)|토큰 (?:갱신|발급|폐기)"),
    ("authorization", 3,
     r"\b(?:authori[sz]ation|authz|permissions?|privileges?|access (?:control|rights?|policy)|"
     r"rbac|acl|consent|revocati(?:on|ons)|revoke[ds]?|unauthorized|unauthorised)\b|"
     r"권한|(?<![가-힣])인가(?:\b|를|가|는| 정책| 검사| 처리)|접근 ?(?:제어|통제|허용|거부)|동의 ?(?:취소|철회|관리)"),
    ("durable_state", 2,
     r"\b(?:persist(?:s|ed|ing|ence)?|persistent (?:state|storage|data|record|cache|draft|settings)|"
     r"durable (?:state|storage|writes?|records?)|databases?|db|sqlite3?|indexeddb|local ?storage|"
     r"user ?defaults|on disk|auto ?save[ds]?|saved (?:settings|preferences|drafts?)|"
     r"(?:schema|data|file) migration|migrat(?:e[ds]?|ing|ion))\b|"
     r"영속|영구 ?저장|영구 ?상태|상태 ?유지|디스크에 저장|데이터베이스|자동 ?저장|(?:설정|상태|초안|파일|데이터|세션)(?:을|를|의)? 저장|"
     r"저장(?:한|된|하는) (?:설정|상태|초안|파일|데이터|세션)|마이그레이션|재시작 (?:시|뒤|후)"),
    ("recovery", 3,
     r"\b(?:recover(?:y|able|ed|ing)?|roll ?backs?|roll back|back ?ups?|disaster recovery|"
     r"lost acknowledg(?:e)?ment|restore (?:the )?(?:stored |saved |user )?"
     r"(?:data|files?|drafts?|database|checkpoint|session|state|snapshot))\b|복구|복원|백업|롤백"),
    ("data_loss", 3,
     r"\b(?:destructive migration|irreversible|(?:data|file|edit|draft) loss|"
     r"(?:overwrit(?:e|ing)|delet(?:e|ing)|purg(?:e|ing)|drop|wipe|truncate) "
     r"(?:the |a |user |stored |all |old |existing |newer |later )*(?:data|entries|records?|tables?|files?|drafts?|saves?|edits?|databases?))\b|"
     r"덮어쓰|덮어쓸|유실|손실|파괴적|비가역|(?:초안|데이터|파일|레코드|테이블|원본)(?:을|를)? (?:삭제|초기화)|"
     r"(?:편집|내용|데이터|원본)(?:을|를)? 잃"),
)
# Ignore narrow exclusions, never a whole sentence containing an exclusion.
EXCLUDED = (
    r"#(?:login|logout|sign in|sign out)\b|(?:복구|복원) (?:안내|버튼|글꼴|문구)|"
    r"\b(?:do not|don't|never|without) (?:change|modify|touch|alter|changing|modifying) "
    r"(?:the )?(?:auth(?:entication|orization)?|permissions?|persistence|recovery)\b|"
    r"(?:인증|권한|영속 상태|복구)(?:은|는|을|를)? (?:변경|수정)하지 (?:않는다|마세요|말 것)"
)
# Only remove a narrow quoted/negative mention. An instruction to prevent loss,
# deny access or preserve a draft through a crash is itself a risk signal.
MENTIONS = (
    ("presentation",
     r"로그인 시 자동 실행|(?:로그인|인증|권한|복구|백업|복원) (?:메뉴|문구|안내|라벨|레이블|버튼)(?!\s*(?:동작|처리))|"
     r"\b(?:sign in|login|recovery|backup|password|permission|consent) (?:icon|label|caption|tooltip|color|menu sync)\b|"
     r"\b(?:login|password|recovery|consent|backup) button (?:color|label|text|font|size)\b|"
     r"\b(?:rename|relabel|restyle) (?:the )?(?:login|recovery|backup|password|permission|consent) button\b"),
    ("unchanged",
     r"\b(?:no changes? to|leave unchanged|without touching|do not edit) (?:the )?"
     r"(?:authentication|authorization|permissions?|recovery|backups?|persistence)\b|"
     r"\b(?:authentication|authorization|permissions?|recovery|backups?|persistence) "
     r"(?:(?:must )?(?:stay|remain|is) )?unchanged\b|"
     r"(?:인증|권한|복구|백업)(?:은|는|을|를)? (?:변경 금지|변경 없음|수정 대상에서 제외)"),
    ("display_state",
     r"\bconsent (?=ownership|menu sync)|\beditor consent\b(?! (?:revocation|grant|revoke))|"
     r"\bconsent transfers\b"),
    ("transient_retry",
     r"\b(?:transient|temporary) (?:provider |network )?(?:failures?|errors?) recover(?:s|ed)?\b|"
     r"\berror recovers on the next\b|\brecover(?:s)? cleanly from (?:a )?cache miss\b|"
     r"\b(?:render|viewport|retained document) recovery(?=.{0,200}(?:placeholders?|render|viewport|lazy))|"
     r"(?:일시적|일시적인) (?:렌더링|표시) 오류 복구"),
)

DOC_SCOPE = (r"^(?:(?:docs|documentation) only\b|pure (?:\w+ )?documentation edit\b|"
             r"documentation edit \(no code changes\)|문서만 (?:수정|편집)|문서 전용|"
             r"(?:on [^.;()\n]{0,80}\()?(?:strictly )?(?:headless )?(?:markdown )?"
             r"documentation editing and [^.;\n]{0,60}validation only\b\)?)")
DESCRIPTION = (r"^(?:describe|explain|document|summarize|outline)\b|"
               r"(?:설명|문서화|서술)(?:한다|해|하라|하세요|합니다)?[.!]?$")
CHANGE = (r"\b(?:implement|deploy|rewrite|revoke|enforce|rotate|invalidate|migrate|grant|"
          r"prevent|delete|persist|recover|restore|deny|reject|block|save|purge|overwrite|"
          r"modify (?:the )?(?:implementation|source|code)|(?:fix|change|modify|update) (?:the )?(?:login|recovery|auth|permissions?|access control) (?:flow|logic|code|policy|handler)|fix (?:the )?(?:login|recovery|auth))\b|"
          r"(?:구현|권한 철회|권한 부여|토큰 갱신|코드 수정|로직 변경)(?:한다|해|하라|하세요|합니다|$)")
PRIVATE_ACCESS = (r"\b(?:403|forbidden|deny|reject|eligib(?:le|ility))\b.{0,80}\bprivate (?:\w+ )?"
                  r"(?:reads?|writes?|state|files?)\b|비공개.{0,40}(?:차단|거부|접근 제한)")
EVIDENCE = r"^(?:base revision evidence|repository evidence) \(context only\):"
# Compound cases require *joint* constraints, not just several files, tests or verbs.
COMPOUND = {
    "correlated_effects": (
        r"\b(?:protocol|contract|header|api|http|response|client|서버)\b|응답|계약|프로토콜",
        r"\b(?:correlat\w*|receipts?|idempot\w*|request id|message uuid|request uuid|deduplication key for requests)\b|상관관계|요청 식별|멱등|영수증",
        r"\b(?:before|after|prior to|pre|post) (?:any |a |the )?(?:writes?|mutation|commit|acceptance|publication|side effects?)\b|"
        r"\b(?:zero|one|exactly once) (?:side )?effects?\b|(?:커밋|저장|쓰기|수락|반영) (?:직전|직후|전|후)|부작용",
        r"\b(?:reject\w*|fail\w*|conflicts?|retry|timeout|replay|rollback)\b|거부|실패|재시도|충돌"),
    "versioned_transport": (
        r"\b(?:server|backend)\b|서버", r"\b(?:client side|client reported|browser consumer|client protocol|client and server|server and client)\b|클라이언트|브라우저",
        r"\b(?:backward compatib\w*(?!\w| (?:positional|constructor|function|method|property|argument))|legacy (?:clients?|servers?|protocol|format)|older (?:clients?|servers?|engines?)|protocol fallback|opt out)\b|하위 호환|이전 버전|대체 경로",
        r"\b(?:delta|snapshot\w*|digest\w*|compression|gzip|heartbeat|watchdog)\b|스냅샷|압축|하트비트",
        r"\b(?:bounded|limits?|bytes|timeout|expiry|deadlines?|overflow)\b|상한|제한|시간 초과"),
    "concurrent_commit": (
        r"\b(?:concurren\w*|races?|interleav\w*|overlapping (?:writes?|saves?|transactions?)|cross process|simultaneous\w*)\b|동시|경합",
        r"\b(?:transaction commit|commit boundary|publication|transactions?|locks?|locking|atomic|atomically|rollback|exactly once)\b|커밋 경계|트랜잭션|잠금|원자적|롤백",
        r"\b(?:failure|consistency|conflicts?|deadline|durab\w*|stale|crash|recovery|overwrite)\b|실패|일관성|복구|충돌|덮어쓰"),
}


def normalize(text):
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", unicodedata.normalize("NFKC", text))
    return re.sub(r"[\s_\-‐‑]+", " ", text.casefold()).strip()


def assess(task):
    """Return reproducible reason codes only. No model, labels or runner metadata."""
    active, omitted = [], set()
    docs = re.match(DOC_SCOPE, normalize(task["goal"]))
    for value in [task["goal"], *task.get("acceptance", [])]:
        for line in value.splitlines():
            text = normalize(line)
            if re.match(EVIDENCE, text):
                omitted.add("background")
                continue
            for clause in re.split(r"(?<=[.!?;])\s+|\s+(?:but|however|하지만)\s+", text):
                # A documentation declaration can excuse descriptive text
                # only in its own scope. Never suppress another requirement.
                if docs:
                    subject = re.sub(DOC_SCOPE, "", clause).lstrip(" :.,")
                    if re.search(DESCRIPTION, subject) and not re.search(CHANGE, subject):
                        omitted.add("documentation")
                        continue
                for code, expression in MENTIONS:
                    if code == "display_state" and (
                            not re.search(r"\b(?:menu|menubar|overflow|unchanged)\b", clause)
                            or re.search(r"\b(?:enforce|revoke\w*|revocation|grant\w*|validate|deny|allow)\b", clause)):
                        continue
                    clause, count = re.subn(expression, " ", clause)
                    if count:
                        omitted.add(code)
                if re.search(r"\b(?:not change|do not change) (?:behavior|behaviour) for\b", clause):
                    clause, count = re.subn(r"\b(?:or|and) authorization[.]?$", "", clause)
                    if count:
                        omitted.add("unchanged")
                active.append(clause)
    text = "\n".join(active)
    filtered = "\n".join(re.sub(EXCLUDED, "", clause) for clause in active)
    hits = {code: level for code, level, pattern in RULES if re.search(pattern, filtered)}
    impact, reasons = max(hits.values(), default=0), tuple(hits)
    if re.search(PRIVATE_ACCESS, text):
        impact = 3
        if "authorization" not in reasons:
            reasons += ("authorization",)
    compound = tuple(code for code, patterns in COMPOUND.items()
                     if all(re.search(pattern, text) for pattern in patterns))
    return dict(impact=impact, complexity=3 if compound else 0, rules=reasons,
                compound=compound, omitted=tuple(sorted(omitted)))
