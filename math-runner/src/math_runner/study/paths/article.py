"""Self-contained notes. Only local, explicitly declared dependencies enter the graph."""
from __future__ import annotations

from html import escape
from math import cos, exp, pi, sin
import re
from unicodedata import category, normalize

from ..corpus.verify import require
from ..files import digest

FORMAT = "math-natural-article-v1"
GOALS = ("compare","derive","define","apply",None)
ROLES = ("setup","identity","derivation","interpretation","diagram")


def example():
    def part(key,label,role,dependencies,*items,heading=False):
        return {"id":key,"label":label,"role":role,"requires":dependencies,"items":list(items),
                "heading":heading}

    return {"format":FORMAT,"id":"heat-string","family":"interval-evolution","goal":"compare",
            "title":"두 사인파에 흐르는 시간","history":"familiar",
            "blocks":[
        part("initial","같은 초기 모양","setup",[],
             ["p","구간 $0 ≤ x ≤ π$에서 막대의 양 끝은 온도 0으로 유지하고 줄의 양 끝은 고정한다. 처음 온도와 변위는 같은 함수 $f$로 주고, 줄은 정지 상태에서 놓는다."],
             ["eq","f(x) = sin x + ⅓ ~sin(3x)~"],
             ["p","열확산계수와 파동의 속도를 모두 1로 둔다. 잔물결을 만드는 $~sin(3x)~$가 시간이 지나며 어떻게 달라지는지 따라가 보자."]),
        part("space","공간에서 두 번 미분하면","identity",["initial"],
             ["p","양의 정수 $n$에 대해 $φₙ(x) = sin(nx)$는 양 끝에서 0이다. 두 번 미분하면 원래 함수가 다시 나타난다."],
             ["eq","φₙ′(x) = n cos(nx)"],
             ["eq","−φₙ″(x) = ~n²~ φₙ(x)"],
             ["p","따라서 $−∂ₓ²$의 고윳값은 첫 사인파에서 $1$, 세 번째 사인파에서 $~9~$다."],heading=True),
        part("heat","온도에 남는 두 성분","derivation",["space"],
             ["p","열방정식 $uₜ = uₓₓ$에 $u(t,x) = aₙ(t)φₙ(x)$를 넣자. $φₙ$이 구간 전체에서 0인 함수는 아니므로 양변의 계수가 같다."],
             ["eq","aₙ′ φₙ = −~n²~ aₙ φₙ"],
             ["eq","aₙ′ = −~n²~ aₙ"],
             ["eq","aₙ(t) = aₙ(0) e^{−n²t}"],heading=True),
        part("sum","열방정식의 해","derivation",["initial","heat"],
             ["p","열방정식은 선형이므로 처음 계수가 $1$과 $⅓$인 두 해를 더하면 된다."],
             ["eq","u(t,x) = e^{−t} sin x"],
             ["tail","+ ⅓ ~e^{−9t}~ sin(3x)"],
             ["ref","initial","처음의 두 사인파"],
             ["p","시간이 $t$만큼 지나면 세 번째 성분의 진폭은 처음의 $~e^{−9t}~$배가 된다."]),
        part("wave","줄에서 달라지는 시간 미분","derivation",["space"],
             ["p","파동방정식 $vₜₜ = vₓₓ$에는 같은 공간 함수를 쓰되 시간에 대해 두 번 미분한다. $v(t,x) = bₙ(t)φₙ(x)$로 놓으면"],
             ["eq","bₙ″ φₙ = −~n²~ bₙ φₙ"],
             ["eq","bₙ″ + ~n²~ bₙ = 0"],
             ["ref","space","공간 미분식"],
             ["p","진동의 빠르기를 정하려면 $cos(ωt)$의 두 번째 미분을 위의 식과 비교하면 된다."],
             ["eq","(cos(ωt))″ = −ω² cos(ωt)"],
             ["eq","ω² = ~n²~　⇒　ω = n　(ω > 0)"],heading=True),
        part("release","정지 상태에서 놓은 줄","derivation",["wave","initial"],
             ["p","일반해에 처음 속도 $bₙ′(0) = 0$을 대입하면 사인항의 계수가 정해진다."],
             ["eq","bₙ(t) = A cos(nt) + B sin(nt)"],
             ["eq","bₙ′(0) = nB = 0　⇒　B = 0"],
             ["eq","bₙ(t) = bₙ(0) cos(nt)"],
             ["p","처음 모양 $f$의 두 성분을 다시 합치면"],
             ["eq","v(t,x) = cos t sin x"],
             ["tail","+ ⅓ ~cos(3t)~ sin(3x)"]),
        part("instant","같은 시각의 두 모습","interpretation",["sum","release"],
             ["p","$t = π/3$에서 처음 진폭 $⅓$에 곱해지는 인자만 나란히 보자."],
             ["eq","e^{−9·π/3} = e^{−3π} ≈ 0.000081"],
             ["eq","cos(3·π/3) = cos π = ~−1~"],
             ["p","막대에서는 잔물결이 거의 사라졌다. 줄에서는 그 성분이 처음과 같은 크기로 뒤집혀 있다."],heading=True),
        part("pictures","처음과 나중의 모양","diagram",["instant"],
             ["figure","heat-wave"],
             ["p","두 그림의 점선은 처음의 같은 함수 $f$다. 실선은 같은 시각 $t = π/3$의 온도와 변위를 같은 축척으로 그린 것이다."]),
        part("rate","하나의 고윳값을 읽는 두 방식","interpretation",["heat","wave"],
             ["p","고윳값을 $λ = n²$로 쓰면 시간 미분이 한 번인지 두 번인지에 따라 계수의 식이 갈린다."],
             ["eq","a′ = −λa　⇒　a(t) = e^{−λt}"],
             ["eq","b″ = −λb　⇒　b(t) = cos(√λ t)"],
             ["p","여기서는 $a(0) = b(0) = 1$, $b′(0) = 0$이다. 같은 고윳값 $λ = 9$가 열에서는 감쇠율 $9$, 줄에서는 각주파수 $3$을 준다."],heading=True)
    ]}


