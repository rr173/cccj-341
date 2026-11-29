"""Public collection excerpt links and geographic protection orders.

An archivist selects a non-empty list of published citations that were judged
consistent at publication time and receives an unguessable capability link.
The token is persisted in SQLite, so the link keeps working across restarts.

Visibility rules
----------------
* A protection order is a closed axis-aligned rectangle of non-zero area.
* A link binds every order effective at creation, and every later order that
  becomes effective while the link exists.  The rectangle is *copied* into the
  link's binding, so:
    - lifting an order never restores anything on an existing link;
    - lifting an order only affects links created afterwards;
    - with overlapping orders, lifting one still leaves the other one's
      rectangle protecting the same progress.
* For each citation the service walks the published snapshot (its two evidence
  geometries, bound sheet versions, comparison intervals and direction).  At
  common progress ``s`` it suppresses ``s`` whenever either public point lies
  inside any bound closed rectangle.  What remains are maximal positive-length
  intervals; a corner graze masks a single point and therefore still splits
  the progress instead of being bridged.
* Every mutation runs in ``BEGIN IMMEDIATE`` and public reads use one deferred
  read snapshot, so creation, protection changes, disablement and public
  reads always correspond to one complete serialization order.
"""

from __future__ import annotations

import secrets
import sqlite3
from fractions import Fraction
from typing import Any, Sequence

from . import db
from .exact import exact_str, parse_exact
from .excerpt_geometry import Rect, build_citation_excerpt
from .mapping import PathError, map_polyline
from .service import ServiceError, sheet_geometry

TOKEN_BYTES = 32  # 256 bits of entropy; unguessable and restart-stable.

# Presentation-only conversion endpoint; never exposes raw evidence.
PUBLIC_PATH_PREFIX = "/public/excerpts/"


# --------------------------------------------------------------------------
# Loading helpers
# --------------------------------------------------------------------------


def _bounds(row: sqlite3.Row) -> tuple[Fraction, Fraction, Fraction, Fraction]:
    return (
        parse_exact(row["x_min"]),
        parse_exact(row["y_min"]),
        parse_exact(row["x_max"]),
        parse_exact(row["y_max"]),
    )


def _rect_from_row(row: sqlite3.Row) -> Rect:
    x_min, y_min, x_max, y_max = _bounds(row)
    return Rect(x_min, y_min, x_max, y_max)


def validate_rectangle(corners: Sequence[Sequence[Fraction]]) -> Rect:
    """Validate two diagonal corners and normalise them into a closed rect."""
    if len(corners) != 2:
        raise ServiceError(422, "bad_protection_rect",
                           "a protection order requires exactly two diagonal corners")
    (x1, y1) = corners[0]
    (x2, y2) = corners[1]
    if x1 == x2 or y1 == y2:
        raise ServiceError(
            422, "zero_area_protection_rect",
            "the two diagonal corners must span a non-zero axis-aligned area",
        )
    return Rect(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


def _rect_json(rect: Rect) -> dict:
    return {
        "x_min": exact_str(rect.x_min),
        "y_min": exact_str(rect.y_min),
        "x_max": exact_str(rect.x_max),
        "y_max": exact_str(rect.y_max),
        "closed": True,
        "corners": [
            [exact_str(rect.x_min), exact_str(rect.y_min)],
            [exact_str(rect.x_max), exact_str(rect.y_max)],
        ],
    }


# --------------------------------------------------------------------------
# Protection orders
# --------------------------------------------------------------------------


def _order_view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "order_id": row["id"],
        "active": bool(row["active"]),
        "note": row["note"],
        "revoked_at": row["revoked_at"],
        "created_at": row["created_at"],
        "rectangle": _rect_json(_rect_from_row(row)),
    }


def create_protection_order(
    conn: sqlite3.Connection,
    corners: Sequence[Sequence[Fraction]],
    note: str | None = None,
) -> dict[str, Any]:
    rect = validate_rectangle(corners)
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO protection_orders (x_min, y_min, x_max, y_max, note) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                exact_str(rect.x_min), exact_str(rect.y_min),
                exact_str(rect.x_max), exact_str(rect.y_max), note,
            ),
        )
        order_id = int(cur.lastrowid)
        # Every link that exists now permanently inherits this rectangle.
        link_ids = [
            r["id"] for r in conn.execute("SELECT id FROM collection_links").fetchall()
        ]
        for link_id in link_ids:
            conn.execute(
                "INSERT OR IGNORE INTO collection_link_rects "
                "(link_id, order_id, x_min, y_min, x_max, y_max) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    link_id, order_id,
                    exact_str(rect.x_min), exact_str(rect.y_min),
                    exact_str(rect.x_max), exact_str(rect.y_max),
                ),
            )
    return order_view(conn, order_id)


