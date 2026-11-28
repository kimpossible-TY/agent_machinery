#import "../Styles/styles.typ": *
#import "@preview/mannot:0.4.0": *

#local-tag-scope(s => [
== Sobolev spaces on Euclidean space

#paragraph_tab
The *regularity* of a function or distribution describes its smoothness relative to a specified function space. For example, classical $C^(k)$ regularity means that all derivatives through order $k$ exist and are continuous. The distributional derivatives $D^(alpha)u$ from @definition_of_distributional_derivative let us describe smoothness using $L^(2)$ conditions. We begin with derivatives through order $k$, then use Fourier analysis to extend the condition to real orders. This section follows Taylor, Chapter 4, §1, pp. 315–320.

=== From integer derivatives to real orders

#paragraph_tab
We keep the unitary normalization in @unitary_fourier_transform_and_inverse and write $hat(u)=cal(F)u$ for the transform on tempered distributions in @definition_of_fourier_transform_on_tempered_distributions. All unspecified integrals are over the full Euclidean space of the displayed variables.

#definition(title: [Integer-order Sobolev space])[
For an integer $k>=0$, the space $H^(k)(bb(R)^(n))$ consists of $u in L^(2)$ such that $D^(alpha)u in L^(2)$ for every $|alpha|<=k$.
]

#paragraph_tab
#highlighted[We want to extend the $L^(2)$ condition on derivatives through integer order $k$ to Sobolev regularity of any real order $s$.] The condition $|alpha|<=k$ in the definition of $H^(k)$ selects derivatives of integer order. To extend the definition, we will find an equivalent condition in which $k$ appears as an exponent in a Fourier weight. By @fourier_multiplier_identity_on_tempered_distributions, $cal(F)(D^(alpha)u)=xi^(alpha)hat(u)$. For $u in L^(2)$, Plancherel's theorem (@Fourier) therefore gives $D^(alpha)u in L^(2)$ exactly when $xi^(alpha)hat(u) in L^(2)$. When these conditions hold for all $|alpha|<=k$, summing the squared norms gives
$
  sum_(|alpha|<=k) norm(D^(alpha)u)_(2)^(2)
  =integral sum_(|alpha|<=k)|xi^(alpha)|^(2)|hat(u)(xi)|^(2) thin d xi.
$
Writing $P_(k)(xi):=sum_(|alpha|<=k)|xi^(alpha)|^(2)$, the right-hand side is the integral of $|hat(u)(xi)|^(2)$ weighted at each frequency by $P_(k)(xi)$. The term $alpha=0$ contributes $norm(u)_(2)^(2)$ on the left and $|hat(u)(xi)|^(2)$ inside the integral, so the condition includes the $L^(2)$ norm of $u$ itself along with its derivatives.

#paragraph_tab
To define Sobolev spaces of real order, we seek an equivalent Fourier weight in which the order appears as an exponent. The case $k=1$ gives a candidate for the base,
$
  P_(1)(xi)=1+sum_(j=1)^(n)xi_(j)^(2)=1+|xi|^(2).
$
The $1$ comes from $u$ itself, and each $xi_(j)^(2)$ comes from a first derivative. Each monomial $|xi^(alpha)|^(2)$ in $P_(k)$ is a product of $|alpha|$ coordinate squares, so we can form it by taking squares from $|alpha|$ copies of $P_(1)$ and taking $1$ from the remaining $k-|alpha|$ copies. This suggests using $P_(1)(xi)^(k)$ as the weight.

