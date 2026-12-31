"""Original microtasks. The short statement is always present, optional lines add one annotation."""
from __future__ import annotations

from . import relations


def example(uid, family, kind, source, target, stem, base, same, extra, task, options=()):
    """Only the reviewed additional relation is targeted. A restatement reuses the base ID."""
    core = relations.row(base,"core")
    return {"id": uid, "family": family, "topic": source, "stem": stem, "task": task,
            "facts": {"core": ["implies", stem, base], "link": [kind, source, target]},
            "arms": {"short": [core], "repeat": [core, relations.row(same,"core")],
                     "link": [core, relations.row(extra,"link")]},
            "options": list(options)}


def catalogue():
    # The first option in author order is the key. Presentation order is independently shuffled.
    cases = [
        example("Sets","transfer","representation","두 집합 중 한 곳에만 속하는 원소","교집합의 중복 횟수",
                "A, B는 유한집합이다. A △ B는 둘 중 한 집합에만 속하는 원소의 집합이다.",
                "|A ∪ B| = |A| + |B| − |A ∩ B|",
                "|A| + |B| = |A ∪ B| + |A ∩ B|",
                "|A △ B| = |A| + |B| − 2|A ∩ B|",
                "|A|, |B|가 그대로이고 교집합이 한 원소 늘면 |A △ B|는 어떻게 될까?",
                ("2만큼 줄어든다","1만큼 줄어든다","변하지 않는다")),
        example("Mean","transfer","representation","평균에서의 거리","제곱오차 증가량",
                "실수 자료의 평균을 m, 제곱오차의 합을 S(t) = ∑ᵢ (xᵢ − t)²라 하자. 자료는 n개다.",
                "S(m) ≤ S(t)",
                "S(t) − S(m) ≥ 0",
                "S(t) − S(m) = n(t − m)²",
                "t ≠ m이다. |t − m|을 두 배로 늘리면 S(t) − S(m)은 몇 배가 될까?",
                ("4배","2배","자료에 따라 달라진다")),
        example("Dilation","transfer","representation","평면 곡선의 확대","길이와 넓이의 척도",
                "평면의 원판을 중심에서 k배 확대한다. k > 0이고, 둘레는 L, 넓이는 S다.",
                "L′ = kL",
                "L′ / L = k",
                "S′ / S = k²",
                "확대 후 넓이가 9배라면 둘레는 몇 배일까?",
                ("3배","9배","81배")),
        example("Fixed","reason","applies","수축 상수의 범위","고정점 사이의 거리",
                "거리 공간에서 x와 y는 같은 수축사상의 고정점이고, 수축 상수는 0 ≤ q < 1이다.",
                "d(x,y) ≤ q d(x,y)",
                "q d(x,y) ≥ d(x,y)",
                "(1 − q) d(x,y) ≤ 0",
                "q = 1로 바꾸면 왜 이 식에서 x = y를 결론 낼 수 없을까?",
                ("양의 거리도 부등식을 만족한다","거리의 대칭성이 사라진다","두 고정점이 자동으로 달라진다")),
        example("Root","reason","justifies","산술평균과 기하평균의 차이","제곱의 등호 조건",
                "u, v는 음이 아닌 실수다.",
                "u + v ≥ 2√(uv)",
                "2√(uv) ≤ u + v",
                "u + v − 2√(uv) = (√u − √v)²",
                "어떤 경우에 정확히 등호가 성립할까?",
                ("√u = √v일 때","uv = 0일 때","u + v = 1일 때")),
        example("Maximum","reason","applies","극대점이 내부에 있다는 가정","좌우 차분몫의 부호",
                "미분 가능한 실함수 f가 내부점 c에서 극대다. 충분히 작은 |h|에 대해 Δ = f(c + h) − f(c)라 두자.",
                "f′(c) = 0",
                "0 = f′(c)",
                "h > 0 ⇒ Δ/h ≤ 0,   h < 0 ⇒ Δ/h ≥ 0",
                "c가 구간의 왼쪽 끝점이고 국소 최댓값을 갖는다면 어느 단계가 막힐까?",
                ("음의 h로 왼쪽 극한을 취하는 단계","양의 h에서 Δ ≤ 0을 얻는 단계","오른쪽 차분몫을 정의하는 단계")),
        example("Odds","choice","representation","성공확률","성공과 실패의 비",
                "성공확률이 p인 시행에서 성공과 실패의 비를 r이라 쓰자. 0 < p < 1이다.",
                "r = p / (1 − p)","p / (1 − p) = r","p = r / (1 + r)",
                "성공과 실패의 비에서 확률을 복원하는 법을 남긴다."),
        example("Trace","choice","representation","행렬 곱의 대각합","두 지표의 교환",
                "A, B는 같은 크기의 정사각행렬이다.",
                "tr(AB) = tr(BA)","tr(BA) = tr(AB)","tr(AB) = ∑ᵢ ∑ⱼ aᵢⱼ bⱼᵢ",
                "행렬 곱의 대각합을 순환시킬 수 있는 이유를 남긴다."),
        example("Level","choice","equivalence","영점 집합","두 함수가 일치하는 집합",
                "f, g는 정의역 X가 같은 실함수다. 두 함수가 일치하는 곳을 E라 쓰자.",
                "E = {x ∈ X | f(x) = g(x)}","{x ∈ X | f(x) = g(x)} = E","E = (f − g)⁻¹({0})",
                "두 함수가 같은 곳을 하나의 원상으로 읽는다."),
        example("Lower","choice","applies","균일한 양의 하한","복소수의 역수 추정",
                "복소수 z와 양의 실수 c가 |z| ≥ c를 만족한다.",
                "|1/z| ≤ 1/c","1/c ≥ |1/z|","|1/z| = 1/|z|",
                "양의 하한이 역수에 대한 상한을 주는 과정을 남긴다."),
    ]

    return cases


def contrast(case, left, right):
    return {"format":relations.FORMAT,"id":case["id"],"task":case["task"],"facts":case["facts"],
            "given":[],"goals":["link"],"a":case["arms"][left],"b":case["arms"][right]}
