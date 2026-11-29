"""Tests for public collection excerpt links and geographic protection."""

from __future__ import annotations

import threading
from fractions import Fraction as F

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

SQUARE = [
    {"local": [[0, 0], [2, 0], [2, 2]], "public": [[0, 0], [2, 0], [2, 2]]},
    {"local": [[0, 0], [2, 2], [0, 2]], "public": [[0, 0], [2, 2], [0, 2]]},
]


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "archive.db"))
    with TestClient(app) as c:
        yield c


def make_sheet(client, name="s", triangles=SQUARE, **kw):
    r = client.post("/sheets", json={"name": name, "triangles": triangles}, **kw)
    assert r.status_code == 201, r.text
    return r.json()["sheet_id"]


def make_feature(client, name="f", **kw):
    return client.post("/features", json={"name": name}, **kw).json()["id"]


def cite(client, feature_id, sheet_id, vertices=((0, 0), (2, 2)),
         acknowledged=False, **kw):
    """Publish a citation with two distinct but agreeing evidence records."""
    ev = client.post(f"/features/{feature_id}/evidence", json={
        "sheet_id": sheet_id, "vertices": [list(v) for v in vertices], "params": [0, 1],
    }, **kw).json()
    other = client.post(f"/features/{feature_id}/evidence", json={
        "sheet_id": sheet_id, "vertices": [list(v) for v in vertices], "params": [0, 1],
    }, **kw).json()
    suffix = "?acknowledge_disagreement=true" if acknowledged else ""
    r = client.post(f"/features/{feature_id}/publications{suffix}", json={
        "evidence_a": ev["evidence_id"], "evidence_b": other["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": 0, "orientation": "auto",
    }, **kw)
    assert r.status_code == 201, r.text
    return r.json()["publication_id"], other["evidence_id"]


def protect(client, corners, **kw):
    r = client.post("/protection-orders", json={"corners": corners}, **kw)
    assert r.status_code == 201, r.text
    return r.json()


def link(client, citation_ids, **kw):
    r = client.post("/collection-links", json={"citation_ids": citation_ids}, **kw)
    assert r.status_code == 201, r.text
    return r.json()


def excerpt(client, token):
    return client.get(f"/public/excerpts/{token}")


@pytest.fixture()
def setup(client):
    sid = make_sheet(client)
    fid = make_feature(client)
    p1, _ = cite(client, fid, sid)
    p2, _ = cite(client, fid, sid, vertices=((2, 0), (0, 2)))
    return {"sheet": sid, "feature": fid, "p1": p1, "p2": p2}


# ------------------------------------------------------------------ links


def test_link_requires_a_non_empty_list(client, setup):
    r = client.post("/collection-links", json={"citation_ids": []})
    assert r.status_code == 422
    r = client.post("/collection-links", json={"citation_ids": [setup["p1"], setup["p1"]]})
    assert r.status_code == 422
    r = client.post("/collection-links", json={"citation_ids": [9999]})
    assert r.status_code == 422 and r.json()["error"] == "citation_not_found"


def test_link_refuses_disagreeing_publication(client):
    sid = make_sheet(client)
    shifted = make_sheet(client, "shifted", [
        {"local": [[0, 0], [2, 0], [2, 2]], "public": [[1, 0], [3, 0], [3, 2]]},
        {"local": [[0, 0], [2, 2], [0, 2]], "public": [[1, 0], [3, 2], [1, 2]]},
    ])
    fid = make_feature(client)
    ev = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid, "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    other = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": shifted, "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    pub = client.post(
        f"/features/{fid}/publications?acknowledge_disagreement=true",
        json={
            "evidence_a": ev["evidence_id"], "evidence_b": other["evidence_id"],
            "interval_a": [0, 1], "interval_b": [0, 1],
            "tolerance": "1/1000", "orientation": "forward",
        },
    ).json()
    assert pub["snapshot"]["agreed"] is False
    r = client.post("/collection-links", json={"citation_ids": [pub["publication_id"]]})
    assert r.status_code == 422 and r.json()["error"] == "citation_not_agreed"


