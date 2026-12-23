#!/usr/bin/env python3
"""Differential impedance of an outer-layer pair, using the stackup in a .kicad_pcb.

Impedance of a given geometry:
    diffpair_impedance.py board.kicad_pcb --width 0.15 --gap 0.2
Width for a target impedance (give --width instead of --gap to solve the gap):
    diffpair_impedance.py board.kicad_pcb --target 100 --gap 0.2
Add --pour 0.15 when ground copper runs alongside the pair at that distance.

Solves the 2D electrostatic field, including copper thickness, solder mask and
coplanar pour. Assumes a solid plane on the next copper layer and rectangular
traces. The board file is only read. Dimensions are in mm. Needs numpy and scipy.
"""
import argparse
import re

import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as sla

E0, C0 = 8.8541878128e-12, 299792458.0


def graded(breaks, hmin, hmax, ratio=1.25):
    """Mesh hitting every breakpoint, fine next to each one, coarse between."""
    out = [breaks[0]]
    for a, b in zip(breaks[:-1], breaks[1:]):
        L = b - a
        left, right, hl = [0.0], [0.0], hmin
        while left[-1] + right[-1] < L:
            left.append(left[-1] + hl)
            right.append(right[-1] + hl)
            hl = min(hl * ratio, hmax)
        pts = np.concatenate([left, 2 * left[-1] - np.array(right[::-1])[1:]])
        pts = pts * (L / pts[-1])
        out.extend((a + pts[1:]).tolist())
        out[-1] = b
    return np.array(out)


def cap(w, s, h, t, er, mask=0.0, er_mask=1.0, pour=None, odd=True, hmin=0.002):
    """Capacitance per metre of one trace, in F/m."""
    x0, x1 = s / 2, s / 2 + w
    far = x1 + max(12 * h, 2.0)
    top = h + t + max(12 * h, 2.0)
    xb = [0, x0, x1]
    if pour is not None:
        xb.append(x1 + pour)
    m = mask
    if m:
        xb += [x1 + m]
        if x0 - m > 0:
            xb.append(x0 - m)
        if pour is not None and x1 + pour - m > x1 + m:
            xb.append(x1 + pour - m)
    xb.append(far)
    yb = [0, h, h + t] + ([h + m, h + t + m] if m else []) + [top]
    clean = lambda v: [p for i, p in enumerate(sorted(v)) if i == 0 or p - sorted(v)[i - 1] > 1e-6]
    x, y = graded(clean(xb), hmin, 0.08), graded(clean(yb), hmin, 0.08)
    nx, ny = len(x), len(y)
    xc, yc = (x[:-1] + x[1:]) / 2, (y[:-1] + y[1:]) / 2
    X, Y = np.meshgrid(xc, yc, indexing="ij")
    eps = np.ones_like(X)
    eps[Y < h] = er
    if m:
        near = (X > x0 - m) & (X < x1 + m) & (Y < h + t + m)
        flat = Y < h + m
        cover = near | flat
        if pour is not None:
            cover |= (X > x1 + pour - m) & (Y < h + t + m)
        eps[(Y > h) & cover] = er_mask
    dx, dy = np.diff(x), np.diff(y)
    idx = np.arange(nx * ny).reshape(nx, ny)

    V = np.full((nx, ny), np.nan)
    V[:, 0] = 0
    V[:, -1] = 0
    V[-1, :] = 0
    if odd:
        V[0, :] = 0
    XX, YY = np.meshgrid(x, y, indexing="ij")
    tol = 1e-7
    iny = (YY >= h - tol) & (YY <= h + t + tol)
    if pour is not None:
        V[(XX >= x1 + pour - tol) & iny] = 0
    trace = (XX >= x0 - tol) & (XX <= x1 + tol) & iny
    V[trace] = 1

    ex = np.zeros((nx - 1, ny))
    ex[:, :-1] += eps * dy / 2
    ex[:, 1:] += eps * dy / 2
    ex /= dx[:, None]
    ey = np.zeros((nx, ny - 1))
    ey[:-1, :] += eps * dx[:, None] / 2
    ey[1:, :] += eps * dx[:, None] / 2
    ey /= dy[None, :]
    a = np.concatenate([idx[:-1].ravel(), idx[:, :-1].ravel()])
    b = np.concatenate([idx[1:].ravel(), idx[:, 1:].ravel()])
    g = np.concatenate([ex.ravel(), ey.ravel()])
    N = nx * ny
    G = sp.coo_matrix((np.concatenate([g, g, -g, -g]),
                       (np.concatenate([a, b, a, b]), np.concatenate([a, b, b, a]))),
                      shape=(N, N)).tocsr()
    v = V.ravel()
    free = np.isnan(v)
    u = np.where(free, 0, v)
    u[free] = sla.spsolve(G[free][:, free].tocsc(), -(G[free][:, ~free] @ v[~free]))
    return E0 * float(u @ (G @ u))


