"""Application service: registration, mapping, comparison and publication.

The service is deliberately framework-agnostic so it can be unit-tested
without HTTP.  ``app.main`` is a thin FastAPI wrapper around it.
"""

from __future__ import annotations

import sqlite3
from fractions import Fraction
from typing import Any, Sequence

from .exact import exact_str, jsonable, parse_exact, parse_point
from .geometry import GeometryError, SheetGeometry, Triangle, make_triangle, validate_triangulation
from .mapping import (
    MappingResult,
    PathError,
    compare_evidence_paths,
    map_polyline,
    validate_vertices,
)


class ServiceError(Exception):
    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------
# Serialisation helpers
# --------------------------------------------------------------------------


def triangles_to_json(tris: Sequence[Triangle]) -> list[dict]:
    return [
        {
            "local": [[exact_str(p[0]), exact_str(p[1])] for p in t.local],
            "public": [[exact_str(p[0]), exact_str(p[1])] for p in t.public],
        }
        for t in tris
    ]


def build_triangles(raw: Sequence[dict]) -> list[Triangle]:
    tris: list[Triangle] = []
    try:
        for seq, item in enumerate(raw):
            local = [parse_point(p) for p in item["local"]]
            public = [parse_point(p) for p in item["public"]]
            tris.append(make_triangle(seq, local, public))
        validate_triangulation(tris)
    except GeometryError as exc:
        raise ServiceError(422, exc.code, exc.detail) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise ServiceError(422, "malformed_triangle", str(exc)) from exc
    return tris


def sheet_geometry(conn: sqlite3.Connection, version_id: int) -> tuple[sqlite3.Row, SheetGeometry]:
    from . import db

    row = db.get_version(conn, version_id)
    if row is None:
        raise ServiceError(404, "version_not_found", f"sheet version {version_id} does not exist")
    sheet = db.get_sheet(conn, row["sheet_id"])
    tris = build_triangles(db.loads(row["triangles_json"]))
    return row, SheetGeometry(sheet_id=row["sheet_id"], version_id=row["id"],
                              version_no=row["version"], triangles=tuple(tris))


def current_geometry(conn: sqlite3.Connection, sheet_id: int) -> tuple[sqlite3.Row, SheetGeometry]:
    from . import db

    row = db.current_version(conn, sheet_id)
    if row is None:
        raise ServiceError(404, "sheet_not_found", f"sheet {sheet_id} does not exist")
    return sheet_geometry(conn, row["id"])


def _vertices_from_json(raw: Sequence[Sequence[str]]) -> tuple[tuple[Fraction, Fraction], ...]:
    return tuple(parse_point(p) for p in raw)


def _params_from_json(raw: Sequence[str]) -> tuple[Fraction, ...]:
    return tuple(parse_exact(p) for p in raw)


# --------------------------------------------------------------------------
# Sheet registration
# --------------------------------------------------------------------------


def create_sheet(
    conn: sqlite3.Connection,
    name: str,
    note: str | None,
    triangles_raw: Sequence[dict],
) -> dict:
    from . import db

    tris = build_triangles(triangles_raw)
    with db.transaction(conn):
        cur = conn.execute("INSERT INTO sheets (name, note) VALUES (?, ?)", (name, note))
        sheet_id = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO sheet_versions (sheet_id, version, note, triangles_json) "
            "VALUES (?, 1, ?, ?)",
            (sheet_id, note, db.dumps(triangles_to_json(tris))),
        )
        version_id = int(cur.lastrowid)
    return {
        "sheet_id": sheet_id,
        "version": 1,
        "version_id": version_id,
        "triangle_count": len(tris),
    }


def revise_sheet(
    conn: sqlite3.Connection,
    sheet_id: int,
    note: str | None,
    triangles_raw: Sequence[dict],
) -> dict:
    from . import db

    if db.get_sheet(conn, sheet_id) is None:
        raise ServiceError(404, "sheet_not_found", f"sheet {sheet_id} does not exist")
    tris = build_triangles(triangles_raw)
    with db.transaction(conn):
        row = conn.execute(
            "SELECT MAX(version) AS v FROM sheet_versions WHERE sheet_id = ?", (sheet_id,)
        ).fetchone()
        next_version = int(row["v"]) + 1
        cur = conn.execute(
            "INSERT INTO sheet_versions (sheet_id, version, note, triangles_json) "
            "VALUES (?, ?, ?, ?)",
            (sheet_id, next_version, note, db.dumps(triangles_to_json(tris))),
        )
        version_id = int(cur.lastrowid)
    return {
        "sheet_id": sheet_id,
        "version": next_version,
        "version_id": version_id,
        "triangle_count": len(tris),
    }


