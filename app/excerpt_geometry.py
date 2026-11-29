"""Exact excerpt geometry for public collection links.

A published citation fixes two evidence paths, the comparison intervals and
the direction pairing.  At common progress ``s`` in ``[0, 1]`` the two public
points are::

    A(s) = path_a.position(a0 + s * (a1 - a0))
    B(s) = path_b.position(b0 + s * (b1 - b0))       # forward
    B(s) = path_b.position(b1 - s * (b1 - b0))       # reverse

Both are piecewise affine in ``s``.  A geographic protection order is a
*closed* axis-aligned rectangle.  Progress is suppressed whenever either
public point lies in any rectangle (boundary included).  The union of those
suppressed closed intervals is subtracted from ``[0, 1]``; what remains is a
finite union of maximal positive-length intervals.

Because a suppressed region is closed, its complement is open at every
interior boundary.  A rectangle that only grazes the trajectory at a single
point still splits the remaining progress in two and is never bridged.

All decisions use :class:`fractions.Fraction`.  The module returns exact
rational strings at its boundary so HTTP responses are lossless.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable, Sequence

from .exact import exact_str
from .geometry import Point
from .mapping import MappingResult, MapPiece

ZERO = Fraction(0)
ONE = Fraction(1)


@dataclass(frozen=True)
class Rect:
    """A closed axis-aligned rectangle on the public plane."""

    x_min: Fraction
    y_min: Fraction
    x_max: Fraction
    y_max: Fraction

    def contains_closed(self, p: Point) -> bool:
        return (
            self.x_min <= p[0] <= self.x_max
            and self.y_min <= p[1] <= self.y_max
        )


@dataclass(frozen=True)
class AffineInS:
    """A public point that is affine in common progress ``s``."""

    at: Point           # value at the beginning of the elementary segment
    slope: Point        # d(point)/ds

    def value(self, s: Fraction, s0: Fraction) -> Point:
        return (
            self.at[0] + self.slope[0] * (s - s0),
            self.at[1] + self.slope[1] * (s - s0),
        )


@dataclass(frozen=True)
class ProgressSegment:
    """An elementary closed interval on which both paths are affine or absent."""

    s0: Fraction
    s1: Fraction
    a: AffineInS | None
    b: AffineInS | None

    @property
    def mapped(self) -> bool:
        return self.a is not None and self.b is not None


# --------------------------------------------------------------------------
# Building the elementary affine segments
# --------------------------------------------------------------------------


def _t_forward(s: Fraction, lo: Fraction, hi: Fraction) -> Fraction:
    return lo + (hi - lo) * s


def _t_reverse(s: Fraction, lo: Fraction, hi: Fraction) -> Fraction:
    return hi - (hi - lo) * s


def _s_forward(t: Fraction, lo: Fraction, hi: Fraction) -> Fraction:
    return (t - lo) / (hi - lo)


def _s_reverse(t: Fraction, lo: Fraction, hi: Fraction) -> Fraction:
    return (hi - t) / (hi - lo)


def _piece_at(path: MappingResult, t: Fraction) -> MapPiece | None:
    # Interior of an elementary segment always lies strictly inside one mapped
    # piece (or strictly inside a gap).  The closed fallback only handles exact
    # piece endpoints robustly.
    for piece in path.pieces:
        if piece.t0 < t < piece.t1:
            return piece
    for piece in path.pieces:
        if piece.t0 <= t <= piece.t1:
            return piece
    return None


def _interp_piece(piece: MapPiece, t: Fraction) -> Point:
    span = piece.t1 - piece.t0
    f = ZERO if span == 0 else (t - piece.t0) / span
    ps, pe = piece.public_start, piece.public_end
    return (ps[0] + (pe[0] - ps[0]) * f, ps[1] + (pe[1] - ps[1]) * f)


def _affine_on(
    path: MappingResult,
    t_at,
    dt_ds: Fraction,
    s0: Fraction,
    s1: Fraction,
) -> AffineInS | None:
    """Affine public point of ``path`` over ``[s0, s1]``, or None in a gap.

    The elementary segment was cut at every mapped-piece boundary, so its
    interior lies strictly inside exactly one piece (or one gap).
    """
    mid = (s0 + s1) / 2
    t_mid = t_at(mid)
    piece = _piece_at(path, t_mid)
    if piece is None or piece.t1 == piece.t0:
        return None
    denom = piece.t1 - piece.t0
    dpx = (piece.public_end[0] - piece.public_start[0]) / denom
    dpy = (piece.public_end[1] - piece.public_start[1]) / denom
    slope = (dpx * dt_ds, dpy * dt_ds)
    p_mid = _interp_piece(piece, t_mid)
    # ``AffineInS.value`` evaluates ``at + slope * (s - s0)``, so ``at`` is the
    # value at the segment's own start, not at s = 0.
    at = (
        p_mid[0] + slope[0] * (s0 - mid),
        p_mid[1] + slope[1] * (s0 - mid),
    )
    # Guard the invariant that made the split exact: both the segment's own
    # ends and its midpoint must be on this same piece.
    for s_probe, t_probe in ((s0, t_at(s0)), (mid, t_mid), (s1, t_at(s1))):
        if not piece.t0 <= t_probe <= piece.t1:
            return None
    return AffineInS(at, slope)


def build_progress_segments(
    path_a: MappingResult,
    path_b: MappingResult,
    interval_a: tuple[Fraction, Fraction],
    interval_b: tuple[Fraction, Fraction],
    reverse_b: bool,
) -> list[ProgressSegment]:
    """Split ``[0, 1]`` at every breakpoint of either path in common progress."""
    a0, a1 = interval_a
    b0, b1 = interval_b
    dt_ds_a = a1 - a0
    dt_ds_b = -(b1 - b0) if reverse_b else (b1 - b0)
    cuts: set[Fraction] = {ZERO, ONE}
    for t in path_a.boundaries():
        s = _s_forward(t, a0, a1)
        if ZERO < s < ONE:
            cuts.add(s)
    for t in path_b.boundaries():
        s = _s_reverse(t, b0, b1) if reverse_b else _s_forward(t, b0, b1)
        if ZERO < s < ONE:
            cuts.add(s)
    ordered = sorted(cuts)
    segments: list[ProgressSegment] = []
    for s0, s1 in zip(ordered, ordered[1:]):
        a = _affine_on(
            path_a, lambda s: _t_forward(s, a0, a1), dt_ds_a, s0, s1
        )
        if reverse_b:
            b = _affine_on(
                path_b, lambda s: _t_reverse(s, b0, b1), dt_ds_b, s0, s1
            )
        else:
            b = _affine_on(
                path_b, lambda s: _t_forward(s, b0, b1), dt_ds_b, s0, s1
            )
        segments.append(ProgressSegment(s0, s1, a, b))
    return segments


# --------------------------------------------------------------------------
# Suppression by closed rectangles
# --------------------------------------------------------------------------


def _axis_interval(
    value: Fraction,
    slope: Fraction,
    low: Fraction,
    high: Fraction,
    s0: Fraction,
    s1: Fraction,
) -> tuple[Fraction, Fraction] | None:
    """Closed ``s`` sub-interval where ``value + slope*(s-s0)`` is in [low, high]."""
    if slope == 0:
        return (s0, s1) if low <= value <= high else None
    one = s0 + (low - value) / slope
    two = s0 + (high - value) / slope
    lo, hi = (one, two) if one <= two else (two, one)
    lo = max(lo, s0)
    hi = min(hi, s1)
    return (lo, hi) if lo <= hi else None


def _rect_mask(
    affine: AffineInS,
    rect: Rect,
    s0: Fraction,
    s1: Fraction,
) -> tuple[Fraction, Fraction] | None:
    ix = _axis_interval(affine.at[0], affine.slope[0],
                        rect.x_min, rect.x_max, s0, s1)
    if ix is None:
        return None
    iy = _axis_interval(affine.at[1], affine.slope[1],
                        rect.y_min, rect.y_max, s0, s1)
    if iy is None:
        return None
    lo = max(ix[0], iy[0])
    hi = min(ix[1], iy[1])
    return (lo, hi) if lo <= hi else None


def merge_closed(
    intervals: Iterable[tuple[Fraction, Fraction]]
) -> list[tuple[Fraction, Fraction]]:
    ordered = sorted(intervals)
    merged: list[tuple[Fraction, Fraction]] = []
    for lo, hi in ordered:
        if merged and lo <= merged[-1][1]:
            if hi > merged[-1][1]:
                merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged


def suppressed_intervals(
    segments: Sequence[ProgressSegment],
    rects: Sequence[Rect],
) -> list[tuple[Fraction, Fraction]]:
    """Closed progress intervals where either public point is suppressed.

    An unmapped elementary segment has no public coordinate and is suppressed
    as a whole; the service only accepts publications that were agreed over
    their whole comparison interval, so this is a defensive rule.
    """
    out: list[tuple[Fraction, Fraction]] = []
    for seg in segments:
        if not seg.mapped:
            out.append((seg.s0, seg.s1))
            continue
        for rect in rects:
            for affine in (seg.a, seg.b):
                mask = _rect_mask(affine, rect, seg.s0, seg.s1)
                if mask is not None:
                    out.append(mask)
    return merge_closed(out)


def surviving_intervals(
    mask: Sequence[tuple[Fraction, Fraction]],
) -> list[tuple[Fraction, Fraction]]:
    """Complement of a closed subset of ``[0, 1]``, in increasing order."""
    survivors: list[tuple[Fraction, Fraction]] = []
    cursor = ZERO
    for lo, hi in mask:
        lo = max(lo, ZERO)
        hi = min(hi, ONE)
        if hi < lo:
            continue
        if lo > cursor:
            survivors.append((cursor, lo))
        if hi > cursor:
            cursor = hi
    if cursor < ONE:
        survivors.append((cursor, ONE))
    return survivors


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def _pt(p: Point) -> list[str]:
    return [exact_str(p[0]), exact_str(p[1])]


def _elementary_at(
    segments: Sequence[ProgressSegment], s: Fraction
) -> ProgressSegment:
    """The elementary segment whose closed span contains ``s``.

    Breakpoints are shared by adjacent segments.  Mapping treats a breakpoint
    reached by a mapped piece as public, so a mapped piece is preferred; a gap
    is only chosen when no mapped piece touches ``s``.
    """
    matches = [seg for seg in segments if seg.s0 <= s <= seg.s1]
    if not matches:
        raise AssertionError(f"progress {s} is outside [0, 1]")
    for seg in matches:
        if seg.mapped:
            return seg
    return matches[0]


def _masked_at(
    segments: Sequence[ProgressSegment],
    rects: Sequence[Rect],
    s: Fraction,
) -> bool:
    seg = _elementary_at(segments, s)
    if not seg.mapped:
        return True
    a = seg.a.value(s, seg.s0)
    b = seg.b.value(s, seg.s0)
    return any(rect.contains_closed(a) or rect.contains_closed(b) for rect in rects)


def _trajectory(
    segments: Sequence[ProgressSegment],
    which: str,
    lo: Fraction,
    hi: Fraction,
    start_included: bool,
    end_included: bool,
) -> list[dict]:
    """Both coordinate pieces over a surviving interval, in ``s`` order.

    The first and last pieces carry the interval's endpoint-inclusion flags;
    internal seam endpoints are exact included points shared by both pieces.
    An open boundary's coordinate is the limiting value at the cut.
    """
    pieces: list[dict] = []
    for seg in segments:
        if not seg.mapped:
            continue
        p0 = max(seg.s0, lo)
        p1 = min(seg.s1, hi)
        if p1 <= p0:
            continue
        affine = seg.a if which == "a" else seg.b
        assert affine is not None
        begin = affine.value(p0, seg.s0)
        end = affine.value(p1, seg.s0)
        pieces.append({
            "s_start": exact_str(p0),
            "s_end": exact_str(p1),
            "start": _pt(begin),
            "end": _pt(end),
            "start_included": True,
            "end_included": True,
        })
    if pieces:
        pieces[0]["start_included"] = start_included
        pieces[-1]["end_included"] = end_included
    return pieces


def _mapped_seg(
    segments: Sequence[ProgressSegment], s: Fraction, prefer_start: bool
) -> ProgressSegment:
    """Mapped piece adjacent to ``s`` on the requested side.

    At a breakpoint the limiting coordinate comes from the side that is being
    approached: the interval's start uses the piece beginning at ``s``, its
    end uses the piece finishing at ``s``.  This never borrows a coordinate
    from across a suppressed gap.
    """
    matches = [seg for seg in segments if seg.mapped and seg.s0 <= s <= seg.s1]
    if not matches:
        raise AssertionError(f"progress {s} has no mapped side")
    edge = [seg for seg in matches if (seg.s0 == s if prefer_start else seg.s1 == s)]
    return (edge or matches)[0]


def build_citation_excerpt(
    path_a: MappingResult,
    path_b: MappingResult,
    interval_a: tuple[Fraction, Fraction],
    interval_b: tuple[Fraction, Fraction],
    reverse_b: bool,
    rects: Sequence[Rect],
) -> dict:
    """Return the citation's public intervals and both coordinate trajectories."""
    segments = build_progress_segments(
        path_a, path_b, interval_a, interval_b, reverse_b
    )
    mask = suppressed_intervals(segments, rects)
    survivors = surviving_intervals(mask)
    intervals: list[dict] = []
    for index, (lo, hi) in enumerate(survivors):
        start_included = not _masked_at(segments, rects, lo)
        end_included = not _masked_at(segments, rects, hi)
        start_seg = _mapped_seg(segments, lo, prefer_start=True)
        end_seg = _mapped_seg(segments, hi, prefer_start=False)
        intervals.append({
            "index": index,
            "s_start": exact_str(lo),
            "s_end": exact_str(hi),
            "start_included": start_included,
            "end_included": end_included,
            # For an included end this is the actual public point; for an open
            # end it is the limiting coordinate at the cut, which the format
            # marks as an open endpoint rather than a point on the excerpt.
            "start_coordinate": {
                "a": _pt(start_seg.a.value(lo, start_seg.s0)),
                "b": _pt(start_seg.b.value(lo, start_seg.s0)),
            },
            "end_coordinate": {
                "a": _pt(end_seg.a.value(hi, end_seg.s0)),
                "b": _pt(end_seg.b.value(hi, end_seg.s0)),
            },
            "a_trajectory": _trajectory(
                segments, "a", lo, hi, start_included, end_included
            ),
            "b_trajectory": _trajectory(
                segments, "b", lo, hi, start_included, end_included
            ),
        })
    return {"intervals": intervals}