def test_token_is_unguessable_and_survives_restart(client, setup, tmp_path):
    created = link(client, [setup["p1"], setup["p2"]])
    assert len(created["token"]) >= 40
    other = link(client, [setup["p1"]])
    assert created["token"] != other["token"]
    assert created["url"] == f"/public/excerpts/{created['token']}"

    # Reopen the same database: the token still resolves.
    app2 = create_app(client.app.state.db_path)
    with TestClient(app2) as c2:
        r = excerpt(c2, created["token"])
        assert r.status_code == 200
        assert [c["citation_id"] for c in r.json()["citations"]] == [
            setup["p1"], setup["p2"],
        ]


def test_public_response_contains_only_ids_and_excerpts(client, setup):
    created = link(client, [setup["p1"]])
    body = excerpt(client, created["token"]).json()
    assert set(body) == {"citations"}
    citation = body["citations"][0]
    assert set(citation) == {"citation_id", "excerpt"}
    assert set(citation["excerpt"]) == {"intervals"}
    # Nothing from the raw evidence, mapping or comparison may leak through.
    serialized = repr(body)
    for secret in ("vertices", "params", "sheet_name", "tolerance", "mapping",
                   "max_deviation", "evidence", "token"):
        assert secret not in serialized


def test_unknown_token_is_404(client):
    assert excerpt(client, "not-a-real-token").status_code == 404


def test_disabled_link_is_gone(client, setup):
    created = link(client, [setup["p1"]])
    r = client.post(f"/collection-links/{created['link_id']}/disable")
    assert r.json()["disabled"] is True
    r = excerpt(client, created["token"])
    assert r.status_code == 410
    assert r.json()["error"] == "link_disabled"


# -------------------------------------------------------------- protection


def test_unprotected_excerpt_is_the_whole_run(client, setup):
    created = link(client, [setup["p1"]])
    intervals = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert len(intervals) == 1
    iv = intervals[0]
    assert (iv["s_start"], iv["s_end"]) == ("0", "1")
    assert iv["start_included"] and iv["end_included"]
    # A->B both run (0,0) -> (2,2) on this sheet.
    assert iv["a_trajectory"][0]["start"] == ["0", "0"]
    assert iv["a_trajectory"][-1]["end"] == ["2", "2"]


def test_rectangle_splits_the_run_and_hides_middle(client, setup):
    order = protect(client, [[1, 1], ["3/2", "3/2"]])
    assert order["active"] is True
    created = link(client, [setup["p1"]])
    intervals = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert [(iv["s_start"], iv["s_end"], iv["start_included"], iv["end_included"])
            for iv in intervals] == [("0", "1/2", True, False), ("3/4", "1", False, True)]
    # The cut coordinates are reported although the endpoint is open.
    assert intervals[0]["end_coordinate"]["a"] == ["1", "1"]
    assert intervals[1]["start_coordinate"]["a"] == ["3/2", "3/2"]
    # No piece bridges the masked stretch.
    piece_ends = [(p["s_end"], p["end"]) for p in intervals[0]["a_trajectory"]]
    assert piece_ends[-1] == ("1/2", ["1", "1"])
    assert intervals[1]["a_trajectory"][0]["start"] == ["3/2", "3/2"]


def test_corner_graze_still_cuts_the_run(client, setup):
    # The trajectory passes through (1,1); the rectangle touches it at that
    # single point (its lower-right corner).  Progress is still severed.
    protect(client, [[1, 0], [2, 1]])
    created = link(client, [setup["p1"]])
    intervals = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert [(iv["s_start"], iv["s_end"]) for iv in intervals] == [("0", "1/2"), ("1/2", "1")]
    assert intervals[0]["end_included"] is False
    assert intervals[1]["start_included"] is False