#paragraph_tab
For $n=2$ and $k=2$, the distributive law gives
#local-scope-annotations(m => [
  #block(breakable: false, above: 1em, below: 2.5em)[
  $
    P_(1)(xi)^(2) &= (1+xi_(1)^(2))(1+xi_(1)^(2)+xi_(2)^(2)) + xi_(2)^(2)(1+xi_(1)^(2)+xi_(2)^(2)) \
    &= 1+2xi_(1)^(2)+2xi_(2)^(2)+xi_(1)^(4)
      + mark(2xi_(1)^(2)xi_(2)^(2), tag: #(m.tag)("mixed"))+xi_(2)^(4).
    #annot((m.tag)("mixed"), pos: bottom, dy: 0.6em, leader: true,
      annot-text-props: (size: 0.8em))[$xi_(1)^(2)xi_(2)^(2)+xi_(2)^(2)xi_(1)^(2)$]
  $
  ]
], parent: s, name: "weight-expansion")
In general, the multinomial expansion and the definition of $P_(k)$ give
$
 P_(1)(xi)^(k)&=sum_(|alpha|<=k) binom(k, k-|alpha|, alpha_(1), ..., alpha_(n)) |xi^(alpha)|^(2), \
 P_(k)(xi)&=sum_(|alpha|<=k)|xi^(alpha)|^(2).
$
For $|alpha|<=k$, the multinomial coefficient counts only those choices among the $(n+1)^(k)$ total choices for which $xi_(j)^(2)$ is selected exactly $alpha_(j)$ times for every $j$. It is at least $1$ because such a choice exists, and #highlighted[at most $(n+1)^(k)$ because it counts a subset of all choices.] The monomials are nonnegative, so
$
  P_(k)(xi)<=P_(1)(xi)^(k)<=(n+1)^(k) P_(k)(xi).
$
Thus the weight $(1+|xi|^(2))^(k)$ gives an equivalent condition for $H^(k)$, and its exponent can be replaced by any real $s$.

#definition(title: [Sobolev space of real order])[
For every $s in bb(R)$, define
$
 H^(s)(bb(R)^(n)):={u in cal(S)^(*): (1+|xi|^(2))^(s/2)hat(u) in L^(2)},
 quad norm(u)_(H^(s))^(2):=integral (1+|xi|^(2))^(s)|hat(u)|^(2) thin d xi.
$
The ambient space $cal(S)^(*)$ is the tempered-distribution space from @definition_of_tempered_distribution.
] #(s.tag)("definition")

#definition(title: [Sobolev regularity])[
Let $s in bb(R)$ and $u in cal(S)^(*) (bb(R)^(n))$. We say that $u$ has *Sobolev regularity of order $s$* if $u in H^(s)(bb(R)^(n))$ as defined in #(s.ref)("definition"). Equivalently, its $H^(s)$ norm is finite.
]

#paragraph_tab
For positive $s$, the weight in #(s.ref)("definition") penalizes high frequencies. For negative $s$, it permits more singular distributions. Since $H^(t) subset H^(s)$ continuously whenever $t>=s$, Sobolev regularity of order $t$ implies regularity of every lower order $s$. Also, $H^(0)=L^(2)$. Sobolev and classical regularity describe different conditions; the embedding results below connect them under specific hypotheses.

#paragraph_tab
For $s in bb(R)$, define the Fourier multiplier $Lambda^(s)$ on $cal(S)^(*)$ by
$
 Lambda^(s)u:=cal(F)^(-1)((1+|xi|^(2))^(s/2)hat(u)).
$
At $s=2$, we have $Lambda^(2)u=(I-Delta)u$.#footnote[By @fourier_multiplier_identity_on_tempered_distributions, $I$ contributes the symbol $1$ and $-Delta=sum_(j=1)^(n) D_(j)^(2)$ contributes $sum_(j=1)^(n) xi_(j)^(2)=|xi|^(2)$.] For general $s$, the notation $(I-Delta)^(s/2)$ denotes the operator obtained by raising the multiplier of $I-Delta$ to the power $s/2$, namely $Lambda^(s)$.

