"""Small non-centred Bayesian choice model, with exact gradients and Metropolis-corrected HMC."""
from __future__ import annotations

from math import ceil, log

import numpy as np

from ..corpus.verify import require
from .records import ADOPTION, CONTEXTS, OUTCOMES, RELATIVE

P = len(RELATIVE)
K = len(CONTEXTS)
A = len(ADOPTION)
SEED = 14027
CHAINS = 4
WARMUP = 300
DRAWS = 800
# Prior location, scale on logits. All sampler coordinates have independent N(0,1) priors.
LOCATION = (-3., -.60, log(.4), 0.)
SCALE = (1., 1., .9, .6)
RANDOM_BOUND = 1.25
GLOBAL_SCALE = .75
ABSTAIN, REJECT, TIE, SIMILARITY = range(4)
FIXED = 4 + A + 1
Y = {s: i for i, s in enumerate((*OUTCOMES, "coarsened"))}


def names(hierarchical):
    keys = ["unclear_intercept", "joint_offset", "tie_intercept", "tie_similarity",
            "adopt:intercept", *("adopt:"+k for k in ADOPTION), *("global:"+k for k in RELATIVE)]
    if hierarchical:
        keys.extend(["logit_scale", *(t+":"+k for t in CONTEXTS for k in RELATIVE)])
    return keys


def sigmoid(z):
    return np.exp(-np.logaddexp(0., -z))


def log_softmax(z):
    z = z - np.max(z, axis=-1, keepdims=True)
    return z - np.log(np.sum(np.exp(z), axis=-1, keepdims=True))


def unpack(z, hierarchical):
    heads = np.asarray(LOCATION) + z[:, :4]*SCALE
    adoption = z[:, 4:FIXED]*[1., *([.7]*A)]
    global_w = GLOBAL_SCALE*z[:, FIXED:FIXED+P]
    if hierarchical:
        tau = RANDOM_BOUND*sigmoid(z[:, FIXED+P]-1.)
        offsets = z[:, FIXED+P+1:].reshape(len(z), K, P)
        weights = global_w[:, None, :]+tau[:, None, None]*offsets
    else:
        tau = np.zeros(len(z))
        offsets = None
        weights = np.broadcast_to(global_w[:, None, :], (len(z), K, P))
    return heads, adoption, global_w, weights, tau, offsets


def _individual(point):
    return [1., *point.adoption]


