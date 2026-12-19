"""All rankings see the current diff, static graph and *earlier* reviews only."""

from hashlib import blake2s
from itertools import product

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit


def rng_for(key, label):
    return np.random.default_rng(
        int.from_bytes(blake2s(f"{key}:{label}".encode(), digest_size=8).digest())
    )


def distances(a, changed):
    d = np.where(changed, 0.0, np.inf)
    for k in range(1, len(d)):
        fresh = np.isinf(d) & (a[d == k - 1] > 0).any(axis=0)
        if not fresh.any():
            break
        d[fresh] = k
    return d


def transition_matrix(a):
    deg = a.sum(axis=1)
    return (a + np.diag(deg == 0)) / np.where(deg > 0, deg, 1.0)[:, None]


def restart(p, seed, alpha):
    return np.linalg.solve(np.eye(len(seed)) - (1 - alpha) * p.T, alpha * seed)


def heat(p, seed, t):
    # Poisson mixture of walks, i.e. exp(t(P^T - I)) seed.
    term = np.exp(-t) * seed
    result = term.copy()
    for k in range(1, 100):
        term = (p.T @ term) * (t / k)
        result += term
        if k > t and term.sum() < 1e-14:
            break
    return result


def average(v, mask):
    return v / max(1e-14, v[mask].mean() if mask.any() else 1.0)


def pairwise(a, field, mandatory, cost, weight, penalty):
    """Sequential greedy marginal reward for a binary quadratic objective."""
    active = ~mandatory
    scores = np.zeros(len(a))
    scale = max(1.0, a.sum(axis=1).mean())
    gain = field.copy() + weight * a[:, mandatory].sum(axis=1) / scale
    for step in range(active.sum()):
        density = gain / cost**penalty
        i = np.where(active, density, -np.inf).argmax()
        active[i] = False
        gain += weight * a[i] / scale
        scores[i] = len(a) - step
    return scores


