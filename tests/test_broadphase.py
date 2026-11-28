"""Differential tests: the sweep broad phase must never miss a conflict."""

import random
from fractions import Fraction as F

from app.geometry import (
    _candidate_pairs,
    classify_contact,
    make_triangle,
    orient,
)


def brute_pairs(tris):
    out = set()
    for i in range(len(tris)):
        for j in range(i + 1, len(tris)):
            t1, t2 = tris[i], tris[j]
            a, b = t1.local, t2.local
            local_touch = not (
                max(p[0] for p in a) < min(p[0] for p in b)
                or max(p[0] for p in b) < min(p[0] for p in a)
                or max(p[1] for p in a) < min(p[1] for p in b)
                or max(p[1] for p in b) < min(p[1] for p in a)
            )
            pa, pb = t1.public, t2.public
            public_touch = not (
                max(p[0] for p in pa) < min(p[0] for p in pb)
                or max(p[0] for p in pb) < min(p[0] for p in pa)
                or max(p[1] for p in pa) < min(p[1] for p in pb)
                or max(p[1] for p in pb) < min(p[1] for p in pa)
            )
            if local_touch or public_touch:
                out.add((i, j))
    return out


def _positive_triangle(rng, seq):
    """A CCW local triangle and a CCW public placement in an integer grid."""
    while True:
        pts = []
        while len(pts) < 3:
            p = (F(rng.randint(-6, 6)), F(rng.randint(-6, 6)))
            if p not in pts:
                pts.append(p)
        if orient(*pts) <= 0:
            pts = [pts[0], pts[2], pts[1]]
            if orient(*pts) <= 0:
                continue
        dx, dy = rng.randint(-3, 3), rng.randint(-3, 3)
        pub = [(x + dx, y + dy) for x, y in pts]
        if orient(*pub) > 0:
            return make_triangle(seq, pts, pub)


def test_sweep_matches_brute_force_random():
    rng = random.Random(1234)
    for _ in range(100):
        tris = [_positive_triangle(rng, k) for k in range(rng.randint(2, 12))]
        assert _candidate_pairs(tris) == brute_pairs(tris)


def test_sweep_covers_every_real_conflict():
    rng = random.Random(99)
    for trial in range(100):
        tris = []
        for k in range(rng.randint(2, 10)):
            base = [(F(0), F(0)), (F(3), F(0)), (F(0), F(3))]
            dx = F(rng.randint(-3, 3), 2)
            dy = F(rng.randint(-3, 3), 2)
            pts = [(x + dx, y + dy) for x, y in base]
            tris.append(make_triangle(len(tris), pts, pts))
        pairs = _candidate_pairs(tris)
        for i in range(len(tris)):
            for j in range(i + 1, len(tris)):
                kind, _ = classify_contact(tris[i].local, tris[j].local)
                if kind in ("overlap", "edge", "point", "invalid"):
                    assert (i, j) in pairs, (trial, i, j, kind)
