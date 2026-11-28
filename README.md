# Map-sheet annotation archive service

A FastAPI + SQLite service for registering triangulated historical map-sheet
versions, mapping annotations into confirmed public coordinates, comparing
evidence for the same feature, and publishing immutable citations.

Pixel/image processing is out of scope: this service only consumes registration
geometry and annotation coordinates.

## Design guarantees

**Exact arithmetic.** Every boundary decision — degenerate area, orientation,
overlap, seam coverage, tolerance, maximum deviation — is made on
`fractions.Fraction`. There is no floating-point slack. JSON accepts integers,
rational strings like `"7/3"`, decimal strings like `"1.25"`, or finite JSON
numbers (interpreted via their shortest decimal form, so `0.1` is exactly
`1/10`). Responses always emit coordinates and parameters as exact strings
(`"5/4"`, `"-2/3"`).

**Sheet versions are immutable.** Re-calibration appends a version; old
versions are never rewritten. Evidence binds to the exact version it was
registered against.

**Registration validation** rejects, at upload time:

| condition | error code |
| --- | --- |
| zero source area (degenerate/repeated/ collinear local vertices) | `zero_source` |
| zero target area | `zero_target` |
| orientation-reversing (mirrored) piece | `orientation_flip` |
| source triangle interiors overlap | `source_overlap` |
| source pieces meet at anything other than a whole edge or a vertex | `source_contact` |
| target triangle interiors overlap | `target_overlap` |
| an shared grid vertex published at two different public coordinates | `vertex_disagreement` |

Shared public vertices and whole public edges are expressly allowed. Adjacent
pieces that share a whole local edge publish identical images for it because
the shared endpoints agree and the map is affine inside each piece.

**Annotations are mapped, never extrapolated.** A multi-vertex annotation is a
polyline with a strictly increasing original-line parameter per vertex
(first 0, last 1); between vertices the parameter is linear. Each local segment
is clipped against every registered triangle, split exactly at seams, and every
part outside the registered union (exterior or hole) is returned as an
`unmapped_segment` with `mapped: false` and `public_*: null`. A gap is never
bridged by a straight segment between mapped endpoints.

**Evidence comparison.** Two evidence paths are compared over archivist-given
intervals `[a0,a1]` and `[b0,b1]` with proportional correspondence
`t_A(s)=a0+s(a1-a0)`, `t_B(s)=b0+s(b1-b0)` (or reversed for flipped evidence
direction). The public paths are piecewise affine in `s`, so the exact maximum
Euclidean deviation occurs at a breakpoint; the service evaluates all
breakpoints and reports the exact squared deviation, the denominator-accurate
decimal value, and the point where it occurs. Agreement additionally requires
both interval endpoints to be mapped and to match within tolerance, and full
coverage of the interval on both evidence lines. A partial comparison interval
is compared as given — a mismatch outside the interval is not silently
"consistent", and an uncovered sub-interval is reported explicitly.

**Publications are snapshots.** A publication stores both evidence geometries,
both bound sheet-version ids, both intervals, tolerance, orientation decision,
and the verdict computed at publish time. `GET /publications/{id}` therefore
keeps returning the original facts. `GET /publications/{id}/status` re-evaluates
the same snapshot against each sheet's *current* version and reports
`sheets_changed`, `currently_consistent`, and a status such as
`inconsistent_after_recalibration` without mutating the citation. Publication
refuses a disagreeing pair unless the caller explicitly passes
`acknowledge_disagreement=true`.

## Exhibition authorization issuing

Several museums run a joint exhibition by citing this archive's published
citations.  The service records right-holder grants, saves unsent exhibition
applications as *issuable* (可签发) or *waitlist* (候补), and issues stable
licence credentials.  Map images are never handled.

**Grants.** `POST /authorizations` records a right-holder grant naming the
citation ids it may display, the venues it applies to, a half-open validity
window `[valid_from, valid_until)` and a positive integer `quota`: the number
of citation-days it may cover simultaneously.  `POST
/authorizations/{id}/withdraw` withdraws a grant.  Withdrawal is a flag, never
a delete: issued records keep the original grant snapshot and its historical
quota occupancy, and a withdrawn grant can never cover a new issue or pending
application.

**Calendar semantics.** Exhibition runs and grant windows are both half-open:
the start day is counted, the end day is not.  Each citation of an exhibition
must be covered by **one single grant** over the whole run (the venue must
match and the grant window must contain the run).  Each displayed day consumes
one quota slot of that grant; non-overlapping runs reuse the same slots because
occupancy is counted per calendar day.  Repeated citations inside one
application or grant, and empty/invalid date ranges, are rejected with `422`.

**Retention in acceptance order.** Saved applications are re-decided from the
current facts whenever a grant is entered/withdrawn or an application is
revoked/issued.  Pending applications are walked by id; an application is
*issuable* exactly when it and every earlier retained application can be
jointly satisfied against active grants and fixed issued occupancy.  A
waitlist application is skipped and never blocks later applications.
Pending applications may freely swap grants between them; every issued
allocation is fixed forever and cannot be reassigned.

**Issuing.** `POST /exhibitions/applications/{id}/issue` only accepts an
application currently evaluated as issuable.  The chosen assignment must leave
every other issuable application still fully satisfiable.  Among the safe
assignments, entries are ordered by citation id and the numeric-
lexicographically smallest sequence of grant ids is taken.  The issue is one
atomic write transaction: a failure rolls back completely, leaving no half
catalogue and no quota usage.  Re-issuing an already-issued application is
idempotent (`200` with the original credential; a new issue returns `201`).
The credential carries a stable number `EXH-000001`, …, and queries return the
venue, run, citations (each resolved at the publication's own bound sheet
versions) and the exact grant used per citation.