#proposition(title: "Sobolev Hilbert structure and Schwartz density")[
The operator $Lambda^(s)$ is an *isometric isomorphism*#footnote[An isometric isomorphism is a linear bijection that preserves the norm.] from $H^(s)$ onto $L^(2)$. Consequently $H^(s)$ is a *Hilbert space*#footnote[A Hilbert space is an inner product space that is complete in the norm induced by its inner product.], and $cal(S)$ is *dense*#footnote[For every $u in H^(s)$ there is a sequence $(u_(m))$ in $cal(S)$ such that $norm(u_(m)-u)_(H^(s)) -> 0$.] in $H^(s)$.
] #(s.tag)("hilbert")
#proof[
Write $w_(s)(xi):=(1+|xi|^(2))^(s/2)$. The first derivative and one more derivative in the same coordinate give
$
  partial_(xi_(j)) w_(s)
  &= s xi_(j) (1+|xi|^(2))^(s/2-1), \
  partial_(xi_(j))^(2) w_(s)
  &= s (1+|xi|^(2))^(s/2-1)
     +s(s-2)xi_(j)^(2)(1+|xi|^(2))^(s/2-2).
$
The two terms in the second derivative come from differentiating $s xi_(j)$ and differentiating the power, respectively. Their polynomial coefficients are $s$ and $s(s-2)xi_(j)^(2)$.

#paragraph_tab
In general, differentiating a term with polynomial coefficient $p(xi)$ gives
$
  partial_(xi_(j)) [p(xi)(1+|xi|^(2))^(s/2-l)]
  &= (partial_(xi_(j))p)(xi)(1+|xi|^(2))^(s/2-l) \
  &quad +(s-2l)xi_(j)p(xi)(1+|xi|^(2))^(s/2-(l+1)).
$
The coefficient is again a polynomial in each term. Starting with coefficient $1$ and $l=0$ in $w_(s)$, the index $l$ increases by at most $1$ per derivative. After $|beta|$ derivatives, grouping terms with the same power gives
$
  partial_(xi)^(beta) w_(s)
  = sum_(l=0)^(|beta|) p_(beta,l)(xi)(1+|xi|^(2))^(s/2-l).
$
#highlighted[Here $p_(beta,l)$ is the sum of the polynomial coefficients for the power $s/2-l$.] Thus every derivative of $w_(s)$ has at most polynomial growth. For $phi in cal(S)$, the Leibniz rule gives
$
  partial_(xi)^(beta)(w_(s) phi)
  =sum_(gamma<=beta) binom(beta, gamma)
     (partial_(xi)^(gamma) w_(s))(partial_(xi)^(beta-gamma) phi).
$
The rapid decay of the derivatives of $phi$ absorbs the polynomial growth in each term. Hence multiplication by $w_(s)$ is continuous on $cal(S)$ and acts on $cal(S)^(*)$ by duality. In particular, $phi in cal(S)$ implies $w_(s) hat(phi) in cal(S) subset.eq L^(2)$, so $cal(S) subset.eq H^(s)$.

#paragraph_tab
For $u in H^(s)$, the weighted transform $(1+|xi|^(2))^(s/2)hat(u)$ is in $L^(2)$ by #(s.ref)("definition"). Plancherel's theorem (@Fourier) gives $Lambda^(s)u in L^(2)$ and
$
 norm(Lambda^(s)u)_(2)^(2)
 =integral (1+|xi|^(2))^(s)|hat(u)(xi)|^(2) thin d xi
 =norm(u)_(H^(s))^(2).
$
To prove injectivity, suppose $Lambda^(s)u=Lambda^(s)v$. By linearity and the norm identity, $norm(u-v)_(H^(s))=norm(Lambda^(s)u-Lambda^(s)v)_(2)=0$, so $u=v$.

#paragraph_tab
To prove surjectivity onto $L^(2)$, fix any $f in L^(2)$ and seek $u in H^(s)$ such that $Lambda^(s)u=f$. On the Fourier side, this equation is $w_(s) hat(u)=hat(f)$. Since $w_(s)(xi)>0$ and $w_(-s)(xi)=1/w_(s)(xi)$, we define the candidate by
$
 u:=cal(F)^(-1)(w_(-s) hat(f))=Lambda^(-s)f.
