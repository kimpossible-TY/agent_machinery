"""New short notes for a voluntary single-article study. No participant responses."""
from pathlib import Path
import sys
import argparse

HOME = Path(__file__).resolve().parent
sys.path.insert(0,str(HOME.parents[1]/"src"))
from math_runner.study.active import local
from math_runner.study.paths import article
from math_runner._publish import json_bytes, publish_bytes
from math_runner.study.corpus import _directory


def part(name,title,role,requires,*items):
    return {"id":name,"role":role,"requires":requires,"items":list(items),"label":title,
            "heading":role not in ("setup","identity")}


def site(source,at,target,line,symbol,*,argument=None,scalar=True):
    return dict(source=source,at=at,target=target,line=line,symbol=symbol,scalar=scalar,argument=argument)


def fresh(name,title,blocks,anchor,seconds):
    return {"article":{"id":name,"family":name,"format":article.FORMAT,"goal":"derive","title":title,
            "blocks":blocks,"history":"new_family"},"sites":[anchor],"seconds":seconds,"partition":"learn"}


def dilation():
    return fresh("plane-dilation","평면에서 크기를 바꿔도 같은 에너지",[
        part("setup","디리클레 에너지","setup",[],
             ["p","평면의 유계 영역 $Ω$를 $a > 0$배로 늘리는 사상 $F(x) = ax$를 생각하자. $aΩ$에서 정의된 매끄러운 함수 $u$를 $Ω$로 당겨 오면"],
             ["eq","v(x) = u(F(x)) = u(ax)."],
             ["p","함수의 기울기를 제곱해 적분한 디리클레 에너지가 이 변환에서 어떻게 달라지는지 보자. 두 적분은 유한하다고 하자."]),
        part("area","넓이의 배율","identity",["setup"],
             ["p","두 축을 각각 $a$배 늘렸으므로 $y = F(x)$에서 넓이의 배율 $J = |det DF|$는"],
             ["eq","J = ~a²~"],
             ["eq","dy = J dx."]),
        part("slope","기울기에 붙는 인자","derivation",["setup"],
             ["p","연쇄법칙을 각 좌표에 적용하면"],
             ["eq","∂ᵢv(x) = a ∂ᵢu(y)"],
             ["eq","∇v(x) = a ∇u(y)."],
             ["p","이제 대응하는 두 점 $x$와 $y$에서 기울기의 길이를 제곱한다."]),
        part("energy","두 배율이 만나는 곳","derivation",["area","slope"],
             ["p","$P = |∇v(x)|²$, $Q = |∇u(y)|²$로 쓰면"],
             ["eq","P = a² Q"],
             ["ref","area","넓이의 배율"],
             ["p","따라서 $P$에 넓이 요소를 곱하면"],
             ["eq","P dx = Q J dx = Q dy."],
             ["p","양변을 대응하는 영역에서 적분하면 에너지가 같다."],
             ["eq","∫_{Ω} |∇v|² dx = ∫_{aΩ} |∇u|² dy."]),
        part("dim","평면이라는 조건","interpretation",["energy"],
             ["p","$n$차원에서는 $J = a^{n}$이고 기울기의 제곱에는 여전히 $a²$이 붙는다. 그래서 에너지의 배율은 $a^{2−n}$이다. 모든 $a > 0$에서 이 배율이 $1$인 차원이 바로 $n = 2$다."])
    ],site("energy",1,"area",1,"a²"),68)


