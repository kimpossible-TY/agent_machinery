== Consecutive integers

#theorem[For every positive integer $n$, the product $n(n+1)$ is even.] <neighbors>
#proof[One of two consecutive integers is even.]

#lemma[For every integer $m$, $m^2 + m$ is even.] <unrestricted>
#proof[
  Rewrite the expression as $m(m+1)$ and apply @neighbors with $n=m$.
]

#lemma[For every integer $k >= 1$, $k^2 + k$ is even.] <positive>
#proof[
  Apply @neighbors with $n=k$, since $k$ is a positive integer.
]

#lemma[For every integer $j$, the integers $j^2$ and $j$ have the same parity.] <parity>
#proof[Their sum is even by @unrestricted.]
