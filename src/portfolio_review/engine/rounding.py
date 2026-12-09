"""1D Largest-Remainder & 2D Min-Cost Max-Flow Controlled Integer Rounding.

Guarantees exact 0-unit drift across every summary hero tile, waterfall bar,
monthly/phase bar, per-symbol footer, and 2D (move x 7-bucket) daily ledger.
"""
from collections import deque
import math


def lrr_round(vals, target=None):
    """Largest-remainder integer rounding so rounded ints sum exactly to target."""
    if not vals:
        return []
    tgt = int(round(sum(vals))) if target is None else int(round(target))
    floors = [math.floor(v) for v in vals]
    rem = tgt - sum(floors)
    fracs = sorted(range(len(vals)), key=lambda i: (vals[i] - floors[i]), reverse=True)
    out = list(floors)
    if rem > 0:
        for i in fracs[:rem]:
            out[i] += 1
    elif rem < 0:
        for i in reversed(fracs[len(vals) + rem:]):
            out[i] -= 1
    return out


def round_exact_ints(vals_dict, target_int):
    """Dict wrapper around lrr_round preserving key order."""
    keys = list(vals_dict.keys())
    rounded = lrr_round([vals_dict[k] for k in keys], target=target_int)
    return dict(zip(keys, rounded))


def controlled_2d_round(matrix, row_targets, col_targets, zero_tol=1e-9):
    """Zero-preserving 2D controlled integer rounding via exact min-cost max-flow.

    Given float matrix M (R x C), integer row_targets (len R), and integer col_targets (len C)
    with sum(row_targets) == sum(col_targets), returns an integer matrix X (R x C) such that:
      - sum_c X[r][c] == row_targets[r] for every row r
      - sum_r X[r][c] == col_targets[c] for every col c
      - exact zeros (|M[r][c]| <= zero_tol) remain 0 whenever feasible
      - non-zero cells stay as close as possible to M[r][c].
    """
    R = len(matrix)
    C = len(matrix[0]) if R else 0
    if R == 0 or C == 0:
        return []
    assert sum(row_targets) == sum(col_targets), (
        f"2D rounding marginal mismatch: rows={sum(row_targets)} vs cols={sum(col_targets)}"
    )

    X = [
        [0 if abs(matrix[r][c]) <= zero_tol else math.floor(matrix[r][c]) for c in range(C)]
        for r in range(R)
    ]
    r_def = [int(row_targets[r]) - sum(X[r]) for r in range(R)]
    c_def = [int(col_targets[c]) - sum(X[r][c] for r in range(R)) for c in range(C)]

    if all(v == 0 for v in r_def) and all(v == 0 for v in c_def):
        return X

    SRC = 0
    ROW0 = 1
    COL0 = 1 + R
    SNK = 1 + R + C
    N = SNK + 1

    for r in range(R):
        while r_def[r] < 0:
            cands = [c for c in range(C) if abs(matrix[r][c]) > zero_tol] or list(range(C))
            bc = min(cands, key=lambda c: matrix[r][c] - X[r][c])
            X[r][bc] -= 1
            r_def[r] += 1
            c_def[bc] += 1
    for c in range(C):
        while c_def[c] < 0:
            cands = [r for r in range(R) if abs(matrix[r][c]) > zero_tol] or list(range(R))
            br = min(cands, key=lambda r: matrix[r][c] - X[r][c])
            X[br][c] -= 1
            r_def[br] += 1
            c_def[c] += 1

    for _ in range(R + C):
        neg_r = [r for r in range(R) if r_def[r] < 0]
        neg_c = [c for c in range(C) if c_def[c] < 0]
        if not neg_r and not neg_c:
            break
        for r in neg_r:
            bc = max(range(C), key=lambda c: (abs(matrix[r][c]) > zero_tol, c_def[c]))
            X[r][bc] -= 1
            r_def[r] += 1
            c_def[bc] += 1
        for c in neg_c:
            br = max(range(R), key=lambda r: (abs(matrix[r][c]) > zero_tol, r_def[r]))
            X[br][c] -= 1
            r_def[br] += 1
            c_def[c] += 1

    total_need = sum(r_def)
    assert total_need == sum(c_def) and all(v >= 0 for v in r_def) and all(v >= 0 for v in c_def)
    if total_need == 0:
        return X

    adj = [[] for _ in range(N)]

    def add_edge(u, v, cap, cost, rc=None):
        adj[u].append([v, len(adj[v]), cap, cost, rc])
        adj[v].append([u, len(adj[u]) - 1, 0, -cost, None])

    for r in range(R):
        if r_def[r] > 0:
            add_edge(SRC, ROW0 + r, r_def[r], 0)
    for c in range(C):
        if c_def[c] > 0:
            add_edge(COL0 + c, SNK, c_def[c], 0)

    for r in range(R):
        for c in range(C):
            val = matrix[r][c]
            if abs(val) > zero_tol:
                frac = val - X[r][c]
                cost1 = int(round((1.0 - frac) * 10000))
                add_edge(ROW0 + r, COL0 + c, 1, cost1, (r, c))
                add_edge(ROW0 + r, COL0 + c, 2, 1_000_000 + cost1, (r, c))
            else:
                add_edge(ROW0 + r, COL0 + c, 1, 100_000_000, (r, c))

    INF = 10**18
    pushed = 0
    while pushed < total_need:
        dist = [INF] * N
        in_q = [False] * N
        prev_u = [-1] * N
        prev_e = [-1] * N
        dist[SRC] = 0
        q = deque([SRC])
        in_q[SRC] = True
        while q:
            u = q.popleft()
            in_q[u] = False
            du = dist[u]
            for ei, e in enumerate(adj[u]):
                v, _, cap, cost, _ = e
                if cap > 0 and du + cost < dist[v]:
                    dist[v] = du + cost
                    prev_u[v] = u
                    prev_e[v] = ei
                    if not in_q[v]:
                        q.append(v)
                        in_q[v] = True
        if dist[SNK] == INF:
            raise RuntimeError("controlled_2d_round: infeasible flow")
        v = SNK
        while v != SRC:
            u = prev_u[v]
            ei = prev_e[v]
            e = adj[u][ei]
            e[2] -= 1
            adj[v][e[1]][2] += 1
            v = u
        pushed += 1

    for r in range(R):
        for e in adj[ROW0 + r]:
            if e[4] is not None:
                rr, cc = e[4]
                rev_cap = adj[e[0]][e[1]][2]
                if rev_cap > 0:
                    X[rr][cc] += rev_cap

    for r in range(R):
        assert sum(X[r]) == row_targets[r], f"2D round row {r} mismatch"
    for c in range(C):
        assert sum(X[r][c] for r in range(R)) == col_targets[c], f"2D round col {c} mismatch"
    return X
