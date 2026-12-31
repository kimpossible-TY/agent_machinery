"""Small Gaussian-prior logistic and Davidson models for one reader.

A MAP fit and the inverse Hessian give a local Gaussian (Laplace) approximation.
Projections into the one or two logits suffice for posterior prediction.
"""
from __future__ import annotations

from math import erf, exp, fsum, log, sqrt

from .numeric import dot, sigmoid, solve

# Positive half of the 20-node Gauss-Hermite rule for N(0,1).
_POSITIVE = (
    (0.346964157081356, 0.2607930634495547),
    (1.042945348802751, 0.161739333984),
    (1.745247320814127, 0.06150637206397695),
    (2.458663611172368, 0.01399783744710099),
    (3.18901481655339, 0.001830103131080492),
    (3.943967350657316, 0.0001288262799619294),
    (4.734581334046055, 4.402121090230864e-06),
    (5.578738805893201, 6.127490259982927e-08),
    (6.510590157013654, 2.482062362315179e-10),
    (7.619048541679758, 1.257800672437926e-13),
)
NODES = tuple((sign*z,w) for sign in (-1,1) for z,w in _POSITIVE)
INTERCEPTS = {"relative":("log_tie_weight",log(.5)), "rejection":("intercept",-2.0),
              "adoption":("intercept",0.0), "indifference":("intercept",log(.25))}
Z95 = 1.959963984540054


def _softmax(x,y,t):
    high = max(x,y,t)
    a,b,c = exp(x-high),exp(y-high),exp(t-high)
    norm = a+b+c
    return a/norm,b/norm,c/norm,high+log(norm)


def objective(theta, observations, prior, precision, relative):
    """Negative log posterior, gradient, Hessian. Last coordinate is the intercept."""
    difference = [a-b for a,b in zip(theta,prior,strict=True)]
    g = [p*d for p,d in zip(precision,difference,strict=True)]
    loss = .5*dot(g,difference)
    h = [[0.0]*len(g) for _ in g]
    for i,p in enumerate(precision):
        h[i][i] = p
    t = theta[-1]
    w = theta[:-1]
    for x,y in observations:
        u = dot(x,w)
        if relative:
            a,b,c,lse = _softmax(.5*u,-.5*u,t)
            outcome = .5 if y == "A" else -.5 if y == "B" else 0
            loss += lse-outcome*u-(t if y=="tie" else 0)
            first = .5*(a-b)
            dx, dt = first-outcome, c-int(y=="tie")
            xx, xt, tt = (a+b)/4-first*first, -first*c, c*(1-c)
        else:
            z = u+t
            p = sigmoid(z)
            loss += max(z,0)+log(1+exp(-abs(z)))-y*z
            dx = dt = p-y
            xx = xt = tt = p*(1-p)
        g[-1] += dt
        h[-1][-1] += tt
        for i,v in enumerate(x):
            g[i] += v*dx
            h[-1][i] += v*xt
            for j in range(i+1):
                h[i][j] += xx*v*x[j]
    for i in range(len(g)):
        for j in range(i):
            h[j][i] = h[i][j]
    return loss,g,h


def positive(mean,sd):
    return .5*(1+erf(mean/(sd*sqrt(2)))) if sd > 0 else float(mean>0)


def fit(family, names, observations, scale=.75):
    """All parameters, including the intercept, have proper normal priors."""
    if family not in INTERCEPTS or not observations or not .1 <= scale <= 2:
        raise ValueError("Need observed outcomes and a prior scale in [0.1,2]")
    relative = family == "relative"
    for x,y in observations:
        if (len(x)!=len(names) or (y not in ("A","B","tie") if relative else y not in (0,1))):
            raise ValueError("Invalid reader model outcome or design")
    name,base = INTERCEPTS[family]
    prior = [0.0]*len(names)+[base]
    precision = [1/scale**2]*len(names)+[1.]
    theta = prior.copy()
    params = observations,prior,precision,relative
    for step in range(60):
        loss,g,h = objective(theta,*params)
        if max(map(abs,g)) < 1e-8:
            break
        direction = solve(h,g)
        for k in range(28):
            trial = [a-d*2**(-k) for a,d in zip(theta,direction)]
            if objective(trial,*params)[0] <= loss+1e-12:
                theta = trial
                break
        else:
            raise ValueError("Reader model line search failed")
    else:
        raise ValueError("Reader model failed to converge")
    n = len(theta)
    columns = [solve(h,[int(j==i) for j in range(n)]) for i in range(n)]
    cov = [[(columns[i][j]+columns[j][i])/2 for j in range(n)] for i in range(n)]
    terms = [*names,name]
    summary = {}
    for i,(key,value) in enumerate(zip(terms,theta)):
        sd = sqrt(cov[i][i])
        summary[key] = {"map":value, "sd":sd,"p_positive":positive(value,sd),
                        "interval95":[value-Z95*sd,value+Z95*sd]}
    return {"family":family, "terms":terms, "coefficients":theta, "covariance":cov,
            "summary":summary, "n":len(observations), "prior_sd":scale,
            "intercept_prior_mean":base, "intercept_prior_sd":1.0, "iterations":step,
            "max_abs_gradient":max(map(abs,g)), "penalized_loss":loss}


def linear(model,x):
    """Mean and variance of a projected posterior under the Gaussian approximation."""
    return dot(model["coefficients"],x), max(0.0,dot(x,[dot(row,x) for row in model["covariance"]]))


def binary(model,x):
    mu,var = linear(model,[*x,1.])
    sd = sqrt(var)
    return {"probability":fsum(w*sigmoid(mu+sd*z) for z,w in NODES),
            "interval95":[sigmoid(mu-Z95*sd),sigmoid(mu+Z95*sd)]}


def relative(model,delta):
    """Integrate the joint Gaussian of utility difference and tie log weight."""
    mu,var = linear(model,[*delta,0.])
    sd = sqrt(var)
    log_tie = model["coefficients"][-1]
    last = model["covariance"][-1]
    loading = dot(last[:-1],delta)/sd if sd>1e-12 else 0.
    rest = sqrt(max(0.,last[-1]-loading*loading))
    values = []
    for z,w in NODES:
        u = (mu+sd*z)/2
        for y,v in NODES:
            a,b,c,_ = _softmax(u,-u,log_tie+loading*z+rest*y)
            values.append((w*v*a,w*v*b,w*v*c))
    probs = dict(zip(("A","B","tie"),map(fsum,zip(*values))))
    return {"probabilities":probs, "utility_delta":mu, "p_positive_delta":positive(mu,sd),
            "utility_delta_interval95":[mu-Z95*sd,mu+Z95*sd]}
