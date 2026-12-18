"""What the series of a chain's step is: its name, its tags, and its points.

Every call in this module is provisional. It was made to get a first run writing back,
before it was agreed how cleaned data is named, tagged and flagged. This is the one place
to change when that is decided otherwise, or when someone has a better way to name, tag or
flag a result. Nothing else in the package knows these names.

Today:

- A step's series is named after its source and the step: the step ``physical`` of a chain
  run on ``Power Avg`` gives ``power-avg.physical``. The source's name is made a slug.
- It does not carry ``rebase.quantity``, so the raw series stays the one series per asset
  with the quantity and a run never finds its own output. It carries ``rebase.stage: cleaned``
  and five tags that say what it was made from and by which step of which chain.
- A series is a step's by those tags (source, chain and step), not by its name.
- Flags are stored in the points' annotations, as ``<flag>: <reason>``.
- Values that were left alone are written exactly as the source stored them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import polars as pl

from rebase.chain_platform.client import POINTS_SCHEMA
from rebase.chain_platform.units import from_quantity_unit
from rebase.validation import CleaningResult

STAGE_TAG, STAGE_CLEANED = "rebase.stage", "cleaned"
CLEANED_QUANTITY_TAG = "rebase.cleaning.quantity"
SOURCE_TAG = "rebase.cleaning.source"
VALIDATOR_TAG = "rebase.cleaning.validator"
CHAIN_TAG = "rebase.cleaning.chain"
STEP_TAG = "rebase.cleaning.step"

# Set by the run on a value a validator left as NaN or infinity: the platform refuses those.
NOT_FINITE = "not-finite"
NOT_FINITE_REASON = "value was not a finite number"

MAX_NAME = 100  # the platform's limit for a series name
MAX_ANNOTATION = 2000  # and for a point's annotation

_NOT_IN_A_NAME = re.compile(r"[^a-z0-9._-]+")


def _slug(source_type: str, room: int) -> str:
    """A source series' name as part of a result name: customer names are not always slugs."""
    slug = _NOT_IN_A_NAME.sub("-", source_type.lower()).strip("-._")
    return slug[: max(room, 1)].rstrip("-._") or "series"[: max(room, 1)]


def output_name(step_name: str, source_type: str) -> str:
    """The name of the series a chain's step writes: the source series' name as a slug, a
    dot, and the step's name. The slug is cut so that the whole name fits the platform's
    limit; the step's name never is."""
    return f"{_slug(source_type, MAX_NAME - len(step_name) - 1)}.{step_name}"


def is_result(tags: Mapping[str, str]) -> bool:
    """Whether a series with these tags is a cleaning result, and so never an input.
    Either tag is enough: customers may change tags, and one may have been removed."""
    return tags.get(STAGE_TAG) == STAGE_CLEANED or SOURCE_TAG in tags


def step_tags(quantity_id: str, source_type: str, chain_id: str, step_id: str, validator: str) -> dict[str, str]:
    """The tags the series of a chain's step is written with: what it is, what it was made
    from, and which step of which chain made it. The validator is there for readers."""
    return {
        STAGE_TAG: STAGE_CLEANED,
        CLEANED_QUANTITY_TAG: quantity_id,
        SOURCE_TAG: source_type,
        CHAIN_TAG: chain_id,
        STEP_TAG: step_id,
        VALIDATOR_TAG: validator,
    }


def step_of(tags: Mapping[str, str], source_type: str, chain_id: str) -> str | None:
    """The step whose series this is, when the tags say it was made from ``source_type`` by
    the chain ``chain_id``; None for every other series. A job writes to an existing series
    only when this names the step it is writing: the series' name is not part of it."""
    if tags.get(SOURCE_TAG) != source_type or tags.get(CHAIN_TAG) != chain_id:
        return None
    return tags.get(STEP_TAG)


def made_by_step(tags: Mapping[str, str], source_type: str, chain_id: str, step_id: str) -> bool:
    """Whether a series with these tags is the series of this step of this chain for ``source_type``."""
    return step_of(tags, source_type, chain_id) == step_id


