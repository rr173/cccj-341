"""Tests for exhibition authorization issuing.

Builds the minimum archive fixtures (sheets, evidence, immutable publications)
and exercises grants, pending/waitlist retention, safe issuing, withdrawal,
revocation and concurrent requests.
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "archive.db"))
    with TestClient(app) as c:
        yield c


SQUARE = [
    {"local": [[0, 0], [2, 0], [2, 2]], "public": [[0, 0], [2, 0], [2, 2]]},
    {"local": [[0, 0], [2, 2], [0, 2]], "public": [[0, 0], [2, 2], [0, 2]]},
]


def make_publication(client, sheet_id, feature_id, label_sheet, vertices=((0, 0), (2, 2))):
    s = client.post("/sheets", json={"name": label_sheet, "triangles": SQUARE}).json()
    ev = client.post(
        f"/features/{feature_id}/evidence",
        json={"sheet_id": s["sheet_id"], "vertices": [list(v) for v in vertices], "params": [0, 1]},
    ).json()
    # Need a second distinct evidence record to publish.
    other = client.post(
        f"/features/{feature_id}/evidence",
        json={"sheet_id": sheet_id, "vertices": [list(v) for v in vertices], "params": [0, 1]},
    ).json()
    pub = client.post(
        f"/features/{feature_id}/publications",
        json={
            "evidence_a": ev["evidence_id"], "evidence_b": other["evidence_id"],
            "interval_a": [0, 1], "interval_b": [0, 1],
            "tolerance": 0, "orientation": "auto",
        },
    )
    assert pub.status_code == 201, pub.text
    return pub.json()["publication_id"], s["sheet_id"]


@pytest.fixture()
def citations(client):
    base = client.post("/sheets", json={"name": "base", "triangles": SQUARE}).json()
    fid = client.post("/features", json={"name": "f"}).json()["id"]
    p1, s1 = make_publication(client, base["sheet_id"], fid, "p1-sheet")
    p2, s2 = make_publication(client, base["sheet_id"], fid, "p2-sheet")
    p3, s3 = make_publication(client, base["sheet_id"], fid, "p3-sheet")
    return {"feature": fid, "base_sheet": base["sheet_id"],
            "p1": p1, "p2": p2, "p3": p3,
            "p1_sheet": s1, "p2_sheet": s2, "p3_sheet": s3}


def grant(client, **overrides):
    body = {
        "holder": "r", "citation_ids": [1], "venues": ["M"],
        "valid_from": "2026-05-01", "valid_until": "2026-06-01", "quota": 1,
    }
    body.update(overrides)
    r = client.post("/authorizations", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def apply(client, **overrides):
    body = {
        "venue": "M", "start_date": "2026-05-01", "end_date": "2026-05-11",
        "citation_ids": [1],
    }
    body.update(overrides)
    r = client.post("/exhibitions/applications", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def status(client, app_id):
    return client.get(f"/exhibitions/applications/{app_id}").json()["status"]


# ------------------------------------------------------------- validation


def test_input_validation(client, citations):
    p1 = citations["p1"]
    assert client.post("/exhibitions/applications", json={
        "venue": "M", "start_date": "2026-05-01", "end_date": "2026-05-01",
        "citation_ids": [p1],
    }).status_code == 422
    assert client.post("/exhibitions/applications", json={
        "venue": "M", "start_date": "2026-05-11", "end_date": "2026-05-01",
        "citation_ids": [p1],
    }).status_code == 422
    assert client.post("/exhibitions/applications", json={
        "venue": "M", "start_date": "2026-05-01", "end_date": "2026-05-11",
        "citation_ids": [p1, p1],
    }).status_code == 422
    r = client.post("/exhibitions/applications", json={
        "venue": "M", "start_date": "2026-05-01", "end_date": "2026-05-11",
        "citation_ids": [9999],
    })
    assert r.status_code == 422 and r.json()["error"] == "citation_not_found"
    r = client.post("/authorizations", json={
        "citation_ids": [p1, p1], "venues": ["M"],
        "valid_from": "2026-05-01", "valid_until": "2026-06-01", "quota": 1,
    })
    assert r.status_code == 422
    r = client.post("/authorizations", json={
        "citation_ids": [p1], "venues": ["M", "M"],
        "valid_from": "2026-05-01", "valid_until": "2026-06-01", "quota": 1,
    })
    assert r.status_code == 422
    r = client.post("/authorizations", json={
        "citation_ids": [p1], "venues": ["M"],
        "valid_from": "2026-05-01", "valid_until": "2026-06-01", "quota": 0,
    })
    assert r.status_code == 422
    r = client.post("/authorizations", json={
        "citation_ids": [4242], "venues": ["M"],
        "valid_from": "2026-05-01", "valid_until": "2026-06-01", "quota": 1,
    })
    assert r.status_code == 422 and r.json()["error"] == "citation_not_found"


# -------------------------------------------------- issuable / waitlist core


def test_waitlist_when_quota_insufficient_and_reuse_when_disjoint(client, citations):
    p1 = citations["p1"]
    grant(client, citation_ids=[p1], quota=1)
    a1 = apply(client, citation_ids=[p1])
    assert status(client, a1["application_id"]) == "issuable"
    # Same window, same single citation, quota 1: the two runs overlap.
    a2 = apply(client, citation_ids=[p1])
    assert status(client, a2["application_id"]) == "waitlist"
    # A disjoint run reuses the same slots: half-open boundary day 5-11 is free.
    a3 = apply(client, start_date="2026-05-11", end_date="2026-05-21", citation_ids=[p1])
    assert status(client, a3["application_id"]) == "issuable"


def test_each_citation_needs_one_grant_for_whole_run(client, citations):
    p1 = citations["p1"]
    # Two grants split the window: neither alone covers the whole run.
    grant(client, citation_ids=[p1], valid_from="2026-05-01", valid_until="2026-05-06")
    grant(client, citation_ids=[p1], valid_from="2026-05-06", valid_until="2026-06-01")
    a = apply(client, citation_ids=[p1])
    assert status(client, a["application_id"]) == "waitlist"
    # A grant ending exactly on the exhibition end day covers it (end excluded).
    grant(client, citation_ids=[p1], valid_from="2026-05-01", valid_until="2026-05-11")
    assert status(client, a["application_id"]) == "issuable"
    # A grant ending one day earlier does not.
    client.post("/authorizations", json={
        "citation_ids": [p1], "venues": ["M"],
        "valid_from": "2026-05-01", "valid_until": "2026-05-10", "quota": 1,
    })
    b = apply(client, citation_ids=[p1])
    # b is still issuable thanks to the exact-boundary grant; the short one must
    # never be selected as partial coverage. Check its eligibility indirectly:
    # withdraw the good grant and b (plus a) must go waitlist.
    ids = client.get("/authorizations").json()
    good = next(g for g in ids if g["valid_until"] == "2026-05-11")
    client.post(f"/authorizations/{good['authorization_id']}/withdraw")
    assert status(client, b["application_id"]) == "waitlist"


def test_venue_mismatch_keeps_application_waitlist(client, citations):
    p1 = citations["p1"]
    grant(client, citation_ids=[p1], venues=["HALL_A"])
    a = apply(client, venue="HALL_B", citation_ids=[p1])
    assert status(client, a["application_id"]) == "waitlist"
    grant(client, citation_ids=[p1], venues=["HALL_A", "HALL_B"])
    assert status(client, a["application_id"]) == "issuable"


def test_greedy_retention_skips_waitlist_and_redecides_on_facts(client, citations):
    p1, p2 = citations["p1"], citations["p2"]
    g1 = grant(client, citation_ids=[p1], quota=1)
    # A1 needs p2 too, which no grant covers yet -> waitlist, must not block A2.
    a1 = apply(client, citation_ids=[p1, p2])
    a2 = apply(client, citation_ids=[p1])
    assert status(client, a1["application_id"]) == "waitlist"
    assert status(client, a2["application_id"]) == "issuable"
    # A new grant makes A1 feasible; re-decision follows acceptance order:
    # A1 is retained first and consumes g1, so A2 drops to waitlist.
    grant(client, citation_ids=[p2], quota=1)
    assert status(client, a1["application_id"]) == "issuable"
    assert status(client, a2["application_id"]) == "waitlist"
    # Revoking the waitlisted A1 changes nothing; revoking an issuable app frees.
    client.post(f"/exhibitions/applications/{a1['application_id']}/revoke")
    assert status(client, a2["application_id"]) == "issuable"
    # g1 withdrawal now pushes A2 to waitlist again.
    client.post(f"/authorizations/{g1['authorization_id']}/withdraw")
    assert status(client, a2["application_id"]) == "waitlist"


# ---------------------------------------------------------------- issuing


def test_issue_records_snapshot_and_credential_is_stable(client, citations):
    p1, p2, p3 = citations["p1"], citations["p2"], citations["p3"]
    grant(client, citation_ids=[p1, p2, p3], quota=3)
    a = apply(client, citation_ids=[p3, p1, p2])  # stored order preserved
    r = client.post(f"/exhibitions/applications/{a['application_id']}/issue")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["credential_no"] == f"EXH-{body['issuance_id']:06d}"
    assert body["venue"] == "M"
    assert body["start_date"] == "2026-05-01" and body["end_date"] == "2026-05-11"
    # Entries are ordered by citation id and each names the grant used.
    assert [e["position"] for e in body["entries"]] == [0, 1, 2]
    assert [e["citation_id"] for e in body["entries"]] == sorted([p1, p2, p3])
    assert all(e["authorization"]["authorization_id"] == 1 for e in body["entries"])
    # The credential is retrievable by its stable number.
    again = client.get(f"/exhibitions/issuances/by-credential/{body['credential_no']}")
    assert again.status_code == 200 and again.json()["credential_no"] == body["credential_no"]
    # The application now reports issued, with the issuance embedded.
    view = client.get(f"/exhibitions/applications/{a['application_id']}").json()
    assert view["status"] == "issued" and view["status_text"] == "已签发"
    assert view["issuance"]["credential_no"] == body["credential_no"]
    # Original publication version snapshot is embedded per entry.
    entry = body["entries"][0]
    assert entry["citation"]["snapshot"]["evidence"][0]["sheet_version"] == 1


def test_citation_still_resolves_at_published_version_after_recalibration(client, citations):
    p1 = citations["p1"]
    grant(client, citation_ids=[p1], quota=1)
    a = apply(client, citation_ids=[p1])
    issued = client.post(f"/exhibitions/applications/{a['application_id']}/issue").json()
    # Recalibrate the sheet bound by the published citation.
    sheet_id = citations["p1_sheet"]
    client.post(f"/sheets/{sheet_id}/versions", json={"triangles": [
        {"local": [[0, 0], [2, 0], [2, 2]], "public": [[5, 5], [7, 5], [7, 7]]},
        {"local": [[0, 0], [2, 2], [0, 2]], "public": [[5, 5], [7, 7], [5, 7]]},
    ]})
    cred = client.get(
        f"/exhibitions/issuances/by-credential/{issued['credential_no']}"
    ).json()
    snap = cred["entries"][0]["citation"]["snapshot"]
    assert snap["evidence"][0]["sheet_version"] == 1
    assert snap["evidence"][0]["vertices"] == [["0", "0"], ["2", "2"]]


def test_retry_issue_returns_same_credential(client, citations):
    p1 = citations["p1"]
    grant(client, citation_ids=[p1], quota=1)
    a = apply(client, citation_ids=[p1])
    first = client.post(f"/exhibitions/applications/{a['application_id']}/issue")
    second = client.post(f"/exhibitions/applications/{a['application_id']}/issue")
    assert first.status_code == 201 and second.status_code == 200
    assert first.json()["issuance_id"] == second.json()["issuance_id"]
    assert first.json()["credential_no"] == second.json()["credential_no"]
    assert len(client.get("/exhibitions/issuances").json()) == 1


def test_issue_waitlist_fails_without_half_state(client, citations):
    p1 = citations["p1"]
    grant(client, citation_ids=[p1], quota=1)
    apply(client, citation_ids=[p1])  # consumes the only slot once issued later
    blocked = apply(client, citation_ids=[p1])
    r = client.post(f"/exhibitions/applications/{blocked['application_id']}/issue")
    assert r.status_code == 409 and r.json()["error"] == "not_issuable"
    assert client.get("/exhibitions/issuances").json() == []
    view = client.get(f"/exhibitions/applications/{blocked['application_id']}").json()
    assert view["status"] == "waitlist"


def test_lexicographically_smallest_safe_assignment(client, citations):
    # App A (p1,p2) and app B (p1), identical window.
    # g1: p1, quota 1; g2: p1+p2, quota 1; g3: p2, quota 1.
    # The naive lex-min for A would be (p1->g1, p2->g2), but that strands B:
    # both p1-capable grants are full. The smallest *safe* sequence is
    # (p1->g1, p2->g3), leaving g2 for B.
    p1, p2 = citations["p1"], citations["p2"]
    grant(client, holder="g1", citation_ids=[p1], quota=1)
    grant(client, holder="g2", citation_ids=[p1, p2], quota=1)
    grant(client, holder="g3", citation_ids=[p2], quota=1)
    a = apply(client, citation_ids=[p1, p2])
    b = apply(client, citation_ids=[p1])
    assert status(client, a["application_id"]) == "issuable"
    assert status(client, b["application_id"]) == "issuable"
    issued = client.post(
        f"/exhibitions/applications/{a['application_id']}/issue"
    ).json()
    alloc = {e["citation_id"]: e["authorization"]["authorization_id"]
             for e in issued["entries"]}
    assert alloc == {p1: 1, p2: 3}
    # B remains issuable and can now be fixed onto g2.
    assert status(client, b["application_id"]) == "issuable"
    b_issued = client.post(
        f"/exhibitions/applications/{b['application_id']}/issue"
    ).json()
    assert b_issued["entries"][0]["authorization"]["authorization_id"] == 2


def test_pure_lexicographic_order_when_all_choices_safe(client, citations):
    p1, p2 = citations["p1"], citations["p2"]
    grant(client, holder="g1", citation_ids=[p1, p2], quota=2)
    grant(client, holder="g2", citation_ids=[p1, p2], quota=2)
    a = apply(client, citation_ids=[p2, p1])
    issued = client.post(
        f"/exhibitions/applications/{a['application_id']}/issue"
    ).json()
    # Entries sorted by citation id (p1 then p2); both pick grant 1 first.
    assert [e["authorization"]["authorization_id"] for e in issued["entries"]] == [1, 1]


# --------------------------------------------------------- withdrawal rules


def test_withdrawal_blocks_new_issues_but_preserves_recorded_occupancy(client, citations):
    p1 = citations["p1"]
    g = grant(client, citation_ids=[p1], quota=1)
    a = apply(client, citation_ids=[p1])
    issued = client.post(
        f"/exhibitions/applications/{a['application_id']}/issue"
    ).json()
    # A disjoint run could reuse g1's slots; another overlapping app cannot.
    overlap = apply(client, citation_ids=[p1])
    assert status(client, overlap["application_id"]) == "waitlist"
    client.post(f"/authorizations/{g['authorization_id']}/withdraw")
    # Withdrawal is idempotent and hides the grant from the active list.
    client.post(f"/authorizations/{g['authorization_id']}/withdraw")
    active = client.get("/authorizations?include_withdrawn=false").json()
    assert all(x["authorization_id"] != g["authorization_id"] for x in active)
    # A fresh disjoint application cannot use the withdrawn grant either.
    later = apply(client, start_date="2026-05-11", end_date="2026-05-21",
                  citation_ids=[p1])
    assert status(client, later["application_id"]) == "waitlist"
    # The issued credential keeps its original grant and marks it withdrawn.
    cred = client.get(
        f"/exhibitions/issuances/by-credential/{issued['credential_no']}"
    ).json()
    used = cred["entries"][0]["authorization"]
    assert used["authorization_id"] == g["authorization_id"]
    assert used["currently_withdrawn"] is True
    # Recorded occupancy still counts: a replacement grant covering only the
    # later disjoint window frees that app but cannot revive the overlap.
    grant(client, citation_ids=[p1], quota=1,
          valid_from="2026-05-11", valid_until="2026-06-01")
    assert status(client, later["application_id"]) == "issuable"
    assert status(client, overlap["application_id"]) == "waitlist"


def test_revoked_applications_are_distinct_and_filterable(client, citations):
    p1 = citations["p1"]
    grant(client, citation_ids=[p1], quota=1)
    a = apply(client, citation_ids=[p1])
    client.post(f"/exhibitions/applications/{a['application_id']}/revoke")
    view = client.get(f"/exhibitions/applications/{a['application_id']}").json()
    assert view["status"] == "revoked" and view["status_text"] == "撤销"
    # Cannot issue a revoked application.
    assert client.post(
        f"/exhibitions/applications/{a['application_id']}/issue"
    ).status_code == 409
    # Cannot revoke an issued one.
    b = apply(client, citation_ids=[p1])
    client.post(f"/exhibitions/applications/{b['application_id']}/issue")
    r = client.post(f"/exhibitions/applications/{b['application_id']}/revoke")
    assert r.status_code == 409 and r.json()["error"] == "application_already_issued"
    # The four states are distinguishable through the filtered listing.
    for name in ("waitlist", "issuable", "revoked", "issued"):
        rows = client.get(f"/exhibitions/applications?status={name}").json()
        assert all(row["status"] == name for row in rows)


def test_unknown_resources_return_404(client):
    assert client.get("/exhibitions/applications/99").status_code == 404
    assert client.get("/exhibitions/issuances/99").status_code == 404
    assert client.get(
        "/exhibitions/issuances/by-credential/EXH-000099"
    ).status_code == 404
    assert client.get("/authorizations/99").status_code == 404
    assert client.post("/authorizations/99/withdraw").status_code == 404


# --------------------------------------------------------------- concurrency


def test_concurrent_issues_serialize_to_one_credential(client, citations):
    from app import db, exhibition_service as exh

    p1 = citations["p1"]
    grant(client, citation_ids=[p1], quota=1)
    a = apply(client, citation_ids=[p1])
    app_id = a["application_id"]

    # The HTTP TestClient serializes requests in one portal; exercise true
    # concurrency at the service layer with one connection per thread, all
    # pointed at the database the HTTP client already wrote to.
    shared_path = client.app.state.db_path
    results: list[tuple[object, object]] = []
    barrier = threading.Barrier(8)
    errors: list[Exception] = []

    def worker():
        conn = db.connect(shared_path)
        try:
            barrier.wait()
            try:
                view, already = exh.issue_application(conn, app_id)
                results.append((200 if already else 201, view["issuance_id"]))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    statuses = sorted(code for code, _ in results)
    assert statuses == [200] * 7 + [201]
    assert len({iid for _, iid in results}) == 1
    assert len(client.get("/exhibitions/issuances").json()) == 1


def test_concurrent_issue_and_withdrawal_never_overcommit(client, citations):
    from app import db, exhibition_service as exh

    p1, p2 = citations["p1"], citations["p2"]
    g1 = grant(client, citation_ids=[p1], quota=1)
    g2 = grant(client, citation_ids=[p2], quota=1)
    apps = [apply(client, citation_ids=[p1, p2]) for _ in range(6)]
    app_ids = [a["application_id"] for a in apps]
    shared_path = client.app.state.db_path
    outcomes: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(7)

    def issue(idx):
        conn = db.connect(shared_path)
        try:
            barrier.wait()
            try:
                _, already = exh.issue_application(conn, app_ids[idx])
                with lock:
                    outcomes.append("retry" if already else "issued")
            except exh.ServiceError as exc:
                with lock:
                    outcomes.append(exc.code)
        finally:
            conn.close()

    def withdraw():
        conn = db.connect(shared_path)
        try:
            barrier.wait()
            for gid in (g1["authorization_id"], g2["authorization_id"]):
                try:
                    exh.withdraw_authorization(conn, gid)
                except exh.ServiceError:  # pragma: no cover
                    pass
        finally:
            conn.close()

    threads = [threading.Thread(target=issue, args=(i,)) for i in range(6)]
    threads.append(threading.Thread(target=withdraw))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # At most one issue could land before both grants were withdrawn.
    assert outcomes.count("issued") + outcomes.count("retry") <= 1
    issuances = client.get("/exhibitions/issuances").json()
    assert len(issuances) <= 1
    for iss in issuances:
        assert len(iss["entries"]) == 2
        grants_used = {e["authorization"]["authorization_id"] for e in iss["entries"]}
        assert len(grants_used) == 2
    # Every application still has a well-defined single state.
    for app in apps:
        st = client.get(f"/exhibitions/applications/{app['application_id']}").json()["status"]
        assert st in {"issuable", "waitlist", "revoked", "issued"}