$
By Plancherel's theorem, $hat(f) in L^(2) subset.eq cal(S)^(*)$. Multiplication by $w_(-s)$ acts on $cal(S)^(*)$, as shown above, so the inverse Fourier transform in @fourier_inversion_on_tempered_distributions defines $u in cal(S)^(*)$ and gives $hat(u)=w_(-s) hat(f)$.

#paragraph_tab
To check that this $u$ belongs to $H^(s)$, multiply its Fourier transform by the weight in #(s.ref)("definition"):
$
 w_(s) hat(u)=w_(s) w_(-s) hat(f)=hat(f) in L^(2).
$
When $s<0$, $w_(-s)$ grows at infinity, and $hat(u)$ itself can lie outside $L^(2)$.#footnote[For example, take $hat(f)(xi)=(1+|xi|^(2))^(s/2-n/4)$. The tail of its squared $L^(2)$ norm is comparable to $integral_(1)^(infinity) r^(2s-1) thin d r$, which is finite for $s<0$. After multiplication by the reciprocal weight, the tail of the squared norm is comparable to $integral_(1)^(infinity) r^(-1) thin d r$, which diverges.] The displayed calculation gives the required condition $w_(s) hat(u) in L^(2)$.

#paragraph_tab
Finally, applying the inverse Fourier transform gives
$
 Lambda^(s)u=cal(F)^(-1)(w_(s) hat(u))=cal(F)^(-1)(hat(f))=f.
$
This proves surjectivity since $f$ was arbitrary. Together with injectivity and norm preservation, it follows that $Lambda^(s)$ is an isometric isomorphism with inverse $Lambda^(-s)$.

#paragraph_tab
Define the inner product by
$
 (u,v)_(H^(s)):=(Lambda^(s)u,Lambda^(s)v)_(L^(2)).
$
It induces the Sobolev norm by the norm identity above. If $(u_(m))$ is Cauchy in $H^(s)$, then $(Lambda^(s)u_(m))$ is Cauchy in $L^(2)$ and converges to some $f in L^(2)$ by completeness. Put $u:=Lambda^(-s)f in H^(s)$. The same identity gives $norm(u_(m)-u)_(H^(s))=norm(Lambda^(s)u_(m)-f)_(2) arrow.r 0$. Hence $H^(s)$ is complete in its inner product norm.

#paragraph_tab
For density, fix $u in H^(s)$ and choose Schwartz functions $f_(m)$ converging to $Lambda^(s)u$ in $L^(2)$. Such a sequence exists because $cal(S)$ contains $C_(c)^(infinity)(bb(R)^(n))$, which is dense in $L^(2)$. Put $u_(m):=Lambda^(-s)f_(m)$. The Fourier transform and its inverse preserve $cal(S)$, and multiplication by the reciprocal weight preserves $cal(S)$ by the derivative bounds above. Thus each $u_(m)$ is a Schwartz function, and
$
 norm(u_(m)-u)_(H^(s))=norm(f_(m)-Lambda^(s)u)_(2) arrow.r 0.
$
]

#paragraph_tab
The duality relevant to distributions extends the $L^(2)$ pairing, rather than the $H^(s)$ inner product. With conjugation in the second argument,
$
 |integral hat(u) overline(hat(v)) thin d xi|
 <=norm(u)_(H^(-s)) norm(v)_(H^(s)).
$
Conversely, transporting any continuous linear functional on $H^(s)$ to $L^(2)$ by $Lambda^(-s)$ and applying the Riesz representation theorem gives a unique element of $H^(-s)$ representing it. Hence $(H^(s))' ≅ H^(-s)$ under this pairing (with the usual conjugate-linear identification in the complex case).

=== Derivatives and difference quotients

#proposition(title: "Derivative bounds and one additional order of Sobolev regularity")[
For every real $s$, $D^(alpha):H^(s)->H^(s-|alpha|)$ is bounded. Moreover, for $u in H^(s)$,
$
 u in H^(s+1) quad arrow.l.r.double quad D_(j)u in H^(s) " for every " j.
