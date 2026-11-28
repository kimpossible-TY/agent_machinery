#local-tag-scope(s => [
== Duhamel Forcing Estimates

=== Forced heat equation decomposition

#paragraph_tab
Consider the inhomogeneous heat equation $partial_(t) u - Delta u = F(x, t)$ on $bb(R)^(n) times (0, infinity)$ with initial profile $g$. Using Duhamel's principle, we write the solution at time $t > 0$ as
$
  u(x, t)
  = integral_(bb(R)^(n)) G(x - y, t) g(y) thin d y
  + integral_(0)^(t) integral_(bb(R)^(n)) G(x - y, t - s) F(y, s) thin d y thin d s.
$ #(s.tag)("duhamel-split")
The first term on the right-hand side represents the free homogeneous evolution of the initial profile, while the second term on the right-hand side accounts for the accumulated forcing history, and the outer integral in the second piece sweeps across past times $s$ whereas the inner integral averages against the spatial propagator.

#paragraph_tab
Here the Gaussian propagator acts as a smoothing base, and in the forced term this attenuation proxy tames the rough source profile while the exponential tail kills the polynomial growth at spatial infinity. Near $s = t$, the short-time kernel is harmless and absorbs the singular prefactor without further calculation:
$
  partial_(j) G(z, tau)
  = -frac(z_(j), 2 tau) (4 pi tau)^(-n/2) e^(-|z|^(2) / (4 tau))
  + 0.
$
The denominator of the first fraction on the right-hand side carries the $(2 tau)^(-1)$ blowup while the exponential factor on the far right beats the algebraic singularity.
])
