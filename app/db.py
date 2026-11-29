"""SQLite persistence.

Design notes
------------
* A sheet has immutable *versions*.  Re-calibration always appends a new
  version; existing versions are never edited in place.
* Evidence records bind to one immutable sheet version and store the local
  geometry exactly as supplied.
* A publication is a snapshot: it stores both evidence geometries, both sheet
  version ids, the comparison parameters and the verdict computed at publish
  time.  A later sheet version therefore cannot silently change what a
  published citation says.  ``GET /publications/{id}/status`` re-evaluates the
  snapshot against the *current* versions and reports drift explicitly.
* All numeric columns that are used for exact decisions are TEXT holding
  rational strings such as ``-7/3``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS features (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS sheets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS sheet_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_id INTEGER NOT NULL REFERENCES sheets(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    note TEXT,
    triangles_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (sheet_id, version)
);

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feature_id INTEGER NOT NULL REFERENCES features(id) ON DELETE CASCADE,
    sheet_id INTEGER NOT NULL REFERENCES sheets(id) ON DELETE CASCADE,
    sheet_version_id INTEGER NOT NULL REFERENCES sheet_versions(id),
    label TEXT,
    vertices_json TEXT NOT NULL,
    params_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feature_id INTEGER NOT NULL REFERENCES features(id) ON DELETE CASCADE,
    evidence_a INTEGER NOT NULL REFERENCES evidence(id),
    evidence_b INTEGER NOT NULL REFERENCES evidence(id),
    sheet_a_version_id INTEGER NOT NULL REFERENCES sheet_versions(id),
    sheet_b_version_id INTEGER NOT NULL REFERENCES sheet_versions(id),
    a_vertices_json TEXT NOT NULL,
    a_params_json TEXT NOT NULL,
    b_vertices_json TEXT NOT NULL,
    b_params_json TEXT NOT NULL,
    interval_a_json TEXT NOT NULL,
    interval_b_json TEXT NOT NULL,
    tolerance TEXT NOT NULL,
    orientation_requested TEXT NOT NULL,
    orientation_selected TEXT,
    agreed INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS publication_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publication_id INTEGER NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
    evidence_id INTEGER NOT NULL REFERENCES evidence(id),
    UNIQUE (publication_id, evidence_id)
);

-- Right-holder grants.  A grant never disappears: withdrawal flips a flag so
-- that issued allocations keep pointing at the original grant and its quota
-- stays occupied for its whole recorded history.
CREATE TABLE IF NOT EXISTS authorizations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    holder TEXT,
    citation_ids_json TEXT NOT NULL,
    venues_json TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    quota INTEGER NOT NULL CHECK (quota >= 1),
    withdrawn INTEGER NOT NULL DEFAULT 0,
    withdrawn_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- A saved exhibition application.  ``status`` only tracks the lifecycle of
-- the request itself; issuable/waitlist is derived from current grants and
-- re-decided whenever facts change.
CREATE TABLE IF NOT EXISTS exhibition_applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venue TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    citation_ids_json TEXT NOT NULL,
    note TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    revoked_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- An issued licence: a stable credential over an immutable snapshot of the
-- application facts and the exact grants that cover each citation.
CREATE TABLE IF NOT EXISTS exhibition_issuances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES exhibition_applications(id),
    credential_no TEXT UNIQUE,
    venue TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS exhibition_issuance_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issuance_id INTEGER NOT NULL REFERENCES exhibition_issuances(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    citation_id INTEGER NOT NULL REFERENCES publications(id),
    authorization_id INTEGER NOT NULL REFERENCES authorizations(id),
    authorization_holder TEXT,
    authorization_quota INTEGER NOT NULL,
    valid_from TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    UNIQUE (issuance_id, citation_id)
);

-- Geographic protection orders.  An order is a closed axis-aligned rectangle
-- with non-zero area.  Orders are never deleted: lifting one flips ``active``
-- so that links already issued keep their historical protection binding.
CREATE TABLE IF NOT EXISTS protection_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    x_min TEXT NOT NULL,
    y_min TEXT NOT NULL,
    x_max TEXT NOT NULL,
    y_max TEXT NOT NULL,
    note TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    revoked_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- A public collection excerpt link.  ``token`` is the unguessable capability
-- carried in the URL; it survives restarts because it lives only here.
CREATE TABLE IF NOT EXISTS collection_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT NOT NULL UNIQUE,
    note TEXT,
    disabled INTEGER NOT NULL DEFAULT 0,
    disabled_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS collection_link_citations (
    link_id INTEGER NOT NULL REFERENCES collection_links(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    citation_id INTEGER NOT NULL REFERENCES publications(id),
    PRIMARY KEY (link_id, citation_id)
);

-- The frozen protection binding of one link: every order that was effective
-- at creation or became effective while the link existed.  Rectangle values
-- are copied so later changes to the order cannot expand an old link.
CREATE TABLE IF NOT EXISTS collection_link_rects (
    link_id INTEGER NOT NULL REFERENCES collection_links(id) ON DELETE CASCADE,
    order_id INTEGER NOT NULL REFERENCES protection_orders(id),
    x_min TEXT NOT NULL,
    y_min TEXT NOT NULL,
    x_max TEXT NOT NULL,
    y_max TEXT NOT NULL,
    bound_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (link_id, order_id)
);

-- ------------------------------------------------------------------------
-- Exhibition funds ledger.  All money is an integer number of fen (分).
-- ------------------------------------------------------------------------

-- One account per issued exhibition credential.  The venue is copied from
-- the issuance: money never leaves the exhibition's venue.
CREATE TABLE IF NOT EXISTS funds_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issuance_id INTEGER NOT NULL UNIQUE REFERENCES exhibition_issuances(id),
    credential_no TEXT NOT NULL UNIQUE,
    venue TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- A bank receipt (到账).  ``amount`` is credited in full to the initial
-- exhibition; transfers move portions between accounts of the same venue.
-- A receipt may be reversed once as a whole; the reversal result snapshot is
-- frozen in ``reversal_json`` so repeated reversals return the original
-- outcome and deduct nothing further.
CREATE TABLE IF NOT EXISTS fund_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no TEXT NOT NULL UNIQUE,
    amount INTEGER NOT NULL CHECK (amount > 0),
    venue TEXT NOT NULL,
    initial_account_id INTEGER NOT NULL REFERENCES funds_accounts(id),
    reversed INTEGER NOT NULL DEFAULT 0,
    reversed_at TEXT,
    reversal_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- How much of each receipt is currently attributed to each account.  A
-- transfer decrements the source row and increments the destination row;
-- reversal zeroes every row of the reversed receipt.  Rows are never deleted
-- so the receipt's processing history stays inspectable.
CREATE TABLE IF NOT EXISTS fund_attributions (
    receipt_id INTEGER NOT NULL REFERENCES fund_receipts(id),
    account_id INTEGER NOT NULL REFERENCES funds_accounts(id),
    amount INTEGER NOT NULL CHECK (amount >= 0),
    PRIMARY KEY (receipt_id, account_id)
);

-- One re-allocation of a receipt between two exhibitions of the same venue.
CREATE TABLE IF NOT EXISTS fund_transfers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transfer_no TEXT NOT NULL UNIQUE,
    receipt_id INTEGER NOT NULL REFERENCES fund_receipts(id),
    from_account_id INTEGER NOT NULL REFERENCES funds_accounts(id),
    to_account_id INTEGER NOT NULL REFERENCES funds_accounts(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- A fee application.  A reservation holds its full amount; confirming turns
-- it into a paid fee; cancelling releases the hold.  Rows are never deleted:
-- amount, timestamps and the cause of cancellation stay queryable.
CREATE TABLE IF NOT EXISTS fund_fees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fee_no TEXT NOT NULL UNIQUE,
    account_id INTEGER NOT NULL REFERENCES funds_accounts(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL CHECK (status IN ('reserved', 'paid', 'cancelled')),
    reserved_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    paid_at TEXT,
    cancelled_at TEXT,
    cancel_reason TEXT,
    cancelled_receipt_no TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    # check_same_thread=False is safe because every request opens its own
    # connection; WAL plus BEGIN IMMEDIATE still serializes writers.
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=10,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A single deferred read: one consistent snapshot for the whole view."""
    conn.execute("BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def get_sheet(conn: sqlite3.Connection, sheet_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sheets WHERE id = ?", (sheet_id,)).fetchone()


def get_versions(conn: sqlite3.Connection, sheet_id: int) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM sheet_versions WHERE sheet_id = ? ORDER BY version",
        (sheet_id,),
    ))


def current_version(conn: sqlite3.Connection, sheet_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM sheet_versions WHERE sheet_id = ? ORDER BY version DESC LIMIT 1",
        (sheet_id,),
    ).fetchone()


def get_version(conn: sqlite3.Connection, version_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sheet_versions WHERE id = ?", (version_id,)).fetchone()


def get_evidence(conn: sqlite3.Connection, evidence_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM evidence WHERE id = ?", (evidence_id,)).fetchone()


def get_publication(conn: sqlite3.Connection, pub_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM publications WHERE id = ?", (pub_id,)).fetchone()


def dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def loads(text: str) -> Any:
    return json.loads(text)
