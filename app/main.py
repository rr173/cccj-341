"""FastAPI HTTP surface.

The API is intentionally stateless per request except for the SQLite archive:
all geometry is recomputed from immutable stored versions, and the client
never needs a GIS stack.
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from os import environ
from pathlib import Path
from typing import Iterator

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import db, exhibition_service as exh, service
from .exact import jsonable
from .exhibition_models import AuthorizationCreate, ExhibitionApplicationCreate
from .models import (
    CompareRequest,
    EvidenceCreate,
    FeatureCreate,
    MapRequest,
    PublishRequest,
    SheetCreate,
    SheetRevision,
)

DEFAULT_DB = environ.get("ARCHIVE_DB", str(Path("archive.db")))


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or DEFAULT_DB
    app = FastAPI(
        title="Map sheet annotation archive",
        version="1.0.0",
        description=(
            "Registration of triangulated map sheet versions, exact mapping of "
            "annotations into the public plane, evidence comparison and immutable "
            "publication citations."
        ),
    )
    app.state.db_path = path

    @asynccontextmanager
    async def lifespan(app_: FastAPI):
        # Validate the database is openable and the schema applies at startup.
        conn = db.connect(app_.state.db_path)
        conn.close()
        yield

    app.router.lifespan_context = lifespan

    def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
        """One connection per request: sqlite3 connections are not thread-safe."""
        conn = db.connect(request.app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    @app.exception_handler(service.ServiceError)
    async def _service_error(_: Request, exc: service.ServiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=jsonable({"error": exc.code, "detail": exc.detail}),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = []
        for err in exc.errors():
            item = {"type": err.get("type"), "loc": list(err.get("loc", [])), "msg": err.get("msg")}
            if err.get("ctx") is not None:
                item["ctx"] = {k: str(v) for k, v in err["ctx"].items()}
            errors.append(item)
        return JSONResponse(
            status_code=422,
            content=jsonable({"error": "validation_error", "detail": errors}),
        )

    # ---------------------------------------------------------------- health
    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    # --------------------------------------------------------------- features
    @app.post("/features", status_code=201)
    def create_feature(
        body: FeatureCreate, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        with db.transaction(conn):
            cur = conn.execute(
                "INSERT INTO features (name, description) VALUES (?, ?)",
                (body.name, body.description),
            )
            feature_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM features WHERE id = ?", (feature_id,)).fetchone()
        return jsonable(dict(row))

    @app.get("/features")
    def list_features(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
        rows = conn.execute("SELECT * FROM features ORDER BY id").fetchall()
        return jsonable([dict(r) for r in rows])

    @app.get("/features/{feature_id}")
    def get_feature(feature_id: int, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        row = conn.execute("SELECT * FROM features WHERE id = ?", (feature_id,)).fetchone()
        if row is None:
            raise service.ServiceError(404, "feature_not_found", f"feature {feature_id} does not exist")
        evidence = conn.execute(
            "SELECT id, sheet_id, sheet_version_id, label FROM evidence WHERE feature_id = ? ORDER BY id",
            (feature_id,),
        ).fetchall()
        publications = conn.execute(
            "SELECT id FROM publications WHERE feature_id = ? ORDER BY id", (feature_id,)
        ).fetchall()
        return jsonable({
            **dict(row),
            "evidence": [dict(r) for r in evidence],
            "publications": [r["id"] for r in publications],
        })

    # ----------------------------------------------------------------- sheets
    @app.post("/sheets", status_code=201)
    def create_sheet(
        body: SheetCreate, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        return jsonable(service.create_sheet(conn, body.name, body.note,
                                             [t.model_dump() for t in body.triangles]))

    @app.get("/sheets")
    def list_sheets(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
        rows = conn.execute("SELECT * FROM sheets ORDER BY id").fetchall()
        out = []
        for row in rows:
            current = db.current_version(conn, row["id"])
            out.append({
                **dict(row),
                "current_version": current["version"],
                "current_version_id": current["id"],
            })
        return jsonable(out)

    @app.get("/sheets/{sheet_id}")
    def get_sheet(sheet_id: int, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        row = db.get_sheet(conn, sheet_id)
        if row is None:
            raise service.ServiceError(404, "sheet_not_found", f"sheet {sheet_id} does not exist")
        versions = db.get_versions(conn, sheet_id)
        current = db.current_version(conn, sheet_id)
        return jsonable({
            **dict(row),
            "current_version": current["version"],
            "current_version_id": current["id"],
            "versions": [
                {
                    "version": v["version"],
                    "version_id": v["id"],
                    "note": v["note"],
                    "created_at": v["created_at"],
                    "triangle_count": len(db.loads(v["triangles_json"])),
                }
                for v in versions
            ],
        })

    @app.get("/sheets/{sheet_id}/versions/{version}")
    def get_sheet_version(
        sheet_id: int, version: int, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        row = conn.execute(
            "SELECT * FROM sheet_versions WHERE sheet_id = ? AND version = ?",
            (sheet_id, version),
        ).fetchone()
        if row is None:
            raise service.ServiceError(404, "version_not_found",
                                       f"sheet {sheet_id} has no version {version}")
        return jsonable({
            "sheet_id": sheet_id,
            "version": row["version"],
            "version_id": row["id"],
            "note": row["note"],
            "created_at": row["created_at"],
            "triangles": db.loads(row["triangles_json"]),
        })

    @app.post("/sheets/{sheet_id}/versions", status_code=201)
    def revise_sheet(
        sheet_id: int,
        body: SheetRevision,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return jsonable(service.revise_sheet(conn, sheet_id, body.note,
                                             [t.model_dump() for t in body.triangles]))

    # -------------------------------------------------------------- mapping
    @app.post("/sheets/{sheet_id}/versions/{version}/map")
    def map_on_version(
        sheet_id: int,
        version: int,
        body: MapRequest,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        row = conn.execute(
            "SELECT * FROM sheet_versions WHERE sheet_id = ? AND version = ?",
            (sheet_id, version),
        ).fetchone()
        if row is None:
            raise service.ServiceError(404, "version_not_found",
                                       f"sheet {sheet_id} has no version {version}")
        return jsonable(service.map_on_version(
            conn, row["id"], body.vertices, body.params
        ))

    @app.post("/sheets/{sheet_id}/map")
    def map_on_current(
        sheet_id: int,
        body: MapRequest,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        current = db.current_version(conn, sheet_id)
        if current is None:
            raise service.ServiceError(404, "sheet_not_found", f"sheet {sheet_id} does not exist")
        return jsonable(service.map_on_version(
            conn, current["id"], body.vertices, body.params
        ))

    # ------------------------------------------------------------- evidence
    @app.post("/features/{feature_id}/evidence", status_code=201)
    def create_evidence(
        feature_id: int,
        body: EvidenceCreate,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return jsonable(service.create_evidence(
            conn, feature_id, body.sheet_id, body.sheet_version, body.label,
            body.vertices, body.params,
        ))

    @app.get("/evidence/{evidence_id}")
    def get_evidence(
        evidence_id: int,
        include_current: bool = Query(True),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return jsonable(service.evidence_view(conn, evidence_id, include_current))

    # ------------------------------------------------------------ comparison
    @app.post("/features/{feature_id}/compare")
    def compare_evidence(
        feature_id: int,
        body: CompareRequest,
        basis: str = Query("published", pattern="^(published|current)$"),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return jsonable(service.compare(
            conn, feature_id, body.evidence_a, body.evidence_b,
            body.interval_a, body.interval_b, body.tolerance, body.orientation, basis,
        ))

    # ----------------------------------------------------------- publication
    @app.post("/features/{feature_id}/publications", status_code=201)
    def publish(
        feature_id: int,
        body: PublishRequest,
        acknowledge_disagreement: bool = Query(False),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return jsonable(service.publish(
            conn, feature_id, body.evidence_a, body.evidence_b,
            body.interval_a, body.interval_b, body.tolerance, body.orientation,
            body.note, acknowledge_disagreement,
        ))

    @app.get("/publications")
    def list_publications(
        feature_id: int | None = Query(None, gt=0),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> list[dict]:
        return jsonable(service.list_publications(conn, feature_id))

    @app.get("/publications/{publication_id}")
    def get_publication(
        publication_id: int,
        include_current: bool = Query(False),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return jsonable(service.publication_view(conn, publication_id, include_current))

    @app.get("/publications/{publication_id}/status")
    def publication_status(
        publication_id: int, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        return jsonable(service.publication_status(conn, publication_id, detail=True))

    # -------------------------------------------------------- authorizations
    @app.post("/authorizations", status_code=201)
    def create_authorization(
        body: AuthorizationCreate, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        return jsonable(exh.create_authorization(
            conn, body.holder, body.citation_ids, body.venues,
            body.valid_from, body.valid_until, body.quota,
        ))

    @app.get("/authorizations")
    def list_authorizations(
        include_withdrawn: bool = Query(True),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> list[dict]:
        with db.read_transaction(conn):
            return jsonable(exh.list_authorizations(conn, include_withdrawn))

    @app.get("/authorizations/{authorization_id}")
    def get_authorization(
        authorization_id: int, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        with db.read_transaction(conn):
            return jsonable(exh.authorization_view(conn, authorization_id))

    @app.post("/authorizations/{authorization_id}/withdraw")
    def withdraw_authorization(
        authorization_id: int, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        return jsonable(exh.withdraw_authorization(conn, authorization_id))

    # ------------------------------------------------------ exhibition apps
    @app.post("/exhibitions/applications", status_code=201)
    def create_exhibition_application(
        body: ExhibitionApplicationCreate, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        return jsonable(exh.create_application(
            conn, body.venue, body.start_date, body.end_date,
            body.citation_ids, body.note,
        ))

    @app.get("/exhibitions/applications")
    def list_exhibition_applications(
        status: str | None = Query(
            None, pattern="^(issuable|waitlist|revoked|issued)$"
        ),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> list[dict]:
        with db.read_transaction(conn):
            return jsonable(exh.list_applications(conn, status))

    @app.get("/exhibitions/applications/{application_id}")
    def get_exhibition_application(
        application_id: int, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        with db.read_transaction(conn):
            return jsonable(exh.application_view(conn, application_id))

    @app.post("/exhibitions/applications/{application_id}/revoke")
    def revoke_exhibition_application(
        application_id: int, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        return jsonable(exh.revoke_application(conn, application_id))

    @app.post("/exhibitions/applications/{application_id}/issue")
    def issue_exhibition(
        application_id: int, conn: sqlite3.Connection = Depends(get_conn)
    ) -> JSONResponse:
        view, already = exh.issue_application(conn, application_id)
        return JSONResponse(status_code=200 if already else 201, content=jsonable(view))

    # ------------------------------------------------------------- issuances
    @app.get("/exhibitions/issuances")
    def list_issuances(conn: sqlite3.Connection = Depends(get_conn)) -> list[dict]:
        with db.read_transaction(conn):
            return jsonable(exh.list_issuances(conn))

    @app.get("/exhibitions/issuances/by-credential/{credential_no}")
    def get_issuance_by_credential(
        credential_no: str, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        with db.read_transaction(conn):
            return jsonable(exh.credential_view(conn, credential_no))

    @app.get("/exhibitions/issuances/{issuance_id}")
    def get_issuance(
        issuance_id: int, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        with db.read_transaction(conn):
            return jsonable(exh.issuance_view(conn, issuance_id))

    return app


app = create_app()
