#local-tag-scope(s => [
== Weighted Sequence Isometry

=== Completeness of exponentially weighted sequences

#paragraph_tab
In discrete decay analysis on $bb(N)_(0)$, unweighted square-summable sequences $ell^(2)$ treat all indices uniformly and cannot enforce exponential tail decay. Introducing the geometric weight $q^(n)$ ($q > 1$) resolves this bottleneck by converting exponential decay into unweighted square-summability via a diagonal scaling map.

#definition(title: "Exponentially weighted sequence space")[
Fix $q > 1$. Define $ell_(q)^(2)$ as the real vector space of sequences $a = (a_(n))_(n >= 0)$ with finite weighted norm
$
  norm(a)_(ell_(q)^(2)) := (sum_(n = 0)^(infinity) q^(2 n) a_(n)^(2))^(1/2) < infinity,
$ #(s.tag)("weighted-norm")
and define the diagonal scaling map $S_(q) : ell_(q)^(2) arrow.r ell^(2)$ by $(S_(q) a)_(n) := q^(n) a_(n)$.
]

#proposition(title: "Banach completeness via diagonal scaling")[
For every $q > 1$, the map $S_(q) : ell_(q)^(2) arrow.r ell^(2)$ is a linear surjective isometry, and $(ell_(q)^(2), norm(dot)_(ell_(q)^(2)))$ is a complete normed space.
]
#proof[
For every $a in ell_(q)^(2)$, substituting $(S_(q) a)_(n) = q^(n) a_(n)$ directly into the standard $ell^(2)$ norm gives the isometry identity
$
  norm(S_(q) a)_(ell^(2))
  = (sum_(n = 0)^(infinity) (q^(n) a_(n))^(2))^(1/2)
  = norm(a)_(ell_(q)^(2)).
$ #(s.tag)("diag-isometry")
Linearity holds termwise, and for any $b = (b_(n)) in ell^(2)$ the inverse sequence $a_(n) := q^(-n) b_(n)$ satisfies $sum_(n = 0)^(infinity) q^(2 n) a_(n)^(2) = norm(b)_(ell^(2))^(2) < infinity$, proving surjectivity with inverse $S_(q)^(-1) b = (q^(-n) b_(n))$.

#paragraph_tab
We have established that $S_(q)$ is a bijective linear isometry onto $ell^(2)$, so to prove that $ell_(q)^(2)$ is complete we still must show that every Cauchy sequence $(a^((k)))_(k >= 1)$ in $ell_(q)^(2)$ converges to a limit $a in ell_(q)^(2)$ in the weighted norm #(s.ref)("weighted-norm"). Because completeness is already known in $ell^(2)$, we transfer the problem along $ell_(q)^(2) arrow.r ell^(2) arrow.r ell_(q)^(2)$ in two steps: first push $(a^((k)))$ forward into $ell^(2)$ to extract a candidate limit $a := S_(q)^(-1) b in ell_(q)^(2)$, and second pull $ell^(2)$ convergence back to $ell_(q)^(2)$. To carry the Cauchy property forward from $ell_(q)^(2)$ into $ell^(2)$ so completeness of $ell^(2)$ applies, we apply linearity of $S_(q)$ and #(s.ref)("diag-isometry") in the forward direction:
$
  norm(S_(q) a^((k)) - S_(q) a^((m)))_(ell^(2))
  = norm(S_(q)(a^((k)) - a^((m))))_(ell^(2))
  = norm(a^((k)) - a^((m)))_(ell_(q)^(2)) arrow.r 0
  quad (k, m arrow.r infinity).
$
Hence $(S_(q) a^((k)))$ is Cauchy in $ell^(2)$, and completeness of $ell^(2)$ yields $b in ell^(2)$ with $norm(S_(q) a^((k)) - b)_(ell^(2)) arrow.r 0$. Setting $a := S_(q)^(-1) b in ell_(q)^(2)$ satisfies $S_(q) a = b$. For the second subgoal—converting $ell^(2)$ convergence of $S_(q) a^((k)) arrow.r b$ back into weighted-norm convergence $a^((k)) arrow.r a$—we reuse the same isometry #(s.ref)("diag-isometry") in the reverse direction ($ell^(2) arrow.r ell_(q)^(2)$), opposite to its forward transfer above, on $a^((k)) - a in ell_(q)^(2)$:
$
  norm(a^((k)) - a)_(ell_(q)^(2))
  = norm(S_(q)(a^((k)) - a))_(ell^(2))
  = norm(S_(q) a^((k)) - b)_(ell^(2)) arrow.r 0.
$
Therefore $a^((k)) arrow.r a$ in $ell_(q)^(2)$, completing the proof of completeness.
]

#paragraph_tab
Structurally, this round-trip pattern shows that any weighted space isometric to $ell^(2)$ inherits completeness automatically without repeating coordinatewise diagonalization arguments.
])
