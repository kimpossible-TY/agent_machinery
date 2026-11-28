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
Next, we verify completeness. Let $(u_(m))$ be a Cauchy sequence in $H^(s)$. By linearity of $Lambda^(s)$ and the isometry identity $norm(Lambda^(s) w)_(2) = norm(w)_(H^(s))$, we have
$
  norm(Lambda^(s) u_(m) - Lambda^(s) u_(k))_(2)
  = norm(Lambda^(s)(u_(m) - u_(k)))_(2)
  = norm(u_(m) - u_(k))_(H^(s)) arrow.r 0
  quad (m, k arrow.r infinity).
$
Hence $(Lambda^(s) u_(m))$ is Cauchy in $L^(2)$, and completeness of $L^(2)$ yields a limit $f in L^(2)$ with $norm(Lambda^(s) u_(m) - f)_(2) arrow.r 0$. Because $Lambda^(s)$ is surjective with inverse $Lambda^(-s)$, the candidate limit $u := Lambda^(-s) f$ belongs to $H^(s)$ and satisfies $Lambda^(s) u = f$. Applying the isometry identity to $u_(m) - u in H^(s)$ gives
$
  norm(u_(m) - u)_(H^(s))
  = norm(Lambda^(s)(u_(m) - u))_(2)
  = norm(Lambda^(s) u_(m) - f)_(2) arrow.r 0.
$
Thus $H^(s)$ is complete in its inner-product norm and is therefore a Hilbert space.
]
])
