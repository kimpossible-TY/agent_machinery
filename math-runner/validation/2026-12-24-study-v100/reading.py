"""A single baseline article, a sealed out-of-topic forecast and its optional receipt."""
import argparse
from math import log
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1] / "src"), str(HERE.parent / "2026-12-24-study-v017")]
from prepare import part, site, fresh
from math_runner.study.active import local, model, plans, trials
from math_runner.study.corpus import _directory
from math_runner.study.corpus.verify import require
from math_runner.study.files import decode, digest, read
from math_runner._publish import json_bytes, publish_bytes


def pool():
    entry = fresh("cone-level", "원뿔에 물을 채울 때", [
        part("setup", "물의 높이", "setup", [],
             ["p", "꼭짓점이 아래로 향한 원뿔 모양의 그릇에 일정한 유량 $Q > 0$으로 물을 붓는다. 수면은 수평이고 물은 새지 않는다."],
             ["p", "꼭짓점에서 잰 수면의 높이를 $h$, 그 높이에서 수면의 반지름을 $r$라 하자. 물이 차는 동안 $0 < h < H$인 순간을 살펴보자. 여기서 $H$는 그릇의 높이다."]),
        part("area", "수면의 넓이", "identity", ["setup"],
             ["p", "그릇 입구의 반지름을 $R$라 두고 축을 지나는 단면을 보면 두 직각삼각형이 닮았다."],
             ["eq", "k = R/H,　r = k h"],
             ["p", "따라서 높이 $h$에서 원판의 넓이는"],
             ["eq", "A = π ~k²~ h²"]),
        part("slice", "수면 바로 아래의 얇은 층", "derivation", ["setup", "area"],
             ["p", "높이 $z$에서의 단면적을 $A(z)$라 쓰자. 물의 부피 $V$는 원판을 쌓아 얻는다."],
             ["eq", "V(h) = ∫_{0}^{h} A(z) dz"],
             ["eq", "dV/dh = A(h)."]),
        part("rise", "높이에서 시간으로", "derivation", ["area", "slice"],
             ["p", "이제 $h = h(t)$로 보고 수면의 상승 속도를 $v = dh/dt$라 두자. 유량 $Q = dV/dt$에 연쇄법칙을 적용하면"],
             ["eq", "Q = π k² h² v"],
             ["ref", "area", "수면의 넓이"],
             ["p", "그러므로"],
             ["eq", "v(h) = Q/(π k² h²)."]),
        part("ratio", "높이가 두 배가 되면", "interpretation", ["rise"],
             ["p", "두 높이가 모두 그릇 안에 있을 때"],
             ["eq", "v(2h)/v(h) = h²/(2h)² = ¼."],
             ["p", "수면의 넓이가 네 배가 된 곳에서는 같은 양의 물을 부어도 수면이 처음의 4분의 1 속도로 올라간다."])
    ], site("rise", 1, "area", 3, "k²"), 70)
    data = {"format": local.POOL, "entries": [entry]}
    local.validate_pool(data)
    return data


def predict(path, pin, previous, old_pin, *, archived=None):
    from math_runner.personalize.scores import transport
    (run, plan, review), step = trials.replay(path, pin, trials.STEP, "reader")
    require(plan["spec"] == pool() and plan["limit"] == 0 and not step["state"]["history"]
            and step["draw"]["propensity"] == 1, "Only the new original may be presented")
    row, = trials.groups(plan, review)["cone-level"]
    w, info = transport([[previous, old_pin]], "cone-level")
    require(row["operation"] == "original" and info["support"] == {"bridge": 1}, "Unexpected design")
    body = {"protocol": digest(read(HERE/"PROTOCOL.md")), "step": pin, "previous": old_pin,
            "posterior": digest(w), "action": row["id"], "prior_joint": model.predictive(model.PRIOR, row),
            "predicted_joint": model.predictive(w, row)}
    _, html = trials.session(plan, step)
    if archived is not None and plans._edition(plan) in ("legacy", "previous"):
        # Both issued templates pinned the candidate before session binding.
        # Only the older one uses legacy effort scoring. Keep that distinction.
        historical = plans.seal(dict(body, html=row["html_sha256"]))
        if json_bytes(historical) == json_bytes(archived):
            return historical
    return plans.seal(dict(body, html=digest(html)))


def check(state, observed=False, *, replay=False):
    step = decode(read(state/"step.json"))
    old = HERE.parent/"2026-12-24-study-v017"/"state"
    pin = decode(read(old/"observed.json"))["update_sha256"]
    saved = decode(read(state/"forecast.json")) if observed else None
    frozen = predict(state/"step.json", step["fingerprint"], old/"update.json", pin,
                     archived=saved if replay else None)
    if not observed:
        return frozen
    require(json_bytes(saved) == json_bytes(frozen), "Changed pre-reading forecast")
    receipt = decode(read(state/"receipt.json"))
    _, data = trials.replay(state/"observed.json", receipt["update_sha256"], trials.UPDATE, "reader")
    event, = data["state"]["history"]
    require(event["step"] == frozen["step"], "Changed step")
    scores = {}
    if event["axes_used"] == 2:
        labels = event["effort"]
        i = model.OUTCOMES.index(tuple(model.LABELS.index(labels[k]) for k in ("mental","visual")))
        scores = {k: -log(frozen[k][i]) for k in ("prior_joint","predicted_joint")}
    return plans.seal({"forecast": frozen["fingerprint"], "update": data["fingerprint"],
                       "axes": event["axes_used"], "log_loss": scores, "exclusions": event["exclusions"]})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("prepare","predict","observe","replay"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    dest = _directory(args.output)
    result = pool() if args.mode == "prepare" else check(
        dest.parent, args.mode in ("observe","replay"), replay=args.mode == "replay")
    if args.mode == "replay":
        require(result == decode(read(dest)), "Outcomes changed")
    else:
        publish_bytes(dest, json_bytes(result))
    print(digest(result))
