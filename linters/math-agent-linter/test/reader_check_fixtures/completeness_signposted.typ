#local-tag-scope(s => [
== Sobolev spaces on $bb(R)^(n)$

=== Definition and Hilbert-space structure

#definition(title: "Sobolev space of real order")[
For $s in bb(R)$, define $w_(s)(xi) := (1 + |xi|^(2))^(s/2)$ and $Lambda^(s) u := cal(F)^(-1)(w_(s) hat(u))$, with norm $norm(u)_(H^(s))^(2) := integral (1 + |xi|^(2))^(s) |hat(u)(xi)|^(2) thin d xi$.
] #(s.tag)("definition")

#proposition(title: "Sobolev Hilbert structure")[
The operator $Lambda^(s)$ is an isometric isomorphism from $H^(s)$ onto $L^(2)$ with $norm(Lambda^(s) w)_(2) = norm(w)_(H^(s))$. Consequently $H^(s)$ is a Hilbert space.
] #(s.tag)("hilbert")
#proof[
For $u in H^(s)$, Plancherel's theorem yields the isometry identity
$
  norm(Lambda^(s) u)_(2) = norm(u)_(H^(s)).
$ #(s.tag)("lambda-isometry")
Together with surjectivity via $Lambda^(-s)$, this establishes that $Lambda^(s) : H^(s) arrow.r L^(2)$ is an isometric isomorphism.

#paragraph_tab
To endow $H^(s)$ with an inner product inducing the Sobolev norm, we pull back the $L^(2)$ inner product by setting $(u, v)_(H^(s)) := (Lambda^(s) u, Lambda^(s) v)_(L^(2))$. Linearity and injectivity of $Lambda^(s)$ together with #(s.ref)("lambda-isometry") verify all inner-product axioms and $(u, u)_(H^(s)) = norm(u)_(H^(s))^(2)$.

#paragraph_tab
We have shown that $(dot, dot)_(H^(s))$ is an inner product inducing $norm(dot)_(H^(s))$, so to establish that $H^(s)$ is a Hilbert space we still need completeness in this norm. Because completeness is already known in $L^(2)$, we take a round trip $H^(s) arrow.r L^(2) arrow.r H^(s)$ along $Lambda^(s)$ and $Lambda^(-s)$ to discharge two subgoals for any Cauchy sequence $(u_(m))$ in $H^(s)$: first obtain a candidate limit $u in H^(s)$ by pushing $(u_(m))$ into $L^(2)$, and then prove that $u_(m) arrow.r u$ in the $H^(s)$ norm. To transfer the Cauchy condition forward from $H^(s)$ into $L^(2)$ so that completeness of $L^(2)$ can act, we use linearity of $Lambda^(s)$ and the isometry identity #(s.ref)("lambda-isometry") ($norm(Lambda^(s) w)_(2) = norm(w)_(H^(s))$):
$
  norm(Lambda^(s) u_(m) - Lambda^(s) u_(k))_(2)
  = norm(Lambda^(s)(u_(m) - u_(k)))_(2)
  = norm(u_(m) - u_(k))_(H^(s)) arrow.r 0
  quad (m, k arrow.r infinity).
$
This shows that $(Lambda^(s) u_(m))$ is Cauchy in $L^(2)$, so completeness of $L^(2)$ supplies a limit $f in L^(2)$ with $norm(Lambda^(s) u_(m) - f)_(2) arrow.r 0$. To pull this $L^(2)$ limit back into $H^(s)$ and fulfill the first subgoal, surjectivity of $Lambda^(s)$ with inverse $Lambda^(-s)$ gives a candidate limit $u := Lambda^(-s) f in H^(s)$ satisfying $Lambda^(s) u = f$. For the second subgoal—converting $L^(2)$ convergence back into $H^(s)$-norm convergence—we now read the same isometry identity #(s.ref)("lambda-isometry") in the reverse direction ($L^(2) arrow.r H^(s)$), opposite to its forward use above, on the difference $u_(m) - u in H^(s)$:
$
  norm(u_(m) - u)_(H^(s))
  = norm(Lambda^(s)(u_(m) - u))_(2)
  = norm(Lambda^(s) u_(m) - f)_(2) arrow.r 0.
$
Thus $u_(m) arrow.r u$ in $H^(s)$, establishing that $H^(s)$ is complete in its inner-product norm and is therefore a Hilbert space.
]
])
