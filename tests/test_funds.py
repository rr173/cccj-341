"""Tests for the exhibition funds ledger.

Fixtures build real issued credentials first (a grant, an application and an
issue), because accounts can only be opened against a signed credential.
Money is always integer fen.
"""

from __future__ import annotations

import threading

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


def _publication(client, feature_id, name):
    sheet = client.post("/sheets", json={"name": name, "triangles": SQUARE}).json()
    a = client.post("/features/{}/evidence".format(feature_id), json={
        "sheet_id": sheet["sheet_id"], "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    b = client.post("/features/{}/evidence".format(feature_id), json={
        "sheet_id": sheet["sheet_id"], "vertices": [[0, 0], [2, 2]], "params": [0, 1],
    }).json()
    r = client.post("/features/{}/publications".format(feature_id), json={
        "evidence_a": a["evidence_id"], "evidence_b": b["evidence_id"],
        "interval_a": [0, 1], "interval_b": [0, 1], "tolerance": 0,
    })
    assert r.status_code == 201, r.text
    return r.json()["publication_id"]


def _issue(client, venue, citation_ids, tag):
    feature = client.post("/features", json={"name": tag}).json()["id"]
    client.post("/authorizations", json={
        "holder": tag, "citation_ids": citation_ids, "venues": [venue],
        "valid_from": "2026-05-01", "valid_until": "2026-06-01", "quota": 1,
    })
    app = client.post("/exhibitions/applications", json={
        "venue": venue, "start_date": "2026-05-01", "end_date": "2026-05-11",
        "citation_ids": citation_ids,
    }).json()
    r = client.post("/exhibitions/applications/{}/issue".format(app["application_id"]))
    assert r.status_code == 201, r.text
    return r.json()["credential_no"]


@pytest.fixture()
def shows(client):
    """Three issued exhibitions: two at venue M, one at venue N."""
    cid1 = _publication(client, client.post("/features", json={"name": "f1"}).json()["id"], "s1")
    cid2 = _publication(client, client.post("/features", json={"name": "f2"}).json()["id"], "s2")
    cid3 = _publication(client, client.post("/features", json={"name": "f3"}).json()["id"], "s3")
    m1 = _issue(client, "M", [cid1], "m1")
    m2 = _issue(client, "M", [cid2], "m2")
    n1 = _issue(client, "N", [cid3], "n1")
    return {"M1": m1, "M2": m2, "N1": n1}


def open_account(client, credential_no):
    r = client.post("/funds/accounts", json={"credential_no": credential_no})
    assert r.status_code == 201, r.text
    return r.json()


def account(client, credential_no):
    return client.get("/funds/accounts/{}".format(credential_no)).json()


def receipt(client, no, amount, credential_no):
    r = client.post("/funds/receipts", json={
        "receipt_no": no, "amount": amount, "initial_credential_no": credential_no,
    })
    assert r.status_code == 201, r.text
    return r.json()


def transfer(client, no, receipt_no, src, dst, amount):
    return client.post("/funds/transfers", json={
        "transfer_no": no, "receipt_no": receipt_no,
        "from_credential_no": src, "to_credential_no": dst, "amount": amount,
    })


def reserve(client, no, credential_no, amount, note=None):
    return client.post("/funds/fees", json={
        "fee_no": no, "credential_no": credential_no, "amount": amount, "note": note,
    })


# --------------------------------------------------------------- accounts


def test_account_requires_issued_credential_and_is_single(client, shows):
    r = client.post("/funds/accounts", json={"credential_no": "EXH-999999"})
    assert r.status_code == 404 and r.json()["error"] == "credential_not_found"
    first = open_account(client, shows["M1"])
    assert first["venue"] == "M" and first["available"] == 0
    again = client.post("/funds/accounts", json={"credential_no": shows["M1"]})
    assert again.status_code == 200
    assert again.json()["account_id"] == first["account_id"]
    assert len([a for a in client.get("/funds/accounts").json() if a["venue"] == "M"]) == 1


