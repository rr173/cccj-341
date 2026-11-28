"""Exact rational values shared by the archive API and geometry kernel.

Nothing that influences a boundary decision is ever represented as a binary
float.  JSON inputs may use integers, rational strings ("3/2"), decimal strings
("1.25") or finite JSON numbers.  JSON numbers are interpreted through their
shortest decimal representation (e.g. 0.1 becomes 1/10); clients that need a
non-decimal rational should send a string such as "7/3".
"""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Annotated, Any

from pydantic import BeforeValidator, PlainSerializer


def parse_exact(value: Any) -> Fraction:
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise ValueError("boolean values are not exact coordinates")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("NaN and infinity are not valid coordinate values")
        # str() is Python's shortest round-tripping decimal representation.
        return Fraction(str(value))
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("NaN and infinity are not valid coordinate values")
        return Fraction(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("empty exact value")
        try:
            return Fraction(text)
        except (ValueError, ZeroDivisionError) as exc:
            raise ValueError(f"invalid exact rational: {value!r}") from exc
    raise ValueError(f"unsupported exact value type: {type(value).__name__}")


def exact_str(value: Fraction | int) -> str:
    value = Fraction(value)
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def exact_sqrt_decimal(value: Fraction, places: int = 12) -> str:
    value = Fraction(value)
    if value < 0:
        raise ValueError("cannot take the square root of a negative rational")
    if value == 0:
        return "0"
    with localcontext() as ctx:
        ctx.prec = max(50, places + abs(value.numerator).bit_length() + len(str(value.denominator)))
        dec = (Decimal(value.numerator) / Decimal(value.denominator)).sqrt()
        return format(dec.quantize(Decimal(1).scaleb(-places)), "f")


Exact = Annotated[
    Fraction,
    BeforeValidator(parse_exact),
    PlainSerializer(exact_str, return_type=str, when_used="json"),
]


def parse_point(value: Any) -> tuple[Fraction, Fraction]:
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise ValueError("a point requires exactly two coordinates")
        return (parse_exact(value[0]), parse_exact(value[1]))
    raise ValueError("a point must be a two-element array")


def serialize_point(value: tuple[Fraction, Fraction]) -> list[str]:
    return [exact_str(value[0]), exact_str(value[1])]


ExactPoint = Annotated[
    tuple[Fraction, Fraction],
    BeforeValidator(parse_point),
    PlainSerializer(serialize_point, return_type=list, when_used="json"),
]


def jsonable(value: Any) -> Any:
    """Recursively turn Fractions (and tuples) into JSON-safe exact values."""
    if isinstance(value, Fraction):
        return exact_str(value)
    if isinstance(value, tuple):
        return [jsonable(item) for item in value]
    if isinstance(value, list):
        return [jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    return value