def identifier(value):
    return isinstance(value,str) and re.fullmatch("[a-zA-Z][A-Za-z0-9_-]{0,63}",value) is not None


def plain(value,limit):
    return (isinstance(value,str) and 0<len(value)<=limit and value==value.strip()
            and all(category(c) not in {"Cf","Cc","Cs","Zl","Zp"} for c in value))


def _math(text):
    require(text.count("~")%2==0,"Close the local math emphasis")
    pieces = []
    for i,value in enumerate(text.split("~")):
        clean = escape(value)
        clean = re.sub(r"\^\{([^{}]+)\}",r"<sup>\1</sup>",clean)
        pieces.append('<span class="accent">'+clean+"</span>" if i%2 else clean)
    return "".join(pieces)


def _prose(text):
    require(text.count("$")%2==0,"Close the inline math delimiter")
    return "".join(('<span class="math">'+_math(t)+"</span>") if i%2 else escape(t)
                   for i,t in enumerate(text.split("$")))


def graph(book):
    require(isinstance(book,dict) and set(book)=={"format","family","id","goal","title","blocks","history"}
            and book["history"] in ("familiar","unknown","new_family")
            and book["format"]==FORMAT and identifier(book["id"]) and identifier(book["family"])
            and book["goal"] in GOALS and plain(book["title"],100), "Invalid article header")
    units = book["blocks"]
    require(type(units) is list and 2<=len(units)<=60,"Use 2 to 60 ordered reading blocks")
    known,dependencies,links,nodes = {},[],[],[]
    for i,b in enumerate(units):
        require(isinstance(b,dict) and set(b)=={"id","label","heading","role","items","requires"}
                and identifier(b["id"]) and b["id"] not in known and plain(b["label"],80)
                and type(b["heading"]) is bool and b["role"] in ROLES and type(b["items"]) is list
                and 1<=len(b["items"])<=16,"Malformed reading block")
        req = b["requires"]
        require(type(req) is list and all(identifier(x) and x in known for x in req)
                and len(set(req))==len(req),"Declare each earlier prerequisite once")
        dep = [known[x] for x in req]
        refs,formulas = [],[]
        previous = None
        for j,item in enumerate(b["items"]):
            require(type(item) is list and len(item) in (2,3) and item[0] in ("p","eq","tail","ref","figure")
                    and plain(item[1],1200) and (len(item)==3)==(item[0]=="ref"),"Malformed line")
            kind,raw = item[:2]
            if kind=="p":
                _prose(raw)
            elif kind in ("eq","tail"):
                require(kind=="eq" or previous in ("eq","tail"), "Use a continuation after an equation")
                _math(raw)
                formulas.append(j)
            elif kind=="ref":
                require(raw in req and raw not in refs and plain(item[2],60) and
                        nodes[known[raw]]["equation_lines"],"A recall link needs an earlier formula")
                refs.append(raw)
            else:
                require(raw=="heat-wave" and book==example(),"Only the verified note contains this figure")
            previous = kind
        require(any(t[0] in ("eq","p","figure") for t in b["items"]),"No readable lines")
        nodes.append({"id":b["id"],"index":i,"role":b["role"],"equation_lines":formulas,
                      "block_sha256":digest(b)})
        dependencies.append(dep)
        links.append([known[r] for r in refs])
        known[b["id"]] = i
    # IDs, topic labels and optional references cannot manufacture independent prose.
    text = ["".join(normalize("NFC",t[1]).split()).replace("~","").replace("$","")
            for b in units for t in b["items"] if t[0] in ("eq","p","tail")]
    return {"nodes":nodes,"dependencies":dependencies,"links":links,
            "exposure_history":book["history"],
            "content_sha256":digest("".join(text)), "document_goal":book["goal"],
            "reader_goal":None, "source_edges":[{"from":i,"to":j,"between":i-j-1,
                  "recall_link":j in links[i]} for i,ds in enumerate(dependencies) for j in ds]}