def test_amounts_must_be_positive_integer_fen(client, shows):
    open_account(client, shows["M1"])
    for bad in (0, -5, 1.5, "10.5"):
        r = client.post("/funds/receipts", json={
            "receipt_no": "R0", "amount": bad, "initial_credential_no": shows["M1"],
        })
        assert r.status_code == 422, (bad, r.text)
    assert receipt(client, "R1", 10, shows["M1"])["amount"] == 10


# --------------------------------------------------- receipts and transfers


def test_receipt_credits_initial_exhibition(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    view = receipt(client, "R1", 10000, shows["M1"])
    assert view["venue"] == "M" and view["initial_credential_no"] == shows["M1"]
    assert account(client, shows["M1"])["available"] == 10000
    assert account(client, shows["M2"])["available"] == 0
    dist = client.get("/funds/receipts/R1").json()["distribution"]
    assert dist == [{"account_id": 1, "credential_no": shows["M1"], "amount": 10000}]


def test_transfer_between_two_exhibitions_same_venue(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 10000, shows["M1"])
    r = transfer(client, "T1", "R1", shows["M1"], shows["M2"], 4000)
    assert r.status_code == 201, r.text
    assert account(client, shows["M1"])["receipts_total"] == 6000
    assert account(client, shows["M2"])["receipts_total"] == 4000
    # The receipt's frozen distribution still sums to its amount.
    dist = client.get("/funds/receipts/R1").json()["distribution"]
    assert sum(d["amount"] for d in dist) == 10000


def test_transfer_limits_attribution_and_available(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 10000, shows["M1"])
    r = transfer(client, "T1", "R1", shows["M1"], shows["M2"], 10001)
    assert r.status_code == 409 and r.json()["error"] == "transfer_exceeds_attribution"
    assert transfer(client, "T2", "R1", shows["M1"], shows["M2"], 6000).status_code == 201
    # Only 4000 of R1 remains attributed to M1.
    r = transfer(client, "T3", "R1", shows["M1"], shows["M2"], 4001)
    assert r.status_code == 409 and r.json()["error"] == "transfer_exceeds_attribution"
    # Chained: money moved to M2 can be moved onwards, bounded by R1 attribution
    # there and by the destination's available amount.
    assert transfer(client, "T4", "R1", shows["M2"], shows["M1"], 6000).status_code == 201
    assert account(client, shows["M1"])["receipts_total"] == 10000


def test_transfer_cannot_exceed_source_available(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 10000, shows["M1"])
    # Spend most of M1's money: only 3000 remains available to transfer.
    assert reserve(client, "F1", shows["M1"], 7000).status_code == 201
    r = transfer(client, "T1", "R1", shows["M1"], shows["M2"], 3001)
    assert r.status_code == 409 and r.json()["error"] == "transfer_exceeds_available"
    assert transfer(client, "T2", "R1", shows["M1"], shows["M2"], 3000).status_code == 201


def test_transfer_venue_and_account_rules(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["N1"])
    receipt(client, "R1", 5000, shows["M1"])
    assert transfer(client, "T1", "R1", shows["M1"], shows["N1"], 100).status_code == 422
    assert transfer(client, "T2", "R1", shows["M1"], shows["M1"], 100).status_code == 422
    assert transfer(client, "T3", "R9", shows["M1"], shows["M1"], 100).status_code == 404


# ------------------------------------------------------------------- fees


def test_fee_full_reservation_pay_and_cancel(client, shows):
    open_account(client, shows["M1"])
    receipt(client, "R1", 10000, shows["M1"])
    r = reserve(client, "F1", shows["M1"], 4000)
    assert r.status_code == 201 and r.json()["status"] == "reserved"
    assert account(client, shows["M1"])["available"] == 6000
    # Full amount must be available, not just part.
    assert reserve(client, "F2", shows["M1"], 7000).status_code == 409
    assert client.post("/funds/fees/F1/pay").json()["status"] == "paid"
    assert account(client, shows["M1"])["paid_total"] == 4000
    assert account(client, shows["M1"])["available"] == 6000
    # A paid fee cannot be cancelled.
    assert client.post("/funds/fees/F1/cancel").status_code == 409
    assert reserve(client, "F3", shows["M1"], 5000).status_code == 201
    assert client.post("/funds/fees/F3/cancel").json()["status"] == "cancelled"
    assert account(client, shows["M1"])["reserved_total"] == 0
    history = client.get("/funds/fees", params={"credential_no": shows["M1"]}).json()
    assert [f["status"] for f in history] == ["paid", "cancelled"]
    assert history[0]["paid_at"] is not None


# --------------------------------------------------------------- reversal


def test_reversal_creates_arrears_and_keeps_paid_fee(client, shows):
    open_account(client, shows["M1"])
    receipt(client, "R1", 5000, shows["M1"])
    assert reserve(client, "F1", shows["M1"], 3000).status_code == 201
    client.post("/funds/fees/F1/pay")
    r = client.post("/funds/receipts/R1/reverse", json={"reversal_no": "V1"})
    assert r.status_code == 201, r.text
    view = account(client, shows["M1"])
    assert view["receipts_total"] == 0
    assert view["paid_total"] == 3000
    assert view["available"] == -3000 and view["arrears"] == 3000
    fee = client.get("/funds/fees/F1").json()
    assert fee["status"] == "paid"  # paid fee stays with the exhibition
    # A later receipt covers the arrears.
    receipt(client, "R2", 3000, shows["M1"])
    assert account(client, shows["M1"])["available"] == 0
    assert account(client, shows["M1"])["arrears"] == 0


def test_reversal_cancels_reservations_and_blocks_payment(client, shows):
    open_account(client, shows["M1"])
    receipt(client, "R1", 5000, shows["M1"])
    assert reserve(client, "F1", shows["M1"], 5000).status_code == 201
    client.post("/funds/receipts/R1/reverse", json={"reversal_no": "V1"})
    fee = client.get("/funds/fees/F1").json()
    assert fee["status"] == "cancelled"
    assert fee["cancelled_receipt_no"] == "R1"
    assert fee["cancel_reason"] == "receipt_reversed"
    r = client.post("/funds/fees/F1/pay")
    assert r.status_code == 409 and r.json()["error"] == "fee_cancelled"


def test_reversal_spans_every_account_holding_the_receipt(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 9000, shows["M1"])
    assert transfer(client, "T1", "R1", shows["M1"], shows["M2"], 4000).status_code == 201
    assert reserve(client, "F1", shows["M2"], 4000).status_code == 201
    client.post("/funds/receipts/R1/reverse", json={"reversal_no": "V1"})
    assert account(client, shows["M1"])["receipts_total"] == 0
    assert account(client, shows["M2"])["receipts_total"] == 0
    assert client.get("/funds/fees/F1").json()["status"] == "cancelled"


def test_repeated_reversal_deducts_once(client, shows):
    open_account(client, shows["M1"])
    receipt(client, "R1", 5000, shows["M1"])
    first = client.post("/funds/receipts/R1/reverse", json={"reversal_no": "V1"})
    assert first.status_code == 201
    second = client.post("/funds/receipts/R1/reverse", json={"reversal_no": "V2"})
    assert second.status_code == 200
    assert second.json()["reversal"] == first.json()["reversal"]
    assert account(client, shows["M1"])["receipts_total"] == 0


def test_transfer_from_reversed_receipt_rejected(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 5000, shows["M1"])
    client.post("/funds/receipts/R1/reverse", json={"reversal_no": "V1"})
    r = transfer(client, "T1", "R1", shows["M1"], shows["M2"], 1000)
    assert r.status_code == 409 and r.json()["error"] == "receipt_reversed"


def test_reversal_accepts_no_body(client, shows):
    open_account(client, shows["M1"])
    receipt(client, "R1", 5000, shows["M1"])
    r = client.post("/funds/receipts/R1/reverse")
    assert r.status_code == 201 and r.json()["reversed"] is True


# ------------------------------------------------------------ idempotency


def test_resend_same_content_returns_original(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    r1 = receipt(client, "R1", 5000, shows["M1"])
    r2 = client.post("/funds/receipts", json={
        "receipt_no": "R1", "amount": 5000, "initial_credential_no": shows["M1"],
    })
    assert r2.status_code == 200 and r2.json()["receipt_id"] == r1["receipt_id"]
    assert account(client, shows["M1"])["receipts_total"] == 5000  # not doubled

    t1 = transfer(client, "T1", "R1", shows["M1"], shows["M2"], 2000)
    t2 = transfer(client, "T1", "R1", shows["M1"], shows["M2"], 2000)
    assert t2.status_code == 200 and t2.json()["transfer_id"] == t1.json()["transfer_id"]
    assert account(client, shows["M2"])["receipts_total"] == 2000

    f1 = reserve(client, "F1", shows["M2"], 1500)
    f2 = reserve(client, "F1", shows["M2"], 1500)
    assert f2.status_code == 200 and f2.json()["fee_id"] == f1.json()["fee_id"]
    assert account(client, shows["M2"])["reserved_total"] == 1500


def test_conflicting_number_rejected(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 5000, shows["M1"])
    r = client.post("/funds/receipts", json={
        "receipt_no": "R1", "amount": 4000, "initial_credential_no": shows["M1"],
    })
    assert r.status_code == 409 and r.json()["error"] == "receipt_conflict"
    assert transfer(client, "T1", "R1", shows["M1"], shows["M2"], 1000).status_code == 201
    r = transfer(client, "T1", "R1", shows["M2"], shows["M1"], 1000)
    assert r.status_code == 409 and r.json()["error"] == "transfer_conflict"
    assert reserve(client, "F1", shows["M2"], 500).status_code == 201
    r = reserve(client, "F1", shows["M2"], 600)
    assert r.status_code == 409 and r.json()["error"] == "fee_conflict"
    assert r and client.get("/funds/fees/F1").json()["amount"] == 500


def test_failed_operation_leaves_state_unchanged(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 1000, shows["M1"])
    before = client.get("/funds/receipts/R1").json()
    assert transfer(client, "T1", "R1", shows["M1"], shows["M2"], 5000).status_code == 409
    after = client.get("/funds/receipts/R1").json()
    assert after["distribution"] == before["distribution"]
    assert account(client, shows["M1"])["available"] == 1000
    assert account(client, shows["M2"])["available"] == 0


# -------------------------------------------------------------- queries


def test_ledger_shows_receipts_transfers_and_fee_history(client, shows):
    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 8000, shows["M1"])
    transfer(client, "T1", "R1", shows["M1"], shows["M2"], 3000)
    reserve(client, "F1", shows["M1"], 2000)
    client.post("/funds/fees/F1/pay")
    reserve(client, "F2", shows["M1"], 1000)
    client.post("/funds/fees/F2/cancel")
    ledger = client.get("/funds/accounts/{}/ledger".format(shows["M1"])).json()
    assert ledger["account"]["receipts_total"] == 5000
    assert ledger["account"]["available"] == 3000
    assert [r["receipt_no"] for r in ledger["receipts"]] == ["R1"]
    assert [t["transfer_no"] for t in ledger["transfers"]] == ["T1"]
    assert [(f["fee_no"], f["status"]) for f in ledger["fees"]] == [
        ("F1", "paid"), ("F2", "cancelled"),
    ]
    # Reversed and cancelled rows remain queryable.
    client.post("/funds/receipts/R1/reverse", json={"reversal_no": "V1"})
    ledger = client.get("/funds/accounts/{}/ledger".format(shows["M1"])).json()
    assert ledger["receipts"][0]["reversed"] is True
    assert ledger["fees"][1]["status"] == "cancelled"


# ---------------------------------------------------------- persistence


def test_state_survives_restart(client, shows):
    open_account(client, shows["M1"])
    receipt(client, "R1", 5000, shows["M1"])
    reserve(client, "F1", shows["M1"], 2000)
    path = client.app.state.db_path
    with TestClient(create_app(path)) as again:
        assert again.get("/funds/accounts/{}".format(shows["M1"])).json()["available"] == 3000
        assert again.get("/funds/fees/F1").json()["status"] == "reserved"
        assert again.get("/funds/receipts/R1").json()["amount"] == 5000


# ------------------------------------------------------------ concurrency


def test_concurrent_transfers_never_overdraw(client, shows):
    from app import db, funds_service as funds

    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 10000, shows["M1"])
    path = client.app.state.db_path
    outcomes: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker(i):
        conn = db.connect(path)
        try:
            barrier.wait()
            try:
                funds.transfer_funds(conn, "T{}".format(i), "R1",
                                     shows["M1"], shows["M2"], 3000)
                with lock:
                    outcomes.append("ok")
            except funds.ServiceError as exc:
                with lock:
                    outcomes.append(exc.code)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 10000 / 3000 => three transfers can land; a fourth would exceed attribution.
    assert outcomes.count("ok") == 3
    assert account(client, shows["M1"])["receipts_total"] == 1000
    assert account(client, shows["M2"])["receipts_total"] == 9000