def hoop():
    return fresh("rolling-hoop","고리가 구르면서 얻는 속력",[
        part("setup","고리의 운동","setup",[],
             ["p","질량 $m$, 반지름 $R$인 얇고 균일한 고리가 정지 상태에서 출발해 경사면을 미끄러지지 않고 굴러간다. 고리 중심이 높이 $h$만큼 내려오면 중력이 한 일은 $mgh$다."],
             ["p","이 에너지의 일부는 고리 자체가 도는 데 쓰인다."]),
        part("inertia","질량과 회전축 사이의 거리","identity",["setup"],
             ["p","회전축은 고리 중심을 지나고 고리의 평면에 수직이다. 모든 질량 요소가 축에서 거리 $R$만큼 떨어져 있으므로 관성모멘트 $I = ∫ r² dm$은"],
             ["eq","I = m ~R²~"]),
        part("speed","접점의 속도","derivation",["setup"],
             ["p","고리 중심의 속력을 $v$, 각속력의 크기를 $ω$라 쓰자. 접점에서는 중심의 전진 속도와 회전이 만드는 속도가 서로 상쇄된다."],
             ["eq","v − Rω = 0"],
             ["eq","v = Rω."]),
        part("spin","회전에 쓰인 에너지","derivation",["inertia","speed"],
             ["p","회전 에너지를 $K$라 쓰면 $K = ½ Iω²$이므로"],
             ["eq","2K = m R² ω²"],
             ["ref","inertia","고리의 관성모멘트"],
             ["p","여기서 $Rω = v$를 대입하면"],
             ["eq","2K = m(Rω)² = mv²."],
             ["p","따라서 회전 에너지 $K$는 중심의 운동 에너지 $½ mv²$와 같다."]),
        part("total","높이에서 속력으로","interpretation",["setup","spin"],
             ["p","고정된 경사면과의 접점은 순간적으로 정지해 있으므로 정지 마찰력이 한 일은 0이다. 공기 저항과 구름 저항을 무시하면"],
             ["eq","mgh = ½ mv² + K = mv²"],
             ["eq","v = √(gh)."],
             ["p","중력이 한 일의 절반씩을 두 운동이 나눠 가진다."])
    ],site("spin",1,"inertia",1,"R²"),65)


def conduction():
    return fresh("layered-rod","짧은 층에서 온도가 더 많이 떨어질 때",[
        part("setup","맞붙인 두 층","setup",[],
             ["p","왼쪽이 더 뜨거운 막대에서 열이 오른쪽으로 흐른다. 단면적은 일정하고, 길이가 각각 $L₁$, $L₂$인 두 층 사이에서 온도는 연속이다. 옆면은 단열되어 있고 내부에 열원은 없다."],
             ["p","정상 상태에서는 두 층의 단위 면적당 열유량 $q$가 같다. 그렇다고 두 층에서 온도가 같은 폭으로 떨어지는 것은 아니다."]),
        part("resistance","첫째 층의 열저항","identity",["setup"],
             ["p","각 층에서 열전도율 $kᵢ > 0$은 일정하다. 그 역수를 $ρᵢ = 1/kᵢ$라 쓰자. 첫째 층의 단위 면적 기준 열저항을 다음과 같이 둔다."],
             ["eq","R₁ = ~ρ₁~ L₁"]),
        part("gradient","온도의 기울기","derivation",["resistance"],
             ["p","열전도 법칙을 $i$번째 층에 적용하면"],
             ["eq","q = −kᵢ T′(x)"],
             ["eq","−T′(x) = q ρᵢ."],
             ["p","우변이 상수이므로 온도는 각 층 안에서 직선으로 내려간다."]),
        part("drop","층별 온도 차","derivation",["gradient","resistance"],
             ["p","$ΔTᵢ$를 각 층의 왼쪽 온도에서 오른쪽 온도를 뺀 값이라 하자. 첫째 층에서 $−T′$를 길이 $L₁$에 걸쳐 적분하면"],
             ["eq","ΔT₁ = q ρ₁ L₁"],
             ["ref","resistance","첫째 층의 열저항"],
             ["p","둘째 층도 마찬가지로 $ΔT₂ = q ρ₂ L₂$다. 같은 $q$를 약분하면"],
             ["eq","ΔT₁ / ΔT₂ = (ρ₁ L₁) / (ρ₂ L₂)."]),
        part("example","길이는 절반, 온도 차는 두 배","interpretation",["drop"],
             ["p","첫째 층의 길이가 둘째 층의 절반이고 열전도율은 4분의 1이라고 하자."],
             ["eq","ρ₁ / ρ₂ = k₂ / k₁ = 4"],
             ["eq","ΔT₁ / ΔT₂ = 4 × ½ = 2."],
             ["p","막대 전체의 온도 차가 $30$도라면 짧은 첫째 층에서 $20$도, 긴 둘째 층에서 $10$도가 떨어진다."])
    ],site("drop",1,"resistance",1,"ρ₁"),82)


def pool():
    earlier = {"article":article.example(),"partition":"diagnostic","seconds":155,
               "sites":[site("sum",1,"initial",1,None,scalar=False),site("wave",1,"space",2,"n²",argument="x")]}
    return {"format":local.POOL,"entries":[earlier,dilation(),hoop(),conduction()]}


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output",type=Path,default=HOME/"state/pool.json")
    dest = _directory(parser.parse_args().output)
    spec = pool()
    local.validate_pool(spec)
    dest.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
    publish_bytes(dest,json_bytes(spec))
