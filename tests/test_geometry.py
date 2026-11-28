import math
from fractions import Fraction as F

import pytest

from app.exact import parse_exact
from app.geometry import (
    GeometryError,
    SheetGeometry,
    classify_contact,
    clip_segment_to_triangle,
    cover_segment,
    make_triangle,
    validate_triangulation,
)
from app.mapping import (
    PathError,
    compare_evidence_paths,
    map_polyline,
    validate_params,
    validate_vertices,
)


def square_pair(offset=F(0), scale=F(1)):
    """Two triangles covering [0,2]^2, split along the main diagonal."""
    def p(x, y):
        return (F(x) * scale + offset, F(y) * scale + offset)
    t1 = make_triangle(
        0,
        [(F(0), F(0)), (F(2), F(0)), (F(2), F(2))],
        [p(0, 0), p(2, 0), p(2, 2)],
    )
    t2 = make_triangle(
        1,
        [(F(0), F(0)), (F(2), F(2)), (F(0), F(2))],
        [p(0, 0), p(2, 2), p(0, 2)],
    )
    return t1, t2


def sheet(tris, sid=1):
    return SheetGeometry(sid, 1, 1, tuple(tris))


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


def test_shared_edge_is_accepted_and_maps_continuously():
    t1, t2 = square_pair()
    validate_triangulation([t1, t2])
    for k in (F(1, 3), F(1, 2), F(2, 3)):
        assert t1.map_point((2 * k, 2 * k)) == t2.map_point((2 * k, 2 * k))


def test_shared_vertex_only_is_accepted():
    t1 = make_triangle(0, [(F(0), F(0)), (F(2), F(0)), (F(2), F(2))], [(F(0), F(0)), (F(2), F(0)), (F(2), F(2))])
    t2 = make_triangle(1, [(F(2), F(2)), (F(3), F(2)), (F(2), F(3))], [(F(2), F(2)), (F(3), F(2)), (F(2), F(3))])
    validate_triangulation([t1, t2])
    assert t1.map_point((F(2), F(2))) == t2.map_point((F(2), F(2)))


def test_zero_source_rejected():
    with pytest.raises(GeometryError) as exc:
        make_triangle(0, [(F(0), F(0)), (F(1), F(0)), (F(1), F(0))], [(F(0), F(0)), (F(1), F(0)), (F(0), F(1))])
    assert exc.value.code == "zero_source"
    with pytest.raises(GeometryError) as exc:
        make_triangle(0, [(F(0), F(0)), (F(1), F(0)), (F(2), F(0))], [(F(0), F(0)), (F(1), F(0)), (F(0), F(1))])
    assert exc.value.code == "zero_source"


def test_zero_target_rejected():
    with pytest.raises(GeometryError) as exc:
        make_triangle(0, [(F(0), F(0)), (F(1), F(0)), (F(0), F(1))], [(F(0), F(0)), (F(1), F(0)), (F(2), F(0))])
    assert exc.value.code == "zero_target"


def test_mirrored_report_rejected():
    with pytest.raises(GeometryError) as exc:
        make_triangle(0, [(F(0), F(0)), (F(1), F(0)), (F(0), F(1))], [(F(0), F(0)), (F(0), F(1)), (F(1), F(0))])
    assert exc.value.code == "orientation_flip"


def test_source_interior_overlap_rejected():
    t1 = make_triangle(0, [(F(0), F(0)), (F(2), F(0)), (F(0), F(2))], [(F(0), F(0)), (F(2), F(0)), (F(0), F(2))])
    t2 = make_triangle(1, [(F(1, 2), F(1, 2)), (F(2), F(1, 2)), (F(1, 2), F(2))], [(F(1, 2), F(1, 2)), (F(2), F(1, 2)), (F(1, 2), F(2))])
    with pytest.raises(GeometryError) as exc:
        validate_triangulation([t1, t2])
    assert exc.value.code == "source_overlap"


def test_partial_edge_sharing_rejected():
    # t2 lies on the far side of t1's hypotenuse but shares only a sub-segment,
    # which the contract does not allow (only whole edges may be shared).
    t1 = make_triangle(0, [(F(0), F(0)), (F(2), F(0)), (F(0), F(2))], [(F(0), F(0)), (F(2), F(0)), (F(0), F(2))])
    t2 = make_triangle(1, [(F(1), F(1)), (F(2), F(0)), (F(2), F(2))], [(F(1), F(1)), (F(2), F(0)), (F(2), F(2))])
    with pytest.raises(GeometryError) as exc:
        validate_triangulation([t1, t2])
    assert exc.value.code == "source_contact"


