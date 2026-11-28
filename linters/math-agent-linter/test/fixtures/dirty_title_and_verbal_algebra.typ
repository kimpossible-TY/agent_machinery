#local-tag-scope(s => [
== Semigroup Algebraic Bounds

=== Norm estimates in prose

#proposition(title: "Contraction equivalence; Pazy, Theorem 4.3, Chapter 1")[
A dissipative generator $A$ satisfies the resolvent bound for all $lambda > 0$.
]
#proof[
In the forward direction expand the squared norm of $lambda u - A u$ into three inner-product pieces, drop the nonnegative cross term using dissipativity, and divide both sides by $lambda$ after taking square roots; in the reverse direction multiply the squared resolvent inequality by $lambda^(2)$, subtract the leading $lambda^(2) norm(u)^(2)$ contribution, divide through by $2 lambda$, and pass to the limit as $lambda$ tends to infinity so lowering the prefactor by one power recovers the sign of the inner product.
]
])
