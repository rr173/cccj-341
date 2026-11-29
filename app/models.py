"""Pydantic request models.

Coordinates are exact rationals.  Local sheet-grid vertices are additionally
required to be integers, as stated by the survey contract.
"""

from __future__ import annotations

from fractions import Fraction

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .exact import Exact, ExactPoint

# A local-grid or comparison point: exactly two rationals.
PointIn = ExactPoint


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TriangleIn(StrictModel):
    local: list[ExactPoint]
    public: list[ExactPoint]

    @field_validator("local", "public")
    @classmethod
    def _three_points(cls, value: list[tuple[Fraction, Fraction]]) -> list[tuple[Fraction, Fraction]]:
        if len(value) != 3:
            raise ValueError("a triangle requires exactly three vertices")
        return value

    @field_validator("local")
    @classmethod
    def _integer_local(
        cls, value: list[tuple[Fraction, Fraction]]
    ) -> list[tuple[Fraction, Fraction]]:
        for i, point in enumerate(value):
            if point[0].denominator != 1 or point[1].denominator != 1:
                raise ValueError(
                    f"triangle local vertex {i} must have integer coordinates "
                    "(the sheet grid is integral)"
                )
        return value


class FeatureCreate(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)


class SheetCreate(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=2000)
    triangles: list[TriangleIn] = Field(min_length=1)


class SheetRevision(StrictModel):
    note: str | None = Field(default=None, max_length=2000)
    triangles: list[TriangleIn] = Field(min_length=1)


class AnnotationIn(StrictModel):
    vertices: list[PointIn]
    params: list[Exact]

    @model_validator(mode="after")
    def _shape(self) -> "AnnotationIn":
        if len(self.vertices) != len(self.params):
            raise ValueError("one parameter is required per vertex")
        if len(self.vertices) < 2:
            raise ValueError("an annotation needs at least two vertices")
        p = self.params
        if p[0] != 0 or p[-1] != 1:
            raise ValueError("the first original-line parameter must be 0 and the last 1")
        for i in range(len(p) - 1):
            if p[i + 1] <= p[i]:
                raise ValueError("original-line parameters must be strictly increasing")
        if any(t < 0 or t > 1 for t in p):
            raise ValueError("original-line parameters must lie in [0, 1]")
        for i in range(len(self.vertices) - 1):
            if self.vertices[i] == self.vertices[i + 1]:
                raise ValueError(f"vertices {i} and {i + 1} are identical (zero-length segment)")
        return self


class MapRequest(StrictModel):
    vertices: list[PointIn]
    params: list[Exact]

    @model_validator(mode="after")
    def _shape(self) -> "MapRequest":
        AnnotationIn(vertices=self.vertices, params=self.params)
        return self


class EvidenceCreate(AnnotationIn):
    sheet_id: int = Field(gt=0)
    sheet_version: int | None = Field(default=None, gt=0)
    label: str | None = Field(default=None, max_length=200)


class CompareRequest(StrictModel):
    evidence_a: int = Field(gt=0)
    evidence_b: int = Field(gt=0)
    interval_a: PointIn
    interval_b: PointIn
    tolerance: Exact = Field(ge=0)
    orientation: str = "auto"

    @field_validator("orientation")
    @classmethod
    def _orientation(cls, value: str) -> str:
        if value not in ("auto", "forward", "reverse"):
            raise ValueError("orientation must be auto, forward or reverse")
        return value

    @field_validator("interval_a", "interval_b")
    @classmethod
    def _interval(cls, value: tuple[Fraction, Fraction]) -> tuple[Fraction, Fraction]:
        lo, hi = value
        if not (0 <= lo < hi <= 1):
            raise ValueError("comparison interval must satisfy 0 <= start < end <= 1")
        return value

    @model_validator(mode="after")
    def _distinct(self) -> "CompareRequest":
        if self.evidence_a == self.evidence_b:
            raise ValueError("two distinct evidence records are required")
        return self


class PublishRequest(CompareRequest):
    note: str | None = Field(default=None, max_length=2000)


class ProtectionOrderCreate(StrictModel):
    """A closed axis-aligned rectangle, given by two diagonal corners."""

    corners: list[ExactPoint]
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("corners")
    @classmethod
    def _two_corners(cls, value: list[tuple[Fraction, Fraction]]) -> list[tuple[Fraction, Fraction]]:
        if len(value) != 2:
            raise ValueError("a protection order requires exactly two diagonal corners")
        (x1, y1), (x2, y2) = value
        if x1 == x2 or y1 == y2:
            raise ValueError(
                "the two diagonal corners must span a non-zero axis-aligned area"
            )
        return value


class CollectionLinkCreate(StrictModel):
    citation_ids: list[int] = Field(min_length=1)
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("citation_ids")
    @classmethod
    def _positive(cls, value: list[int]) -> list[int]:
        if any(cid <= 0 for cid in value):
            raise ValueError("citation ids must be positive")
        return value