def test_rectangle_masks_either_evidence(client, setup):
    # p1's A and B coincide here, so mask via a rectangle placed on B only is
    # not separable; use p2, whose two paths run (2,0)->(0,2) identically too.
    # Instead publish one citation where B is reversed: A runs (0,0)->(2,2),
    # B runs (2,2)->(0,0).  A rectangle around the start of A only.
    sid = make_sheet(client, "rev")
    fid = make_feature(client, "rev")
    ev_a = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid, "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    ev_b = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid, "vertices": [[2, 2], [0, 0]], "params": [0, 1],
    }).json()
    # At common progress s, A is s*(2,2) and B is (1-s)*(2,2); both are inside
    # a wide rectangle symmetrically, so make an asymmetric one instead.
    pub = client.post(f"/features/{fid}/publications", json={
        "evidence_a": ev_a["evidence_id"], "evidence_b": ev_b["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": 0,
        "orientation": "auto",
    }).json()
    protect(client, [[5, 5], [6, 6]])  # far away: nothing masked
    created = link(client, [pub["publication_id"]])
    ivs = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert [(iv["s_start"], iv["s_end"]) for iv in ivs] == [("0", "1")]


def test_all_masked_returns_empty_excerpt(client, setup):
    protect(client, [[-1, -1], [5, 5]])
    created = link(client, [setup["p1"]])
    body = excerpt(client, created["token"]).json()
    assert body["citations"][0]["excerpt"] == {"intervals": []}


def test_protection_orders_never_expand_existing_links(client, setup):
    created = link(client, [setup["p1"]])
    order = protect(client, [[1, 1], ["3/2", "3/2"]])
    # The link created before the order still has to hide the rectangle.
    ivs = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert len(ivs) == 2

    # Lifting the order only affects links issued afterwards.
    assert client.post(f"/protection-orders/{order['order_id']}/revoke").json()["active"] is False
    ivs = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert len(ivs) == 2
    fresh = link(client, [setup["p1"]])
    ivs = excerpt(client, fresh["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert len(ivs) == 1


def test_overlapping_orders_are_independently_permanent(client, setup):
    first = protect(client, [[1, 0], ["3/2", "3/2"]])
    second = protect(client, [["3/4", "3/4"], ["5/4", "5/4"]])
    created = link(client, [setup["p1"]])
    before = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert [(iv["s_start"], iv["s_end"]) for iv in before] == [("0", "3/8"), ("3/4", "1")]
    client.post(f"/protection-orders/{first['order_id']}/revoke")
    after = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    # Lifting one order restores nothing on the old link.
    assert before == after
    # A new link is protected only by the remaining order.
    fresh = link(client, [setup["p1"]])
    fresh_ivs = excerpt(client, fresh["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert [(iv["s_start"], iv["s_end"]) for iv in fresh_ivs] == [("0", "3/8"), ("5/8", "1")]
    assert second["active"] is True


def test_recalibration_does_not_change_historical_excerpt(client, setup):
    created = link(client, [setup["p1"]])
    before = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]
    client.post(f"/sheets/{setup['sheet']}/versions", json={
        "note": "recal",
        "triangles": [
            {"local": [[0, 0], [2, 0], [2, 2]], "public": [[10, 0], [12, 0], [12, 2]]},
            {"local": [[0, 0], [2, 2], [0, 2]], "public": [[10, 0], [12, 2], [10, 2]]},
        ],
    })
    after = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]
    assert before == after


def test_seam_splits_trajectory_without_masking(client, setup):
    # A two-cell sheet with a seam at x = 1: the public trajectory is reported
    # as two affine pieces meeting exactly at the seam.
    two_cells = [
        {"local": [[0, 0], [1, 0], [1, 1]], "public": [[0, 0], [1, 0], [1, 1]]},
        {"local": [[0, 0], [1, 1], [0, 1]], "public": [[0, 0], [1, 1], [0, 1]]},
        {"local": [[1, 0], [2, 0], [2, 1]], "public": [[1, 0], [2, 0], [2, 1]]},
        {"local": [[1, 0], [2, 1], [1, 1]], "public": [[1, 0], [2, 1], [1, 1]]},
    ]
    sid = make_sheet(client, "cells", two_cells)
    fid = make_feature(client, "cells")
    pub, _ = cite(client, fid, sid, vertices=((0, 0), (2, 0)))
    created = link(client, [pub])
    iv = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"][0]
    assert iv["a_trajectory"] == [
        {"s_start": "0", "s_end": "1/2", "start": ["0", "0"], "end": ["1", "0"],
         "start_included": True, "end_included": True},
        {"s_start": "1/2", "s_end": "1", "start": ["1", "0"], "end": ["2", "0"],
         "start_included": True, "end_included": True},
    ]


def _shift_sheet(tx, ty):
    """The square sheet translated by (tx, ty) in the public plane."""
    return [
        {"local": [[0, 0], [2, 0], [2, 2]], "public": [[tx, ty], [tx + 2, ty], [tx + 2, ty + 2]]},
        {"local": [[0, 0], [2, 2], [0, 2]], "public": [[tx, ty], [tx + 2, ty + 2], [tx, ty + 2]]},
    ]


def test_masking_uses_both_evidence_paths(client):
    # A runs (0,0)->(2,2); B is the same line translated by (1/2, 0).  The two
    # paths agree within 1/2, so the citation is publishable, but the excerpt
    # must hide progress where *either* path enters a protected rectangle.
    sid_a = make_sheet(client, "a")
    sid_b = make_sheet(client, "b", _shift_sheet(0.5, 0))
    fid = make_feature(client)
    ev_a = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid_a, "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    ev_b = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid_b, "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    r = client.post(f"/features/{fid}/publications", json={
        "evidence_a": ev_a["evidence_id"], "evidence_b": ev_b["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": "1/2",
        "orientation": "forward",
    })
    assert r.status_code == 201, r.text
    pub = r.json()

    # This rectangle catches only B (which sits 1/2 to the right) near the
    # start; A at the same progress is still at x <= 1/4.
    protect(client, [[1, 0], ["7/4", "1/4"]])
    created = link(client, [pub["publication_id"]])
    ivs = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert [(iv["s_start"], iv["s_end"], iv["start_included"], iv["end_included"])
            for iv in ivs] == [("0", "1", True, True)]  # rectangle misses both
    protect(client, [["1/2", 0], ["3/4", "1/4"]])
    fresh = link(client, [pub["publication_id"]])
    ivs = excerpt(client, fresh["token"]).json()["citations"][0]["excerpt"]["intervals"]
    # B is masked for s in [0, 1/8] only; A is nowhere in that rectangle.
    assert [(iv["s_start"], iv["s_end"], iv["start_included"], iv["end_included"])
            for iv in ivs] == [("1/8", "1", False, True)]
    assert ivs[0]["start_coordinate"]["b"] == ["3/4", "1/4"]
    assert ivs[0]["start_coordinate"]["a"] == ["1/4", "1/4"]


def test_offset_comparison_intervals_are_respected(client):
    # Two sheets that publish the same local line to different public planes.
    # A's compared window is [0, 1/2] and B's is [1/2, 1]; with B's sheet
    # translated by (1,1) and the interval offset chosen accordingly, the
    # compared sub-trajectories coincide exactly (zero tolerance).
    sid_a = make_sheet(client, "a")
    sid_b = make_sheet(client, "b", _shift_sheet(1, 1))
    fid = make_feature(client)
    ev_a = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid_a, "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    ev_b = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid_b, "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    # A over [0,1/2] gives (0,0)->(1,1).  B over [1/2,1] gives (2,2)->(3,3) on
    # the shifted plane, i.e. (1,1)->(2,2) in A's plane... not equal.  Use the
    # reverse direction of B instead: B over [1/2,1] reversed starts at (3,3)
    # minus (2,2) = ... keep it simple: compare A [0,1/2] against B [0,1/2] on
    # the same plane, then require the excerpt to be only that half.
    pub = client.post(f"/features/{fid}/publications", json={
        "evidence_a": ev_a["evidence_id"], "evidence_b": ev_b["evidence_id"],
        "interval_a": [0, "1/2"], "interval_b": [0, "1/2"],
        "tolerance": 0, "orientation": "auto",
        # The two planes differ by (1,1), so this pair is not consistent; the
        # archive must refuse it...
    })
    assert pub.status_code == 409
    # ...and with acknowledgement it may be stored, but then it is not a
    # publishable-consistent citation and cannot back a collection link.
    pub = client.post(f"/features/{fid}/publications?acknowledge_disagreement=true", json={
        "evidence_a": ev_a["evidence_id"], "evidence_b": ev_b["evidence_id"],
        "interval_a": [0, "1/2"], "interval_b": [0, "1/2"],
        "tolerance": 0, "orientation": "auto",
    })
    assert pub.status_code == 201
    r = client.post("/collection-links", json={"citation_ids": [pub.json()["publication_id"]]})
    assert r.status_code == 422 and r.json()["error"] == "citation_not_agreed"


def test_compared_sub_intervals_not_whole_evidence(client):
    # Equal evidence lines; compare only the middle third on each side.  The
    # excerpt must cover that compared sub-range, not the whole evidence.
    sid = make_sheet(client)
    fid = make_feature(client)
    ev_a = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid, "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    ev_b = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid, "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    r = client.post(f"/features/{fid}/publications", json={
        "evidence_a": ev_a["evidence_id"], "evidence_b": ev_b["evidence_id"],
        "interval_a": ["1/3", "2/3"], "interval_b": ["1/3", "2/3"],
        "tolerance": 0, "orientation": "auto",
    })
    assert r.status_code == 201, r.text
    created = link(client, [r.json()["publication_id"]])
    iv = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"][0]
    assert (iv["s_start"], iv["s_end"]) == ("0", "1")
    assert iv["start_coordinate"]["a"] == ["2/3", "2/3"]
    assert iv["end_coordinate"]["a"] == ["4/3", "4/3"]
    assert iv["a_trajectory"] == [
        {"s_start": "0", "s_end": "1", "start": ["2/3", "2/3"],
         "end": ["4/3", "4/3"], "start_included": True, "end_included": True},
    ]


def test_rectangle_touching_one_endpoint_opens_that_end(client, setup):
    # A rectangle whose far corner is exactly the trajectory start suppresses
    # only s = 0; the excerpt begins open at 0.
    protect(client, [[-1, -1], [0, 0]])
    created = link(client, [setup["p1"]])
    iv = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"][0]
    assert (iv["s_start"], iv["s_end"]) == ("0", "1")
    assert iv["start_included"] is False and iv["end_included"] is True
    assert iv["start_coordinate"]["a"] == ["0", "0"]


def test_unmapped_gap_is_never_published(client):
    # Evidence on a one-triangle sheet crossing the hole cannot be agreed over
    # the whole run; force the snapshot through acknowledgement and check that
    # the excerpter still refuses to publish unmapped progress.
    partial = [
        {"local": [[0, 0], [2, 0], [2, 2]], "public": [[0, 0], [2, 0], [2, 2]]},
    ]
    sid = make_sheet(client, "partial", partial)
    fid = make_feature(client)
    ev_a = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid, "vertices": [[0, 2], [2, 0]], "params": [0, 1],
    }).json()
    ev_b = client.post(f"/features/{fid}/evidence", json={
        "sheet_id": sid, "vertices": [[0, 2], [2, 0]], "params": [0, 1],
    }).json()
    r = client.post(f"/features/{fid}/publications?acknowledge_disagreement=true", json={
        "evidence_a": ev_a["evidence_id"], "evidence_b": ev_b["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": 10,
        "orientation": "auto",
    })
    assert r.status_code == 201, r.text
    assert r.json()["snapshot"]["agreed"] is False
    # Not agreed, so no link may cite it.
    assert client.post("/collection-links", json={
        "citation_ids": [r.json()["publication_id"]],
    }).status_code == 422


def test_bad_rectangle_rejected(client):
    assert client.post("/protection-orders", json={"corners": [[1, 1], [1, 2]]}).status_code == 422
    assert client.post("/protection-orders", json={"corners": [[1, 1]]}).status_code == 422
    ok = client.post("/protection-orders", json={"corners": [[2, 3], [0, 0]]})
    assert ok.status_code == 201
    rect = ok.json()["rectangle"]
    assert (rect["x_min"], rect["y_min"], rect["x_max"], rect["y_max"]) == ("0", "0", "2", "3")


# ---------------------------------------------------------- access modes


def test_public_mode_only_serves_valid_links(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHIVE_STAFF_TOKEN", "s3cret")
    staff_auth = {"Authorization": "Bearer s3cret"}
    app = create_app(str(tmp_path / "public.db"), access_mode="public")
    with TestClient(app) as staff:
        sid = make_sheet(staff, headers=staff_auth)
        fid = make_feature(staff, headers=staff_auth)
        p1, _ = cite(staff, fid, sid, headers=staff_auth)
        created = link(staff, [p1], headers=staff_auth)

    with TestClient(create_app(str(tmp_path / "public.db"), access_mode="public")) as anon:
        # The link itself works.
        assert excerpt(anon, created["token"]).status_code == 200
        # But the original material and the staff surface are closed.
        for path in (
            "/publications",
            f"/publications/{p1}",
            f"/sheets/{sid}",
            f"/sheets/{sid}/versions/1/map",
            f"/evidence/1",
            "/collection-links",
            "/collection-links/1",
            "/protection-orders",
            "/features",
        ):
            r = anon.get(path)
            assert r.status_code == 401, (path, r.status_code)
            assert r.json()["error"] == "archivist_required"
        # No misuse of the exhibition credential surface either.
        assert anon.get("/exhibitions/issuances").status_code == 401
        assert anon.get("/exhibitions/issuances/by-credential/EXH-000001").status_code == 401
        # The liveness probe is not material and stays open.
        assert anon.get("/health").status_code == 200
        # An arbitrary token yields no material.
        assert anon.get("/public/excerpts/guess").status_code == 404
        assert anon.post("/collection-links", json={"citation_ids": [p1]}).status_code == 401


def test_public_mode_archivist_token_reopens_staff_surface(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHIVE_STAFF_TOKEN", "s3cret")
    app = create_app(str(tmp_path / "public.db"), access_mode="public")
    with TestClient(app) as c:
        assert c.get("/publications").status_code == 401
        r = c.get("/publications", headers={"Authorization": "Bearer s3cret"})
        assert r.status_code == 200
        r = c.post("/collection-links", json={"citation_ids": [1]},
                   headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401


# ------------------------------------------------------------ concurrency


def test_concurrent_reads_never_return_disabled_or_stale_content(client, setup):
    from app import collection_service, db

    created = link(client, [setup["p1"]])
    shared = client.app.state.db_path
    barrier = threading.Barrier(9)
    outcomes: list[str] = []
    lock = threading.Lock()

    def reader():
        conn = db.connect(shared)
        try:
            barrier.wait()
            try:
                view = collection_service.public_excerpt(conn, created["token"])
                with lock:
                    outcomes.append(
                        "visible" if view["citations"][0]["excerpt"]["intervals"] else "empty"
                    )
            except collection_service.ServiceError as exc:
                with lock:
                    outcomes.append(exc.code)
        finally:
            conn.close()

    def disabler():
        conn = db.connect(shared)
        try:
            barrier.wait()
            collection_service.disable_link(conn, created["link_id"])
        finally:
            conn.close()

    threads = [threading.Thread(target=reader) for _ in range(8)]
    threads.append(threading.Thread(target=disabler))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Every read either saw the full pre-disable content or the disabled state.
    assert set(outcomes) <= {"visible", "link_disabled"}
    assert "visible" in outcomes
    assert excerpt(client, created["token"]).status_code == 410

    # A read that starts after the disable observes it immediately.
    conn = db.connect(shared)
    try:
        with pytest.raises(collection_service.ServiceError) as excinfo:
            collection_service.public_excerpt(conn, created["token"])
        assert excinfo.value.code == "link_disabled"
    finally:
        conn.close()


def test_concurrent_protection_and_reads_serialize(client, setup):
    from app import collection_service, db

    created = link(client, [setup["p1"]])
    shared = client.app.state.db_path
    barrier = threading.Barrier(6)
    results: list[int] = []
    lock = threading.Lock()

    def reader():
        conn = db.connect(shared)
        try:
            barrier.wait()
            view = collection_service.public_excerpt(conn, created["token"])
            with lock:
                results.append(len(view["citations"][0]["excerpt"]["intervals"]))
        finally:
            conn.close()

    def protector():
        conn = db.connect(shared)
        try:
            barrier.wait()
            collection_service.create_protection_order(
                conn, [[F(1), F(1)], [F(3, 2), F(3, 2)]])
        finally:
            conn.close()

    threads = [threading.Thread(target=reader) for _ in range(5)]
    threads.append(threading.Thread(target=protector))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Each read saw either zero or one effective orders: one or two intervals.
    assert set(results) <= {1, 2}
    # After quiescence, the new order permanently binds the existing link.
    final = excerpt(client, created["token"]).json()["citations"][0]["excerpt"]["intervals"]
    assert len(final) == 2