def test_concurrent_reversal_and_transfer_serialize(client, shows):
    from app import db, funds_service as funds

    open_account(client, shows["M1"])
    open_account(client, shows["M2"])
    receipt(client, "R1", 5000, shows["M1"])
    path = client.app.state.db_path
    barrier = threading.Barrier(3)

    def do_transfer():
        conn = db.connect(path)
        try:
            barrier.wait()
            try:
                funds.transfer_funds(conn, "T1", "R1", shows["M1"], shows["M2"], 5000)
            except funds.ServiceError:
                pass
        finally:
            conn.close()

    def do_reverse():
        conn = db.connect(path)
        try:
            barrier.wait()
            funds.reverse_receipt(conn, "R1", "V1")
        finally:
            conn.close()

    threads = [threading.Thread(target=do_transfer),
               threading.Thread(target=do_reverse),
               threading.Thread(target=do_reverse)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Whichever order won, the receipt is reversed and no money survives as
    # spendable attribution; a post-reversal transfer cannot land.
    assert client.get("/funds/receipts/R1").json()["reversed"] is True
    assert account(client, shows["M1"])["receipts_total"] == 0
    assert account(client, shows["M2"])["receipts_total"] == 0
    assert transfer(client, "T2", "R1", shows["M1"], shows["M2"], 10).status_code == 409


def test_concurrent_reversal_and_fee_payment(client, shows):
    from app import db, funds_service as funds

    open_account(client, shows["M1"])
    receipt(client, "R1", 5000, shows["M1"])
    reserve(client, "F1", shows["M1"], 5000)
    path = client.app.state.db_path
    barrier = threading.Barrier(2)

    def pay():
        conn = db.connect(path)
        try:
            barrier.wait()
            try:
                funds.pay_fee(conn, "F1")
            except funds.ServiceError:
                pass
        finally:
            conn.close()

    def reverse():
        conn = db.connect(path)
        try:
            barrier.wait()
            funds.reverse_receipt(conn, "R1", "V1")
        finally:
            conn.close()

    threads = [threading.Thread(target=pay), threading.Thread(target=reverse)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    fee = client.get("/funds/fees/F1").json()
    # Either paid before reversal and now an arrear, or cancelled by reversal.
    if fee["status"] == "paid":
        assert account(client, shows["M1"])["arrears"] == 5000
    else:
        assert fee["status"] == "cancelled"
        assert fee["cancelled_receipt_no"] == "R1"