$
] #(s.tag)("derivatives")
#proof[
By @fourier_multiplier_identity_on_tempered_distributions, $D^(alpha)$ multiplies $hat(u)$ by $xi^(alpha)$. Since $|xi^(alpha)|<=(1+|xi|^(2))^(|alpha|/2)$, lowering the Sobolev weight by $|alpha|$ bounds $norm(D^(alpha)u)_(H^(s-|alpha|))$ by $norm(u)_(H^(s))$. For the second assertion, the defining weights give the exact identity
$
 norm(u)_(H^(s+1))^(2)=norm(u)_(H^(s))^(2)+sum_(j=1)^(n)norm(D_(j)u)_(H^(s))^(2).
$
]

#paragraph_tab
For the forward shift $tau_(y)u(x)=u(x+y)$, take $a=-y$ in @translation-trigonometric-basis. The resulting multiplier $e^(i y dot xi)$ defines the shift on $H^(s)$ and has unit modulus, so it preserves every Sobolev norm. Dominated convergence also gives $norm(tau_(y)u-u)_(H^(s))->0$ as $y->0$. The next result lets us estimate a derivative before knowing that it lies in the desired space.

#proposition(title: [Difference quotients; Taylor, Proposition 1.1])[
For $u in H^(s)$ and a coordinate vector $e_(j)$,
$
 sup_(0<h<=1) norm(frac(tau_(h e_(j))u-u,h))_(H^(s))<infinity
 quad arrow.l.r.double quad D_(j)u in H^(s).
$
] #(s.tag)("difference")
#proof[
Write $q_(h)=(tau_(h e_(j))u-u)/h$. If $D_(j)u in H^(s)$, the estimate $|e^(i h xi_(j))-1|<=h|xi_(j)|$ yields $norm(q_(h))_(H^(s))<=norm(D_(j)u)_(H^(s))$. For the converse, the multipliers converge pointwise to $i xi_(j)$ and are bounded by $|xi_(j)|$. Dominated convergence therefore gives $q_(h)->i D_(j)u$ in $H^(s-1)$.

#paragraph_tab
If the difference quotients are bounded in $H^(s)$, Hilbert-space weak compactness supplies a sequence $h_(m)->0$ and a weak limit $w in H^(s)$. The continuous inclusion into $H^(s-1)$ identifies this limit with $i D_(j)u$. Thus the distributional derivative actually belongs to $H^(s)$.
]

#paragraph_tab
Combining #(s.ref)("difference") with #(s.ref)("derivatives") shows that $u in H^(s+1)$ exactly when $y mapsto tau_(y)u$ is Lipschitz as an $H^(s)$-valued map. In the forward direction use $|e^(i y dot xi)-e^(i z dot xi)|<=|y-z||xi|$; in the reverse direction take coordinate increments. This is a statement about translation in a function-space norm, not pointwise Lipschitz continuity of $u$.

=== From integral regularity to classical continuity

#proposition(title: [Sobolev embedding; Taylor, Proposition 1.3 and Corollary 1.4])[
If $s>n/2$, every element of $H^(s)$ has a unique bounded continuous representative, with $norm(u)_(infinity)<=C norm(u)_(H^(s))$. If $k>=0$ is an integer and $s>n/2+k$, this representative belongs to $C^(k)$ and its derivatives through order $k$ are bounded.
] #(s.tag)("embedding")
#proof[
To use Fourier inversion pointwise, we first show $hat(u) in L^(1)$. Cauchy–Schwarz gives
$
 norm(hat(u))_(1)<=norm(u)_(H^(s))
 (integral (1+|xi|^(2))^(-s) thin d xi)^(1/2).
$
The weight is harmless near zero. In polar coordinates its tail is comparable to $integral_(1)^(infinity)r^(n-1-2s) thin d r$, finite precisely when $s>n/2$. The inverse transform of an $L^(1)$ function is bounded and continuous and represents $u$. Continuous representatives equal almost everywhere must agree everywhere. If $s>n/2+k$, the same estimate applies to $xi^(alpha)hat(u)$ for $|alpha|<=k$; differentiation under the absolutely convergent Fourier integral gives the classical derivatives.
]