# --------------------------------------------------------------------------
# Annotations / mapping
# --------------------------------------------------------------------------


def _map_report(sheet: SheetGeometry, vertices: Sequence[Any], params: Sequence[Any]) -> dict:
    try:
        result = map_polyline(sheet, vertices, params)
    except PathError as exc:
        raise ServiceError(422, exc.code, exc.detail) from exc
    return result


def map_on_version(
    conn: sqlite3.Connection,
    version_id: int,
    vertices_raw: Sequence[Any],
    params_raw: Sequence[Any],
) -> dict:
    _, geo = sheet_geometry(conn, version_id)
    vertices = _vertices_from_json(vertices_raw)
    params = _params_from_json(params_raw)
    result = _map_report(geo, vertices, params)
    payload = result.to_json()
    payload["sheet_id"] = geo.sheet_id
    payload["sheet_version"] = geo.version_no
    payload["version_id"] = geo.version_id
    return payload


def annotation_positions(result: MappingResult) -> list[dict]:
    rows = []
    for i, (vertex, t) in enumerate(zip(result.vertices, result.params)):
        p = result.position(t)
        rows.append({
            "index": i,
            "local": [exact_str(vertex[0]), exact_str(vertex[1])],
            "t": exact_str(t),
            "mapped": p is not None,
            "public": None if p is None else [exact_str(p[0]), exact_str(p[1])],
        })
    return rows


def create_evidence(
    conn: sqlite3.Connection,
    feature_id: int,
    sheet_id: int,
    sheet_version: int | None,
    label: str | None,
    vertices_raw: Sequence[Any],
    params_raw: Sequence[Any],
) -> dict:
    from . import db

    if db.get_sheet(conn, sheet_id) is None:
        raise ServiceError(404, "sheet_not_found", f"sheet {sheet_id} does not exist")
    feature = conn.execute("SELECT * FROM features WHERE id = ?", (feature_id,)).fetchone()
    if feature is None:
        raise ServiceError(404, "feature_not_found", f"feature {feature_id} does not exist")
    if sheet_version is not None:
        version_row = conn.execute(
            "SELECT * FROM sheet_versions WHERE sheet_id = ? AND version = ?",
            (sheet_id, sheet_version),
        ).fetchone()
        if version_row is None:
            raise ServiceError(404, "version_not_found",
                               f"sheet {sheet_id} has no version {sheet_version}")
    else:
        version_row = db.current_version(conn, sheet_id)
        if version_row is None:
            raise ServiceError(404, "sheet_not_found", f"sheet {sheet_id} does not exist")

    vertices = _vertices_from_json(vertices_raw)
    params = _params_from_json(params_raw)
    try:
        validate_vertices(vertices, params)
    except PathError as exc:
        raise ServiceError(422, exc.code, exc.detail) from exc
    _, geo = sheet_geometry(conn, version_row["id"])
    result = _map_report(geo, vertices, params)

    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO evidence (feature_id, sheet_id, sheet_version_id, label, "
            "vertices_json, params_json) VALUES (?, ?, ?, ?, ?, ?)",
            (
                feature_id, sheet_id, version_row["id"], label,
                db.dumps([[exact_str(p[0]), exact_str(p[1])] for p in vertices]),
                db.dumps([exact_str(t) for t in params]),
            ),
        )
        evidence_id = int(cur.lastrowid)

    return evidence_view(conn, evidence_id)


def evidence_view(
    conn: sqlite3.Connection,
    evidence_id: int,
    include_current: bool = True,
) -> dict:
    from . import db

    row = db.get_evidence(conn, evidence_id)
    if row is None:
        raise ServiceError(404, "evidence_not_found", f"evidence {evidence_id} does not exist")
    vertices = _vertices_from_json(db.loads(row["vertices_json"]))
    params = _params_from_json(db.loads(row["params_json"]))
    _, bound_geo = sheet_geometry(conn, row["sheet_version_id"])
    bound_result = _map_report(bound_geo, vertices, params)
    sheet = db.get_sheet(conn, row["sheet_id"])
    payload: dict[str, Any] = {
        "evidence_id": row["id"],
        "feature_id": row["feature_id"],
        "sheet_id": row["sheet_id"],
        "sheet_name": sheet["name"],
        "label": row["label"],
        "bound_sheet_version": bound_geo.version_no,
        "bound_version_id": bound_geo.version_id,
        "vertices": payload_points(vertices),
        "params": [exact_str(t) for t in params],
        "mapping": bound_result.to_json(),
        "vertex_positions": annotation_positions(bound_result),
    }
    if include_current:
        current_row, current_geo = current_geometry(conn, row["sheet_id"])
        current_result = _map_report(current_geo, vertices, params)
        payload["current"] = {
            "sheet_version": current_geo.version_no,
            "version_id": current_geo.version_id,
            "same_version": current_geo.version_id == bound_geo.version_id,
            "mapping": current_result.to_json(),
            "vertex_positions": annotation_positions(current_result),
            "endpoint_shift": _endpoint_shift(bound_result, current_result),
        }
    return payload


