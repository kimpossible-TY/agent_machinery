#let paragraph_tab = h(1em)
#let theorem(title: "", body) = block([*#title.* #body])
#let proof(body) = block([*Proof.* #body])
== Study notes

=== Completeness of the Bessel potential space

#paragraph_tab
A linear surjective isometry $Lambda^s : H^s(bb(R)^n) -> L^2(bb(R)^n)$ lets us transfer a Cauchy sequence to a space whose completeness is already known. There is one point to keep track of: the resulting $L^2$ limit belongs to the target space of $Lambda^s$. Its existence alone does not supply a limit in $H^s$. Surjectivity provides the missing candidate, and the norm identity then gives convergence in the required norm.

#theorem(title: "Completeness of the Bessel potential space")[
For every integer $n >= 1$ and every $s in bb(R)$, the normed space $H^s(bb(R)^n)$ is complete, provided
$
Lambda^s : H^s(bb(R)^n) -> L^2(bb(R)^n)
$
is a linear surjective isometry.
]

#proof[
Let $(u_k)_(k >= 1)$ be a Cauchy sequence in $H^s(bb(R)^n)$. To show that its image under $Lambda^s$ is Cauchy in $L^2(bb(R)^n)$, we use linearity and the isometry to compare the distances:
$
norm(Lambda^s u_k - Lambda^s u_l)_(L^2)
= norm(u_k - u_l)_(H^s).
$
Thus $(Lambda^s u_k)$ is Cauchy in $L^2(bb(R)^n)$. By completeness of $L^2$, there exists $f in L^2(bb(R)^n)$ such that $Lambda^s u_k -> f$ in $L^2$.

#paragraph_tab
This limit is a limit of the transformed sequence. To obtain a candidate for the original sequence, use surjectivity to choose $u in H^s(bb(R)^n)$ satisfying $Lambda^s u = f$. Whereas the isometry first transferred the Cauchy property from $H^s$ to $L^2$, we now use the same norm identity to recover convergence in $H^s$ from convergence in $L^2$:
$
norm(u_k - u)_(H^s)
= norm(Lambda^s(u_k - u))_(L^2)
= norm(Lambda^s u_k - f)_(L^2)
-> 0.
$
Hence $u_k -> u$ in $H^s$. Every Cauchy sequence therefore converges in that space. The candidate was obtained from surjectivity, without assuming completeness of $H^s$.
]