def revoke_protection_order(conn: sqlite3.Connection, order_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM protection_orders WHERE id = ?", (order_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "protection_order_not_found",
                           f"protection order {order_id} does not exist")
    if row["active"]:
        with db.transaction(conn):
            conn.execute(
                "UPDATE protection_orders SET active = 0, "
                "revoked_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                (order_id,),
            )
    # Bindings already copied into existing links are intentionally left
    # untouched: lifting an order never widens an existing link.
    return order_view(conn, order_id)


def order_view(conn: sqlite3.Connection, order_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM protection_orders WHERE id = ?", (order_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "protection_order_not_found",
                           f"protection order {order_id} does not exist")
    return _order_view(row)


def list_protection_orders(
    conn: sqlite3.Connection, include_revoked: bool = True
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM protection_orders"
    if not include_revoked:
        sql += " WHERE active = 1"
    rows = conn.execute(sql + " ORDER BY id").fetchall()
    return [_order_view(row) for row in rows]


# --------------------------------------------------------------------------
# Collection links
# --------------------------------------------------------------------------


def _load_link_row(conn: sqlite3.Connection, link_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM collection_links WHERE id = ?", (link_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "link_not_found", f"collection link {link_id} does not exist")
    return row


def _link_citation_ids(conn: sqlite3.Connection, link_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT citation_id FROM collection_link_citations "
        "WHERE link_id = ? ORDER BY position",
        (link_id,),
    ).fetchall()
    return [r["citation_id"] for r in rows]


def _eligible_publication(conn: sqlite3.Connection, citation_id: int) -> sqlite3.Row:
    row = db.get_publication(conn, citation_id)
    if row is None:
        raise ServiceError(422, "citation_not_found",
                           f"published citation {citation_id} does not exist")
    if not row["agreed"]:
        raise ServiceError(
            422, "citation_not_agreed",
            f"citation {citation_id} was not judged consistent at publication time",
        )
    return row


def _insert_token(conn: sqlite3.Connection, note: str | None = None) -> tuple[int, str]:
    for _ in range(8):
        token = secrets.token_urlsafe(TOKEN_BYTES)
        try:
            cur = conn.execute(
                "INSERT INTO collection_links (token, note) VALUES (?, ?)",
                (token, note),
            )
            return int(cur.lastrowid), token
        except sqlite3.IntegrityError:  # pragma: no cover - astronomically unlikely
            continue
    raise ServiceError(500, "token_generation_failed",
                       "could not allocate a unique link token")


def create_link(
    conn: sqlite3.Connection,
    citation_ids: Sequence[int],
    note: str | None = None,
) -> dict[str, Any]:
    if not citation_ids:
        raise ServiceError(422, "empty_citation_list",
                           "a collection link needs at least one citation")
    if len(set(citation_ids)) != len(citation_ids):
        raise ServiceError(422, "duplicate_citation",
                           "a citation may appear only once in a link")
    with db.transaction(conn):
        for cid in citation_ids:
            _eligible_publication(conn, cid)
        link_id, _token = _insert_token(conn, note)
        for position, cid in enumerate(citation_ids):
            conn.execute(
                "INSERT INTO collection_link_citations (link_id, position, citation_id) "
                "VALUES (?, ?, ?)",
                (link_id, position, cid),
            )
        # Freeze the rectangles of every order effective right now.
        active = conn.execute(
            "SELECT * FROM protection_orders WHERE active = 1 ORDER BY id"
        ).fetchall()
        for order in active:
            conn.execute(
                "INSERT OR IGNORE INTO collection_link_rects "
                "(link_id, order_id, x_min, y_min, x_max, y_max) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    link_id, order["id"], order["x_min"], order["y_min"],
                    order["x_max"], order["y_max"],
                ),
            )
    return link_view(conn, link_id)


def disable_link(conn: sqlite3.Connection, link_id: int) -> dict[str, Any]:
    row = _load_link_row(conn, link_id)
    if not row["disabled"]:
        with db.transaction(conn):
            conn.execute(
                "UPDATE collection_links SET disabled = 1, "
                "disabled_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                (link_id,),
            )
    return link_view(conn, link_id)


def link_view(conn: sqlite3.Connection, link_id: int) -> dict[str, Any]:
    row = _load_link_row(conn, link_id)
    citation_ids = _link_citation_ids(conn, link_id)
    bound = conn.execute(
        "SELECT order_id FROM collection_link_rects WHERE link_id = ? ORDER BY order_id",
        (link_id,),
    ).fetchall()
    return {
        "link_id": row["id"],
        "token": row["token"],
        "url": PUBLIC_PATH_PREFIX + row["token"],
        "note": row["note"],
        "disabled": bool(row["disabled"]),
        "disabled_at": row["disabled_at"],
        "created_at": row["created_at"],
        "citation_ids": citation_ids,
        "bound_order_ids": [r["order_id"] for r in bound],
    }


def list_links(
    conn: sqlite3.Connection, include_disabled: bool = True
) -> list[dict[str, Any]]:
    sql = "SELECT id FROM collection_links"
    if not include_disabled:
        sql += " WHERE disabled = 0"
    rows = conn.execute(sql + " ORDER BY id").fetchall()
    return [link_view(conn, row["id"]) for row in rows]


# --------------------------------------------------------------------------
# Excerpt rendering
# --------------------------------------------------------------------------


def _snapshot_paths(conn: sqlite3.Connection, row: sqlite3.Row):
    """Rebuild both public paths from the publication's own bound versions."""
    try:
        a_vertices = tuple(
            tuple(parse_exact(c) for c in p) for p in db.loads(row["a_vertices_json"])
        )
        a_params = tuple(parse_exact(t) for t in db.loads(row["a_params_json"]))
        b_vertices = tuple(
            tuple(parse_exact(c) for c in p) for p in db.loads(row["b_vertices_json"])
        )
        b_params = tuple(parse_exact(t) for t in db.loads(row["b_params_json"]))
        _, geo_a = sheet_geometry(conn, row["sheet_a_version_id"])
        _, geo_b = sheet_geometry(conn, row["sheet_b_version_id"])
        path_a = map_polyline(geo_a, a_vertices, a_params)
        path_b = map_polyline(geo_b, b_vertices, b_params)
    except PathError as exc:  # pragma: no cover - snapshot was valid at publish time
        raise ServiceError(500, "snapshot_unreadable", exc.detail) from exc
    interval_a = tuple(parse_exact(t) for t in db.loads(row["interval_a_json"]))
    interval_b = tuple(parse_exact(t) for t in db.loads(row["interval_b_json"]))
    direction = row["orientation_selected"]
    if direction not in ("forward", "reverse"):
        requested = row["orientation_requested"]
        direction = requested if requested in ("forward", "reverse") else "forward"
    return path_a, path_b, interval_a, interval_b, direction


def citation_excerpt(
    conn: sqlite3.Connection,
    publication: sqlite3.Row,
    rects: Sequence[Rect],
) -> dict[str, Any]:
    path_a, path_b, interval_a, interval_b, direction = _snapshot_paths(conn, publication)
    return build_citation_excerpt(
        path_a, path_b,
        (interval_a[0], interval_a[1]),
        (interval_b[0], interval_b[1]),
        direction == "reverse",
        rects,
    )


def public_excerpt(conn: sqlite3.Connection, token: str) -> dict[str, Any]:
    """Resolve a capability token to the public-only citation excerpts."""
    with db.read_transaction(conn):
        link = conn.execute(
            "SELECT * FROM collection_links WHERE token = ?", (token,)
        ).fetchone()
        if link is None:
            raise ServiceError(404, "link_not_found",
                               "no collection link exists for this token")
        if link["disabled"]:
            raise ServiceError(410, "link_disabled",
                               "this collection link has been disabled")
        citation_ids = _link_citation_ids(conn, link["id"])
        rects = [
            _rect_from_row(row)
            for row in conn.execute(
                "SELECT * FROM collection_link_rects WHERE link_id = ? ORDER BY order_id",
                (link["id"],),
            ).fetchall()
        ]
        publications = []
        for cid in citation_ids:
            row = db.get_publication(conn, cid)
            if row is None:  # pragma: no cover - FK integrity protects this
                continue
            publications.append(row)
        # Render inside the same snapshot so a concurrent protection change or
        # disablement cannot produce a half-old, half-new response.
        excerpts = [
            (row["id"], citation_excerpt(conn, row, rects)) for row in publications
        ]
    # The public payload is deliberately minimal: the citation ids in the
    # archivist's list and their public excerpts, and nothing else.  No
    # evidence, sheet, mapping, comparison or exhibition material is reachable
    # through a link.
    return {
        "citations": [
            {"citation_id": citation_id, "excerpt": excerpt}
            for citation_id, excerpt in excerpts
        ],
    }
