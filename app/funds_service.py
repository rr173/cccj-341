"""Exhibition funds ledger.

Domain
------
A joint exhibition season can receive one bank transfer covering several
exhibitions at a venue.  The archivist opens one *funds account per issued
exhibition credential* (凭已签发的展览凭证开户); the account inherits the
credential's venue, so money never crosses venues.

Receipts (到账)
    A bank receipt carries a unique receipt number and a positive amount in
    fen, credited in full to the exhibition named on the receipt.  The
    receipt's *remaining* amount at each account is stored in
    ``fund_attributions``; a receipt's distribution therefore always sums back
    to its amount and is inspectable per receipt.

Transfers (转拨)
    Finance may move part of one receipt between two exhibitions of the same
    venue (the source and destination accounts are derived from their
    credentials).  Transfers may be chained: money already moved can be moved
    again.  Two limits apply:

    * the amount may not exceed the receipt's current attribution to the
      source exhibition;
    * the amount may not exceed the *source* exhibition's available amount
      (money already paid to suppliers or held for a fee cannot be moved).

Available amount (可用额)
    still-valid attributed receipts − paid fees − outstanding reservations.
    Reversed receipts no longer count as attributed money.  A fee is
    reserved for its full amount and needs enough available money; it may
    later be confirmed (becomes paid) or cancelled (the hold is released and
    the paid amount is not affected).  A reversed reservation releases its
    hold; a paid fee is kept but its exhibition may become overdrawn.

Reversal (冲正)
    The bank may reverse a whole receipt.  Every account currently holding
    part of that receipt loses exactly its attribution, even if the money was
    already paid to a supplier.  Paid fees stay with the original exhibition,
    so the account can go negative — this is an *arrears* (欠款) balance.
    If a reversed account's balance after subtracting paid fees is below the
    total of its outstanding reservations, all of those reservations are
    cancelled and stamped with the reversing receipt number.  Such cancelled
    reservations can never be paid afterwards.  Later receipts may cover the
    arrears; cancelled reservations remain queryable.

Idempotency
    Re-sending the same content under the same receipt number, transfer
    number or fee number returns the original processing result.  The same
    number with different content is rejected (409).  Reversing the same
    receipt twice deducts once: the reversal outcome snapshot is frozen.

Concurrency
    Every mutation runs in one ``BEGIN IMMEDIATE`` transaction, so concurrent
    operations serialize.  In particular, when a reversal commits first, a
    transfer funded by that receipt can no longer land, and a fee cancelled by
    the reversal can no longer be confirmed.  A failure rolls everything back.

Arithmetic
    Money is integer fen throughout; no floating point is involved.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import db
from .service import ServiceError

FEE_STATUS_TEXT = {
    "reserved": "待付",
    "paid": "已付",
    "cancelled": "取消",
}


# --------------------------------------------------------------------------
# Plain data records
# --------------------------------------------------------------------------


def _now(conn: sqlite3.Connection) -> str:
    return conn.execute(
        "SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
    ).fetchone()[0]


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------


def _account_row(conn: sqlite3.Connection, credential_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM funds_accounts WHERE credential_no = ?", (credential_no,)
    ).fetchone()


def _require_account(conn: sqlite3.Connection, credential_no: str) -> sqlite3.Row:
    row = _account_row(conn, credential_no)
    if row is None:
        raise ServiceError(404, "account_not_found",
                           f"no funds account is open for credential {credential_no!r}")
    return row


def _account_balance(
    conn: sqlite3.Connection, account_id: int, as_of: dict[int, int] | None = None
) -> dict[str, int]:
    """Receipts / fees / hold arithmetic for one account, in integer fen."""
    attributed = _receipt_total(conn, account_id, as_of)
    paid = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM fund_fees "
        "WHERE account_id = ? AND status = 'paid'",
        (account_id,),
    ).fetchone()[0]
    reserved = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM fund_fees "
        "WHERE account_id = ? AND status = 'reserved'",
        (account_id,),
    ).fetchone()[0]
    paid, reserved = int(paid), int(reserved)
    return {
        "receipts": attributed,
        "paid": paid,
        "reserved": reserved,
        "available": attributed - paid - reserved,
        "balance_after_paid": attributed - paid,
        "arrears": max(0, paid - attributed),
    }


def _receipt_total(
    conn: sqlite3.Connection,
    account_id: int,
    as_of: dict[int, int] | None = None,
) -> int:
    if as_of is not None:
        return int(as_of.get(account_id, 0))
    return int(conn.execute(
        "SELECT COALESCE(SUM(a.amount), 0) FROM fund_attributions a "
        "JOIN fund_receipts r ON r.id = a.receipt_id "
        "WHERE a.account_id = ? AND r.reversed = 0",
        (account_id,),
    ).fetchone()[0])


def _account_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    bal = _account_balance(conn, row["id"])
    return {
        "account_id": row["id"],
        "credential_no": row["credential_no"],
        "issuance_id": row["issuance_id"],
        "venue": row["venue"],
        "created_at": row["created_at"],
        "receipts_total": bal["receipts"],
        "paid_total": bal["paid"],
        "reserved_total": bal["reserved"],
        "available": bal["available"],
        "balance_after_paid": bal["balance_after_paid"],
        "arrears": bal["arrears"],
    }


def open_account(
    conn: sqlite3.Connection, credential_no: str
) -> tuple[dict[str, Any], bool]:
    """Open the single funds account of an issued exhibition credential."""
    with db.transaction(conn):
        existing = _account_row(conn, credential_no)
        if existing is not None:
            return _account_view(conn, existing), True
        issuance = conn.execute(
            "SELECT * FROM exhibition_issuances WHERE credential_no = ?",
            (credential_no,),
        ).fetchone()
        if issuance is None:
            raise ServiceError(404, "credential_not_found",
                               f"credential {credential_no!r} does not exist")
        cur = conn.execute(
            "INSERT INTO funds_accounts (issuance_id, credential_no, venue) "
            "VALUES (?, ?, ?)",
            (issuance["id"], credential_no, issuance["venue"]),
        )
        account_id = int(cur.lastrowid)
        row = conn.execute(
            "SELECT * FROM funds_accounts WHERE id = ?", (account_id,)
        ).fetchone()
        return _account_view(conn, row), False


def get_account(conn: sqlite3.Connection, credential_no: str) -> dict[str, Any]:
    return _account_view(conn, _require_account(conn, credential_no))


def list_accounts(conn: sqlite3.Connection, venue: str | None = None) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM funds_accounts ORDER BY id" if venue is None
        else "SELECT * FROM funds_accounts WHERE venue = ? ORDER BY id",
        () if venue is None else (venue,),
    ).fetchall()
    return [_account_view(conn, row) for row in rows]


def account_ledger(conn: sqlite3.Connection, credential_no: str) -> dict[str, Any]:
    """Account balance, its receipts, transfers and fee history."""
    account = _require_account(conn, credential_no)
    receipts = []
    for r in conn.execute(
        "SELECT r.*, a.amount AS attributed FROM fund_receipts r "
        "JOIN fund_attributions a ON a.receipt_id = r.id "
        "WHERE a.account_id = ? ORDER BY r.id",
        (account["id"],),
    ).fetchall():
        receipts.append({
            "receipt_id": r["id"],
            "receipt_no": r["receipt_no"],
            "amount": int(r["amount"]),
            "attributed_here": int(r["attributed"]),
            "initial_credential_no": _credential_of(conn, r["initial_account_id"]),
            "reversed": bool(r["reversed"]),
            "reversed_at": r["reversed_at"],
            "created_at": r["created_at"],
        })
    transfers = [
        _transfer_view(conn, row)
        for row in conn.execute(
            "SELECT * FROM fund_transfers "
            "WHERE from_account_id = ? OR to_account_id = ? ORDER BY id",
            (account["id"], account["id"]),
        ).fetchall()
    ]
    fees = [
        _fee_view(conn, row)
        for row in conn.execute(
            "SELECT * FROM fund_fees WHERE account_id = ? ORDER BY id",
            (account["id"],),
        ).fetchall()
    ]
    return {
        "account": _account_view(conn, account),
        "receipts": receipts,
        "transfers": transfers,
        "fees": fees,
    }


def _credential_of(conn: sqlite3.Connection, account_id: int) -> str:
    row = conn.execute(
        "SELECT credential_no FROM funds_accounts WHERE id = ?", (account_id,)
    ).fetchone()
    return "" if row is None else row["credential_no"]


# --------------------------------------------------------------------------
# Receipts
# --------------------------------------------------------------------------


def _credit(
    conn: sqlite3.Connection, receipt_id: int, account_id: int, amount: int
) -> None:
    conn.execute(
        "INSERT INTO fund_attributions (receipt_id, account_id, amount) "
        "VALUES (?, ?, ?) ON CONFLICT (receipt_id, account_id) "
        "DO UPDATE SET amount = amount + excluded.amount",
        (receipt_id, account_id, amount),
    )


def _receipt_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    return {
        "receipt_id": row["id"],
        "receipt_no": row["receipt_no"],
        "amount": int(row["amount"]),
        "venue": row["venue"],
        "initial_credential_no": _credential_of(conn, row["initial_account_id"]),
        "initial_account_id": row["initial_account_id"],
        "reversed": bool(row["reversed"]),
        "reversed_at": row["reversed_at"],
        "created_at": row["created_at"],
    }


def _receipt_distribution(conn: sqlite3.Connection, receipt_id: int) -> list[dict]:
    return [
        {
            "account_id": row["account_id"],
            "credential_no": _credential_of(conn, row["account_id"]),
            "amount": int(row["amount"]),
        }
        for row in conn.execute(
            "SELECT * FROM fund_attributions WHERE receipt_id = ? ORDER BY account_id",
            (receipt_id,),
        ).fetchall()
    ]


def record_receipt(
    conn: sqlite3.Connection,
    receipt_no: str,
    amount: int,
    initial_credential_no: str,
) -> tuple[dict[str, Any], bool]:
    """Register a bank receipt, credited in full to its named exhibition."""
    with db.transaction(conn):
        existing = conn.execute(
            "SELECT * FROM fund_receipts WHERE receipt_no = ?", (receipt_no,)
        ).fetchone()
        if existing is not None:
            if (int(existing["amount"]) != int(amount)
                    or _credential_of(conn, existing["initial_account_id"])
                    != initial_credential_no):
                raise ServiceError(
                    409, "receipt_conflict",
                    f"receipt {receipt_no!r} was already recorded with different content",
                )
            return _receipt_view(conn, existing), True
        account = _require_account(conn, initial_credential_no)
        cur = conn.execute(
            "INSERT INTO fund_receipts (receipt_no, amount, venue, initial_account_id) "
            "VALUES (?, ?, ?, ?)",
            (receipt_no, int(amount), account["venue"], account["id"]),
        )
        receipt_id = int(cur.lastrowid)
        _credit(conn, receipt_id, account["id"], int(amount))
        row = conn.execute(
            "SELECT * FROM fund_receipts WHERE id = ?", (receipt_id,)
        ).fetchone()
        return _receipt_view(conn, row), False


def get_receipt(conn: sqlite3.Connection, receipt_no: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM fund_receipts WHERE receipt_no = ?", (receipt_no,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "receipt_not_found",
                           f"receipt {receipt_no!r} does not exist")
    payload = _receipt_view(conn, row)
    payload["distribution"] = _receipt_distribution(conn, row["id"])
    payload["transfers"] = [
        _transfer_view(conn, t)
        for t in conn.execute(
            "SELECT * FROM fund_transfers WHERE receipt_id = ? ORDER BY id",
            (row["id"],),
        ).fetchall()
    ]
    if row["reversal_json"] is not None:
        payload["reversal"] = db.loads(row["reversal_json"])
    else:
        payload["reversal"] = None
    return payload


def list_receipts(
    conn: sqlite3.Connection, venue: str | None = None
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM fund_receipts ORDER BY id" if venue is None
        else "SELECT * FROM fund_receipts WHERE venue = ? ORDER BY id",
        () if venue is None else (venue,),
    ).fetchall()
    out = []
    for row in rows:
        payload = _receipt_view(conn, row)
        payload["distribution"] = _receipt_distribution(conn, row["id"])
        out.append(payload)
    return out


# --------------------------------------------------------------------------
# Transfers
# --------------------------------------------------------------------------


def _transfer_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    receipt = conn.execute(
        "SELECT receipt_no, reversed FROM fund_receipts WHERE id = ?",
        (row["receipt_id"],),
    ).fetchone()
    return {
        "transfer_id": row["id"],
        "transfer_no": row["transfer_no"],
        "receipt_no": receipt["receipt_no"],
        "receipt_reversed": bool(receipt["reversed"]),
        "from_credential_no": _credential_of(conn, row["from_account_id"]),
        "to_credential_no": _credential_of(conn, row["to_account_id"]),
        "amount": int(row["amount"]),
        "created_at": row["created_at"],
    }


def transfer_funds(
    conn: sqlite3.Connection,
    transfer_no: str,
    receipt_no: str,
    from_credential_no: str,
    to_credential_no: str,
    amount: int,
) -> tuple[dict[str, Any], bool]:
    """Move part of one receipt's attribution between two same-venue shows."""
    amount = int(amount)
    with db.transaction(conn):
        existing = conn.execute(
            "SELECT * FROM fund_transfers WHERE transfer_no = ?", (transfer_no,)
        ).fetchone()
        if existing is not None:
            receipt_row = conn.execute(
                "SELECT receipt_no FROM fund_receipts WHERE id = ?",
                (existing["receipt_id"],),
            ).fetchone()
            same = (
                receipt_row is not None
                and receipt_row["receipt_no"] == receipt_no
                and _credential_of(conn, existing["from_account_id"]) == from_credential_no
                and _credential_of(conn, existing["to_account_id"]) == to_credential_no
                and int(existing["amount"]) == amount
            )
            if not same:
                raise ServiceError(
                    409, "transfer_conflict",
                    f"transfer {transfer_no!r} was already recorded with different content",
                )
            return _transfer_view(conn, existing), True

        receipt = conn.execute(
            "SELECT * FROM fund_receipts WHERE receipt_no = ?", (receipt_no,)
        ).fetchone()
        if receipt is None:
            raise ServiceError(404, "receipt_not_found",
                               f"receipt {receipt_no!r} does not exist")
        if receipt["reversed"]:
            raise ServiceError(409, "receipt_reversed",
                               f"receipt {receipt_no!r} has been reversed; "
                               "no transfer can be booked against it")
        source = _require_account(conn, from_credential_no)
        target = _require_account(conn, to_credential_no)
        if source["id"] == target["id"]:
            raise ServiceError(422, "same_account_transfer",
                               "a transfer needs two different exhibition accounts")
        if source["venue"] != target["venue"]:
            raise ServiceError(422, "venue_mismatch",
                               "a receipt may only be transferred between exhibitions "
                               "of the same venue")
        attribution = conn.execute(
            "SELECT amount FROM fund_attributions WHERE receipt_id = ? AND account_id = ?",
            (receipt["id"], source["id"]),
        ).fetchone()
        held = 0 if attribution is None else int(attribution["amount"])
        if amount > held:
            raise ServiceError(
                409, "transfer_exceeds_attribution",
                f"receipt {receipt_no!r} currently attributes only {held} fen to "
                f"{from_credential_no!r}",
            )
        # The source exhibition may only give away money it can still spend:
        # receipts already paid out or reserved for fees are not transferable.
        available = _account_balance(conn, source["id"])["available"]
        if amount > available:
            raise ServiceError(
                409, "transfer_exceeds_available",
                f"{from_credential_no!r} has only {available} fen available",
            )
        conn.execute(
            "UPDATE fund_attributions SET amount = amount - ? "
            "WHERE receipt_id = ? AND account_id = ?",
            (amount, receipt["id"], source["id"]),
        )
        _credit(conn, receipt["id"], target["id"], amount)
        cur = conn.execute(
            "INSERT INTO fund_transfers (transfer_no, receipt_id, from_account_id, "
            "to_account_id, amount) VALUES (?, ?, ?, ?, ?)",
            (transfer_no, receipt["id"], source["id"], target["id"], amount),
        )
        row = conn.execute(
            "SELECT * FROM fund_transfers WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
        return _transfer_view(conn, row), False


def get_transfer(conn: sqlite3.Connection, transfer_no: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM fund_transfers WHERE transfer_no = ?", (transfer_no,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "transfer_not_found",
                           f"transfer {transfer_no!r} does not exist")
    return _transfer_view(conn, row)


# --------------------------------------------------------------------------
# Fees
# --------------------------------------------------------------------------


def _fee_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    return {
        "fee_id": row["id"],
        "fee_no": row["fee_no"],
        "account_id": row["account_id"],
        "credential_no": _credential_of(conn, row["account_id"]),
        "amount": int(row["amount"]),
        "status": row["status"],
        "status_text": FEE_STATUS_TEXT[row["status"]],
        "note": row["note"],
        "reserved_at": row["reserved_at"],
        "paid_at": row["paid_at"],
        "cancelled_at": row["cancelled_at"],
        "cancel_reason": row["cancel_reason"],
        "cancelled_receipt_no": row["cancelled_receipt_no"],
        "created_at": row["created_at"],
    }


def _fee_row(conn: sqlite3.Connection, fee_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM fund_fees WHERE fee_no = ?", (fee_no,)
    ).fetchone()


def get_fee(conn: sqlite3.Connection, fee_no: str) -> dict[str, Any]:
    row = _fee_row(conn, fee_no)
    if row is None:
        raise ServiceError(404, "fee_not_found", f"fee {fee_no!r} does not exist")
    return _fee_view(conn, row)


def list_fees(
    conn: sqlite3.Connection,
    credential_no: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    clauses, params = [], []
    if credential_no is not None:
        clauses.append("f.account_id = (SELECT id FROM funds_accounts "
                       "WHERE credential_no = ?)")
        params.append(credential_no)
    if status is not None:
        clauses.append("f.status = ?")
        params.append(status)
    sql = "SELECT f.* FROM fund_fees f"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY f.id"
    return [_fee_view(conn, row) for row in conn.execute(sql, tuple(params)).fetchall()]


def reserve_fee(
    conn: sqlite3.Connection,
    fee_no: str,
    credential_no: str,
    amount: int,
    note: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Reserve a fee's full amount against the account's available money."""
    amount = int(amount)
    with db.transaction(conn):
        existing = _fee_row(conn, fee_no)
        if existing is not None:
            if (int(existing["amount"]) != amount
                    or _credential_of(conn, existing["account_id"]) != credential_no
                    or (existing["note"] or None) != (note or None)):
                raise ServiceError(
                    409, "fee_conflict",
                    f"fee {fee_no!r} was already recorded with different content",
                )
            return _fee_view(conn, existing), True
        account = _require_account(conn, credential_no)
        available = _account_balance(conn, account["id"])["available"]
        if amount > available:
            raise ServiceError(
                409, "insufficient_available",
                f"{credential_no!r} has only {available} fen available; "
                f"a reservation needs its full {amount} fen",
            )
        cur = conn.execute(
            "INSERT INTO fund_fees (fee_no, account_id, amount, status, note) "
            "VALUES (?, ?, ?, 'reserved', ?)",
            (fee_no, account["id"], amount, note),
        )
        row = conn.execute(
            "SELECT * FROM fund_fees WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
        return _fee_view(conn, row), False


def pay_fee(conn: sqlite3.Connection, fee_no: str) -> tuple[dict[str, Any], bool]:
    with db.transaction(conn):
        row = _fee_row(conn, fee_no)
        if row is None:
            raise ServiceError(404, "fee_not_found", f"fee {fee_no!r} does not exist")
        if row["status"] == "paid":
            return _fee_view(conn, row), True
        if row["status"] == "cancelled":
            raise ServiceError(409, "fee_cancelled",
                               f"fee {fee_no!r} was cancelled and can no longer be paid")
        conn.execute(
            "UPDATE fund_fees SET status = 'paid', paid_at = ? WHERE id = ?",
            (_now(conn), row["id"]),
        )
        fresh = conn.execute(
            "SELECT * FROM fund_fees WHERE id = ?", (row["id"],)
        ).fetchone()
        return _fee_view(conn, fresh), False


def cancel_fee(conn: sqlite3.Connection, fee_no: str) -> tuple[dict[str, Any], bool]:
    with db.transaction(conn):
        row = _fee_row(conn, fee_no)
        if row is None:
            raise ServiceError(404, "fee_not_found", f"fee {fee_no!r} does not exist")
        if row["status"] == "cancelled":
            return _fee_view(conn, row), True
        if row["status"] == "paid":
            raise ServiceError(409, "fee_already_paid",
                               f"fee {fee_no!r} is already paid and cannot be cancelled")
        conn.execute(
            "UPDATE fund_fees SET status = 'cancelled', cancelled_at = ?, "
            "cancel_reason = 'manual' WHERE id = ?",
            (_now(conn), row["id"]),
        )
        fresh = conn.execute(
            "SELECT * FROM fund_fees WHERE id = ?", (row["id"],)
        ).fetchone()
        return _fee_view(conn, fresh), False


# --------------------------------------------------------------------------
# Reversal
# --------------------------------------------------------------------------


def reverse_receipt(
    conn: sqlite3.Connection, receipt_no: str, reversal_no: str | None = None
) -> tuple[dict[str, Any], bool]:
    """Reverse a whole receipt exactly once.

    Every account holding part of the receipt loses its attribution.  Paid
    fees stay with their exhibition, so accounts can go into arrears.  Where
    the post-reversal balance after paid fees cannot cover the outstanding
    reservations, all of that account's reservations are cancelled and stamped
    with the receipt number.  The outcome is frozen, so a repeated reversal
    returns the same result without deducting again.
    """
    with db.transaction(conn):
        receipt = conn.execute(
            "SELECT * FROM fund_receipts WHERE receipt_no = ?", (receipt_no,)
        ).fetchone()
        if receipt is None:
            raise ServiceError(404, "receipt_not_found",
                               f"receipt {receipt_no!r} does not exist")
        if receipt["reversed"]:
            return _receipt_view(conn, receipt) | {
                "reversal": db.loads(receipt["reversal_json"])
            }, True

        attributions = conn.execute(
            "SELECT * FROM fund_attributions WHERE receipt_id = ? AND amount > 0 "
            "ORDER BY account_id",
            (receipt["id"],),
        ).fetchall()
        deducted = [
            {
                "credential_no": _credential_of(conn, a["account_id"]),
                "account_id": a["account_id"],
                "amount": int(a["amount"]),
            }
            for a in attributions
        ]

        # Deduct each account's attribution first, then re-decide the
        # reservation hold account by account against the post-reversal facts.
        for a in attributions:
            conn.execute(
                "UPDATE fund_attributions SET amount = 0 "
                "WHERE receipt_id = ? AND account_id = ?",
                (receipt["id"], a["account_id"]),
            )

        stamp = _now(conn)
        conn.execute(
            "UPDATE fund_receipts SET reversed = 1, reversed_at = ? WHERE id = ?",
            (stamp, receipt["id"]),
        )
        post = {
            a["account_id"]: _receipt_total(conn, a["account_id"])
            for a in attributions
        }
        cancelled: list[str] = []
        for account_id in post:
            bal = _account_balance(conn, account_id, as_of=post)
            if bal["balance_after_paid"] < bal["reserved"]:
                rows = conn.execute(
                    "SELECT fee_no FROM fund_fees "
                    "WHERE account_id = ? AND status = 'reserved' ORDER BY id",
                    (account_id,),
                ).fetchall()
                for fee in rows:
                    conn.execute(
                        "UPDATE fund_fees SET status = 'cancelled', cancelled_at = ?, "
                        "cancel_reason = 'receipt_reversed', cancelled_receipt_no = ? "
                        "WHERE fee_no = ?",
                        (stamp, receipt_no, fee["fee_no"]),
                    )
                    cancelled.append(fee["fee_no"])

        reversal = {
            "reversal_no": reversal_no,
            "receipt_no": receipt_no,
            "reversed_at": stamp,
            "deducted": deducted,
            "cancelled_fees": cancelled,
        }
        conn.execute(
            "UPDATE fund_receipts SET reversal_json = ? WHERE id = ?",
            (db.dumps(reversal), receipt["id"]),
        )
        fresh = conn.execute(
            "SELECT * FROM fund_receipts WHERE id = ?", (receipt["id"],)
        ).fetchone()
        return _receipt_view(conn, fresh) | {"reversal": reversal}, False
