from fractions import Fraction as F

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "archive.db"))
    with TestClient(app) as c:
        yield c


def _num(value: F) -> int | str:
    if value.denominator == 1:
        return value.numerator
    return f"{value.numerator}/{value.denominator}"


def square_triangles(offset_num=0, offset_den=1):
    ox = _num(F(offset_num, offset_den))
    two = 2
    ox2 = _num(F(offset_num, offset_den) + 2)
    return [
        {"local": [[0, 0], [2, 0], [2, 2]],
         "public": [[ox, 0], [ox2, 0], [ox2, 2]]},
        {"local": [[0, 0], [2, 2], [0, 2]],
         "public": [[ox, 0], [ox2, 2], [ox, 2]]},
    ]


def make_sheet(client, name="sheet", offset_num=0, offset_den=1):
    r = client.post("/sheets", json={"name": name, "triangles": square_triangles(offset_num, offset_den)})
    assert r.status_code == 201, r.text
    return r.json()


def make_feature(client, name="feature"):
    r = client.post("/features", json={"name": name})
    assert r.status_code == 201
    return r.json()["id"]


def make_evidence(client, feature_id, sheet_id, vertices=None, params=None, version=None):
    body = {
        "sheet_id": sheet_id,
        "vertices": vertices if vertices is not None else [[0, 0], [2, 2]],
        "params": params if params is not None else [0, 1],
    }
    if version is not None:
        body["sheet_version"] = version
    r = client.post(f"/features/{feature_id}/evidence", json=body)
    assert r.status_code == 201, r.text
    return r.json()


# ------------------------------------------------------------------ sheets


def test_sheet_round_trip_and_versions(client):
    s = make_sheet(client)
    r = client.get(f"/sheets/{s['sheet_id']}")
    assert r.status_code == 200
    assert r.json()["current_version"] == 1
    assert r.json()["versions"][0]["triangle_count"] == 2
    r = client.get(f"/sheets/{s['sheet_id']}/versions/1")
    assert r.json()["triangles"][0]["local"] == [["0", "0"], ["2", "0"], ["2", "2"]]


@pytest.mark.parametrize("triangles,code", [
    ([{"local": [[0, 0], [1, 0], [2, 0]], "public": [[0, 0], [1, 0], [0, 1]]}], "zero_source"),
    ([{"local": [[0, 0], [1, 0], [0, 1]], "public": [[0, 0], [1, 0], [2, 0]]}], "zero_target"),
    ([{"local": [[0, 0], [1, 0], [0, 1]], "public": [[0, 0], [0, 1], [1, 0]]}], "orientation_flip"),
    ([{"local": [[0, 0], [2, 0], [0, 2]], "public": [[0, 0], [2, 0], [0, 2]]},
      {"local": [[1, 0], [3, 1], [1, 3]], "public": [[1, 0], [3, 1], [1, 3]]}], "source_overlap"),
    ([{"local": [[0, 0], [2, 0], [0, 2]], "public": [[0, 0], [2, 0], [0, 2]]},
      {"local": [[-2, 1], [0, 1], [0, 2]], "public": [[-2, 1], [0, 1], [0, 2]]}], "source_contact"),
])
def test_bad_sheet_rejected(client, triangles, code):
    r = client.post("/sheets", json={"name": "bad", "triangles": triangles})
    assert r.status_code == 422
    assert r.json()["error"] == code


def test_local_vertices_must_be_integers(client):
    r = client.post("/sheets", json={"name": "bad", "triangles": [
        {"local": [[0.5, 0], [2, 0], [2, 2]], "public": [[0, 0], [2, 0], [2, 2]]}
    ]})
    assert r.status_code == 422


def test_target_interior_overlap_rejected(client):
    r = client.post("/sheets", json={"name": "bad", "triangles": [
        {"local": [[0, 0], [2, 0], [0, 2]], "public": [[0, 0], [2, 0], [0, 2]]},
        {"local": [[3, 0], [5, 0], [3, 2]], "public": [[1, 0], [3, 0], [1, 2]]},
    ]})
    assert r.status_code == 422
    assert r.json()["error"] == "target_overlap"


def test_shared_target_edge_allowed(client):
    # Sources are disjoint.  Targets share the whole edge (0,0)-(2,0) and lie
    # on opposite sides of it, so target interiors do not overlap.  A shared
    # target edge is expressly allowed.
    r = client.post("/sheets", json={"name": "ok", "triangles": [
        {"local": [[0, 0], [2, 0], [0, 2]], "public": [[0, 0], [2, 0], [0, 2]]},
        {"local": [[3, 0], [5, 0], [3, 2]], "public": [[0, 0], [0, -2], [2, 0]]},
    ]})
    assert r.status_code == 201, r.text