class Likelihood:
    """Two independently judged passages are combined before the comparative decision.

    U -> undecided, R -> reject both, otherwise a three-way Davidson choice.
    Weak replies observe only a noisier conditional direction. They never label adoption.
    """

    def __init__(self, rows, hierarchical=True):
        self.hierarchical = hierarchical
        self.pairs = [r for r in rows if r.b]
        self.solo = [r for r in rows if not r.b]
        self.ctx = np.asarray([CONTEXTS.index(r.context) for r in self.pairs], dtype=int)
        self.x = np.array([r.contrast() for r in self.pairs], float).reshape(-1, P)
        self.design = (self.x[:, None, :]*np.eye(K)[self.ctx, :, None]).reshape(-1, K*P)
        self.sim = 1.-np.max(np.abs(self.x)/np.array([2.]*5+[1.]*(P-5)), axis=1)
        self.a = np.array([_individual(r.a) for r in self.pairs], float).reshape(-1, A+1)
        self.b = np.array([_individual(r.b) for r in self.pairs], float).reshape(-1, A+1)
        self.single = np.array([_individual(r.a) for r in self.solo], float).reshape(-1, A+1)
        self.width = len(names(hierarchical))
        self.has_answers = all(r.choice is not None for r in rows)
        if self.has_answers:
            self.positive = np.array([r.choice == "yes" for r in self.solo], float)
            self.y = np.array([Y[r.outcome()] for r in self.pairs], dtype=int)
            self.weak = np.array([r.weak for r in self.pairs], dtype=bool)
            self.standard = (~self.weak) & (self.y < 3)

    def components(self, z):
        heads, adoption, _, weights, _, _ = unpack(z, self.hierarchical)
        delta = weights.reshape(len(z), -1) @ self.design.T
        tie = heads[:, TIE, None] + heads[:, SIMILARITY, None]*self.sim
        relative = log_softmax(np.stack([delta/2, -delta/2, tie], axis=-1))
        a, b = adoption @ self.a.T, adoption @ self.b.T
        # logit[(1-sigmoid(a))(1-sigmoid(b))] = -log(exp(a)+exp(b)+exp(a+b)).
        den = np.logaddexp(np.logaddexp(a, b), a+b)
        rejection = heads[:, REJECT, None] - den
        uncertain = heads[:, ABSTAIN, None]
        return uncertain, rejection, relative, delta, a, b, den, adoption @ self.single.T

    def logp_grad(self, z):
        require(self.has_answers and z.ndim == 2 and z.shape[1] == self.width, "Bad posterior state")
        u, r, relative, delta, a, b, den, solo = self.components(z)
        # For an old, ambiguous reply sum the two possible event probabilities.
        log_u, log_decided = -np.logaddexp(0., -u), -np.logaddexp(0., u)
        log_rej, log_keep = -np.logaddexp(0., -r), -np.logaddexp(0., r)
        log_union = np.logaddexp(log_u, log_decided+log_rej)
        y = self.y
        selected = relative[:, np.arange(len(y)), np.minimum(y, 2)]
        choice = np.where(y == Y["coarsened"], log_union,
                 np.where(y == Y["unclear"], log_u, log_decided +
                 np.where(y == Y["reject_both"], log_rej, log_keep+selected)))
        sign = np.where(y == Y["A"], 1., -1.)
        weak_logp = -np.logaddexp(0., -sign*delta/2)
        value = np.where(self.weak, weak_logp, choice).sum(axis=1)
        value += (self.positive*solo-np.logaddexp(0., solo)).sum(axis=1)
        value -= .5*(z*z).sum(axis=1)
        # Fractional membership is the conditional probability within the reported union.
        u_true = np.where(y == Y["coarsened"], np.exp(log_u-log_union), (y == Y["unclear"])*1.)
        gu = (u_true-sigmoid(u))*(~self.weak)
        gr = ((y >= Y["reject_both"])*1.-sigmoid(r))*(1.-u_true)*(~self.weak)
        pr = np.exp(relative)
        gd = .5*((y == 0)*1.-(y == 1)-pr[:, :, 0]+pr[:, :, 1])*self.standard
        gd += self.weak*sign*.5*sigmoid(-sign*delta*.5)
        gt = ((y == Y["tie"])-pr[:, :, 2])*self.standard
        grad = -z.copy()
        grad[:, :4] += np.column_stack((gu.sum(1), gr.sum(1), gt.sum(1), gt@self.sim))*SCALE
        ga = (np.exp(b-den)-1.)*gr
        gb = (np.exp(a-den)-1.)*gr
        gs = self.positive - sigmoid(solo)
        grad[:, 4:FIXED] += (ga@self.a+gb@self.b+gs@self.single)*[1., *([.7]*A)]
        grad[:, FIXED:FIXED+P] += GLOBAL_SCALE*(gd@self.x)
        if self.hierarchical:
            _, _, _, _, tau, eps = unpack(z, True)
            g = gd @ self.design
            grad[:, FIXED+P] += (g*eps.reshape(len(z), -1)).sum(1)*tau*(1-tau/RANDOM_BOUND)
            grad[:, FIXED+P+1:] += g*tau[:, None]
        return value, grad

    def distribution(self, z):
        u, r, relative, delta, a, b, _, solo = self.components(z)
        decided = sigmoid(-u)
        probs = np.concatenate(((decided*sigmoid(-r))[:, :, None]*np.exp(relative),
                                (decided*sigmoid(r))[:, :, None],
                                np.broadcast_to(sigmoid(u), r.shape)[:, :, None]), axis=2)
        require(np.isfinite(probs).all() and np.allclose(probs.sum(2), 1.), "Invalid posterior probabilities")
        return probs, delta, sigmoid(a), sigmoid(b), sigmoid(solo)