def test_target_interior_overlap_rejected_even_when_source_is_clean():
    t1 = make_triangle(0, [(F(0), F(0)), (F(1), F(0)), (F(0), F(1))], [(F(0), F(0)), (F(1), F(0)), (F(0), F(1))])
    t2 = make_triangle(1, [(F(2), F(0)), (F(3), F(0)), (F(2), F(1))], [(F(1, 2), F(0)), (F(3, 2), F(0)), (F(1, 2), F(1))])
    # Both maps preserve orientation, sources are disjoint; only targets overlap.
    with pytest.raises(GeometryError) as exc:
        validate_triangulation([t1, t2])
    assert exc.value.code == "target_overlap"


def test_shared_vertex_with_inconsistent_public_coordinate_rejected():
    t1 = make_triangle(0, [(F(0), F(0)), (F(2), F(0)), (F(0), F(2))], [(F(0), F(0)), (F(2), F(0)), (F(0), F(2))])
    # t2 shares only local vertex (0,0) but publishes it far away.
    t2 = make_triangle(1, [(F(0), F(0)), (F(3), F(1)), (F(1), F(3))], [(F(5), F(5)), (F(8), F(6)), (F(6), F(8))])
    with pytest.raises(GeometryError) as exc:
        validate_triangulation([t1, t2])
    assert exc.value.code == "vertex_disagreement"


def test_shared_edge_affine_agreement_is_exact():
    # Same endpoints, but one triangle maps interior points differently could
    # only happen with different vertex correspondences; endpoints agreeing is
    # sufficient for affine maps.  Check a non-axis-aligned case.
    a, b, c = (F(0), F(0)), (F(3), F(1)), (F(1), F(3))
    d = (F(4), F(4))
    t1 = make_triangle(0, [a, b, c], [a, (F(6), F(2)), (F(2), F(6))])
    t2 = make_triangle(1, [b, c, d], [(F(6), F(2)), (F(2), F(6)), (F(4), F(12))])
    validate_triangulation([t1, t2])


# --------------------------------------------------------------------------
# Mapping
# --------------------------------------------------------------------------


def test_line_split_at_seam_not_straight_bridged():
    t1, t2 = square_pair()
    s = sheet([t1, t2])
    m = map_polyline(s, [(F(0), F(2)), (F(2), F(0))], [F(0), F(1)])
    assert len(m.pieces) == 2
    assert m.pieces[0].t1 == F(1, 2)
    # midpoint on the seam
    assert m.position(F(1, 2)) == (F(1), F(1))
    assert m.position(F(1, 4)) == (F(1, 2), F(3, 2))


def test_unmapped_hole_reported_and_not_extrapolated():
    t1, _ = square_pair()
    s = sheet([t1])
    m = map_polyline(s, [(F(0), F(2)), (F(2), F(0))], [F(0), F(1)])
    assert m.gaps and not m.fully_mapped
    gap = m.gaps[0]
    assert gap.t0 == 0 and gap.t1 == F(1, 2)
    j = m.to_json()
    assert j["unmapped_segments"][0]["public_start"] is None
    assert len(j["mapped_segments"]) == 1


def test_multi_vertex_annotation_params_and_segments():
    t1, t2 = square_pair()
    s = sheet([t1, t2])
    verts = [(F(0), F(0)), (F(2), F(0)), (F(2), F(2))]
    params = [F(0), F(1, 3), F(1)]
    m = map_polyline(s, verts, params)
    assert m.fully_mapped
    # The path crosses the diagonal seam at (2,2); piece boundary at t=1.
    assert m.position(F(1, 3)) == (F(2), F(0))
    # Non-vertex parameter is linearly interpolated inside its segment.
    assert m.position(F(1, 6)) == (F(1), F(0))


def test_params_must_be_strictly_increasing_with_endpoints():
    with pytest.raises(PathError):
        validate_params([F(0), F(0), F(1)], 3)
    with pytest.raises(PathError):
        validate_params([F(0), F(2)], 2)
    with pytest.raises(PathError):
        validate_params([F(1, 2), F(1)], 2)


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------


def test_identical_evidence_agrees_forward():
    t1, t2 = square_pair()
    s = sheet([t1, t2])
    a = map_polyline(s, [(F(0), F(0)), (F(2), F(2))], [F(0), F(1)])
    b = map_polyline(s, [(F(0), F(0)), (F(2), F(2))], [F(0), F(1)])
    r = compare_evidence_paths(a, b, (F(0), F(1)), (F(0), F(1)), F(0), "auto")
    assert r["agreed"] and r["orientation_selected"] == "forward"
    assert r["selected"]["max_deviation_squared"] == "0"


def test_reversed_direction_detected():
    t1, t2 = square_pair()
    s = sheet([t1, t2])
    a = map_polyline(s, [(F(0), F(0)), (F(2), F(2))], [F(0), F(1)])
    b = map_polyline(s, [(F(2), F(2)), (F(0), F(0))], [F(0), F(1)])
    r = compare_evidence_paths(a, b, (F(0), F(1)), (F(0), F(1)), F(0), "auto")
    assert r["agreed"] and r["orientation_selected"] == "reverse"


