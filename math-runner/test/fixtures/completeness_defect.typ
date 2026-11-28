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
  Next, we verify completeness. Let $(u_(m))$ be Cauchy in $H^(s)(RR^(n))$. By linearity and isometry, we have
  $
     norm(Lambda^(s) u_(m) - Lambda^(s) u_(k))_(L^(2)) = norm(u_(m) - u_(k))_(H^(s)) -> 0.
  $
  Since $L^(2)(RR^(n))$ is complete, $Lambda^(s) u_(m) -> f$ in $L^(2)(RR^(n))$, and setting $u := Lambda^(-s) f in H^(s)(RR^(n))$, applying the isometry identity gives
  $
     norm(u_(m) - u)_(H^(s)) = norm(Lambda^(s) u_(m) - f)_(L^(2)) -> 0.
  $
]