def payload_points(vertices: Sequence[tuple[Fraction, Fraction]]) -> list[list[str]]:
    return [[exact_str(p[0]), exact_str(p[1])] for p in vertices]


def _endpoint_shift(bound: MappingResult, current: MappingResult) -> list[dict]:
    out = []
    for label, t in (("start", Fraction(0)), ("end", Fraction(1))):
        a = bound.position(t)
        b = current.position(t)
        entry: dict[str, Any] = {
            "endpoint": label,
            "bound_mapped": a is not None,
            "current_mapped": b is not None,
        }
        if a is not None:
            entry["bound_public"] = [exact_str(a[0]), exact_str(a[1])]
        if b is not None:
            entry["current_public"] = [exact_str(b[0]), exact_str(b[1])]
        if a is not None and b is not None:
            dx, dy = b[0] - a[0], b[1] - a[1]
            entry["shift_squared"] = exact_str(dx * dx + dy * dy)
        out.append(entry)
    return out


# --------------------------------------------------------------------------
# Comparison and publication
# --------------------------------------------------------------------------


def _load_evidence_paths(
    conn: sqlite3.Connection,
    evidence_id: int,
    basis: str,
) -> tuple[sqlite3.Row, MappingResult]:
    from . import db

    row = db.get_evidence(conn, evidence_id)
    if row is None:
        raise ServiceError(404, "evidence_not_found", f"evidence {evidence_id} does not exist")
    vertices = _vertices_from_json(db.loads(row["vertices_json"]))
    params = _params_from_json(db.loads(row["params_json"]))
    if basis == "published":
        version_row, geo = sheet_geometry(conn, row["sheet_version_id"])
    elif basis == "current":
        version_row, geo = current_geometry(conn, row["sheet_id"])
    else:
        raise ServiceError(422, "bad_basis", "basis must be published or current")
    return row, _map_report(geo, vertices, params)


def _compare(
    conn: sqlite3.Connection,
    feature_id: int,
    evidence_a: int,
    evidence_b: int,
    interval_a: Sequence[Fraction],
    interval_b: Sequence[Fraction],
    tolerance: Fraction,
    orientation: str,
    basis: str,
) -> dict:
    row_a, path_a = _load_evidence_paths(conn, evidence_a, basis)
    row_b, path_b = _load_evidence_paths(conn, evidence_b, basis)
    for row in (row_a, row_b):
        if row["feature_id"] != feature_id:
            raise ServiceError(409, "feature_mismatch",
                               f"evidence {row['id']} belongs to feature {row['feature_id']}")
    try:
        comparison = compare_evidence_paths(
            path_a, path_b,
            (Fraction(interval_a[0]), Fraction(interval_a[1])),
            (Fraction(interval_b[0]), Fraction(interval_b[1])),
            tolerance, orientation,
        )
    except PathError as exc:
        raise ServiceError(422, exc.code, exc.detail) from exc
    return {
        "basis": basis,
        "comparison": comparison,
        "evidence_a": {
            "evidence_id": row_a["id"],
            "sheet_id": row_a["sheet_id"],
            "sheet_version": path_a.sheet.version_no,
            "version_id": path_a.sheet.version_id,
            "mapping": path_a.to_json(),
            "vertex_positions": annotation_positions(path_a),
        },
        "evidence_b": {
            "evidence_id": row_b["id"],
            "sheet_id": row_b["sheet_id"],
            "sheet_version": path_b.sheet.version_no,
            "version_id": path_b.sheet.version_id,
            "mapping": path_b.to_json(),
            "vertex_positions": annotation_positions(path_b),
        },
    }


def compare(
    conn: sqlite3.Connection,
    feature_id: int,
    evidence_a: int,
    evidence_b: int,
    interval_a: Sequence[Fraction],
    interval_b: Sequence[Fraction],
    tolerance: Fraction,
    orientation: str,
    basis: str = "published",
) -> dict:
    return _compare(conn, feature_id, evidence_a, evidence_b, interval_a, interval_b,
                    tolerance, orientation, basis)