def _is_not_finite(column: str) -> pl.Expr:
    """NaN or infinity; a null is not."""
    return (pl.col(column).is_nan() | pl.col(column).is_infinite()).fill_null(False)


def result_points(
    source: pl.DataFrame,
    given: pl.DataFrame,
    result: CleaningResult,
    *,
    quantity_unit: str,
    source_unit: str,
    to_unit: str,
) -> pl.DataFrame:
    """The points to write for a validator's result: ``valid_time``, ``value`` and
    ``annotation`` (``POINTS_SCHEMA``), sorted by time.

    ``source`` is the series as it was read, in ``source_unit``. ``given`` is the same
    rows in ``quantity_unit``, as the validator got them. ``to_unit`` is the unit the result
    series is stored in.

    - The rows are the cleaned series' rows.
    - NaN and infinity become null, flagged ``not-finite``.
    - A value the validator left as it was given is written as the source stored it, when
      the result is stored in the source's unit. Every other value is converted from the
      quantity's unit. A result therefore equals its source except where cleaning changed it.
    - A point's annotation is its flags, ``<flag>: <reason>`` joined with ``; `` in the
      order given, the run's ``not-finite`` last, cut to the platform's limit.
    - A flag at a time the cleaned series has no row for becomes a null point with the
      annotation, so dropping a row and nulling it are stored the same way.

    A cleaned row or a flag without a ``valid_time`` raises ``ValueError``: it cannot be stored.
    """
    if result.cleaned["valid_time"].null_count() or result.flags["valid_time"].null_count():
        raise ValueError("a cleaned row or a flag has no valid_time")
    value = pl.col("value")
    rows = result.cleaned.select("valid_time", "value")
    rows = rows.with_columns(_converted=from_quantity_unit(rows.select("value"), quantity_unit, to_unit)["value"])
    # Not finite as the validator left it, or after the conversion back: a value can be too
    # large for the unit the series is stored in.
    rows = rows.with_columns(_bad=_is_not_finite("value") | _is_not_finite("_converted"))

    if to_unit == source_unit:
        before = pl.DataFrame(
            {"valid_time": given["valid_time"], "_given": given["value"], "_source": source["value"]}
        ).unique(subset="valid_time", keep="first")
        rows = rows.join(before.with_columns(_was_given=pl.lit(True)), on="valid_time", how="left")
        unchanged = pl.col("_was_given").is_not_null() & value.eq_missing(pl.col("_given"))
        kept = pl.when(unchanged).then(pl.col("_source")).otherwise(pl.col("_converted"))
    else:
        kept = pl.col("_converted")
    rows = rows.with_columns(value=pl.when("_bad").then(None).otherwise(kept))

    not_finite = (
        rows.filter("_bad")
        .unique(subset="valid_time")
        .select("valid_time", flag=pl.lit(NOT_FINITE), reason=pl.lit(NOT_FINITE_REASON))
    )
    flags = pl.concat([result.flags.select("valid_time", "flag", "reason"), not_finite], how="vertical_relaxed")
    annotations = (
        flags.with_columns(_text=pl.format("{}: {}", pl.col("flag").fill_null(""), pl.col("reason").fill_null("")))
        .group_by("valid_time", maintain_order=True)
        .agg(annotation=pl.col("_text").str.join("; "))
        .with_columns(pl.col("annotation").str.slice(0, MAX_ANNOTATION))
    )

    points = rows.select("valid_time", "value").join(annotations, on="valid_time", how="left")
    flagged_only = annotations.join(rows, on="valid_time", how="anti").select(
        "valid_time", value=pl.lit(None, dtype=pl.Float64), annotation="annotation"
    )
    return (
        pl.concat([points, flagged_only], how="vertical_relaxed")
        .sort("valid_time", maintain_order=True)
        .select(pl.col(name).cast(dtype) for name, dtype in POINTS_SCHEMA.items())
    )