def profiles(x):
    return (sin(x)+sin(3*x)/3,exp(-pi/3)*sin(x)+exp(-3*pi)*sin(3*x)/3,
            cos(pi/3)*sin(x)-sin(3*x)/3)


def figure():
    points = [[] for _ in range(3)]
    for i in range(151):
        for out,y in zip(points,profiles(i*pi/150),strict=True):
            out.append(f"{17+i*1.80:.1f},{106-91*y:.2f}")
    panels = []
    for idx,label in ((1,"막대의 온도"),(2,"줄의 변위")):
        panels.append(f'''<div class="plot"><b>{label}</b>
        <svg viewBox="0 0 304 137" role="img" aria-label="{label}와 처음 모양 비교">
        <path d="M17 7V106H287" fill="none" stroke="var(--rule)"/>
        <polyline points="{' '.join(points[0])}" class="curve original"/>
        <polyline points="{' '.join(points[idx])}" class="curve new"/>
        <text x="14" y="128">0</text><text x="282" y="128">π</text></svg></div>''')
    return '<div class="plots">'+"".join(panels)+"</div>"


def render(book):
    ids = {b["id"]:i for i,b in enumerate(book["blocks"])}
    html = ['<h1>'+escape(book["title"])+"</h1>"]
    for i,b in enumerate(book["blocks"]):
        html.append(f'<section data-block="{i}">')
        if b["heading"]:
            html.append('<h2>'+escape(b["label"])+'</h2>')
        for item in b["items"]:
            kind,t = item[:2]
            if kind=="p":
                html.append('<p>'+_prose(t)+'</p>')
            elif kind=="ref":
                html.append(f'<button type="button" class="recall" data-from="{i}" data-to="{ids[t]}" '
                            'aria-haspopup="dialog"><span aria-hidden="true">↶</span> '+escape(item[2])+'</button>')
            elif kind=="figure":
                html.append(figure())
            else:
                html.append('<div class="math line '+kind+'">'+_math(t)+'</div>')
        html.append("</section>")
    return "".join(html)