def test_shared_target_vertex_allowed(client):
    r = client.post("/sheets", json={"name": "ok", "triangles": [
        {"local": [[0, 0], [2, 0], [0, 2]], "public": [[0, 0], [2, 0], [0, 2]]},
        {"local": [[3, 0], [5, 0], [3, 2]], "public": [[0, 2], [2, 4], [0, 4]]},
    ]})
    assert r.status_code == 201, r.text


# ------------------------------------------------------------------ mapping


def test_map_splits_at_seam_and_reports_segments(client):
    s = make_sheet(client)
    r = client.post(f"/sheets/{s['sheet_id']}/map", json={
        "vertices": [[0, 2], [2, 0]], "params": [0, 1],
    })
    assert r.status_code == 200
    body = r.json()
    assert body["fully_mapped"]
    assert body["seam_splits"] == 1
    assert len(body["mapped_segments"]) == 2
    # crossing point on the seam
    segs = body["mapped_segments"]
    assert segs[0]["public_end"] == ["1", "1"]
    assert segs[1]["public_start"] == ["1", "1"]


def test_map_reports_hole_without_extrapolation(client):
    s = make_sheet(client)
    # Register a sheet with only the lower triangle: the upper half is a hole.
    r = client.post("/sheets", json={"name": "partial", "triangles": [
        {"local": [[0, 0], [2, 0], [2, 2]], "public": [[0, 0], [2, 0], [2, 2]]},
    ]})
    assert r.status_code == 201
    sid = r.json()["sheet_id"]
    r = client.post(f"/sheets/{sid}/map", json={"vertices": [[0, 2], [2, 0]], "params": [0, 1]})
    body = r.json()
    assert not body["fully_mapped"]
    assert body["unmapped_segments"]
    assert body["unmapped_segments"][0]["public_start"] is None
    # The mapped segment never spans the gap as if it were a straight line.
    assert body["mapped_segments"][0]["public_start"] == ["1", "1"]


def test_map_multi_vertex_params(client):
    s = make_sheet(client)
    r = client.post(f"/sheets/{s['sheet_id']}/map", json={
        "vertices": [[0, 0], [2, 0], [2, 2]], "params": [0, "1/3", 1],
    })
    assert r.status_code == 200
    body = r.json()
    assert body["fully_mapped"]
    assert body["params"] == ["0", "1/3", "1"]
    assert body["vertices"][1] == ["2", "0"]


def test_map_rejects_bad_params(client):
    s = make_sheet(client)
    for params in ([0, 0.5], [0, 2], [0, 0.5, 0.4]):
        r = client.post(f"/sheets/{s['sheet_id']}/map", json={"vertices": [[0, 0], [1, 1]], "params": params})
        assert r.status_code == 422


# --------------------------------------------------------- evidence/compare


def test_evidence_binds_version_and_exposes_current(client):
    s = make_sheet(client)
    fid = make_feature(client)
    e = make_evidence(client, fid, s["sheet_id"])
    r = client.get(f"/evidence/{e['evidence_id']}")
    body = r.json()
    assert body["bound_sheet_version"] == 1
    assert body["current"]["same_version"] is True


def test_recalibration_does_not_mutate_old_evidence(client):
    s = make_sheet(client)
    fid = make_feature(client)
    e = make_evidence(client, fid, s["sheet_id"])
    # Re-map the sheet with a different public location.
    r = client.post(f"/sheets/{s['sheet_id']}/versions", json={
        "note": "recal", "triangles": square_triangles(1, 1),  # offset +1
    })
    assert r.status_code == 201
    body = client.get(f"/evidence/{e['evidence_id']}").json()
    assert body["mapping"]["segments"][0]["public_end"] == ["2", "2"]
    assert body["bound_sheet_version"] == 1
    assert body["current"]["same_version"] is False
    assert body["current"]["mapping"]["segments"][0]["public_end"] == ["3", "2"]
    assert body["current"]["endpoint_shift"][1]["shift_squared"] == "1"


