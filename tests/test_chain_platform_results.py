"""What a result series is called and tagged, and how a validator's result becomes points.
Expected values are worked by hand."""

from __future__ import annotations

from datetime import timedelta

import polars as pl
import pytest

from rebase.chain_platform.client import POINTS_SCHEMA
from rebase.chain_platform.results import (
    is_result,
    made_by_step,
    output_name,
    result_points,
    step_of,
    step_tags,
)
from rebase.chain_platform.units import from_quantity_unit, to_quantity_unit
from rebase.validation import CleaningResult, empty_flags
from tests.chain_platform_fakes import FLAGS_SCHEMA, START, make_series


def _flags(rows: list[tuple[int, str, str]]) -> pl.DataFrame:
    """Flags at the given 10-minute steps from START, as make_series counts them."""
    return pl.DataFrame(
        {
            "valid_time": [START + i * timedelta(minutes=10) for i, _, _ in rows],
            "flag": [flag for _, flag, _ in rows],
            "reason": [reason for _, _, reason in rows],
        },
        schema=FLAGS_SCHEMA,
    )


def _points(points: pl.DataFrame) -> list[tuple[float | None, str | None]]:
    return list(zip(points["value"].to_list(), points["annotation"].to_list(), strict=True))


def _same_unit(source: pl.DataFrame, cleaned: pl.DataFrame, flags: pl.DataFrame | None = None) -> pl.DataFrame:
    """The points for a series whose stored unit is the quantity's, m/s."""
    result = CleaningResult(cleaned, flags if flags is not None else empty_flags())
    return result_points(source, source, result, quantity_unit="m/s", source_unit="m/s", to_unit="m/s")


def test_a_steps_series_is_named_after_its_source_and_the_step():
    assert output_name("physical", "Wind Speed (avg)") == "wind-speed-avg.physical"


def test_a_long_source_name_is_cut_and_the_step_name_kept():
    name = output_name("physical", "w" * 150)
    assert name == "w" * 91 + ".physical"
    assert len(name) == 100


def test_output_name_for_a_source_without_slug_characters():
    assert output_name("physical", "Ω °") == "series.physical"


def test_the_longest_step_name_still_leaves_room_for_the_source():
    name = output_name("s" * 63, "Wind Speed Average Of The Ten Minute Period")
    assert name == "wind-speed-average-of-the-ten-minute" + "." + "s" * 63
    assert len(name) == 100


def test_is_result():
    assert is_result({"rebase.stage": "cleaned"})
    assert is_result({"rebase.cleaning.source": "power-avg"})  # the stage tag was removed by hand
    assert not is_result({"rebase.quantity": "wind-speed"})
    assert not is_result({})


def test_step_tags():
    assert step_tags("wind-speed", "Wind Speed", "c1", "a", "bounds") == {
        "rebase.stage": "cleaned",
        "rebase.cleaning.quantity": "wind-speed",
        "rebase.cleaning.source": "Wind Speed",
        "rebase.cleaning.chain": "c1",
        "rebase.cleaning.step": "a",
        "rebase.cleaning.validator": "bounds",
    }
    assert is_result(step_tags("wind-speed", "Wind Speed", "c1", "a", "bounds"))


def test_a_series_is_a_steps_when_source_chain_and_step_match():
    tags = step_tags("wind-speed", "ws", "c1", "a", "bounds")
    assert made_by_step(tags, "ws", "c1", "a")
    assert not made_by_step(tags, "other", "c1", "a")
    assert not made_by_step(tags, "ws", "c2", "a")
    assert not made_by_step(tags, "ws", "c1", "b")
    assert not made_by_step({}, "ws", "c1", "a")


def test_step_of_names_the_step_of_this_chain_and_source():
    tags = step_tags("wind-speed", "ws", "c1", "a", "bounds")
    assert step_of(tags, "ws", "c1") == "a"
    assert step_of(tags, "ws", "c2") is None
    assert step_of(tags, "other", "c1") is None
    assert step_of({"rebase.cleaning.source": "ws"}, "ws", "c1") is None


def test_unchanged_values_are_the_sources_own():
    source = make_series([2.3, 2.5])  # MW
    given = to_quantity_unit(source, "MW", "kW")
    # Converting 2.3 MW to kW and back gives 2.3000000000000003: a round trip would drift.
    assert from_quantity_unit(given, "kW", "MW")["value"][0] != 2.3
    points = result_points(
        source, given, CleaningResult(given, empty_flags()), quantity_unit="kW", source_unit="MW", to_unit="MW"
    )
    assert _points(points) == [(2.3, None), (2.5, None)]
    assert dict(points.schema) == POINTS_SCHEMA