**Concurrency.** Every mutation runs in `BEGIN IMMEDIATE`, so concurrent grant
changes, revocations and issues always correspond to one complete serialization
order.  Application queries distinguish four states: `issuable`/可签发,
`waitlist`/候补, `revoked`/撤销 and `issued`/已签发.

### Exhibition API

```
POST   /authorizations                                   enter a grant
GET    /authorizations, /authorizations/{id}
POST   /authorizations/{id}/withdraw                     withdraw (idempotent)

POST   /exhibitions/applications                         save an application
GET    /exhibitions/applications?status=issuable|waitlist|revoked|issued
GET    /exhibitions/applications/{id}
POST   /exhibitions/applications/{id}/revoke
POST   /exhibitions/applications/{id}/issue              issue (or retry)

GET    /exhibitions/issuances
GET    /exhibitions/issuances/{id}
GET    /exhibitions/issuances/by-credential/{credential_no}
```

### Entering a grant and saving an application

```json
POST /authorizations
{
  "holder": "city archive",
  "citation_ids": [1, 2],
  "venues": ["north museum"],
  "valid_from": "2026-05-01",
  "valid_until": "2026-06-01",
  "quota": 3
}

POST /exhibitions/applications
{
  "venue": "north museum",
  "start_date": "2026-05-01",
  "end_date": "2026-05-11",
  "citation_ids": [1, 2],
  "note": "joint spring show"
}
```

The application response immediately reports `status` (`issuable` or
`waitlist`) with the Chinese label in `status_text`.  An issued credential's
`entries` are ordered by citation id; each entry embeds the immutable
publication snapshot and the grant (including its current withdrawal flag).

## Run

```bash
python3 -m uvicorn app.main:app --reload
# ARCHIVE_DB=/path/to/archive.db to choose the SQLite file
```

Tests: `python3 -m pytest -q` (uses an isolated temporary database per test).

## API

```
POST   /features                                  create feature
GET    /features, /features/{id}
POST   /sheets                                   register sheet version 1
GET    /sheets, /sheets/{id}
GET    /sheets/{id}/versions/{version}
POST   /sheets/{id}/versions                     re-calibrate (append version)

POST   /sheets/{id}/map                          map on current version
POST   /sheets/{id}/versions/{v}/map             map on a specific version

POST   /features/{id}/evidence                   register evidence on a sheet version
GET    /evidence/{id}                            bound mapping + current-status

POST   /features/{id}/compare?basis=published|current
POST   /features/{id}/publications?acknowledge_disagreement=bool
GET    /publications, /publications/{id}
GET    /publications/{id}/status                 re-check against current versions

POST   /authorizations                           enter right-holder grant
GET    /authorizations, /authorizations/{id}
POST   /authorizations/{id}/withdraw

POST   /exhibitions/applications                 save application (issuable/waitlist)
GET    /exhibitions/applications, /exhibitions/applications/{id}
POST   /exhibitions/applications/{id}/revoke
POST   /exhibitions/applications/{id}/issue      issue licence / idempotent retry

GET    /exhibitions/issuances, /exhibitions/issuances/{id}
GET    /exhibitions/issuances/by-credential/{credential_no}
```

### Registering a sheet

```json
POST /sheets
{
  "name": "north sheet",
  "triangles": [
    {"local": [[0,0],[2,0],[2,2]], "public": [[0,0],[2,0],[2,2]]},
    {"local": [[0,0],[2,2],[0,2]], "public": [[0,0],[2,2],[0,2]]}
  ]
}
```

### Mapping an annotation across a seam and a hole

```json
POST /sheets/1/map
{"vertices": [[0,2],[1,1],[2,0]], "params": [0, "1/2", 1]}
```

The response has `segments` in parameter order, split at every triangle seam;
each row carries `triangle_index`, exact `local_*` and `public_*` endpoints and
`t0`/`t1`. Rows outside coverage have `mapped: false`. `seam_splits` counts
adjacent mapped pieces meeting at a seam; `internal_hole_gaps` counts pairs of
mapped pieces that do not meet (i.e. a hole lies between them). Annotation
vertices may be arbitrary exact coordinates, not only integers.

### Comparing two evidence records

```json
POST /features/1/compare
{
  "evidence_a": 1, "evidence_b": 2,
  "interval_a": [0, 1], "interval_b": [0, 1],
  "tolerance": "1/100",
  "orientation": "auto"
}
```

`orientation` is `auto` (try both directions and pick a passing one with the
smallest deviation, preferring forward), `forward`, or `reverse`. The response
reports, per attempt, `endpoint_comparison` (comparison-interval endpoint
distances under the direction pairing) and `evidence_outer_endpoints`
(informational whole-evidence endpoint coordinates and four corner distances).
`interval` carries coverage details, `uncovered_ranges`/`uncovered_points`,
boundary distances, the exact `max_deviation_squared`, the decimal
`max_deviation`, and where it occurs. Disagreement `reasons` include
`interval_endpoint_unmapped`, `interval_endpoints_mismatch`,
`interval_uncovered`, and `max_deviation_exceeds_tolerance`.

### Publishing

```json
POST /features/1/publications
{
  "evidence_a": 1, "evidence_b": 2,
  "interval_a": [0, 1], "interval_b": [0, 1],
  "tolerance": "1/100", "orientation": "auto", "note": "confirmed"
}
```

The stored snapshot is what `GET /publications/{id}` returns forever. After
recalibration, `GET /publications/{id}/status` reports whether the same pair
still agrees on the current versions.
