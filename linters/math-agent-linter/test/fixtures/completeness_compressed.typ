#local-tag-scope(s => [
== Weighted Sequence Space

=== Completeness of scaled sequences

#definition(title: "Geometric weight space")[
For $q > 1$, define $ell_(q)^(2)$ with norm $norm(a)_(ell_(q)^(2)) := (sum_(n = 0)^(infinity) q^(2 n) a_(n)^(2))^(1/2)$ and scaling map $(S_(q) a)_(n) := q^(n) a_(n)$ into $ell^(2)$.
] #(s.tag)("def-geom")

#proposition(title: "Completeness of geometric sequence space")[
The map $S_(q) : ell_(q)^(2) arrow.r ell^(2)$ is a surjective linear isometry and $ell_(q)^(2)$ is complete.
]
#proof[
For every $a in ell_(q)^(2)$, direct substitution yields the isometry identity
$
  norm(S_(q) a)_(ell^(2)) = norm(a)_(ell_(q)^(2)).
$ #(s.tag)("isom")
Together with the inverse $(S_(q)^(-1) b)_(n) = q^(-n) b_(n)$, this shows $S_(q)$ is a bijective linear isometry.

#paragraph_tab
Next, check completeness. Let $(a^((k)))$ be Cauchy in $ell_(q)^(2)$. Applying #(s.ref)("isom") gives
$
  norm(S_(q) a^((k)) - S_(q) a^((m)))_(ell^(2)) = norm(a^((k)) - a^((m)))_(ell_(q)^(2)) arrow.r 0.
$
By completeness of $ell^(2)$ there is $b in ell^(2)$ with $S_(q) a^((k)) arrow.r b$, so set $a := S_(q)^(-1) b$. Applying #(s.ref)("isom") again gives
$
  norm(a^((k)) - a)_(ell_(q)^(2)) = norm(S_(q) a^((k)) - b)_(ell^(2)) arrow.r 0.
$
Hence $ell_(q)^(2)$ is complete.
]
])