def test_changed_values_are_converted_back():
    source = make_series([2.5, 9.0])  # MW
    given = to_quantity_unit(source, "MW", "kW")
    cleaned = given.with_columns(value=pl.Series([2500.0, 3000.0]))
    points = result_points(
        source, given, CleaningResult(cleaned, empty_flags()), quantity_unit="kW", source_unit="MW", to_unit="MW"
    )
    assert _points(points) == [(2.5, None), (3.0, None)]


def test_nulled_value_carries_its_flag():
    flags = _flags([(1, "out-of-bounds", "80.0 above max 70.0 m/s")])
    points = _same_unit(make_series([5.0, 80.0, 12.0]), make_series([5.0, None, 12.0]), flags)
    assert _points(points) == [(5.0, None), (None, "out-of-bounds: 80.0 above max 70.0 m/s"), (12.0, None)]


def test_nulls_left_alone_stay_null_without_a_flag():
    source = make_series([5.0, None])
    assert _points(_same_unit(source, source)) == [(5.0, None), (None, None)]


def test_several_flags_on_one_point_are_joined():
    source = make_series([1.0])
    points = _same_unit(source, source, _flags([(0, "a", "one"), (0, "b", "two")]))
    assert _points(points) == [(1.0, "a: one; b: two")]


def test_annotation_is_cut_at_2000():
    source = make_series([1.0])
    points = _same_unit(source, source, _flags([(0, "a", "x" * 3000)]))
    assert len(points["annotation"][0]) == 2000


def test_flag_without_a_row_becomes_a_null_point():
    source = make_series([5.0, 80.0])
    points = _same_unit(source, source.head(1), _flags([(1, "dropped", "why")]))  # the validator dropped a row
    assert _points(points) == [(5.0, None), (None, "dropped: why")]
    assert points["valid_time"].to_list() == source["valid_time"].to_list()


def test_non_finite_becomes_null_and_flagged():
    source = make_series([float("nan"), 1.0, 2.0])
    points = _same_unit(source, make_series([float("nan"), float("inf"), 2.0]))
    assert _points(points) == [
        (None, "not-finite: value was not a finite number"),
        (None, "not-finite: value was not a finite number"),
        (2.0, None),
    ]


def test_not_finite_comes_after_the_validators_own_flags():
    source = make_series([float("-inf")])
    points = _same_unit(source, source, _flags([(0, "odd", "looks wrong")]))
    assert _points(points) == [(None, "odd: looks wrong; not-finite: value was not a finite number")]


def test_a_different_result_unit_converts_every_value():
    source = make_series([2500.0])  # the source is in kW; the result series is already stored in MW
    points = result_points(
        source, source, CleaningResult(source, empty_flags()), quantity_unit="kW", source_unit="kW", to_unit="MW"
    )
    assert _points(points) == [(2.5, None)]


def test_unsorted_cleaned_comes_back_sorted():
    source = make_series([1.0, 2.0, 3.0])
    points = _same_unit(source, source.reverse())
    assert points["valid_time"].to_list() == source["valid_time"].to_list()
    assert points["value"].to_list() == [1.0, 2.0, 3.0]


def test_duplicate_times_in_cleaned_are_kept_as_given():
    source = make_series([5.0])
    cleaned = pl.concat([source, source.with_columns(value=pl.lit(6.0))])
    points = _same_unit(source, cleaned)
    assert sorted(points["value"].to_list()) == [5.0, 6.0]


def test_empty_result_gives_no_points():
    empty = make_series([])
    points = _same_unit(empty, empty)
    assert points.is_empty() and dict(points.schema) == POINTS_SCHEMA


def test_value_that_overflows_in_the_conversion_back_becomes_null_and_flagged():
    source = make_series([1.0])  # stored in W; the quantity's unit is MW
    given = to_quantity_unit(source, "W", "MW")
    cleaned = given.with_columns(value=pl.lit(1e305))  # 1e305 MW is past the largest float in W
    points = result_points(
        source, given, CleaningResult(cleaned, empty_flags()), quantity_unit="MW", source_unit="W", to_unit="W"
    )
    assert _points(points) == [(None, "not-finite: value was not a finite number")]


def test_null_valid_time_in_the_cleaned_series_is_refused():
    source = make_series([1.0, 2.0])
    cleaned = source.with_columns(valid_time=pl.when(pl.col("value") > 1).then(None).otherwise(pl.col("valid_time")))
    with pytest.raises(ValueError, match="valid_time"):
        _same_unit(source, cleaned)


def test_null_valid_time_in_the_flags_is_refused():
    source = make_series([1.0])
    flags = _flags([(0, "a", "one")]).with_columns(valid_time=pl.lit(None, dtype=pl.Datetime("us", "UTC")))
    with pytest.raises(ValueError, match="valid_time"):
        _same_unit(source, source, flags)
