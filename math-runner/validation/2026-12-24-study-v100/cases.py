"""Three fresh native examples, outside the two reading families. No private text."""
from pathlib import Path
import sys
from textwrap import dedent

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
from math_runner.study.corpus.verify import require

# Each file has one subsection. The conclusion is the only authorized replacement
# in a lines run. The paired cue needs both displays within the scope.
PREAMBLE = '''#set page(width: 166mm, height: 197mm, margin: 17mm)
#set text(size: 11pt)
#set par(leading: 0.76em)
#set math.equation(numbering: "(1)")
#let paragraph_tab = h(1em)
'''

MANUSCRIPTS = {
    "gradient-drift": {
        "draft": True, "symbol": "U'", "scope": "section",
        "premise": "F = -U'", "use": "v = -mu U'", "middle": "mu F",
        "text": """\
            == Motion in a potential

            === Energy along a trajectory

            #paragraph_tab
            Let $U$ be a differentiable potential on the line. At the current position $x(t)$, write $U'$ for $U'(x(t))$. The force is
            $ F = -U' $ <force>

            #paragraph_tab
            Suppose the velocity is proportional to the force, with constant mobility $mu > 0$. Here $v = x'(t)$.

            #paragraph_tab
            Substitution of @force gives
            $ v = -mu U' $ <speed>

            #paragraph_tab
            By the chain rule and @speed,
            $ dif/(dif t) U(x(t)) = U' v = -mu (U')^2 <= 0. $
            The energy decreases strictly wherever $U'$ is nonzero.
            """,
    },
    "optical-phase": {
        "draft": False, "symbol": "k_0", "scope": "subsection",
        "premise": "k = n k_0", "use": "theta = n k_0 L", "middle": "k L",
        "text": """\
            == Optical path length

            === A uniform slab

            #paragraph_tab
            A monochromatic plane wave crosses a uniform transparent slab at normal incidence. The vacuum wavelength is $lambda_0$ and $k_0 = 2 pi / lambda_0$. For a positive refractive index $n$, the wave number in the slab is
            $ k = n k_0 $ <wave-number>

            #paragraph_tab
            Take the phase to be $k z - omega t$. Compare the two faces $z = 0$ and $z = L$ at the same time. We track the continuous phase, ignoring reflections.

            #paragraph_tab
            The time terms cancel. By @wave-number the phase difference is
            $ theta = n k_0 L $ <phase>

            #paragraph_tab
            By @phase a path of length $n L$ in vacuum gives the same phase difference at this frequency.
            """,
    },
    "serial-yield": {
        "draft": False, "symbol": "p_2", "scope": "section",
        "premise": "s = p_1 p_2", "use": "P = p_1 p_2 p_3", "middle": "s p_3",
        "text": """\
            == Conditional yields

            === Three successive inspections

            #paragraph_tab
            Write $A$, $B$, and $C$ for passing the three inspections. Assume $Pr(A inter B) > 0$. Set $p_1 = Pr(A)$ and $p_2 = Pr(B bar.v A)$. By conditional probability the first two inspections have joint yield $s = Pr(A inter B)$, so
            $ s = p_1 p_2 $ <two>

            #paragraph_tab
            Among items that passed both, the third inspection has yield
            $ p_3 = Pr(C bar.v A inter B). $

            #paragraph_tab
            For $P = Pr(A inter B inter C)$, condition on $A inter B$ and use @two.
            $ P = p_1 p_2 p_3 $ <three>

            #paragraph_tab
            The factors in @three are successive conditional yields. The events can be dependent.
            """,
    },
}


def manuscript(key):
    spec = MANUSCRIPTS[key]
    lines = (PREAMBLE + "\n" + dedent(spec["text"])).splitlines()
    def find(which):
        hits = [i for i, s in enumerate(lines, 1) if s.startswith("$ " + spec[which] + " $")]
        require(len(hits) == 1, "Repeated fixture equation")
        return hits[0]
    loc = dict(family=key, symbol=spec["symbol"], scalar=True, premise=find("premise"), at=find("use"))
    return ("\n".join(lines)+"\n").encode(), loc