def diagnostics(samples, keys):
    """Split-chain R-hat and an initial-positive-pair autocorrelation ESS on raw coordinates."""
    n = samples.shape[1]//2
    x = np.concatenate((samples[:, :n], samples[:, -n:]), axis=0)
    var = np.var(x, axis=1, ddof=1).mean(0)
    total = (1.-1/n)*var + np.var(x.mean(axis=1), axis=0, ddof=1)
    require(np.all(var > 0) and np.isfinite(total).all(), "Degenerate posterior chain")
    rhat = np.sqrt(total/var)
    fft = np.fft.rfft(x-x.mean(axis=1, keepdims=True), n=2*n, axis=1)
    acov = np.fft.irfft((fft*fft.conj()).real, n=2*n, axis=1)[:, :n].mean(0)/n
    rho = 1.-(var-acov)/total
    rho[0] = 1.
    pairs = np.minimum.accumulate(rho[:n//2*2].reshape(n//2, 2, len(keys)).sum(1), axis=0)
    ess = len(x)*n/np.maximum(1., -1.+2.*np.maximum(0., pairs).sum(0))
    return {"split_rhat_max": float(rhat.max()), "ess_min": float(ess.min()),
            "split_rhat_by_coordinate": dict(zip(keys, rhat.tolist(), strict=True)),
            "ess_by_coordinate": dict(zip(keys, ess.tolist(), strict=True))}


def sample(rows, hierarchical=True, *, seed=SEED, draws=DRAWS, warmup=WARMUP):
    """Fixed Gaussian prior coordinates, unit mass, randomized path length. Adapt only in warmup."""
    require(draws >= 20 and warmup >= 20, "Insufficient sampler length")
    target = Likelihood(rows, hierarchical)
    rng = np.random.default_rng(seed)
    z = rng.normal(size=(CHAINS, target.width))
    logp, grad = target.logp_grad(z)
    saved = np.empty((CHAINS, draws, target.width))
    step = .16
    accepted, divergent = np.zeros(CHAINS), 0
    for t in range(draws+warmup):
        momentum = rng.normal(size=z.shape)
        candidate, velocity = z.copy(), momentum+.5*step*grad
        leaps = ceil(rng.uniform(.9, 2.4)/step)
        for i in range(leaps):
            candidate += step*velocity
            prop, force = target.logp_grad(candidate)
            velocity += (.5 if i == leaps-1 else 1.)*step*force
        delta = (prop-logp) + .5*(momentum**2-velocity**2).sum(1)
        require(np.isfinite(delta).all(), "Nonfinite proposal energy")
        prob = np.exp(np.minimum(0., delta))
        keep = rng.random(CHAINS) < prob
        z[keep], logp[keep], grad[keep] = candidate[keep], prop[keep], force[keep]
        if t < warmup:
            step = float(np.clip(step*np.exp((prob.mean()-.87)*.65/(1.+t/20)**.6), .025, .45))
        else:
            accepted += keep
            divergent += int(np.count_nonzero(np.abs(delta) > 100))
            saved[:, t-warmup] = z
    diag = diagnostics(saved, names(hierarchical))
    diag.update(chains=CHAINS, warmup=warmup, draws_per_chain=draws, seed=seed,
                step_size=step, acceptance=(accepted/draws).tolist(), energy_errors_over_100=divergent,
                adequate=bool(divergent == 0 and diag["split_rhat_max"] <= 1.05 and diag["ess_min"] >= 100))
    return saved.reshape(-1, target.width), diag
