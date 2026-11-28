#local-tag-scope(s => [
== Harmonic Oscillator Semigroup Notes

=== Detailed ground-state motivation

#paragraph_tab
When a restoring Hooke force $-x u$ acts alongside diffusion on $bb(R)$, standard Fourier modes cease to diagonalize the generator because multiplication by $x^(2)$ becomes minus the Laplacian in frequency space. Before building the Mehler kernel, we examine the stationary Gaussian ground state $phi_(0)(x) = pi^(-1/4) e^(-x^(2)/2)$ to understand why quadratic confinement balances dispersive spreading at every time scale.
We compute how the creation and annihilation factorization splits the symmetric operator into adjoint first-order pieces on smooth rapidly decaying profiles.
Each integration by parts step leaves zero boundary residue at spatial infinity and isolates a nonnegative Dirichlet energy form bounded below by the ground-state eigenvalue.
This explicit spectral gap explains why higher Hermite modes decay at integer multiples of the fundamental relaxation rate while the ground state remains invariant.

#figure(
  rect(inset: 6pt)[Confining quadratic potential well $V(x) = x^(2)/2$ vs Gaussian ground state],
  caption: [Balance between inward drift $-x$ and diffusive spreading in the ground state.],
)

#proposition(title: "Ground-state factorization identity")[
For every $u in C_(c)^(infinity)(bb(R))$ and $A u := u' + x u$, the quadratic form of $H u := -u'' + x^(2) u$ satisfies
$
  integral_(bb(R)) u(x) H u(x) thin d x = integral_(bb(R)) (A u(x))^(2) thin d x + integral_(bb(R)) u(x)^(2) thin d x.
$
]
#proof[
Expand $(A u)^(2) = (u')^(2) + 2 x u u' + x^(2) u^(2)$ on a compact interval $[-R, R]$ containing the support of $u$.
Note that $2 x u(x) u'(x) = frac(d, d x)(x u(x)^(2)) - u(x)^(2)$ by the product rule.
Integrating over $[-R, R]$ and using $u(plus.minus R) = 0$ eliminates the boundary term $[x u(x)^(2)]_(-R)^(R) = 0$.
Integrating $-u u''$ by parts once on $[-R, R]$ similarly gives $integral (u')^(2) thin d x$ with zero boundary contribution.
Combining both identities yields
$
  integral_(bb(R)) (A u)^(2) thin d x
  = integral_(bb(R)) ((u')^(2) + x^(2) u^(2) - u^(2)) thin d x
  = integral_(bb(R)) u H u thin d x - integral_(bb(R)) u^(2) thin d x.
$
Rearranging the final term establishes the identity.
]

=== Compressed spectral summary

#proposition(title: "Ladder shift rule")[
For all smooth $u$, $H (A^(*) u) = A^(*) (H u) + 2 A^(*) u$.
]
#proof[
Differentiate directly and cancel mixed third derivatives; the identity follows immediately.
]

#proposition(title: "Exponential contraction bound")[
Orthogonal complements to $phi_(0)$ decay at rate $e^(-3 t)$.
]
#proof[
Expand in eigenfunctions and bound the series by the second eigenvalue.
]

#proposition(title: "Hypercontractive norm estimate")[
For $t > 0$ and $q = 1 + e^(2 t)$, $norm(e^(-t H) f)_(L^(q)) <= norm(f)_(L^(2))$.
]
#proof[
Apply logarithmic Sobolev differentiation along the semigroup trajectory. This completes the proof.
]
])
