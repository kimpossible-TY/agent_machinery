"""Small dense systems (6 items, 9 features, 13 vertices), using the standard library."""
from __future__ import annotations

from math import copysign, exp, fsum, hypot, sqrt


def sigmoid(x):
    if x >= 0:
        return 1 / (1 + exp(-x))
    p = exp(x)
    return p / (1 + p)


def dot(x, y):
    return fsum(a*b for a, b in zip(x, y, strict=True))


def solve(a, b):
    """Partial pivoting. Caller removes the known additive null space first."""
    n = len(b)
    m = [list(row)+[rhs] for row, rhs in zip(a, b, strict=True)]
    for i in range(n):
        pivot = max(range(i, n), key=lambda k: abs(m[k][i]))
        m[i], m[pivot] = m[pivot], m[i]
        if abs(m[i][i]) < 1e-12:
            raise ValueError("Singular study information matrix")
        for j in range(i+1, n):
            factor = m[j][i]/m[i][i]
            for k in range(i, n+1):
                m[j][k] -= factor*m[i][k]
    x = [0.0]*n
    for i in reversed(range(n)):
        x[i] = (m[i][n]-dot(m[i][i+1:n], x[i+1:])) / m[i][i]
    return x


def spectrum(rows, names, *, include_null_space=False):
    """One-sided Jacobi SVD; avoid squaring the condition number in rank tests."""
    n = len(names)
    cols = [[r[j] for r in rows] for j in range(n)]
    directions = [[float(i == j) for i in range(n)] for j in range(n)]
    for sweep in range(100):
        changed = False
        for j in range(n):
            for i in range(j):
                x, y = cols[i], cols[j]
                xx, yy, xy = dot(x,x), dot(y,y), dot(x,y)
                if abs(xy) <= 1e-13 * sqrt(xx*yy) or min(xx,yy) < 1e-30:
                    continue
                tau = (yy-xx) / (2*xy)
                tangent = copysign(1/(abs(tau)+hypot(1,tau)), tau)
                c = 1/hypot(1, tangent)
                s = tangent*c
                for mat in (cols, directions):
                    x, y = mat[i], mat[j]
                    mat[i] = [c*a-s*b for a,b in zip(x,y)]
                    mat[j] = [s*a+c*b for a,b in zip(x,y)]
                changed = True
        if not changed:
            break
    else:
        raise ValueError("Study singular values did not converge")
    pairs = sorted(((sqrt(dot(c,c)), v) for c,v in zip(cols,directions)), reverse=True)
    values = [s for s, _ in pairs]
    floor = 1e-10 * max(1, values[0])
    rank = sum(s > floor for s in values)
    return {
        "rows": len(rows), "columns": n, "rank": rank, "tolerance": floor,
        "singular_values": values,
        "condition_number": values[0]/values[-1] if rank == n else None,
        "weakest_direction": dict(zip(names, pairs[-1][1])) if rank else None,
        "nullity": n-rank, "full_rank": rank == n,
        **({"null_space":[v for _,v in pairs[rank:]]} if include_null_space else {}),
        "local_binary_logit_information_eigenvalues_at_zero": [s*s/4 for s in values],
    }