def publish(
    conn: sqlite3.Connection,
    feature_id: int,
    evidence_a: int,
    evidence_b: int,
    interval_a: Sequence[Fraction],
    interval_b: Sequence[Fraction],
    tolerance: Fraction,
    orientation: str,
    note: str | None,
    acknowledge_disagreement: bool,
) -> dict:
    from . import db

    feature = conn.execute("SELECT * FROM features WHERE id = ?", (feature_id,)).fetchone()
    if feature is None:
        raise ServiceError(404, "feature_not_found", f"feature {feature_id} does not exist")
    if evidence_a == evidence_b:
        raise ServiceError(422, "same_evidence", "two distinct evidence records are required")
    if tolerance < 0:
        raise ServiceError(422, "bad_tolerance", "tolerance must be non-negative")
    if orientation not in ("auto", "forward", "reverse"):
        raise ServiceError(422, "bad_orientation", "orientation must be auto, forward or reverse")
    a0, a1 = Fraction(interval_a[0]), Fraction(interval_a[1])
    b0, b1 = Fraction(interval_b[0]), Fraction(interval_b[1])
    if not (0 <= a0 < a1 <= 1) or not (0 <= b0 < b1 <= 1):
        raise ServiceError(422, "bad_interval", "intervals must satisfy 0 <= start < end <= 1")

    row_a, path_a = _load_evidence_paths(conn, evidence_a, "published")
    row_b, path_b = _load_evidence_paths(conn, evidence_b, "published")
    for row in (row_a, row_b):
        if row["feature_id"] != feature_id:
            raise ServiceError(409, "feature_mismatch",
                               f"evidence {row['id']} belongs to feature {row['feature_id']}")
    try:
        comparison = compare_evidence_paths(path_a, path_b, (a0, a1), (b0, b1),
                                            tolerance, orientation)
    except PathError as exc:
        raise ServiceError(422, exc.code, exc.detail) from exc
    if not comparison["agreed"] and not acknowledge_disagreement:
        raise ServiceError(
            409,
            "evidence_disagreement",
            "evidence is not consistent within tolerance; pass acknowledge_disagreement=true "
            "to record a published non-agreement explicitly",
        )

    def ev_json(row: sqlite3.Row) -> tuple[str, str]:
        return row["vertices_json"], row["params_json"]

    a_vertices, a_params = ev_json(row_a)
    b_vertices, b_params = ev_json(row_b)
    result_json = jsonable(comparison)
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO publications (feature_id, evidence_a, evidence_b, "
            "sheet_a_version_id, sheet_b_version_id, a_vertices_json, a_params_json, "
            "b_vertices_json, b_params_json, interval_a_json, interval_b_json, "
            "tolerance, orientation_requested, orientation_selected, agreed, "
            "result_json, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                feature_id, evidence_a, evidence_b,
                row_a["sheet_version_id"], row_b["sheet_version_id"],
                a_vertices, a_params, b_vertices, b_params,
                db.dumps([exact_str(a0), exact_str(a1)]),
                db.dumps([exact_str(b0), exact_str(b1)]),
                exact_str(tolerance), orientation,
                comparison["orientation_selected"],
                1 if comparison["agreed"] else 0,
                db.dumps(result_json), note,
            ),
        )
        pub_id = int(cur.lastrowid)
        for ev in (evidence_a, evidence_b):
            conn.execute(
                "INSERT INTO publication_claims (publication_id, evidence_id) VALUES (?, ?)",
                (pub_id, ev),
            )
    return publication_view(conn, pub_id, include_current=False)