#proposition(title: [Hölder embedding; Taylor, Proposition 1.5])[
If $0<alpha<1$ and $s=n/2+alpha$, then
$
 norm(u)_(infinity)+sup_(x != z)frac(|u(x)-u(z)|,|x-z|^(alpha))<=C norm(u)_(H^(s)).
$
] #(s.tag)("holder")
#proof[
Fourier inversion and Cauchy–Schwarz reduce the increment estimate to
$
 |u(x+y)-u(x)|<=C norm(u)_(H^(s)) I(y)^(1/2),
 quad I(y)=integral |e^(i y dot xi)-1|^(2)(1+|xi|^(2))^(-n/2-alpha) thin d xi.
$
Put $rho=|y|$ and assume $0<rho<=1/2$. To exploit both bounds in $|e^(i y dot xi)-1|<=min(rho|xi|,2)$, split at $|xi|=rho^(-1)$. Polar coordinates give
$
 I(y)&<=C rho^(2)+C rho^(2)integral_(1)^(rho^(-1))r^(1-2alpha) thin d r
       +C integral_(rho^(-1))^(infinity)r^(-1-2alpha) thin d r\
 &<=C_(alpha)rho^(2alpha).
$
The first term accounts for $|xi|<=1$. The middle integral uses $alpha<1$, and the tail uses $alpha>0$. Taking square roots proves the small-increment estimate. For $rho>1/2$, the boundedness from #(s.ref)("embedding") supplies the same bound after enlarging the constant.
]

#paragraph_tab
At $alpha=1$, the middle integral becomes $log(1/rho)$, so the same proof gives only
$
 |u(x+y)-u(x)|<=C norm(u)_(H^(n/2+1))|y|sqrt(log(1/|y|)),
 quad 0<|y|<=1/2.
$
This estimate does not imply Lipschitz continuity. At the other endpoint, $H^(n/2)$ need not even consist of bounded functions, as the following construction demonstrates.

#proposition(title: "Failure of boundedness at the critical Sobolev order")[
The tempered distribution defined by
$
 hat(u)(xi)=frac((1+|xi|^(2))^(-n/2),1+1/2 log(1+|xi|^(2)))
$
belongs to $H^(n/2)$ but has no bounded representative.
]
#proof[
At large radii the squared Sobolev norm has the same convergence behavior as $integral_(2)^(infinity)1/(r(log r)^(2)) thin d r$, which is finite. On the other hand, $hat(u)>=0$ and its integral diverges like $integral_(2)^(infinity)1/(r log r) thin d r$.

#paragraph_tab
Suppose $u$ is bounded. The whole-space heat kernel $p_(t)^((n))$ in @whole-space-heat-kernel is nonnegative and has mass one, so $|(p_(t)^((n))*u)(0)|<=norm(u)_(infinity)$. The same equation identifies convolution by $p_(t)^((n))$ with the heat multiplier $e^(-t|xi|^(2))$. Evaluating its inverse transform at the origin gives
$
 (p_(t)^((n))*u)(0)=(2pi)^(-n/2)integral e^(-t|xi|^(2))hat(u)(xi) thin d xi -> infinity
$
as $t$ decreases to zero, by monotone convergence. This is a contradiction.
]

#paragraph_tab
The Fourier transform of the point mass $delta_(0)$ is constant by @fourier-transform-of-dirac-and-one. The norm in #(s.ref)("definition") then reduces to integrating $(1+|xi|^(2))^(t)$, which gives
$
 delta_(0) in H^(t) quad arrow.l.r.double quad t<-n/2.
$
Applying the derivative bound #(s.ref)("derivatives") yields $D^(alpha)delta_(0) in H^(-n/2-|alpha|-epsilon)$ for every $epsilon>0$. The action of $delta_(0)$ in @definition_of_dirac_distribution is evaluation at the origin. The criterion $delta_(0) in H^(-s)$ for $s>n/2$ agrees with the bound for point evaluation in #(s.ref)("embedding").

