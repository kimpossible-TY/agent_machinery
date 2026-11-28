== Sobolev Space Completeness Fixture

=== Bessel Potential Isometry and Completeness

#paragraph_tab
We already know that $Lambda^(s): H^(s)(RR^(n)) -> L^(2)(RR^(n))$ is a linear bijection satisfying the norm identity
$
   norm(u)_(H^(s)) = norm(Lambda^(s) u)_(L^(2))
$
for every $u in H^(s)(RR^(n))$.

#theorem(title: "Hilbert space structure of Sobolev spaces")[
  For every $s in RR$, the space $H^(s)(RR^(n))$ equipped with $chevron.l u, v chevron.r_(H^(s)) := chevron.l Lambda^(s) u, Lambda^(s) v chevron.r_(L^(2))$ is a Hilbert space.
]
#proof[
  Routine linearity and conjugate symmetry of the $L^(2)$ inner product make $chevron.l dot, dot chevron.r_(H^(s))$ an inner product recovering $norm(u)_(H^(s))$.

  #paragraph_tab
  An inner-product space is still not a Hilbert space until every $H^(s)$-Cauchy sequence has a candidate limit in $H^(s)(RR^(n))$ and converges to it in the $H^(s)$ norm; we bridge both subgoals through the round-trip $H^(s) -> L^(2) -> H^(s)$, pushing Cauchyness into $L^(2)$ via $Lambda^(s)$ and pulling the $L^(2)$ limit back via $Lambda^(-s)$. Let $(u_(m))$ be a Cauchy sequence in $H^(s)(RR^(n))$. To transfer the Cauchy property into $L^(2)(RR^(n))$, where completeness is already established, we apply linearity of $Lambda^(s)$ and the forward isometry $H^(s) -> L^(2)$ to differences $u_(m) - u_(k)$:
  $
     norm(Lambda^(s) u_(m) - Lambda^(s) u_(k))_(L^(2)) = norm(Lambda^(s)(u_(m) - u_(k)))_(L^(2)) = norm(u_(m) - u_(k))_(H^(s)) -> 0
  $
  as $m, k -> infinity$. Because $L^(2)(RR^(n))$ is complete, $(Lambda^(s) u_(m))$ converges in $L^(2)(RR^(n))$ to some $f in L^(2)(RR^(n))$. Using surjectivity of $Lambda^(s): H^(s)(RR^(n)) -> L^(2)(RR^(n))$, define the candidate limit $u := Lambda^(-s) f in H^(s)(RR^(n))$ so that $Lambda^(s) u = f$. Now applying the same norm identity in the opposite direction $L^(2) -> H^(s)$ to lift $L^(2)$ convergence of $Lambda^(s) u_(m) -> f$ back to $H^(s)$ convergence of $u_(m) -> u$, we obtain
  $
     norm(u_(m) - u)_(H^(s)) = norm(Lambda^(s) u_(m) - Lambda^(s) u)_(L^(2)) = norm(Lambda^(s) u_(m) - f)_(L^(2)) -> 0,
  $
  establishing completeness of $H^(s)(RR^(n))$.
]

