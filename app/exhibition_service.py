"""Exhibition authorization service.

Rules implemented here
----------------------
* A grant (``authorizations`` row) names the citations it may display, the
  venues it applies to, a half-open validity window ``[valid_from,
  valid_until)`` and a positive integer *quota*: how many citation-days it may
  cover simultaneously.
* An exhibition application is a half-open run ``[start_date, end_date)`` at
  one venue over one or more distinct published citations.  Each citation
  needs a *single* grant covering the whole run; each displayed day consumes
  one quota slot of that grant.  Non-overlapping runs therefore reuse slots
  automatically because consumption is counted per calendar day.
* Issued allocations are fixed forever: withdrawn grants keep their recorded
  occupancy and may never be reassigned.  Pending applications may freely
  swap grants between them.
* Pending applications are retained in acceptance order: an application is
  *issuable* exactly when it and every earlier retained application can be
  jointly satisfied; otherwise it is *waitlist* and does not block later
  applications.
* Issuing fixes an assignment that leaves every other issuable application
  still fully satisfiable.  When several assignments qualify, entries are
  ordered by citation id and the numeric-lexicographically smallest sequence
  of grant ids is chosen.
* Every mutation runs in one ``BEGIN IMMEDIATE`` transaction, so concurrent
  grant changes, revocations and issues always correspond to one complete
  serialization order.  A failed issue rolls back entirely: no half catalogue
  and no quota usage survive.

The feasibility problem (interval jobs, per-grant day capacity, eligibility
sets) is solved with memoized backtracking over per-day capacities.  The
consecutive interval structure keeps the search tiny for realistic inputs.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Sequence

from . import db
from .service import ServiceError, publication_view

# Lifecycle labels exposed alongside the English machine status.
STATUS_TEXT = {
    "issuable": "可签发",
    "waitlist": "候补",
    "revoked": "撤销",
    "issued": "已签发",
}


# --------------------------------------------------------------------------
# Plain data records
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Grant:
    id: int
    holder: str | None
    citation_ids: frozenset[int]
    venues: frozenset[str]
    valid_from: str
    valid_until: str
    quota: int
    withdrawn: bool


@dataclass(frozen=True)
class App:
    id: int
    venue: str
    start: str
    end: str
    citation_ids: tuple[int, ...]


@dataclass(frozen=True)
class Entry:
    """One (application, citation) slot that needs one whole-run grant."""

    app_id: int
    citation_id: int
    start: str
    end: str
    venue: str


@dataclass(frozen=True)
class FixedEntry:
    """An already-issued allocation: immutable occupancy."""

    app_id: int
    citation_id: int
    grant_id: int
    start: str
    end: str


def _iso(value: date) -> str:
    return value.isoformat()


# --------------------------------------------------------------------------
# Loaders
# --------------------------------------------------------------------------


def _load_grants(conn: sqlite3.Connection, active_only: bool) -> list[Grant]:
    rows = conn.execute(
        "SELECT * FROM authorizations ORDER BY id"
        if not active_only
        else "SELECT * FROM authorizations WHERE withdrawn = 0 ORDER BY id"
    ).fetchall()
    return [
        Grant(
            id=row["id"],
            holder=row["holder"],
            citation_ids=frozenset(db.loads(row["citation_ids_json"])),
            venues=frozenset(db.loads(row["venues_json"])),
            valid_from=row["valid_from"],
            valid_until=row["valid_until"],
            quota=int(row["quota"]),
            withdrawn=bool(row["withdrawn"]),
        )
        for row in rows
    ]


def _load_pending_apps(conn: sqlite3.Connection) -> list[App]:
    rows = conn.execute(
        "SELECT * FROM exhibition_applications WHERE status = 'pending' ORDER BY id"
    ).fetchall()
    return [
        App(
            id=row["id"], venue=row["venue"], start=row["start_date"],
            end=row["end_date"], citation_ids=tuple(db.loads(row["citation_ids_json"])),
        )
        for row in rows
    ]


def _app_from_row(row: sqlite3.Row) -> App:
    return App(
        id=row["id"], venue=row["venue"], start=row["start_date"],
        end=row["end_date"], citation_ids=tuple(db.loads(row["citation_ids_json"])),
    )


def _app_entries(app: App) -> list[Entry]:
    return [
        Entry(app.id, cid, app.start, app.end, app.venue)
        for cid in sorted(app.citation_ids)
    ]


def _load_fixed_entries(conn: sqlite3.Connection) -> list[FixedEntry]:
    rows = conn.execute(
        """
        SELECT i.application_id AS application_id, e.citation_id AS citation_id,
               e.authorization_id AS authorization_id,
               i.start_date AS start_date, i.end_date AS end_date
        FROM exhibition_issuance_entries e
        JOIN exhibition_issuances i ON i.id = e.issuance_id
        """
    ).fetchall()
    return [
        FixedEntry(
            app_id=row["application_id"], citation_id=row["citation_id"],
            grant_id=row["authorization_id"], start=row["start_date"],
            end=row["end_date"],
        )
        for row in rows
    ]


def _require_citations_exist(conn: sqlite3.Connection, citation_ids: Iterable[int]) -> None:
    for cid in dict.fromkeys(citation_ids):
        if db.get_publication(conn, cid) is None:
            raise ServiceError(422, "citation_not_found",
                               f"published citation {cid} does not exist")


# --------------------------------------------------------------------------
# Capacity model and memoized feasibility search
# --------------------------------------------------------------------------


class CapacityModel:
    """Per-day capacity of every grant after fixed (issued) occupancy.

    Time is cut at every application/issuance boundary into disjoint day
    segments; each (grant, segment) cell starts at ``quota - fixed_load``.
    Assigning an entry to a grant decrements every segment cell the entry
    spans.  A grant is eligible only when it names the citation, serves the
    venue and its validity window contains the whole exhibition run.
    """

    def __init__(
        self,
        grants: Sequence[Grant],
        entries: Sequence[Entry],
        fixed: Sequence[FixedEntry],
    ) -> None:
        self.grants = grants
        self.entries = list(entries)
        boundaries = {d for e in entries for d in (e.start, e.end)}
        boundaries.update(d for f in fixed for d in (f.start, f.end))
        ordered = sorted(boundaries)
        self.segments: list[tuple[str, str]] = list(zip(ordered, ordered[1:]))

        self.entry_segments: dict[Entry, tuple[int, ...]] = {}
        for e in self.entries:
            self.entry_segments[e] = tuple(
                k for k, (lo, hi) in enumerate(self.segments)
                if e.start <= lo and hi <= e.end
            )

        self.eligible: dict[Entry, tuple[int, ...]] = {}
        for e in self.entries:
            opts = []
            for g in grants:
                if (
                    e.venue in g.venues
                    and e.citation_id in g.citation_ids
                    and g.valid_from <= e.start
                    and g.valid_until >= e.end
                ):
                    opts.append(g.id)
            self.eligible[e] = tuple(sorted(opts))

        load: dict[tuple[int, int], int] = {}
        for f in fixed:
            for k, (lo, hi) in enumerate(self.segments):
                if f.start <= lo and hi <= f.end:
                    load[(f.grant_id, k)] = load.get((f.grant_id, k), 0) + 1

        self.base_capacity: dict[tuple[int, int], int] = {}
        for g in grants:
            for k in range(len(self.segments)):
                remaining = g.quota - load.get((g.id, k), 0)
                self.base_capacity[(g.id, k)] = remaining

    def _key(self, remaining: frozenset[Entry], caps: dict[tuple[int, int], int]) -> tuple:
        deltas = tuple(sorted(
            (cell, value)
            for cell, value in caps.items()
            if value != self.base_capacity[cell]
        ))
        return (remaining, deltas)

    def feasible(
        self,
        entries: Sequence[Entry] | None = None,
        initial_caps: dict[tuple[int, int], int] | None = None,
    ) -> bool:
        targets = list(self.entries if entries is None else entries)
        if any(not self.eligible.get(e) for e in targets):
            return False
        caps = dict(self.base_capacity if initial_caps is None else initial_caps)
        memo: set[tuple] = set()

        def dfs(remaining: set[Entry], current: dict[tuple[int, int], int]) -> bool:
            if not remaining:
                return True
            key = self._key(frozenset(remaining), current)
            if key in memo:
                return False
            # MRV: extend the entry with the fewest currently usable grants.
            chosen: Entry | None = None
            chosen_opts: tuple[int, ...] | None = None
            for e in remaining:
                opts = tuple(
                    aid for aid in self.eligible[e]
                    if all(current[(aid, k)] > 0 for k in self.entry_segments[e])
                )
                if not opts:
                    memo.add(key)
                    return False
                if chosen is None or len(opts) < len(chosen_opts):
                    chosen, chosen_opts = e, opts
                    if len(opts) == 1:
                        break
            assert chosen is not None and chosen_opts is not None
            for aid in chosen_opts:
                nxt = dict(current)
                for k in self.entry_segments[chosen]:
                    nxt[(aid, k)] -= 1
                if dfs(remaining - {chosen}, nxt):
                    return True
            memo.add(key)
            return False

        return dfs(set(targets), caps)

    def pick_safe_assignment(
        self,
        target_entries: Sequence[Entry],
        other_entries: Sequence[Entry],
    ) -> dict[Entry, int] | None:
        """Assign the target application, keeping every other app satisfiable.

        Entries are visited in citation-id order; eligible grant ids are
        tried in numeric order, so the first complete assignment found is the
        numeric-lexicographically smallest one.  A leaf is accepted only when
        the remaining issuable applications can still all be satisfied under
        the capacities the chosen assignment leaves behind.
        """
        ordered = sorted(target_entries, key=lambda e: e.citation_id)
        if any(not self.eligible.get(e) for e in ordered):
            return None
        caps = dict(self.base_capacity)
        assignment: dict[Entry, int] = {}

        def dfs(pos: int) -> bool:
            if pos == len(ordered):
                return self.feasible(other_entries, initial_caps=caps)
            entry = ordered[pos]
            for aid in self.eligible[entry]:
                if any(caps[(aid, k)] <= 0 for k in self.entry_segments[entry]):
                    continue
                for k in self.entry_segments[entry]:
                    caps[(aid, k)] -= 1
                assignment[entry] = aid
                if dfs(pos + 1):
                    return True
                del assignment[entry]
                for k in self.entry_segments[entry]:
                    caps[(aid, k)] += 1
            return False

        return dict(assignment) if dfs(0) else None


# --------------------------------------------------------------------------
# Retention / issuability evaluation
# --------------------------------------------------------------------------


def evaluate_pending(conn: sqlite3.Connection) -> tuple[set[int], list[App]]:
    """Return (ids of issuable pending apps, retained apps in acceptance order).

    Greedy retention: walk pending applications by id; keep one exactly when
    the whole retained prefix including it is jointly feasible against active
    grants and fixed issued occupancy.  A rejected (waitlist) application is
    skipped and never constrains later ones.
    """
    grants = _load_grants(conn, active_only=True)
    pending = _load_pending_apps(conn)
    fixed = _load_fixed_entries(conn)
    retained: list[App] = []
    issuable: set[int] = set()
    for app in pending:
        entries: list[Entry] = [e for kept in retained for e in _app_entries(kept)]
        entries.extend(_app_entries(app))
        model = CapacityModel(grants, entries, fixed)
        if model.feasible():
            retained.append(app)
            issuable.add(app.id)
    return issuable, retained


# --------------------------------------------------------------------------
# Grant lifecycle
# --------------------------------------------------------------------------


def create_authorization(
    conn: sqlite3.Connection,
    holder: str | None,
    citation_ids: Sequence[int],
    venues: Sequence[str],
    valid_from: date,
    valid_until: date,
    quota: int,
) -> dict[str, Any]:
    _require_citations_exist(conn, citation_ids)
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO authorizations (holder, citation_ids_json, venues_json, "
            "valid_from, valid_until, quota) VALUES (?, ?, ?, ?, ?, ?)",
            (
                holder, db.dumps(list(citation_ids)), db.dumps(list(venues)),
                _iso(valid_from), _iso(valid_until), int(quota),
            ),
        )
        grant_id = int(cur.lastrowid)
    return authorization_view(conn, grant_id)


def withdraw_authorization(conn: sqlite3.Connection, grant_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM authorizations WHERE id = ?", (grant_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "authorization_not_found",
                           f"authorization {grant_id} does not exist")
    if not row["withdrawn"]:
        with db.transaction(conn):
            conn.execute(
                "UPDATE authorizations SET withdrawn = 1, "
                "withdrawn_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                (grant_id,),
            )
    return authorization_view(conn, grant_id)


def authorization_view(conn: sqlite3.Connection, grant_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM authorizations WHERE id = ?", (grant_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "authorization_not_found",
                           f"authorization {grant_id} does not exist")
    return {
        "authorization_id": row["id"],
        "holder": row["holder"],
        "citation_ids": db.loads(row["citation_ids_json"]),
        "venues": db.loads(row["venues_json"]),
        "valid_from": row["valid_from"],
        "valid_until": row["valid_until"],
        "quota": int(row["quota"]),
        "withdrawn": bool(row["withdrawn"]),
        "withdrawn_at": row["withdrawn_at"],
        "created_at": row["created_at"],
    }


def list_authorizations(conn: sqlite3.Connection, include_withdrawn: bool = True) -> list[dict]:
    rows = conn.execute(
        "SELECT id FROM authorizations ORDER BY id"
        if include_withdrawn
        else "SELECT id FROM authorizations WHERE withdrawn = 0 ORDER BY id"
    ).fetchall()
    return [authorization_view(conn, row["id"]) for row in rows]


# --------------------------------------------------------------------------
# Application lifecycle
# --------------------------------------------------------------------------


def create_application(
    conn: sqlite3.Connection,
    venue: str,
    start_date: date,
    end_date: date,
    citation_ids: Sequence[int],
    note: str | None,
) -> dict[str, Any]:
    _require_citations_exist(conn, citation_ids)
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO exhibition_applications (venue, start_date, end_date, "
            "citation_ids_json, note) VALUES (?, ?, ?, ?, ?)",
            (venue, _iso(start_date), _iso(end_date),
             db.dumps(list(citation_ids)), note),
        )
        app_id = int(cur.lastrowid)
    return application_view(conn, app_id)


def revoke_application(conn: sqlite3.Connection, app_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM exhibition_applications WHERE id = ?", (app_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "application_not_found",
                           f"exhibition application {app_id} does not exist")
    if row["status"] == "issued":
        raise ServiceError(409, "application_already_issued",
                           "an issued exhibition cannot be revoked")
    if row["status"] == "pending":
        with db.transaction(conn):
            conn.execute(
                "UPDATE exhibition_applications SET status = 'revoked', "
                "revoked_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                (app_id,),
            )
    # Re-deciding who is issuable is implicit in the next evaluation; the
    # revoked row is excluded from the pending set already.
    return application_view(conn, app_id)


def _application_status(conn: sqlite3.Connection, row: sqlite3.Row,
                        issuable: set[int] | None) -> str:
    if row["status"] == "revoked":
        return "revoked"
    if row["status"] == "issued":
        return "issued"
    if issuable is None:
        issuable, _ = evaluate_pending(conn)
    return "issuable" if row["id"] in issuable else "waitlist"


def application_view(
    conn: sqlite3.Connection,
    app_id: int,
    detail: bool = True,
    issuable: set[int] | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM exhibition_applications WHERE id = ?", (app_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "application_not_found",
                           f"exhibition application {app_id} does not exist")
    status = _application_status(conn, row, issuable)
    payload: dict[str, Any] = {
        "application_id": row["id"],
        "venue": row["venue"],
        "start_date": row["start_date"],
        "end_date": row["end_date"],
        "citation_ids": db.loads(row["citation_ids_json"]),
        "note": row["note"],
        "status": status,
        "status_text": STATUS_TEXT[status],
        "created_at": row["created_at"],
        "revoked_at": row["revoked_at"],
    }
    if detail:
        payload["citations"] = [
            publication_view(conn, cid, include_current=False)
            for cid in db.loads(row["citation_ids_json"])
        ]
        issuance = conn.execute(
            "SELECT * FROM exhibition_issuances WHERE application_id = ?", (app_id,)
        ).fetchone()
        payload["issuance"] = None if issuance is None else issuance_view(conn, issuance["id"])
    return payload


def list_applications(
    conn: sqlite3.Connection, status: str | None = None
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM exhibition_applications ORDER BY id"
    ).fetchall()
    issuable, _ = evaluate_pending(conn)
    out = []
    for row in rows:
        current = _application_status(conn, row, issuable)
        if status is not None and current != status:
            continue
        out.append(application_view(conn, row["id"], detail=False, issuable=issuable))
    return out


# --------------------------------------------------------------------------
# Issuance
# --------------------------------------------------------------------------


def issue_application(conn: sqlite3.Connection, app_id: int) -> tuple[dict[str, Any], bool]:
    """Issue a licence.  Returns (view, already_issued).

    Re-issuing an already-issued application is idempotent: the original
    credential and its fixed grant allocations come back untouched.  All
    decisions happen inside one write transaction so concurrent issues are
    serialized against one complete fact base.
    """
    with db.transaction(conn):
        row = conn.execute(
            "SELECT * FROM exhibition_applications WHERE id = ?", (app_id,)
        ).fetchone()
        if row is None:
            raise ServiceError(404, "application_not_found",
                               f"exhibition application {app_id} does not exist")

        existing = conn.execute(
            "SELECT id FROM exhibition_issuances WHERE application_id = ?", (app_id,)
        ).fetchone()
        if existing is not None:
            already = True
            issuance_id = existing["id"]
        else:
            if row["status"] == "revoked":
                raise ServiceError(409, "application_revoked",
                                   "a revoked application cannot be issued")
            issuable, retained = evaluate_pending(conn)
            if app_id not in issuable:
                raise ServiceError(409, "not_issuable",
                                   "the application is waitlist: the catalogue cannot be "
                                   "fully authorized together with earlier retained applications")
            grants = _load_grants(conn, active_only=True)
            fixed = _load_fixed_entries(conn)
            target = _app_from_row(row)
            target_entries = _app_entries(target)
            other_entries = [
                e for a in retained if a.id != app_id for e in _app_entries(a)
            ]
            model = CapacityModel(grants, target_entries + other_entries, fixed)
            assignment = model.pick_safe_assignment(target_entries, other_entries)
            if assignment is None:  # pragma: no cover - feasibility already established
                raise ServiceError(409, "not_issuable",
                                   "no safe grant assignment exists")

            cur = conn.execute(
                "INSERT INTO exhibition_issuances (application_id, venue, start_date, end_date) "
                "VALUES (?, ?, ?, ?)",
                (app_id, target.venue, target.start, target.end),
            )
            issuance_id = int(cur.lastrowid)
            credential_no = f"EXH-{issuance_id:06d}"
            conn.execute(
                "UPDATE exhibition_issuances SET credential_no = ? WHERE id = ?",
                (credential_no, issuance_id),
            )
            conn.execute(
                "UPDATE exhibition_applications SET status = 'issued' WHERE id = ?",
                (app_id,),
            )
            grants_by_id = {g.id: g for g in grants}
            for position, entry in enumerate(sorted(assignment, key=lambda e: e.citation_id)):
                grant = grants_by_id[assignment[entry]]
                conn.execute(
                    "INSERT INTO exhibition_issuance_entries (issuance_id, position, "
                    "citation_id, authorization_id, authorization_holder, authorization_quota, "
                    "valid_from, valid_until) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        issuance_id, position, entry.citation_id, grant.id, grant.holder,
                        grant.quota, grant.valid_from, grant.valid_until,
                    ),
                )
            already = False
    return issuance_view(conn, issuance_id), already


def issuance_view(conn: sqlite3.Connection, issuance_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM exhibition_issuances WHERE id = ?", (issuance_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "issuance_not_found",
                           f"issuance {issuance_id} does not exist")
    entry_rows = conn.execute(
        "SELECT * FROM exhibition_issuance_entries WHERE issuance_id = ? ORDER BY position",
        (issuance_id,),
    ).fetchall()
    entries = []
    for er in entry_rows:
        grant_row = conn.execute(
            "SELECT * FROM authorizations WHERE id = ?", (er["authorization_id"],)
        ).fetchone()
        entries.append({
            "position": er["position"],
            "citation_id": er["citation_id"],
            "citation": publication_view(conn, er["citation_id"], include_current=False),
            "authorization": {
                "authorization_id": er["authorization_id"],
                "holder": er["authorization_holder"],
                "quota": er["authorization_quota"],
                "valid_from": er["valid_from"],
                "valid_until": er["valid_until"],
                "currently_withdrawn": None if grant_row is None else bool(grant_row["withdrawn"]),
            },
        })
    return {
        "issuance_id": row["id"],
        "credential_no": row["credential_no"],
        "application_id": row["application_id"],
        "venue": row["venue"],
        "start_date": row["start_date"],
        "end_date": row["end_date"],
        "created_at": row["created_at"],
        "entries": entries,
    }


def list_issuances(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id FROM exhibition_issuances ORDER BY id").fetchall()
    return [issuance_view(conn, row["id"]) for row in rows]


def credential_view(conn: sqlite3.Connection, credential_no: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM exhibition_issuances WHERE credential_no = ?", (credential_no,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "credential_not_found",
                           f"credential {credential_no!r} does not exist")
    return issuance_view(conn, row["id"])
