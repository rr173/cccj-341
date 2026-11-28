"""Exact planar geometry for triangulated map sheets.

All boundary decisions use :class:`fractions.Fraction`; there is no floating
point slack.  The module provides:

* triangulation validation (degenerate/flipped/overlapping pieces, seams);
* clipping a line segment to a triangle;
* covering a line segment by registered triangles, in order, without
  extrapolating through holes.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable, Sequence

Point = tuple[Fraction, Fraction]
Affine = tuple[Fraction, Fraction, Fraction, Fraction, Fraction, Fraction]


class GeometryError(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------
# Elementary exact predicates
# --------------------------------------------------------------------------


def sub(a: Point, b: Point) -> Point:
    return (a[0] - b[0], a[1] - b[1])


def orient(a: Point, b: Point, c: Point) -> Fraction:
    """Twice the signed area of triangle a, b, c."""
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def point_eq(a: Point, b: Point) -> bool:
    return a[0] == b[0] and a[1] == b[1]


def on_segment(p: Point, a: Point, b: Point) -> bool:
    if orient(a, b, p) != 0:
        return False
    return (
        min(a[0], b[0]) <= p[0] <= max(a[0], b[0])
        and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])
    )


def strictly_inside(p: Point, a: Point, b: Point, c: Point) -> bool:
    o1, o2, o3 = orient(a, b, p), orient(b, c, p), orient(c, a, p)
    return (o1 > 0 and o2 > 0 and o3 > 0) or (o1 < 0 and o2 < 0 and o3 < 0)


# --------------------------------------------------------------------------
# Triangle
# --------------------------------------------------------------------------


def _affine(
    local: tuple[Point, Point, Point], public: tuple[Point, Point, Point]
) -> Affine:
    (x1, y1), (x2, y2), (x3, y3) = local
    (u1, v1), (u2, v2), (u3, v3) = public
    det = (x1 - x3) * (y2 - y3) - (x2 - x3) * (y1 - y3)
    if det == 0:
        raise GeometryError("zero_source", "triangle has zero source area")
    a = ((u1 - u3) * (y2 - y3) - (u2 - u3) * (y1 - y3)) / det
    b = ((u2 - u3) * (x1 - x3) - (u1 - u3) * (x2 - x3)) / det
    c = u1 - a * x1 - b * y1
    d = ((v1 - v3) * (y2 - y3) - (v2 - v3) * (y1 - y3)) / det
    e = ((v2 - v3) * (x1 - x3) - (v1 - v3) * (x2 - x3)) / det
    f = v1 - d * x1 - e * y1
    return (a, b, c, d, e, f)


@dataclass(frozen=True)
class Triangle:
    seq: int
    local: tuple[Point, Point, Point]
    public: tuple[Point, Point, Point]
    affine: Affine

    def map_point(self, p: Point) -> Point:
        a, b, c, d, e, f = self.affine
        return (a * p[0] + b * p[1] + c, d * p[0] + e * p[1] + f)

    def det_sign(self) -> Fraction:
        a, b, _, d, e, _ = self.affine
        return a * e - b * d

    def contains_closed(self, p: Point) -> bool:
        a, b, c = self.local
        if on_segment(p, a, b) or on_segment(p, b, c) or on_segment(p, c, a):
            return True
        return strictly_inside(p, a, b, c)

    def contains_strict(self, p: Point) -> bool:
        return strictly_inside(p, *self.local)


def make_triangle(
    seq: int, local: Sequence[Point], public: Sequence[Point]
) -> Triangle:
    if len(local) != 3 or len(public) != 3:
        raise GeometryError("malformed_triangle", "each triangle needs exactly 3 vertices")
    loc = (local[0], local[1], local[2])
    pub = (public[0], public[1], public[2])
    if len({(p[0], p[1]) for p in loc}) != 3:
        raise GeometryError("zero_source", f"triangle {seq}: repeated local vertex")
    if orient(*loc) == 0:
        raise GeometryError("zero_source", f"triangle {seq}: source area is zero")
    if orient(*pub) == 0:
        raise GeometryError("zero_target", f"triangle {seq}: target area is zero")
    aff = _affine(loc, pub)
    if aff[0] * aff[4] - aff[1] * aff[3] < 0:
        raise GeometryError("orientation_flip", f"triangle {seq}: mapping reverses orientation")
    return Triangle(seq, loc, pub, aff)


# --------------------------------------------------------------------------
# Exact convex intersection (for overlap / contact checks)
# --------------------------------------------------------------------------


def _dedupe(poly: list[Point]) -> list[Point]:
    if not poly:
        return []
    out: list[Point] = []
    seen: set[Point] = set()
    for p in poly:
        if p not in seen:
            seen.add(p)
            out.append(p)
    if len(out) > 1 and out[0] == out[-1]:
        out.pop()
    return out


def _line_crossing(p: Point, q: Point, vp: Fraction, vc: Fraction) -> Point:
    if vp == 0:
        return p
    if vc == 0:
        return q
    t = vp / (vp - vc)
    return (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1]))


def _clip_halfplane(poly: list[Point], a: Point, b: Point) -> list[Point]:
    """Keep the closed side orient(a,b,p) >= 0 from a convex point list."""
    if not poly:
        return []
    out: list[Point] = []
    prev = poly[-1]
    vp = orient(a, b, prev)
    for cur in poly:
        vc = orient(a, b, cur)
        if vc >= 0:
            if vp < 0:
                out.append(_line_crossing(prev, cur, vp, vc))
            out.append(cur)
        elif vp >= 0:
            out.append(_line_crossing(prev, cur, vp, vc))
        prev, vp = cur, vc
    return _dedupe(out)


def convex_intersection(poly_a: Sequence[Point], tri_b: Sequence[Point]) -> list[Point]:
    """Vertices of the exact intersection of a convex polygon and a triangle."""
    b = list(tri_b)
    if orient(b[0], b[1], b[2]) < 0:
        b = [b[0], b[2], b[1]]
    poly = _dedupe(list(poly_a))
    for i in range(3):
        a, c = b[i], b[(i + 1) % 3]
        poly = _clip_halfplane(poly, a, c)
        if not poly:
            return []
    return _dedupe(poly)


def _area2(poly: Sequence[Point]) -> Fraction:
    if len(poly) < 3:
        return Fraction(0)
    total = Fraction(0)
    n = len(poly)
    for i in range(n):
        p, q = poly[i], poly[(i + 1) % n]
        total += p[0] * q[1] - q[0] * p[1]
    return abs(total)


def _distinct(poly: Sequence[Point]) -> list[Point]:
    out: list[Point] = []
    for p in poly:
        if not any(point_eq(p, q) for q in out):
            out.append(p)
    return out


def _extreme_pair(points: Sequence[Point]) -> tuple[Point, Point] | None:
    if len(points) < 2:
        return None
    best = None
    best_d = Fraction(-1)
    for i in range(len(points)):
        for j in range(i + 1, len(points)):
            d = (points[i][0] - points[j][0]) ** 2 + (points[i][1] - points[j][1]) ** 2
            if d > best_d:
                best_d = d
                best = (points[i], points[j])
    return best


def _edge_matches(tri_pts: Sequence[Point], a: Point, b: Point) -> bool:
    for i in range(3):
        p, q = tri_pts[i], tri_pts[(i + 1) % 3]
        if (point_eq(p, a) and point_eq(q, b)) or (point_eq(p, b) and point_eq(q, a)):
            return True
    return False


ContactKind = str  # "none" | "point" | "edge" | "overlap" | "invalid"


def classify_contact(a_pts: Sequence[Point], b_pts: Sequence[Point]) -> tuple[ContactKind, str]:
    """Classify the intersection of two closed triangles.

    ``overlap`` means interiors overlap.  ``edge`` means one whole edge is
    shared.  ``point`` means exactly one common vertex.  Anything else with
    contact (partial edge, vertex on edge interior) is ``invalid``.
    """
    poly = convex_intersection(a_pts, b_pts)
    if not poly:
        return "none", ""
    if _area2(poly) > 0:
        return "overlap", "interiors overlap"
    pts = _distinct(poly)
    if len(pts) <= 1:
        if (
            len(pts) == 1
            and any(point_eq(pts[0], v) for v in a_pts)
            and any(point_eq(pts[0], v) for v in b_pts)
        ):
            return "point", ""
        return "invalid", "contact is not a common vertex"
    pair = _extreme_pair(pts)
    assert pair is not None
    p, q = pair
    if _edge_matches(a_pts, p, q) and _edge_matches(b_pts, p, q):
        return "edge", ""
    return "invalid", "contact is not a whole edge of both pieces"


# --------------------------------------------------------------------------
# Triangulation validation
# --------------------------------------------------------------------------


def _bbox(pts: Sequence[Point]) -> tuple[Fraction, Fraction, Fraction, Fraction]:
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _candidate_pairs(tris: Sequence[Triangle]) -> set[tuple[int, int]]:
    """Pairs whose source or public bounding boxes touch, via an x-sweep.

    Only these pairs can interact.  For a long strip of triangles this is
    O(n) rather than O(n^2); a fully overlapping sheet still degenerates to
    O(n^2), which is inherent to the problem.  The sweep is a filter only.
    """
    pairs: set[tuple[int, int]] = set()
    for which in ("local", "public"):
        boxes = []
        for idx, t in enumerate(tris):
            pts = t.local if which == "local" else t.public
            x0, y0, x1, y1 = _bbox(pts)
            boxes.append((x0, x1, y0, y1, idx))
        boxes.sort(key=lambda b: (b[0], b[1], b[4]))
        active: list[tuple[Fraction, Fraction, Fraction, Fraction, int]] = []
        for x0, x1, y0, y1, idx in boxes:
            # Drop boxes whose x-range ends before this box starts.
            active = [b for b in active if b[1] >= x0]
            for b in active:
                if not (b[3] < y0 or y1 < b[2]):
                    a, c = (idx, b[4]) if idx < b[4] else (b[4], idx)
                    pairs.add((a, c))
            active.append((x0, x1, y0, y1, idx))
    return pairs


def validate_triangulation(triangles: Iterable[Triangle]) -> None:
    tris = list(triangles)
    seen_seq: set[int] = set()
    for t in tris:
        if t.seq in seen_seq:
            raise GeometryError("duplicate_triangle", f"duplicate triangle sequence {t.seq}")
        seen_seq.add(t.seq)
        if t.det_sign() <= 0:
            raise GeometryError("orientation_flip", f"triangle {t.seq}: orientation is not preserved")
        if orient(*t.public) == 0:
            raise GeometryError("zero_target", f"triangle {t.seq}: target area is zero")
        if orient(*t.local) == 0:
            raise GeometryError("zero_source", f"triangle {t.seq}: source area is zero")
    for i, j in sorted(_candidate_pairs(tris)):
        t1, t2 = tris[i], tris[j]
        # A common local vertex is the same physical point, so both pieces
        # must publish the same public coordinate for it.  This is checked
        # before overlap classification so the most specific cause wins.
        for p in t1.local:
            if any(point_eq(p, q) for q in t2.local):
                if not point_eq(t1.map_point(p), t2.map_point(p)):
                    raise GeometryError(
                        "vertex_disagreement",
                        f"triangles {t1.seq} and {t2.seq}: shared vertex {p} maps differently",
                    )
        kind, why = classify_contact(t1.local, t2.local)
        if kind == "overlap":
            raise GeometryError(
                "source_overlap",
                f"triangles {t1.seq} and {t2.seq}: source interiors overlap",
            )
        if kind == "invalid":
            raise GeometryError(
                "source_contact",
                f"triangles {t1.seq} and {t2.seq}: {why}",
            )
        kind_pub, why_pub = classify_contact(t1.public, t2.public)
        if kind_pub == "overlap":
            raise GeometryError(
                "target_overlap",
                f"triangles {t1.seq} and {t2.seq}: target interiors overlap",
            )
        # The contract forbids target *interior* overlap only.  Shared target
        # vertices and whole target edges are expressly allowed; boundary
        # contact (e.g. a published vertex touching another piece's edge) is
        # not an interior overlap and is accepted.


# --------------------------------------------------------------------------
# Segment clipping and per-sheet coverage
# --------------------------------------------------------------------------


def clip_segment_to_triangle(a: Point, b: Point, tri: Triangle) -> tuple[Fraction, Fraction] | None:
    """Fractions f0 <= f1 such that a + f*(b-a), f in [f0,f1], lies in tri."""
    if point_eq(a, b):
        return (Fraction(0), Fraction(1)) if tri.contains_closed(a) else None
    d = sub(b, a)
    loc = tri.local
    lo, hi = Fraction(0), Fraction(1)
    for i in range(3):
        e1, e2 = loc[i], loc[(i + 1) % 3]
        third = loc[(i + 2) % 3]
        ref = orient(e1, e2, third)
        s0 = orient(e1, e2, a)
        s1 = orient(e1, e2, b)
        if ref < 0:
            s0, s1 = -s0, -s1
        if s1 == s0:
            if s0 < 0:
                return None
            continue
        root = -s0 / (s1 - s0)
        if s1 > s0:
            if root > lo:
                lo = root
        else:
            if root < hi:
                hi = root
    if lo > hi:
        return None
    if lo == hi and not tri.contains_closed((a[0] + d[0] * lo, a[1] + d[1] * lo)):
        return None
    return (lo, hi)


@dataclass
class SheetGeometry:
    sheet_id: int
    version_id: int
    version_no: int
    triangles: tuple[Triangle, ...]

    def __post_init__(self) -> None:
        # ``Triangle.seq`` is its index into this tuple; MappingResult uses the
        # index as a stable handle and relies on this invariant.
        for index, tri in enumerate(self.triangles):
            if tri.seq != index:
                raise ValueError(
                    f"sheet triangle at position {index} has seq {tri.seq}; "
                    "triangles must be ordered with seq equal to position"
                )

    def locate(self, p: Point) -> Triangle | None:
        hit = None
        for t in self.triangles:
            if t.contains_strict(p):
                return t
            if hit is None and t.contains_closed(p):
                hit = t
        return hit


CoverRegion = tuple[Fraction, Fraction, Triangle | None]  # None marks a gap


def cover_segment(sheet: SheetGeometry, a: Point, b: Point) -> list[CoverRegion]:
    """Cover [a,b] by registered triangles, in order, leaving gaps as None.

    Parameters are fractions along a->b in [0, 1].  Touching seams are split
    exactly at the parameter where the line crosses them.
    """
    if point_eq(a, b):
        tri = sheet.locate(a)
        return [(Fraction(0), Fraction(1), tri)]
    intervals: list[tuple[Fraction, Fraction, Triangle]] = []
    for tri in sheet.triangles:
        clipped = clip_segment_to_triangle(a, b, tri)
        if clipped is not None and clipped[1] > clipped[0]:
            intervals.append((clipped[0], clipped[1], tri))
    cuts = {Fraction(0), Fraction(1)}
    for f0, f1, _ in intervals:
        cuts.add(f0)
        cuts.add(f1)
    cuts_sorted = sorted(cuts)
    regions: list[CoverRegion] = []
    for lo, hi in zip(cuts_sorted, cuts_sorted[1:]):
        mid = (lo + hi) / 2
        mid_point = (a[0] + (b[0] - a[0]) * mid, a[1] + (b[1] - a[1]) * mid)
        covering = [
            tri for f0, f1, tri in intervals if f0 <= lo and hi <= f1 and tri.contains_closed(mid_point)
        ]
        if covering:
            # If the line runs along a shared edge several pieces cover it;
            # their maps agree there, so choose the lowest sequence stably.
            tri = min(covering, key=lambda t: t.seq)
            regions.append((lo, hi, tri))
        else:
            regions.append((lo, hi, None))
    # Merge neighbours with the same triangle (or gap) across cut points.
    merged: list[CoverRegion] = []
    for lo, hi, tri in regions:
        if merged and merged[-1][1] == lo and merged[-1][2] is tri:
            merged[-1] = (merged[-1][0], hi, tri)
        else:
            merged.append((lo, hi, tri))
    return merged