class Frame:
    def __init__(self, record, *, source=False, force_previous=False, shuffle=None):
        self.group = record["group"]
        self.key = f"{self.group}/{record['id']}"
        rows = record["files"]
        self.n = len(rows)
        self.a = a = np.zeros((self.n, self.n))
        for i, j, w in record["edges"]:
            a[i, j] = a[j, i] = w
        if shuffle is not None:
            perm = rng_for(self.key, shuffle).permutation(self.n)
            self.a = a = a[perm][:, perm]

        def col(k):
            return np.array([r[k] for r in rows], dtype=float)

        self.cost = col("cost") + (col("source") if source else 0)
        self.extra = record["delta_out"]
        self.delta = col("delta")
        self.changed = self.delta > 0
        self.must = self.changed | ((col("previous") > 0) & force_previous)
        self.free = ~self.must
        self.age, self.evidence = col("age"), col("evidence")
        self.recent, self.prior = col("recent"), col("prior")
        self.hot, self.cited = col("hot"), col("cited")
        self.prev = col("previous")
        directory = col("directory")
        self.local = np.isin(directory, directory[self.changed]).astype(float)
        self.kinds = np.array([r["kind"] for r in rows])
        self.code = (self.kinds == "code").astype(float)
        self.prod = np.select(
            [self.code > 0, self.kinds == "test"], [1.0, 0.45], default=0.25
        )
        self.dist = distances(a, self.changed)
        self.edge = a[:, self.changed].sum(axis=1)
        self.degree = a.sum(axis=1)
        self.p = transition_matrix(a)
        self.seed = self.changed.astype(float) / max(1, self.changed.sum())
        self.ppr = restart(self.p, self.seed, 0.35)
        self.heat = heat(self.p, self.seed, 2.0)
        self.size = col("cost") / 1000.0
        self.file = (1 + col("source")) / 1000.0
        self.field = self.prod * self.size**0.5
        assert np.all(self.cost > 0)

    def features(self, mode):
        x = [np.log(self.size), np.log(self.file), self.local]
        x.extend((self.kinds == k).astype(float) for k in ["code", "test", "docs"])
        if mode in ("history", "both"):
            x += [
                np.log1p(v)
                for v in [self.age, self.evidence, self.prior, self.hot, self.cited]
            ]
            x += [self.prev, self.recent]
        if mode in ("graph", "both"):
            x += [
                np.log1p(self.degree),
                np.log1p(self.edge),
                np.minimum(5.0, self.dist),
                np.log1p(1000 * self.ppr),
                np.log1p(1000 * self.heat),
            ]
        return np.stack(x, axis=1)

    def rules(self):
        one = np.ones(self.n)
        yield "random/order", one
        for label, v in {
            "small": -self.size,
            "large": self.size,
            "source": self.file,
            "directory": self.local,
            "code": self.code,
            "kind": self.prod,
            "recent": self.recent,
            "age": -self.age,
            "old": self.age,
            "hot": self.hot,
            "prior": self.prior,
            "cited": self.cited,
            "previous": self.prev,
            "evidence": -self.evidence,
        }.items():
            yield "simple/" + label, v
        yield "static/distance", -np.minimum(self.dist, 999)
        for k in (1, 2, 3):
            yield "static/hop" + str(k), (self.dist <= k).astype(float)
        walks = {}
        for name, seed in [
            ("uniform", self.seed),
            ("delta", self.delta / max(1, self.delta.sum())),
        ]:
            q = seed
            for k in range(1, 7):
                q = self.p.T @ q
                walks[f"rw{k}-{name}"] = q
            for alpha in (0.05, 0.15, 0.35, 0.6, 0.85):
                walks[f"ppr{alpha}-{name}"] = restart(self.p, seed, alpha)
            for t in (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0):
                walks[f"heat{t}-{name}"] = heat(self.p, seed, t)
        for penalty in (0.0, 0.5, 1.0):
            for label, v in {
                "degree": self.degree,
                "edge": self.edge,
                "count": (self.a[:, self.changed] > 0).sum(axis=1),
                "max": self.a[:, self.changed].max(axis=1, initial=0.0),
            }.items():
                yield f"static/{label}-c{penalty}", v / self.cost**penalty
            for name, u in walks.items():
                yield f"walk/{name}-c{penalty}", u / self.cost**penalty
        for power in (-1.0, -0.5, 0.0, 0.5):
            for label, v in {
                "prod": self.prod,
                "flat": one,
                "directory": 1 + self.local,
                "age": 1 / (1 + self.age),
                "avoid": 1 / (1 + self.evidence),
                "prior": 1 + self.prior,
                "hot": 0.25 + self.hot,
                "cited": 0.25 + self.cited,
                "recent": 0.125 + self.recent,
                "prev": 0.25 + self.prev,
            }.items():
                yield f"field/{label}-s{power}", v * self.size**power
        for gname, v in [
            ("none", one),
            ("edge", self.edge),
            ("ppr", self.ppr),
            ("heat", self.heat),
        ]:
            z = average(v, self.free)
            for hname, h in [
                ("none", one),
                ("hot", self.hot),
                ("cited", self.cited),
                ("recent", self.recent),
                ("avoid", 1 / (1 + self.evidence)),
            ]:
                h = average(h, self.free)
                for power in (-0.5, 0.0):
                    yield (
                        f"mix/{gname}-{hname}-s{power}",
                        self.prod * self.size**power * (1 + z + h),
                    )
        for penalty, weight in product((0.5, 1.0), (0.25, 1.0, 4.0)):
            for label, field in [
                ("prod", self.field),
                ("history", self.field * (1 + self.cited)),
                ("avoid", self.field / (1 + self.evidence) ** 0.5),
            ]:
                yield (
                    f"pair/{label}-w{weight}-c{penalty}",
                    pairwise(self.a, field, self.must, self.cost, weight, penalty),
                )


def fit(train, mode, ridge):
    """Regularized Bernoulli model: whether a residual file has >=1 anchor."""
    x = np.vstack([f.features(mode)[f.free] for f, _ in train])
    y = np.hstack([y[f.free] > 0 for f, y in train]).astype(float)
    mean, sd = x.mean(axis=0), np.maximum(1e-6, x.std(axis=0))
    x = np.column_stack((np.ones(len(x)), (x - mean) / sd))

    def obj(beta):
        logit = x @ beta
        reg = ridge * beta
        reg[0] = 0.0
        return (np.logaddexp(0, logit) - y * logit).sum() + 0.5 * beta @ reg, x.T @ (
            expit(logit) - y
        ) + reg

    res = minimize(
        obj,
        np.zeros(x.shape[1]),
        jac=True,
        method="L-BFGS-B",
        options={"ftol": 1e-11, "maxiter": 500},
    )
    assert res.success, res.message
    return lambda f: expit(res.x[0] + ((f.features(mode) - mean) / sd) @ res.x[1:])


def learned(train, test):
    for mode, ridge in product(
        ("base", "history", "graph", "both"), (1.0, 10.0, 100.0)
    ):
        predict = fit(train, mode, ridge)
        for f in test:
            v = predict(f)
            for penalty in (0.0, 0.5, 1.0):
                yield f, f"learn/{mode}-r{ridge}-c{penalty}", v / f.cost**penalty
