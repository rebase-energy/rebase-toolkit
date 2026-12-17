"""Unit conversion for series values, so validators always see the quantity's unit."""

from __future__ import annotations

from functools import cache
from typing import TYPE_CHECKING, Any

from rebase._optional import optional_module

if TYPE_CHECKING:
    import polars as pl


class IncompatibleUnit(ValueError):
    """The series' unit cannot be converted to the quantity's unit, or back."""


@cache
def _registry() -> Any:
    return optional_module("pint", "validation").UnitRegistry()


def to_quantity_unit(frame: pl.DataFrame, from_unit: str, to_unit: str) -> pl.DataFrame:
    """Convert ``value`` from ``from_unit`` to ``to_unit``.

    The frame comes back unchanged when the units are equal or the series is
    ``dimensionless`` (as the platform treats it). Conversions are affine, so offset
    units such as degF to degC are exact.
    """
    if from_unit == to_unit or from_unit == "dimensionless":
        return frame
    return _convert(frame, from_unit, to_unit)


def from_quantity_unit(frame: pl.DataFrame, quantity_unit: str, to_unit: str) -> pl.DataFrame:
    """The way back: convert ``value`` from the quantity's unit to the unit a series is stored in.

    The mirror of ``to_quantity_unit``: unchanged when the units are equal or the stored
    unit is ``dimensionless``.
    """
    if quantity_unit == to_unit or to_unit == "dimensionless":
        return frame
    return _convert(frame, quantity_unit, to_unit)


def _convert(frame: pl.DataFrame, from_unit: str, to_unit: str) -> pl.DataFrame:
    polars = optional_module("polars", "validation")
    try:
        units = _registry()
        offset = float(units.Quantity(0.0, from_unit).to(to_unit).magnitude)
        scale = float(units.Quantity(1.0, from_unit).to(to_unit).magnitude) - offset
    except ImportError:
        raise
    except Exception as exc:  # pint raises several error types for a unit string it cannot read or convert
        raise IncompatibleUnit(f"cannot convert {from_unit!r} to {to_unit!r}: {exc}") from exc
    return frame.with_columns(polars.col("value") * scale + offset)
