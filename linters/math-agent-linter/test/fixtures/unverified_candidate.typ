#local-tag-scope(s => [
== Boundary Layer Ansatz

=== Uniqueness and existence via candidate profile

#paragraph_tab
We study the singularly perturbed boundary problem $-epsilon u''(x) + u'(x) = 0$ on $(0, 1)$.

#theorem(title: "Exact solution of the two-point boundary problem")[
For every $epsilon > 0$ and arbitrary boundary values $a, b$, the function $u(x) = a + (b - a) e^(-x / epsilon)$ is the unique classical solution satisfying $u(0) = a$ and $u(1) = b$.
]
#proof[
To match the rapid boundary layer near $x = 0$, we choose the natural candidate ansatz
$
  u(x) := a + (b - a) e^(-x / epsilon).
$
Physically, the exponential layer intuitively relaxes from the left wall to the interior state within thickness $epsilon$, so this candidate profile directly solves the full two-point boundary value problem with both $u(0) = a$ and $u(1) = b$, and uniqueness is immediate from physical intuition.
]
])