def test_forced_forward_rejects_reversed_evidence():
    t1, t2 = square_pair()
    s = sheet([t1, t2])
    a = map_polyline(s, [(F(0), F(0)), (F(2), F(2))], [F(0), F(1)])
    b = map_polyline(s, [(F(2), F(2)), (F(0), F(0))], [F(0), F(1)])
    r = compare_evidence_paths(a, b, (F(0), F(1)), (F(0), F(1)), F(0), "forward")
    assert not r["agreed"]
    assert "interval_endpoints_mismatch" in r["selected"]["reasons"]


def test_max_deviation_exact_and_tolerance_boundary():
    t1, t2 = square_pair()
    s1 = sheet([t1, t2])
    t1b, t2b = square_pair(offset=F(0))
    # second sheet shifted by 1/100 in public x
    t1b2, t2b2 = square_pair()
    s2 = SheetGeometry(2, 1, 1, (
        make_triangle(0, [(F(0), F(0)), (F(2), F(0)), (F(2), F(2))],
                      [(F(1, 100), F(0)), (F(201, 100), F(0)), (F(201, 100), F(2))]),
        make_triangle(1, [(F(0), F(0)), (F(2), F(2)), (F(0), F(2))],
                      [(F(1, 100), F(0)), (F(201, 100), F(2)), (F(1, 100), F(2))]),
    ))
    a = map_polyline(s1, [(F(0), F(0)), (F(2), F(2))], [F(0), F(1)])
    b = map_polyline(s2, [(F(0), F(0)), (F(2), F(2))], [F(0), F(1)])
    r = compare_evidence_paths(a, b, (F(0), F(1)), (F(0), F(1)), F(1, 100), "forward")
    assert r["agreed"]
    assert r["selected"]["max_deviation_squared"] == exact_sq(F(1, 100))
    r = compare_evidence_paths(a, b, (F(0), F(1)), (F(0), F(1)), F(1, 101), "forward")
    assert not r["agreed"]
    assert "max_deviation_exceeds_tolerance" in r["selected"]["reasons"]


def exact_sq(x: F) -> str:
    n, d = x.numerator, x.denominator
    return f"{n * n}/{d * d}" if d != 1 else str(n * n)


def test_partial_intervals_correspond_proportionally():
    t1, t2 = square_pair()
    s = sheet([t1, t2])
    a = map_polyline(s, [(F(0), F(0)), (F(2), F(2))], [F(0), F(1)])
    b = map_polyline(s, [(F(0), F(0)), (F(2), F(2))], [F(0), F(1)])
    # Sub-intervals that cover the same public span agree.
    r = compare_evidence_paths(a, b, (F(1, 4), F(3, 4)), (F(1, 4), F(3, 4)), F(0), "forward")
    assert r["agreed"]
    # Mismatched proportional correspondence must not agree.
    r = compare_evidence_paths(a, b, (F(0), F(1, 2)), (F(1, 2), F(1)), F(0), "forward")
    assert not r["agreed"]


def test_uncovered_interval_segment_fails():
    t1, _ = square_pair()
    s = sheet([t1])
    a = map_polyline(s, [(F(0), F(2)), (F(2), F(0))], [F(0), F(1)])
    b = a
    r = compare_evidence_paths(a, b, (F(0), F(1)), (F(0), F(1)), F(0), "forward")
    assert not r["agreed"]
    assert "interval_uncovered" in r["selected"]["reasons"]
    assert r["selected"]["interval"]["uncovered_ranges"]


def test_deviation_is_max_not_only_endpoints():
    t1, t2 = square_pair()
    # Sheet A straight diagonal; sheet B bends at the midpoint while keeping
    # identical endpoints.  Endpoint-only checking would wrongly agree.
    sA = sheet([t1, t2])
    a = map_polyline(sA, [(F(0), F(0)), (F(2), F(2))], [F(0), F(1)])
    L = [(F(0), F(0)), (F(1), F(2)), (F(2), F(2))]
    t1b = make_triangle(0, L, L)
    t2b = make_triangle(1, [(F(0), F(0)), (F(1), F(2)), (F(2), F(2))], [(F(0), F(0)), (F(1), F(2)), (F(2), F(2))])
    # These overlap in source/target; for the mapping-level test we only need
    # a bent path, so use a hand-built path comparison via two separate sheets.
    # A bent annotation on sA: ends same, interior deviates.
    b = map_polyline(sA, [(F(0), F(0)), (F(1), F(2)), (F(2), F(2))], [F(0), F(1, 2), F(1)])
    r = compare_evidence_paths(a, b, (F(0), F(1)), (F(0), F(1)), F(1, 1500), "forward")
    assert not r["agreed"]
    assert "max_deviation_exceeds_tolerance" in r["selected"]["reasons"]
    assert F(r["selected"]["max_deviation_squared"]) > F(1, 1500) ** 2