def z(w, s, h, t, er, mask=0.0, er_mask=1.0, pour=None, odd=True, hmin=0.002):
    c = cap(w, s, h, t, er, mask, er_mask, pour, odd, hmin)
    ca = cap(w, s, h, t, 1.0, 0.0, 1.0, pour, odd, hmin)
    z0 = 1 / (C0 * np.sqrt(c * ca))
    return 2 * z0 if odd else z0


def read_stackup(path, layer):
    """Return h, t, er, mask, er_mask for F.Cu or B.Cu."""
    text = open(path, encoding="utf-8").read()
    start = text.find("(stackup")
    if start < 0:
        raise SystemExit("No stackup in this board: set it in Board Setup > Physical Stackup.")
    depth = 0
    for end in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[end], 0)
        if depth == 0:
            break
    layers = []
    for part in re.split(r'\(layer "', text[start:end])[1:]:
        nums = lambda key: [float(v) for v in re.findall(r"\(%s ([\d.]+)" % key, part)]
        layers.append((part.split('"')[0], nums("thickness"), nums("epsilon_r")))
    if layer == "B.Cu":
        layers.reverse()
    names = [n for n, _, _ in layers]
    i = names.index(layer)
    j = next(k for k in range(i + 1, len(layers)) if names[k].endswith(".Cu"))
    sub = [(d, e) for _, th, er in layers[i + 1:j] for d, e in zip(th, er)]
    if not sub or not layers[i][1]:
        raise SystemExit("Stackup is missing a thickness or epsilon_r value.")
    h = sum(d for d, _ in sub)
    er = h / sum(d / e for d, e in sub)
    mask = next((l for l in layers if l[0] == layer[0] + ".Mask"), None)
    m = mask[1][0] if mask and mask[1] else 0.0
    er_mask = mask[2][0] if mask and mask[2] else 3.5
    return dict(h=h, t=layers[i][1][0], er=er, mask=m, er_mask=er_mask), names[j]


def bisect(f, target, lo, hi, rising):
    if not min(f(lo), f(hi)) <= target <= max(f(lo), f(hi)):
        raise SystemExit(f"{target:g} ohm is not reachable between {lo} and {hi} mm.")
    for _ in range(14):
        mid = (lo + hi) / 2
        if (f(mid) < target) == rising:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("board")
    p.add_argument("--layer", choices=["F.Cu", "B.Cu"], default="F.Cu")
    p.add_argument("--width", type=float)
    p.add_argument("--gap", type=float)
    p.add_argument("--target", type=float, help="differential impedance in ohm")
    p.add_argument("--pour", type=float, help="distance to ground copper on both sides")
    a = p.parse_args()
    if any(v is not None and v <= 0 for v in (a.width, a.gap, a.target, a.pour)):
        p.error("dimensions and target must be positive")
    if a.target is None and None in (a.width, a.gap):
        p.error("give --width and --gap, or --target with one of them")
    if a.target is not None and (a.width is None) == (a.gap is None):
        p.error("with --target give exactly one of --width or --gap")
    k, ref = read_stackup(a.board, a.layer)
    w, g = a.width, a.gap
    if w is None:
        w = bisect(lambda v: z(v, g, pour=a.pour, **k), a.target, 0.05, 1.0, rising=False)
    if g is None:
        g = bisect(lambda v: z(w, v, pour=a.pour, **k), a.target, 0.05, 1.0, rising=True)
    print(f"{a.layer} over {ref}: h={k['h']:.3f} er={k['er']:.2f} copper={k['t']:.3f} "
          f"mask={k['mask']:.3f} (er {k['er_mask']:.1f}), pour={a.pour or 'none'}")
    print(f"width {w:.3f} mm, gap {g:.3f} mm -> Zdiff {z(w, g, pour=a.pour, **k):.1f} ohm")


if __name__ == "__main__":
    main()
