#!/usr/bin/env python3
"""Derive the stored sideways curves (SIDEWAYS in finals-accel) from a 'before' config. Offline design tool, not used at runtime.

    uv run --no-project --with scipy --with numpy python design-sideways.py --bin ~/.local/share/finals-mouse-accel/accel-proxy \
        --config ~/.local/state/finals-mouse-accel/config.before-<stamp>-sideways

Problem (at in-game sens 2): close-range tracking darts, slow mid/long-range tracking runs out of pad, flicks are
fine. In log-log terms L = ln(gain), u = ln(hand speed); the slope s = dL/du sets how much a hand-speed wobble moves the crosshair
speed: a 10% wobble changes it by (1 + s) x 10%. For each lift the curve is the solution of a linear program:
  - identical to before up to 3 cm/s (micro-aim) with zero slope there, and identical from 45 cm/s up (flicks);
  - at least lift x before from 5 to 13 cm/s, at most (lift + 0.08) x, never slower than before from 4 cm/s;
  - never hotter than before from 16 cm/s to 45 cm/s (close range);
  - one-hump slope: non-decreasing up to 16 cm/s, non-increasing from 30 cm/s; monotone gain;
  - bend (change of slope per ln-speed) at most 4 (the before curve bends up to 9.7 around 12.6 cm/s);
  - stage 1 minimises the largest slope from 10 to 50 cm/s, stage 2 the bend within 1% of that optimum.
Then point speeds are chosen greedily so the proxy's own spline (monotone cubic in ln-speed) reproduces the solution within 0.5%.
Result for the 10-18 before curve: the largest slope is about 1.47 for every lift (before: 2.04 at 15.7 cm/s), because the part from
16 cm/s up is pinned by 'never hotter' at 16 and the flick join at 45; the lift only changes the slow end.
"""
import argparse
import math
import subprocess

import numpy as np
from scipy.optimize import linprog

LIFTS = (1.0, 1.1, 1.2)
JOIN = 45.0


def before_gains(binary, config):
    speeds = [3.0 * 1.005 ** i for i in range(0, 700) if 3.0 * 1.005 ** i <= 90]
    out = subprocess.run([binary, '--config', config, '--directions-at', ','.join(f'{s:.5f}' for s in speeds)],
                         capture_output=True, text=True, check=True).stdout.split('\n')
    rows = [list(map(float, line.split())) for line in out if line]
    assert all(abs(r[1] - r[2]) < 1e-9 for r in rows), 'before curve is not left/right symmetric'
    return np.array([r[0] for r in rows]), np.array([r[1] for r in rows])


def solve(cv, cg, lift, du=0.01, kappa=4.0):
    gcur = lambda v: float(np.exp(np.interp(math.log(v), np.log(cv), np.log(cg))))  # noqa: E731
    u = np.arange(math.log(3), math.log(70) + 1e-9, du)
    v = np.exp(u)
    n, T, K = len(u), len(u), len(u) + 1
    A, b, Aeq, beq = [], [], [], []
    row = lambda: np.zeros(n + 2)  # noqa: E731
    r = row(); r[0] = 1; Aeq.append(r); beq.append(math.log(gcur(3)))
    r = row(); r[1] = 1; r[0] = -1; Aeq.append(r); beq.append(0.0)
    for i in range(n):
        lc = math.log(gcur(v[i]))
        if v[i] >= JOIN:
            r = row(); r[i] = 1; Aeq.append(r); beq.append(lc)
        if 4 <= v[i] <= 13:
            r = row(); r[i] = -1; A.append(r); b.append(-lc - math.log(lift if v[i] >= 5 else 1.0))
            r = row(); r[i] = 1; A.append(r); b.append(lc + math.log(lift + 0.08))
        if 16 <= v[i] < JOIN:
            r = row(); r[i] = 1; A.append(r); b.append(lc)
    for i in range(n - 1):
        r = row(); r[i] = 1; r[i + 1] = -1; A.append(r); b.append(0.0)
        if 10 <= v[i] < 50:
            r = row(); r[i + 1] = 1 / du; r[i] = -1 / du; r[T] = -1; A.append(r); b.append(0.0)
    for i in range(n - 2):
        curv = row(); curv[i + 2] = 1 / du ** 2; curv[i + 1] = -2 / du ** 2; curv[i] = 1 / du ** 2
        r = curv.copy(); r[K] = -1; A.append(r); b.append(0.0)
        r = -curv; r[K] = -1; A.append(r); b.append(0.0)
        if v[i + 1] <= 16:
            A.append(-curv); b.append(0.0)
        if v[i + 1] >= 30:
            A.append(curv.copy()); b.append(0.0)
    A, Aeq = np.array(A), np.array(Aeq)
    bounds = [(None, None)] * n + [(0, None), (0, kappa)]
    c = np.zeros(n + 2); c[T] = 1
    res = linprog(c, A_ub=A, b_ub=b, A_eq=Aeq, b_eq=beq, bounds=bounds, method='highs')
    if res.status != 0:
        raise SystemExit(f'lift {lift}: infeasible ({res.message})')
    bounds[T] = (0, res.x[T] * 1.01 + 1e-6)
    c = np.zeros(n + 2); c[K] = 1
    res2 = linprog(c, A_ub=A, b_ub=b, A_eq=Aeq, b_eq=beq, bounds=bounds, method='highs')
    res = res2 if res2.status == 0 else res
    return v, np.exp(res.x[:n])