def test_compare_forward_and_reverse(client):
    s1 = make_sheet(client, "a")
    s2 = make_sheet(client, "b")
    fid = make_feature(client)
    e1 = make_evidence(client, fid, s1["sheet_id"], [[0, 0], [2, 2]])
    e2 = make_evidence(client, fid, s2["sheet_id"], [[2, 2], [0, 0]])
    r = client.post(f"/features/{fid}/compare", json={
        "evidence_a": e1["evidence_id"], "evidence_b": e2["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": 0, "orientation": "auto",
    })
    assert r.status_code == 200
    c = r.json()["comparison"]
    assert c["agreed"] and c["orientation_selected"] == "reverse"


def test_compare_reports_max_deviation_exactly(client):
    s1 = make_sheet(client, "a")
    s2 = make_sheet(client, "b", offset_num=1, offset_den=100)
    fid = make_feature(client)
    e1 = make_evidence(client, fid, s1["sheet_id"], [[0, 0], [2, 2]])
    e2 = make_evidence(client, fid, s2["sheet_id"], [[0, 0], [2, 2]])
    body = client.post(f"/features/{fid}/compare", json={
        "evidence_a": e1["evidence_id"], "evidence_b": e2["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": "1/100", "orientation": "forward",
    }).json()
    sel = body["comparison"]["selected"]
    assert body["comparison"]["agreed"]
    assert sel["max_deviation_squared"] == "1/10000"
    body = client.post(f"/features/{fid}/compare", json={
        "evidence_a": e1["evidence_id"], "evidence_b": e2["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": "1/101", "orientation": "forward",
    }).json()
    assert not body["comparison"]["agreed"]
    assert "max_deviation_exceeds_tolerance" in body["comparison"]["selected"]["reasons"]


def test_compare_rejects_uncovered_interval(client):
    s = make_sheet(client)
    fid = make_feature(client)
    e1 = make_evidence(client, fid, s["sheet_id"], [[0, 0], [2, 2]])
    # A line crossing the hole of a one-triangle sheet.
    partial = client.post("/sheets", json={"name": "partial", "triangles": [
        {"local": [[0, 0], [2, 0], [2, 2]], "public": [[0, 0], [2, 0], [2, 2]]},
    ]}).json()
    e2 = make_evidence(client, fid, partial["sheet_id"], [[0, 2], [2, 0]])
    r = client.post(f"/features/{fid}/compare", json={
        "evidence_a": e1["evidence_id"], "evidence_b": e2["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": "10", "orientation": "auto",
    })
    assert r.status_code == 200
    c = r.json()["comparison"]
    assert not c["agreed"]
    assert any("interval_uncovered" in a["reasons"] for a in c["attempts"])


def test_compare_requires_same_feature(client):
    s = make_sheet(client)
    f1, f2 = make_feature(client, "x"), make_feature(client, "y")
    e1 = make_evidence(client, f1, s["sheet_id"])
    e2 = make_evidence(client, f2, s["sheet_id"])
    r = client.post(f"/features/{f1}/compare", json={
        "evidence_a": e1["evidence_id"], "evidence_b": e2["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": 0,
    })
    assert r.status_code == 409


# --------------------------------------------------------------- publication


def test_publication_snapshot_is_immutable_and_status_reports_drift(client):
    s1 = make_sheet(client, "a")
    s2 = make_sheet(client, "b")
    fid = make_feature(client)
    e1 = make_evidence(client, fid, s1["sheet_id"], [[0, 0], [2, 2]])
    e2 = make_evidence(client, fid, s2["sheet_id"], [[0, 0], [2, 2]])
    r = client.post(f"/features/{fid}/publications", json={
        "evidence_a": e1["evidence_id"], "evidence_b": e2["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": "1/100",
        "orientation": "auto", "note": "first",
    })
    assert r.status_code == 201, r.text
    pub = r.json()
    assert pub["snapshot"]["agreed"] is True
    assert pub["snapshot"]["evidence"][0]["sheet_version"] == 1

    # Recalibrate sheet b: shift its public plane.
    r = client.post(f"/sheets/{s2['sheet_id']}/versions", json={
        "triangles": square_triangles(5, 10),  # shift +1/2
    })
    assert r.status_code == 201

    # Old citation still returns its original facts...
    old = client.get(f"/publications/{pub['publication_id']}").json()
    assert old["snapshot"]["agreed"] is True
    assert old["snapshot"]["tolerance"] == "1/100"
    # ...but status reports that it is no longer consistent, without mutating it.
    st = client.get(f"/publications/{pub['publication_id']}/status").json()
    assert st["published_agreed"] is True
    assert st["currently_consistent"] is False
    assert st["status"] == "inconsistent_after_recalibration"
    assert st["sheets_changed"]["b"] is True


def test_publication_refuses_disagreement_without_acknowledgement(client):
    s1 = make_sheet(client, "a")
    s2 = make_sheet(client, "b", offset_num=1, offset_den=2)
    fid = make_feature(client)
    e1 = make_evidence(client, fid, s1["sheet_id"], [[0, 0], [2, 2]])
    e2 = make_evidence(client, fid, s2["sheet_id"], [[0, 0], [2, 2]])
    body = {
        "evidence_a": e1["evidence_id"], "evidence_b": e2["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": "1/1000",
        "orientation": "forward",
    }
    r = client.post(f"/features/{fid}/publications", json=body)
    assert r.status_code == 409
    assert r.json()["error"] == "evidence_disagreement"
    r = client.post(f"/features/{fid}/publications?acknowledge_disagreement=true", json=body)
    assert r.status_code == 201
    pub = r.json()
    assert pub["snapshot"]["agreed"] is False
    assert pub["snapshot"]["result"]["agreed"] is False


def test_publication_uses_bound_versions_not_current(client):
    s1 = make_sheet(client, "a")
    s2 = make_sheet(client, "b")
    fid = make_feature(client)
    e1 = make_evidence(client, fid, s1["sheet_id"], [[0, 0], [2, 2]])
    e2 = make_evidence(client, fid, s2["sheet_id"], [[0, 0], [2, 2]], version=1)
    # Recalibrate s2 before publishing: the publication must still bind the
    # version the evidence was registered against.
    client.post(f"/sheets/{s2['sheet_id']}/versions", json={"triangles": square_triangles(1, 1)})
    r = client.post(f"/features/{fid}/publications", json={
        "evidence_a": e1["evidence_id"], "evidence_b": e2["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": 0, "orientation": "auto",
    })
    assert r.status_code == 201, r.text
    pub = r.json()
    assert pub["snapshot"]["agreed"] is True
    assert pub["snapshot"]["evidence"][1]["sheet_version"] == 1
    # Status compares against current versions and now flags drift.
    st = client.get(f"/publications/{pub['publication_id']}/status").json()
    assert st["currently_consistent"] is False
    assert st["status"] == "inconsistent_after_recalibration"


def test_publication_same_evidence_rejected(client):
    s = make_sheet(client)
    fid = make_feature(client)
    e = make_evidence(client, fid, s["sheet_id"])
    r = client.post(f"/features/{fid}/publications", json={
        "evidence_a": e["evidence_id"], "evidence_b": e["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": 0,
    })
    assert r.status_code in (409, 422)


def test_five_triangle_strip_seam_continuity_and_holes(client):
    # Five triangles forming a 2x1 strip with seams; one triangle is omitted,
    # creating a hole in the middle.  Mapping a horizontal line must split at
    # every seam, report the hole, and never bridge it.
    tris = [
        {"local": [[0, 0], [2, 0], [2, 2]], "public": [[0, 0], [2, 0], [2, 2]]},
        {"local": [[0, 0], [2, 2], [0, 2]], "public": [[0, 0], [2, 2], [0, 2]]},
        {"local": [[2, 0], [4, 0], [4, 2]], "public": [[2, 0], [4, 0], [4, 2]]},
        # second triangle of the right cell is intentionally missing
        {"local": [[4, 0], [6, 0], [6, 2]], "public": [[4, 0], [6, 0], [6, 2]]},
        {"local": [[4, 0], [6, 2], [4, 2]], "public": [[4, 0], [6, 2], [4, 2]]},
    ]
    r = client.post("/sheets", json={"name": "strip", "triangles": tris})
    assert r.status_code == 201, r.text
    sid = r.json()["sheet_id"]
    r = client.post(f"/sheets/{sid}/map", json={"vertices": [[0, 1], [6, 1]], "params": [0, 1]})
    body = r.json()
    assert not body["fully_mapped"]
    # mapped pieces are contiguous within each cell but separated by the hole
    mapped = body["mapped_segments"]
    assert len(mapped) >= 2
    # the seam between two mapped pieces sharing a triangle edge is at the same
    # exact public point on both sides
    for a, b in zip(mapped, mapped[1:]):
        if a["t1"] == b["t0"]:
            assert a["public_end"] == b["public_start"]
    # the hole over x in [2,3] (the missing triangle in the middle cell) is
    # reported as unmapped and never bridged: the line leaves coverage at x=2
    # and resumes at x=3.
    gaps = body["unmapped_segments"]
    assert gaps == [{
        "source_segment": 0, "t0": "1/3", "t1": "1/2",
        "local_start": ["2", "1"], "local_end": ["3", "1"],
        "mapped": False, "triangle_index": None,
        "public_start": None, "public_end": None,
    }]
    # mapped pieces on both sides of the hole are not joined by a straight line
    before = [m for m in mapped if F(m["t1"]) <= F(1, 3)]
    after = [m for m in mapped if F(m["t0"]) >= F(1, 2)]
    assert before and after
    assert before[-1]["public_end"] == ["2", "1"]
    assert after[0]["public_start"] == ["3", "1"]