=== Traces and the loss of half an order

#paragraph_tab
An $L^(2)$ equivalence class does not determine values on a hyperplane of measure zero. To define boundary values, we first restrict Schwartz functions, then seek a bound that permits a unique continuous extension. Write $x=(x_(1),x')$ and define $tau u(x')=u(0,x')$ on $cal(S)$. The trace $tau$ is distinct from the translation $tau_(y)$ used earlier.

#proposition(title: [Trace theorem; Taylor, Proposition 1.6])[
For $s>1/2$, restriction extends uniquely to a bounded linear map
$
 tau:H^(s)(bb(R)^(n))->H^(s-1/2)(bb(R)^(n-1)).
$
] #(s.tag)("trace")
#proof[
For $u in cal(S)$ and $f=tau u$, apply the inverse transform from @unitary_fourier_transform_and_inverse in the normal frequency $xi_(1)$, then set $x_(1)=0$. This gives
$
 hat(f)(xi')=(2pi)^(-1/2)integral_(bb(R))hat(u)(xi_(1),xi') thin d xi_(1).
$ #(s.tag)("trace-fourier")
To estimate this integral, put $a=(1+|xi'|^(2))^(1/2)$ and use weighted Cauchy–Schwarz. The needed weight is computed by $xi_(1)=a t$:
$
 integral_(bb(R))(a^(2)+xi_(1)^(2))^(-s) thin d xi_(1)
 =c_(s)a^(1-2s),
 quad c_(s)=integral_(bb(R))(1+t^(2))^(-s) thin d t<infinity.
$ #(s.tag)("normal-integral")
The finiteness condition is exactly $s>1/2$. Consequently
$
 a^(2s-1)|hat(f)(xi')|^(2)
 <=frac(c_(s),2pi)integral_(bb(R))(1+|xi|^(2))^(s)|hat(u)(xi)|^(2) thin d xi_(1).
$
Integrating in $xi'$ gives $norm(tau u)_(H^(s-1/2))<=C_(s)norm(u)_(H^(s))$. Density from #(s.ref)("hilbert") then defines the extension uniquely. The half-order loss comes from integrating out one frequency variable, as the factor $a^(1-2s)$ in #(s.ref)("normal-integral") shows.
]

#proposition(title: [Extension of boundary data; Taylor, Proposition 1.7])[
The trace in #(s.ref)("trace") is surjective and has a bounded linear right inverse $E:H^(s-1/2)->H^(s)$.
]
#proof[
Use the constant $c_(s)$ from #(s.ref)("normal-integral") and define
$
 hat(E g)(xi_(1),xi')=frac(sqrt(2pi),c_(s))hat(g)(xi')
 frac((1+|xi'|^(2))^(s-1/2),(1+|xi|^(2))^(s)).
$
This is a candidate extension; both its norm and its trace must be checked. Integrating first in $xi_(1)$ using #(s.ref)("normal-integral") gives
$
 norm(E g)_(H^(s))^(2)=frac(2pi,c_(s))integral
 |hat(g)(xi')|^(2)(1+|xi'|^(2))^(s-1/2) thin d xi'
 =frac(2pi,c_(s))norm(g)_(H^(s-1/2))^(2).
$
The normal integral in #(s.ref)("trace-fourier") equals $hat(g)$ with this normalization. To justify that formula for the constructed Sobolev element, approximate it in $H^(s)$ by Schwartz functions. The same weighted estimate used in the trace proof makes normal integration continuous into the weighted boundary $L^(2)$ space, so the formula passes to the limit. Thus $tau E g=g$.
]

#paragraph_tab
For example, the trace of an $H^(1)$ function lies in $H^(1/2)$, and every datum in $H^(1/2)$ is the trace of some $H^(1)$ function. This extension need not solve a PDE and is not unique. The trace theorem identifies the natural space of boundary data; the differential equation supplies the additional conditions needed to select a solution.
])
