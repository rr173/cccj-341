"""HTTP routes for the exhibition funds ledger.

Mounted by :mod:`app.main`.  Every write is delegated to
:mod:`app.funds_service`, which owns transaction boundaries and idempotency.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from . import db
from . import funds_service as funds
from .exact import jsonable
from .funds_models import (
    AccountCreate,
    FeeCreate,
    ReceiptCreate,
    ReversalCreate,
    TransferCreate,
)

router = APIRouter(prefix="/funds", tags=["funds"])


def get_conn(request: Request):
    conn = db.connect(str(request.app.state.db_path))
    try:
        yield conn
    finally:
        conn.close()


# ------------------------------------------------------------------ accounts


@router.post("/accounts", status_code=201)
def open_account(body: AccountCreate, conn: sqlite3.Connection = Depends(get_conn)):
    view, existed = funds.open_account(conn, body.credential_no)
    return JSONResponse(status_code=200 if existed else 201, content=jsonable(view))


@router.get("/accounts")
def list_accounts(
    venue: str | None = Query(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[dict]:
    with db.read_transaction(conn):
        return jsonable(funds.list_accounts(conn, venue))


@router.get("/accounts/{credential_no}")
def get_account(credential_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    with db.read_transaction(conn):
        return jsonable(funds.get_account(conn, credential_no))


@router.get("/accounts/{credential_no}/ledger")
def get_account_ledger(
    credential_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    with db.read_transaction(conn):
        return jsonable(funds.account_ledger(conn, credential_no))


# ------------------------------------------------------------------ receipts


@router.post("/receipts", status_code=201)
def record_receipt(body: ReceiptCreate, conn: sqlite3.Connection = Depends(get_conn)):
    view, existed = funds.record_receipt(
        conn, body.receipt_no, body.amount, body.initial_credential_no
    )
    return JSONResponse(status_code=200 if existed else 201, content=jsonable(view))


@router.get("/receipts")
def list_receipts(
    venue: str | None = Query(None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[dict]:
    with db.read_transaction(conn):
        return jsonable(funds.list_receipts(conn, venue))


@router.get("/receipts/{receipt_no}")
def get_receipt(receipt_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    with db.read_transaction(conn):
        return jsonable(funds.get_receipt(conn, receipt_no))


@router.post("/receipts/{receipt_no}/reverse")
def reverse_receipt(
    receipt_no: str,
    body: ReversalCreate | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    view, existed = funds.reverse_receipt(
        conn, receipt_no, None if body is None else body.reversal_no
    )
    return JSONResponse(status_code=200 if existed else 201, content=jsonable(view))


# ----------------------------------------------------------------- transfers


@router.post("/transfers", status_code=201)
def transfer(body: TransferCreate, conn: sqlite3.Connection = Depends(get_conn)):
    view, existed = funds.transfer_funds(
        conn, body.transfer_no, body.receipt_no,
        body.from_credential_no, body.to_credential_no, body.amount,
    )
    return JSONResponse(status_code=200 if existed else 201, content=jsonable(view))


@router.get("/transfers/{transfer_no}")
def get_transfer(
    transfer_no: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    with db.read_transaction(conn):
        return jsonable(funds.get_transfer(conn, transfer_no))


# ---------------------------------------------------------------------- fees


@router.post("/fees", status_code=201)
def reserve_fee(body: FeeCreate, conn: sqlite3.Connection = Depends(get_conn)):
    view, existed = funds.reserve_fee(
        conn, body.fee_no, body.credential_no, body.amount, body.note
    )
    return JSONResponse(status_code=200 if existed else 201, content=jsonable(view))


@router.get("/fees")
def list_fees(
    credential_no: str | None = Query(None),
    status: str | None = Query(None, pattern="^(reserved|paid|cancelled)$"),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[dict]:
    with db.read_transaction(conn):
        return jsonable(funds.list_fees(conn, credential_no, status))


@router.get("/fees/{fee_no}")
def get_fee(fee_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    with db.read_transaction(conn):
        return jsonable(funds.get_fee(conn, fee_no))


@router.post("/fees/{fee_no}/pay")
def pay_fee(fee_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    view, _ = funds.pay_fee(conn, fee_no)
    return jsonable(view)


@router.post("/fees/{fee_no}/cancel")
def cancel_fee(fee_no: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    view, _ = funds.cancel_fee(conn, fee_no)
    return jsonable(view)