def pchip(points, x):
    """The proxy's table spline: Fritsch-Carlson/Butland monotone cubic in ln-speed, flat ends."""
    xs, ys = [math.log(p) for p, _ in points], [g for _, g in points]
    k_n = len(points)
    h = [xs[k + 1] - xs[k] for k in range(k_n - 1)]
    d = [(ys[k + 1] - ys[k]) / h[k] for k in range(k_n - 1)]
    m = [0.0] * k_n
    for k in range(1, k_n - 1):
        if d[k - 1] * d[k] > 0:
            w1, w2 = 2 * h[k] + h[k - 1], h[k] + 2 * h[k - 1]
            m[k] = (w1 + w2) / (w1 / d[k - 1] + w2 / d[k])
    if x <= points[0][0]:
        return ys[0]
    if x >= points[-1][0]:
        return ys[-1]
    k = max(i for i in range(k_n - 1) if x >= points[i][0])
    t = (math.log(x) - xs[k]) / h[k]
    return ((2 * t ** 3 - 3 * t ** 2 + 1) * ys[k] + (t ** 3 - 2 * t ** 2 + t) * h[k] * m[k]
            + (-2 * t ** 3 + 3 * t ** 2) * ys[k + 1] + (t ** 3 - t ** 2) * h[k] * m[k + 1])


def fit_points(v, g, max_points=22, tol=0.005):
    """Greedy knot insertion: start at 3 and 70 cm/s, add the grid speed with the largest relative error."""
    target = lambda x: float(np.exp(np.interp(math.log(x), np.log(v), np.log(g))))  # noqa: E731
    grid = [float(x) for x in v[::4]]
    knots = [3.0, 70.0]
    while True:
        pts = [(k, round(target(k), 4)) for k in sorted(knots)]
        errs = [(abs(pchip(pts, x) / target(x) - 1), x) for x in grid]
        worst, at = max(errs)
        if worst < tol or len(knots) >= max_points:
            return pts, worst
        knots.append(round(at, 2))


def slopes(points, lo=10, hi=50):
    xs = [lo * 1.005 ** i for i in range(int(math.log(hi / lo) / math.log(1.005)))]
    return max((math.log(pchip(points, b)) - math.log(pchip(points, a))) / math.log(b / a) for a, b in zip(xs, xs[1:]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--bin', required=True)
    ap.add_argument('--config', required=True, help='the config the sideways curves are designed against (the before state)')
    args = ap.parse_args()
    cv, cg = before_gains(args.bin, args.config)
    gcur = lambda x: float(np.exp(np.interp(math.log(x), np.log(cv), np.log(cg))))  # noqa: E731
    print(f'before: largest slope 10-50 cm/s {slopes([(x, y) for x, y in zip(cv[::3], cg[::3])]):.2f}')
    print('SIDEWAYS = {')
    for lift in LIFTS:
        v, g = solve(cv, cg, lift)
        pts, err = fit_points(v, g)
        print(f'    # lift {lift}: {len(pts)} points, spline error {100 * err:.2f}%, largest slope 10-50 cm/s {slopes(pts):.2f}; '
              + ' '.join(f'{x}:{pchip(pts, x) / gcur(x):.2f}' for x in (4, 5, 6, 8, 10, 12, 14, 16, 20, 25, 30, 35, 40, 45)))
        print(f'    {lift}: [' + ', '.join(f'({x:g}, {y:.4f})' for x, y in pts) + '],')
    print('}')


if __name__ == '__main__':
    main()