def publication_view(
    conn: sqlite3.Connection, pub_id: int, include_current: bool = False
) -> dict:
    from . import db

    row = db.get_publication(conn, pub_id)
    if row is None:
        raise ServiceError(404, "publication_not_found", f"publication {pub_id} does not exist")
    feature = conn.execute("SELECT * FROM features WHERE id = ?", (row["feature_id"],)).fetchone()
    sheet_a = db.get_sheet(conn, db.get_version(conn, row["sheet_a_version_id"])["sheet_id"])
    sheet_b = db.get_sheet(conn, db.get_version(conn, row["sheet_b_version_id"])["sheet_id"])
    version_a = db.get_version(conn, row["sheet_a_version_id"])
    version_b = db.get_version(conn, row["sheet_b_version_id"])
    payload = {
        "publication_id": row["id"],
        "feature_id": row["feature_id"],
        "feature_name": feature["name"],
        "note": row["note"],
        "created_at": row["created_at"],
        "snapshot": {
            "evidence": [
                {
                    "evidence_id": row["evidence_a"],
                    "sheet_id": sheet_a["id"],
                    "sheet_name": sheet_a["name"],
                    "sheet_version": version_a["version"],
                    "version_id": version_a["id"],
                    "vertices": db.loads(row["a_vertices_json"]),
                    "params": db.loads(row["a_params_json"]),
                },
                {
                    "evidence_id": row["evidence_b"],
                    "sheet_id": sheet_b["id"],
                    "sheet_name": sheet_b["name"],
                    "sheet_version": version_b["version"],
                    "version_id": version_b["id"],
                    "vertices": db.loads(row["b_vertices_json"]),
                    "params": db.loads(row["b_params_json"]),
                },
            ],
            "interval_a": db.loads(row["interval_a_json"]),
            "interval_b": db.loads(row["interval_b_json"]),
            "tolerance": row["tolerance"],
            "orientation_requested": row["orientation_requested"],
            "orientation_selected": row["orientation_selected"],
            "agreed": bool(row["agreed"]),
            "result": db.loads(row["result_json"]),
        },
    }
    if include_current:
        payload["current_status"] = publication_status(conn, pub_id, detail=True)
    return payload


def publication_status(
    conn: sqlite3.Connection, pub_id: int, detail: bool = True
) -> dict:
    from . import db

    row = db.get_publication(conn, pub_id)
    if row is None:
        raise ServiceError(404, "publication_not_found", f"publication {pub_id} does not exist")
    version_a = db.get_version(conn, row["sheet_a_version_id"])
    version_b = db.get_version(conn, row["sheet_b_version_id"])
    current_a = db.current_version(conn, version_a["sheet_id"])
    current_b = db.current_version(conn, version_b["sheet_id"])

    a_vertices = _vertices_from_json(db.loads(row["a_vertices_json"]))
    a_params = _params_from_json(db.loads(row["a_params_json"]))
    b_vertices = _vertices_from_json(db.loads(row["b_vertices_json"]))
    b_params = _params_from_json(db.loads(row["b_params_json"]))
    _, geo_a = sheet_geometry(conn, current_a["id"])
    _, geo_b = sheet_geometry(conn, current_b["id"])
    path_a = _map_report(geo_a, a_vertices, a_params)
    path_b = _map_report(geo_b, b_vertices, b_params)

    interval_a = _params_from_json(db.loads(row["interval_a_json"]))
    interval_b = _params_from_json(db.loads(row["interval_b_json"]))
    tolerance = parse_exact(row["tolerance"])
    comparison = compare_evidence_paths(
        path_a, path_b,
        (interval_a[0], interval_a[1]), (interval_b[0], interval_b[1]),
        tolerance, row["orientation_requested"],
    )

    sheets_changed = {
        "a": current_a["id"] != version_a["id"],
        "b": current_b["id"] != version_b["id"],
    }
    status = "consistent" if comparison["agreed"] else "inconsistent"
    if sheets_changed["a"] or sheets_changed["b"]:
        if comparison["agreed"] and row["agreed"]:
            status = "consistent_after_recalibration"
        elif comparison["agreed"] and not row["agreed"]:
            status = "consistent_now"
        elif row["agreed"]:
            status = "inconsistent_after_recalibration"
    payload: dict[str, Any] = {
        "publication_id": pub_id,
        "published_agreed": bool(row["agreed"]),
        "currently_consistent": bool(comparison["agreed"]),
        "status": status,
        "sheets_changed": sheets_changed,
        "published_versions": {
            "a": {"sheet_id": version_a["sheet_id"], "version": version_a["version"], "version_id": version_a["id"]},
            "b": {"sheet_id": version_b["sheet_id"], "version": version_b["version"], "version_id": version_b["id"]},
        },
        "current_versions": {
            "a": {"sheet_id": current_a["sheet_id"], "version": current_a["version"], "version_id": current_a["id"]},
            "b": {"sheet_id": current_b["sheet_id"], "version": current_b["version"], "version_id": current_b["id"]},
        },
        "comparison": comparison,
    }
    if detail:
        payload["current_mapping"] = {
            "a": path_a.to_json(),
            "b": path_b.to_json(),
        }
    return payload


def list_publications(conn: sqlite3.Connection, feature_id: int | None = None) -> list[dict]:
    from . import db

    if feature_id is None:
        rows = conn.execute("SELECT * FROM publications ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM publications WHERE feature_id = ? ORDER BY id", (feature_id,)
        ).fetchall()
    return [publication_view(conn, row["id"], include_current=False) for row in rows]
