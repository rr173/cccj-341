"""Annotation mapping and evidence comparison.

A registration annotation is a polyline in the sheet's local integer grid with
a strictly increasing original-line parameter per vertex.  Mapping to the
public plane splits every local segment wherever it crosses a triangle seam,
and reports every part of the line that falls outside the registered
triangulation (a hole or the exterior) as unmapped.  A gap is never bridged by
a straight line between mapped endpoints.

Evidence comparison follows the archivist-supplied intervals:

    t_A(s) = a0 + s*(a1-a0)
    t_B(s) = b0 + s*(b1-b0)      (forward)
    t_B(s) = b1 - s*(b1-b0)      (reversed evidence direction)

Both public paths are piecewise affine in ``s``.  Their difference is
piecewise affine, so the maximum Euclidean deviation over any piece occurs at
the piece endpoints.  Evaluating all breakpoints therefore gives the exact
maximum.  Deviations, tolerances and coverage are compared with Fractions.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Sequence

from .exact import exact_sqrt_decimal, exact_str
from .geometry import Point, SheetGeometry, cover_segment

ZERO = Fraction(0)
ONE = Fraction(1)


class PathError(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------
# Parameter helpers
# --------------------------------------------------------------------------


def validate_params(params: Sequence[Fraction], n_vertices: int) -> None:
    if n_vertices < 2:
        raise PathError("too_few_vertices", "an annotation needs at least two vertices")
    if len(params) != n_vertices:
        raise PathError("params_length", "one parameter is required per vertex")
    if params[0] != 0 or params[-1] != 1:
        raise PathError("params_endpoints", "the first parameter must be 0 and the last 1")
    for a, b in zip(params, params[1:]):
        if not a <= 1 or b < 0:
            raise PathError("params_range", "vertex parameters must lie in [0, 1]")
        if not b > a:
            raise PathError("params_order", "vertex parameters must be strictly increasing")


def validate_vertices(vertices: Sequence[Point], params: Sequence[Fraction]) -> None:
    if len(vertices) < 2:
        raise PathError("too_few_vertices", "an annotation needs at least two vertices")
    validate_params(params, len(vertices))
    for i in range(len(vertices) - 1):
        if vertices[i] == vertices[i + 1]:
            raise PathError(
                "zero_length_segment",
                f"vertices {i} and {i + 1} are identical",
            )


def interpolate(vertices: Sequence[Point], params: Sequence[Fraction], t: Fraction) -> Point:
    """Local point at original-line parameter t, linear within each segment."""
    if t < params[0] or t > params[-1]:
        raise PathError("param_outside", "line parameter is outside [0, 1]")
    for i in range(len(vertices) - 1):
        t0, t1 = params[i], params[i + 1]
        if t0 <= t <= t1:
            f = ZERO if t1 == t0 else (t - t0) / (t1 - t0)
            return _point_at(vertices[i], vertices[i + 1], f)
    raise PathError("param_outside", "line parameter is outside [0, 1]")


def _point_at(p0: Point, p1: Point, f: Fraction) -> Point:
    return (p0[0] + (p1[0] - p0[0]) * f, p0[1] + (p1[1] - p0[1]) * f)


def _dist2(a: Point, b: Point) -> Fraction:
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    return dx * dx + dy * dy


def _pt(p: Point | None) -> list[str] | None:
    return None if p is None else [exact_str(p[0]), exact_str(p[1])]


def _dist_report(d2: Fraction, tol2: Fraction) -> dict:
    return {
        "distance_squared": exact_str(d2),
        "distance": exact_sqrt_decimal(d2),
        "within_tolerance": d2 <= tol2,
    }


# --------------------------------------------------------------------------
# Mapping a polyline
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class MapPiece:
    source_segment: int
    t0: Fraction
    t1: Fraction
    local_start: Point
    local_end: Point
    triangle_index: int
    public_start: Point
    public_end: Point


@dataclass(frozen=True)
class MapGap:
    source_segment: int
    t0: Fraction
    t1: Fraction
    local_start: Point
    local_end: Point


@dataclass
class MappingResult:
    sheet: SheetGeometry
    vertices: tuple[Point, ...]
    params: tuple[Fraction, ...]
    pieces: tuple[MapPiece, ...]
    gaps: tuple[MapGap, ...]

    @property
    def fully_mapped(self) -> bool:
        return not self.gaps

    def position(self, t: Fraction) -> Point | None:
        """Public point at original-line parameter t, or None when unmapped."""
        for piece in self.pieces:
            if piece.t0 <= t <= piece.t1:
                span = piece.t1 - piece.t0
                f = ZERO if span == 0 else (t - piece.t0) / span
                return _point_at(piece.public_start, piece.public_end, f)
        if ZERO <= t <= ONE and self.params[0] <= t <= self.params[-1]:
            local = interpolate(self.vertices, self.params, t)
            tri = self.sheet.locate(local)
            if tri is not None:
                return tri.map_point(local)
        return None

    def boundaries(self) -> set[Fraction]:
        out = {ZERO, ONE}
        for piece in self.pieces:
            out.add(piece.t0)
            out.add(piece.t1)
        for gap in self.gaps:
            out.add(gap.t0)
            out.add(gap.t1)
        return out

    def _segments(self) -> list[dict]:
        rows: list[dict] = []
        for piece in self.pieces:
            tri = self.sheet.triangles[piece.triangle_index]
            rows.append({
                "source_segment": piece.source_segment,
                "t0": exact_str(piece.t0),
                "t1": exact_str(piece.t1),
                "local_start": _pt(piece.local_start),
                "local_end": _pt(piece.local_end),
                "mapped": True,
                "triangle_index": tri.seq,
                "public_start": _pt(piece.public_start),
                "public_end": _pt(piece.public_end),
            })
        for gap in self.gaps:
            rows.append({
                "source_segment": gap.source_segment,
                "t0": exact_str(gap.t0),
                "t1": exact_str(gap.t1),
                "local_start": _pt(gap.local_start),
                "local_end": _pt(gap.local_end),
                "mapped": False,
                "triangle_index": None,
                "public_start": None,
                "public_end": None,
            })
        rows.sort(key=lambda s: (Fraction(s["t0"]), Fraction(s["t1"]), 0 if s["mapped"] else 1))
        return rows

    def to_json(self) -> dict:
        rows = self._segments()
        mapped = [s for s in rows if s["mapped"]]
        unmapped = [s for s in rows if not s["mapped"]]
        # A seam split is two mapped pieces that meet at a shared parameter and
        # belong to the same source segment.  A gap between mapped pieces is a
        # hole boundary, not a seam, and is counted separately below.
        splits = 0
        hole_gaps = 0
        for seg in range(len(self.vertices) - 1):
            rows_seg = [r for r in mapped if r["source_segment"] == seg]
            for a, b in zip(rows_seg, rows_seg[1:]):
                if a["t1"] == b["t0"]:
                    splits += 1
                else:
                    hole_gaps += 1
        return {
            "vertices": [_pt(v) for v in self.vertices],
            "params": [exact_str(p) for p in self.params],
            "segments": rows,
            "mapped_segments": mapped,
            "unmapped_segments": unmapped,
            "fully_mapped": not unmapped,
            "seam_splits": splits,
            "internal_hole_gaps": hole_gaps,
        }


def map_polyline(
    sheet: SheetGeometry,
    vertices: Sequence[Point],
    params: Sequence[Fraction],
) -> MappingResult:
    validate_vertices(vertices, params)
    pieces: list[MapPiece] = []
    gaps: list[MapGap] = []
    for i in range(len(vertices) - 1):
        a, b = vertices[i], vertices[i + 1]
        pa, pb = params[i], params[i + 1]
        for f0, f1, tri in cover_segment(sheet, a, b):
            t0 = pa + (pb - pa) * f0
            t1 = pa + (pb - pa) * f1
            l0 = _point_at(a, b, f0)
            l1 = _point_at(a, b, f1)
            if tri is None:
                gaps.append(MapGap(i, t0, t1, l0, l1))
            else:
                pieces.append(MapPiece(
                    i, t0, t1, l0, l1, tri.seq,
                    tri.map_point(l0), tri.map_point(l1),
                ))
    pieces.sort(key=lambda p: (p.t0, p.t1, p.triangle_index))
    gaps.sort(key=lambda g: (g.t0, g.t1, g.source_segment))
    return MappingResult(sheet, tuple(vertices), tuple(params), tuple(pieces), tuple(gaps))


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------


def _t_for_s(s: Fraction, lo: Fraction, hi: Fraction, reverse: bool) -> Fraction:
    length = hi - lo
    return hi - length * s if reverse else lo + length * s


def _s_for_t(t: Fraction, lo: Fraction, hi: Fraction, reverse: bool) -> Fraction:
    length = hi - lo
    return (hi - t) / length if reverse else (t - lo) / length


def _pair_endpoints(
    a0: Point | None,
    a1: Point | None,
    b0: Point | None,
    b1: Point | None,
    reverse_b: bool,
    tol2: Fraction,
) -> tuple[list[dict], bool, bool]:
    """Compare the two compared-interval endpoints under a direction pairing.

    Returns (pairs, all_mapped, all_within_tolerance).  With a reverse pairing
    A's interval start corresponds to B's interval end and vice versa.
    """
    if reverse_b:
        targets = [
            ("interval_start", "a", a0, "interval_end", "b", b1),
            ("interval_end", "a", a1, "interval_start", "b", b0),
        ]
    else:
        targets = [
            ("interval_start", "a", a0, "interval_start", "b", b0),
            ("interval_end", "a", a1, "interval_end", "b", b1),
        ]
    pairs: list[dict] = []
    for label_a, side_a, pa, label_b, side_b, pb in targets:
        entry: dict[str, Any] = {
            f"{side_a}_endpoint": label_a,
            f"{side_b}_endpoint": label_b,
            "a_point": _pt(pa),
            "b_point": _pt(pb),
            "mapped": pa is not None and pb is not None,
        }
        if pa is not None and pb is not None:
            entry.update(_dist_report(_dist2(pa, pb), tol2))
        pairs.append(entry)
    mapped = all(entry["mapped"] for entry in pairs)
    ok = mapped and all(entry["within_tolerance"] for entry in pairs)
    return pairs, mapped, ok


def compare_paths(
    path_a: MappingResult,
    path_b: MappingResult,
    interval_a: tuple[Fraction, Fraction],
    interval_b: tuple[Fraction, Fraction],
    tolerance: Fraction,
    reverse_b: bool,
) -> dict:
    if tolerance < 0:
        raise PathError("bad_tolerance", "tolerance must be non-negative")
    tol2 = tolerance * tolerance
    a0, a1 = interval_a
    b0, b1 = interval_b
    if not (ZERO <= a0 < a1 <= ONE) or not (ZERO <= b0 < b1 <= ONE):
        raise PathError("bad_interval", "comparison intervals must satisfy 0 <= start < end <= 1")

    # Endpoint comparison applies to the archivist-specified comparison
    # intervals, not to the outer evidence vertices.  The respondent's
    # requirement is that evidence *endpoints* are compared (by segment
    # direction, flippable) and that the respective intervals correspond
    # proportionally; when the interval is [0,1] these are the evidence ends.
    a_int_start = path_a.position(a0)
    a_int_end = path_a.position(a1)
    b_int_start = path_b.position(b0)
    b_int_end = path_b.position(b1)
    endpoint_pairs, endpoints_mapped, endpoints_ok = _pair_endpoints(
        a_int_start, a_int_end, b_int_start, b_int_end, reverse_b, tol2
    )
    # Whole-evidence endpoints (always 0 and 1) for informational reporting.
    a_start, a_end = path_a.position(ZERO), path_a.position(ONE)
    b_start, b_end = path_b.position(ZERO), path_b.position(ONE)

    cuts: set[Fraction] = {ZERO, ONE}
    for t in path_a.boundaries():
        s = _s_for_t(t, a0, a1, False)
        if ZERO <= s <= ONE:
            cuts.add(s)
    for t in path_b.boundaries():
        s = _s_for_t(t, b0, b1, reverse_b)
        if ZERO <= s <= ONE:
            cuts.add(s)
    cuts_sorted = sorted(cuts)

    positions: list[tuple[Fraction, Point | None, Point | None]] = []
    for s in cuts_sorted:
        pa = path_a.position(_t_for_s(s, a0, a1, False))
        pb = path_b.position(_t_for_s(s, b0, b1, reverse_b))
        positions.append((s, pa, pb))

    uncovered_ranges: list[dict] = []
    interval_covered = True
    for s0, s1 in zip(cuts_sorted, cuts_sorted[1:]):
        s_mid = (s0 + s1) / 2
        pa = path_a.position(_t_for_s(s_mid, a0, a1, False))
        pb = path_b.position(_t_for_s(s_mid, b0, b1, reverse_b))
        if pa is None or pb is None:
            interval_covered = False
            uncovered_ranges.append({
                "s0": exact_str(s0),
                "s1": exact_str(s1),
                "a_t0": exact_str(_t_for_s(s0, a0, a1, False)),
                "a_t1": exact_str(_t_for_s(s1, a0, a1, False)),
                "b_t0": exact_str(_t_for_s(s0, b0, b1, reverse_b)),
                "b_t1": exact_str(_t_for_s(s1, b0, b1, reverse_b)),
                "a_mapped": pa is not None,
                "b_mapped": pb is not None,
            })

    uncovered_points = [
        {
            "s": exact_str(s),
            "a_t": exact_str(_t_for_s(s, a0, a1, False)),
            "b_t": exact_str(_t_for_s(s, b0, b1, reverse_b)),
            "a_mapped": pa is not None,
            "b_mapped": pb is not None,
        }
        for s, pa, pb in positions
        if pa is None or pb is None
    ]
    if uncovered_points:
        interval_covered = False

    max_d2: Fraction | None = None
    max_at: Fraction | None = None
    max_pair: tuple[Point, Point] | None = None
    for s, pa, pb in positions:
        if pa is None or pb is None:
            continue
        d2 = _dist2(pa, pb)
        if max_d2 is None or d2 > max_d2:
            max_d2, max_at, max_pair = d2, s, (pa, pb)

    within_tolerance = max_d2 is not None and max_d2 <= tol2 and interval_covered
    reasons: list[str] = []
    if not endpoints_mapped:
        reasons.append("interval_endpoint_unmapped")
    elif not endpoints_ok:
        reasons.append("interval_endpoints_mismatch")
    if not interval_covered:
        reasons.append("interval_uncovered")
    if max_d2 is not None and max_d2 > tol2:
        reasons.append("max_deviation_exceeds_tolerance")

    boundaries = []
    for s in (ZERO, ONE):
        pa = path_a.position(_t_for_s(s, a0, a1, False))
        pb = path_b.position(_t_for_s(s, b0, b1, reverse_b))
        entry = {
            "s": exact_str(s),
            "a_t": exact_str(_t_for_s(s, a0, a1, False)),
            "b_t": exact_str(_t_for_s(s, b0, b1, reverse_b)),
            "a_point": _pt(pa),
            "b_point": _pt(pb),
            "mapped": pa is not None and pb is not None,
        }
        if pa is not None and pb is not None:
            entry.update(_dist_report(_dist2(pa, pb), tol2))
        boundaries.append(entry)

    agreed = (
        endpoints_ok
        and interval_covered
        and max_d2 is not None
        and max_d2 <= tol2
    )
    return {
        "agreed": agreed,
        "reasons": reasons,
        "orientation": "reverse" if reverse_b else "forward",
        "tolerance": exact_str(tolerance),
        "tolerance_squared": exact_str(tol2),
        "endpoint_comparison": {
            "applies_to": "comparison_intervals",
            "pairs": endpoint_pairs,
            "all_mapped": endpoints_mapped,
            "within_tolerance": endpoints_ok,
        },
        "evidence_outer_endpoints": {
            "a_start": _pt(a_start),
            "a_end": _pt(a_end),
            "b_start": _pt(b_start),
            "b_end": _pt(b_end),
            "informational": True,
            "a_start_to_b_start_squared": (
                exact_str(_dist2(a_start, b_start)) if a_start is not None and b_start is not None else None
            ),
            "a_end_to_b_end_squared": (
                exact_str(_dist2(a_end, b_end)) if a_end is not None and b_end is not None else None
            ),
            "a_start_to_b_end_squared": (
                exact_str(_dist2(a_start, b_end)) if a_start is not None and b_end is not None else None
            ),
            "a_end_to_b_start_squared": (
                exact_str(_dist2(a_end, b_start)) if a_end is not None and b_start is not None else None
            ),
        },
        "interval": {
            "a": [exact_str(a0), exact_str(a1)],
            "b": [exact_str(b0), exact_str(b1)],
            "direction": "reverse" if reverse_b else "forward",
            "proportional": True,
            "covered": interval_covered,
            "uncovered_ranges": uncovered_ranges,
            "uncovered_points": uncovered_points,
            "boundaries": boundaries,
            "max_deviation_squared": exact_str(max_d2) if max_d2 is not None else None,
            "max_deviation": exact_sqrt_decimal(max_d2) if max_d2 is not None else None,
            "max_at_s": exact_str(max_at) if max_at is not None else None,
            "max_a_point": _pt(max_pair[0]) if max_pair else None,
            "max_b_point": _pt(max_pair[1]) if max_pair else None,
            "within_tolerance": within_tolerance,
        },
        "max_deviation_squared": exact_str(max_d2) if max_d2 is not None else None,
        "max_deviation": exact_sqrt_decimal(max_d2) if max_d2 is not None else None,
    }


def compare_evidence_paths(
    path_a: MappingResult,
    path_b: MappingResult,
    interval_a: tuple[Fraction, Fraction],
    interval_b: tuple[Fraction, Fraction],
    tolerance: Fraction,
    orientation: str,
) -> dict:
    if orientation not in ("auto", "forward", "reverse"):
        raise PathError("bad_orientation", "orientation must be auto, forward or reverse")
    attempts: list[dict] = []
    if orientation in ("auto", "forward"):
        attempts.append(compare_paths(path_a, path_b, interval_a, interval_b, tolerance, False))
    if orientation in ("auto", "reverse"):
        attempts.append(compare_paths(path_a, path_b, interval_a, interval_b, tolerance, True))

    passing = [a for a in attempts if a["agreed"]]
    if passing:
        def key(a: dict) -> tuple:
            d2 = a["max_deviation_squared"]
            return (
                Fraction(d2) if d2 is not None else Fraction(0),
                0 if a["orientation"] == "forward" else 1,
            )
        best = min(passing, key=key)
        agreed, selected = True, best["orientation"]
    else:
        def bad_key(a: dict) -> tuple:
            d2 = a["max_deviation_squared"]
            return (
                0 if a["interval"]["covered"] else 1,
                Fraction(d2) if d2 is not None else Fraction(10**30),
                0 if a["orientation"] == "forward" else 1,
            )
        best = min(attempts, key=bad_key)
        agreed, selected = False, None
    return {
        "agreed": agreed,
        "orientation_requested": orientation,
        "orientation_selected": selected,
        "selected": best,
        "attempts": attempts,
    }
