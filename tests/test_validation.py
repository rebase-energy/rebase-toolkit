from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Literal

import polars as pl
import pytest

import rebase as rb
from rebase.validation import QUANTITIES, UNSPECIFIED

START = datetime(2026, 1, 1, tzinfo=UTC)
SCHEMA = {"valid_time": pl.Datetime("us", "UTC"), "value": pl.Float64}


def make_series(values: list[float | None]) -> pl.DataFrame:
    times = [START + timedelta(minutes=10 * n) for n in range(len(values))]
    return pl.DataFrame({"valid_time": times, "value": values}, schema=SCHEMA)


class AtMost(rb.Validator):
    id = "at_most"
    title = "At most"

    limit: float | None = rb.setting("Limit", "Values above it are removed.", in_quantity_unit=True)

    def validate(self, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
        limit = self.limit if self.limit is not None else context.quantity.maximum
        bad = pl.col("value") > limit
        flags = series.filter(bad).select("valid_time", flag=pl.lit("high"), reason=pl.format("{} is high", "value"))
        return rb.CleaningResult(series.with_columns(value=pl.when(bad).then(None).otherwise(pl.col("value"))), flags)


class Broken(rb.Validator):
    id = "broken"
    title = "Broken"

    def validate(self, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
        raise RuntimeError("no luck")


class FlagsOnly(rb.Validator):
    id = "flags_only"
    title = "Flags only"
    inputs = {"wind": rb.ValidatorInput("wind-speed"), "state": rb.ValidatorInput("operating-state", required=False)}

    def validate(self, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
        assert "wind" in context.others
        assert "state" not in context.others
        flags = series.head(1).select("valid_time", flag=pl.lit("look"), reason=pl.lit("first"))
        return rb.CleaningResult(series, flags)


# --- settings


def test_a_setting_has_its_default_until_given() -> None:
    class Window(rb.Validator):
        id = "window"
        title = "Window"
        hours: int = rb.setting("Hours", default=6, minimum=1)
        share: float = rb.setting("Share", default=1, maximum=1)
        side: Literal["low", "high"] = rb.setting("Side", default="low")

    assert Window().settings == {"hours": 6, "share": 1.0, "side": "low"}
    assert Window(hours=3, side="high", share=None).settings == {"hours": 3, "share": 1.0, "side": "high"}
    assert Window.parameters["side"].choices == ("low", "high")
    assert repr(Window(name="w", hours=2)) == "Window(name='w', hours=2, share=1.0, side='low')"


def test_every_problem_with_the_settings_is_said_at_once() -> None:
    with pytest.raises(ValueError, match='AtMost: "limit" takes a number, not "fast"; no setting named "limt"'):
        AtMost(limit="fast", limt=3)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, 10**400])
def test_a_number_setting_refuses_what_is_not_a_usable_number(value: float) -> None:
    with pytest.raises(ValueError, match="takes a number"):
        AtMost(limit=value)


def test_a_setting_that_cannot_work_is_refused_when_the_class_is_made() -> None:
    with pytest.raises(TypeError, match="its type has to allow None"):
        type("A", (rb.Validator,), {"__annotations__": {"x": float}, "x": rb.setting("X")})
    with pytest.raises(TypeError, match="already uses"):
        type("B", (rb.Validator,), {"__annotations__": {"name": str}, "name": rb.setting("N", default="n")})
    with pytest.raises(TypeError, match="needs a type"):
        type("C", (rb.Validator,), {"__annotations__": {"x": list}, "x": rb.setting("X")})
    with pytest.raises(TypeError, match="below its minimum"):
        type("D", (rb.Validator,), {"__annotations__": {"x": int}, "x": rb.setting("X", default=0, minimum=1)})


def test_a_subclass_keeps_the_settings_and_can_change_a_default() -> None:
    class AtMostTen(AtMost):
        limit: float = rb.setting("Limit", default=10)

    assert AtMostTen().limit == 10
    assert AtMost().limit is None


# --- chains


def test_each_step_works_on_the_one_before_and_flags_add_up() -> None:
    raw = make_series([5, 95, 35, None])
    chain = rb.ModelChain([AtMost(name="physical"), AtMost(name="site", limit=30)], quantity="wind-speed")
    first, second = chain.run(raw)

    assert (first.name, first.status, first.flagged) == ("physical", "ran", 1)
    assert (second.name, second.status, second.flagged) == ("site", "ran", 1)
    assert first.result is not None and second.result is not None
    assert first.result.cleaned["value"].to_list() == [5, None, 35, None]
    assert second.result.cleaned["value"].to_list() == [5, None, None, None]
    assert second.result.flags["reason"].to_list() == ["95.0 is high", "35.0 is high"]
    assert raw["value"].to_list() == [5, 95, 35, None]


def test_a_failed_step_keeps_the_ones_before_and_stops_the_ones_after() -> None:
    outcomes = rb.ModelChain([AtMost(limit=30), Broken(), AtMost(limit=20)]).run(make_series([5, 95]))
    assert [(o.name, o.status, o.reason) for o in outcomes] == [
        ("at-most", "ran", None),
        ("broken", "failed", "RuntimeError: no luck"),
        ("at-most-2", "not-run", 'step "broken" failed'),
    ]


def test_a_result_that_cannot_be_used_fails_its_step() -> None:
    class NoValue(AtMost):
        id = "no_value"

        def validate(self, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
            return rb.CleaningResult(series.select("valid_time"), rb.empty_flags())

    (outcome,) = rb.ModelChain([NoValue()]).run(make_series([1]))
    assert (outcome.status, outcome.reason) == ("failed", "the cleaned series has no column value")


def test_a_step_without_an_input_it_needs_is_skipped() -> None:
    raw = make_series([1, 2])
    chain = rb.ModelChain([FlagsOnly(), AtMost(limit=1)])
    assert [(o.status, o.reason) for o in chain.run(raw)] == [
        ("skipped", "needs wind, which was not given"),
        ("ran", None),
    ]
    flagged = chain.run(raw, inputs={"wind-speed": raw})[0]
    assert flagged.result is not None
    assert flagged.flagged == 1
    assert flagged.result.cleaned.equals(raw)


def test_a_series_of_the_wrong_shape_is_refused() -> None:
    chain = rb.ModelChain([AtMost(limit=1)])
    with pytest.raises(ValueError, match="the series has no column valid_time"):
        chain.run(pl.DataFrame({"value": [1.0]}))
    with pytest.raises(ValueError, match="value has the type"):
        chain.run(make_series([1]).with_columns(pl.col("value").cast(pl.String)))
    with pytest.raises(ValueError, match="without a valid_time"):
        chain.run(make_series([1]).with_columns(valid_time=pl.lit(None, dtype=SCHEMA["valid_time"])))


def test_names_are_made_unique_and_checked() -> None:
    chain = rb.ModelChain([AtMost(limit=1), AtMost(name="at-most", limit=2), AtMost(limit=3)])
    assert chain.step_names == ("at-most-2", "at-most", "at-most-3")
    with pytest.raises(ValueError, match='two models are named "a"'):
        rb.ModelChain([AtMost(name="a"), AtMost(name="a")])
    with pytest.raises(ValueError, match="is not a name"):
        rb.ModelChain([AtMost(name="Not A Name")])


def test_a_chain_holds_only_finished_validators() -> None:
    with pytest.raises(ValueError, match="at least one"):
        rb.ModelChain([])
    with pytest.raises(TypeError, match="holds validators"):
        rb.ModelChain(["physical"])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="needs an id and a title"):
        rb.ModelChain([rb.Validator()])
    with pytest.raises(TypeError, match="has no validate method"):
        rb.ModelChain([type("Empty", (rb.Validator,), {"id": "empty", "title": "Empty"})()])


def test_a_chain_as_data() -> None:
    chain = rb.ModelChain([AtMost(name="site", limit=30), AtMost()], name="clean", quantity="wind-speed")
    assert chain.to_dict() == {
        "id": "clean",
        "quantity": "wind-speed",
        "steps": [
            {"id": "site", "validator": "at_most", "parameters": {"limit": 30.0}},
            {"id": "at-most", "validator": "at_most", "parameters": {}},
        ],
    }


def test_quantities() -> None:
    assert rb.ModelChain([AtMost()]).quantity is UNSPECIFIED
    assert rb.ModelChain([AtMost()], quantity="wind-speed").quantity is QUANTITIES["wind-speed"]
    load = rb.Quantity("load", "MW", minimum=0)
    assert rb.ModelChain([AtMost()], quantity=load).quantity is load
    with pytest.raises(ValueError, match='no standard quantity "wind"'):
        rb.ModelChain([AtMost()], quantity="wind")


def test_the_sdk_imports_without_polars_and_names_the_extra() -> None:
    script = (
        "import sys; sys.modules['polars'] = None\n"
        "import rebase as rb\n"
        "class V(rb.Validator):\n"
        "    id = title = 'v'\n"
        "    def validate(self, series, context): ...\n"
        "chain = rb.ModelChain([V()])\n"
        "try: chain.run(None)\n"
        "except ImportError as exc: assert 'rebase-toolkit[validation]' in str(exc)\n"
        "else: raise SystemExit('ran without polars')\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True, timeout=120)


# --- an input that cannot be used, and a quantity given to a run


class Passes(rb.Validator):
    id = "passes"
    title = "Passes"

    def validate(self, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
        return rb.CleaningResult(series, rb.empty_flags())


class NeedsWind(Passes):
    id = "needs_wind"
    title = "Needs wind"
    inputs = {"wind": rb.ValidatorInput("wind-speed")}


class MayUseWind(Passes):
    id = "may_use_wind"
    title = "May use wind"
    inputs = {"wind": rb.ValidatorInput("wind-speed", required=False)}


def test_an_input_that_cannot_be_used_fails_its_step_and_stops_the_chain() -> None:
    chain = rb.ModelChain([Passes(name="first"), NeedsWind(name="second"), Passes(name="third")], name="c")
    outcomes = chain.run(
        make_series([1.0]), inputs={"wind-speed": rb.UnusableInput("this asset has 2 series for it: a, b")}
    )
    assert [(o.name, o.status) for o in outcomes] == [("first", "ran"), ("second", "failed"), ("third", "not-run")]
    assert outcomes[1].reason == "wind (wind-speed): this asset has 2 series for it: a, b"
    assert outcomes[2].reason == 'step "second" failed'


def test_an_optional_input_that_cannot_be_used_fails_its_step_too() -> None:
    chain = rb.ModelChain([MayUseWind(name="only")], name="c")
    [outcome] = chain.run(make_series([1.0]), inputs={"wind-speed": rb.UnusableInput("read failed")})
    assert (outcome.status, outcome.reason) == ("failed", "wind (wind-speed): read failed")


def test_an_input_that_cannot_be_used_is_nothing_to_a_step_that_does_not_ask_for_it() -> None:
    chain = rb.ModelChain([Passes(name="only")], name="c")
    [outcome] = chain.run(make_series([1.0]), inputs={"wind-speed": rb.UnusableInput("read failed")})
    assert outcome.status == "ran"


def test_a_quantity_given_to_run_is_the_one_the_validators_get() -> None:
    seen: list[rb.Quantity] = []

    class Sees(Passes):
        id = "sees"
        title = "Sees"

        def validate(self, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
            seen.append(context.quantity)
            return super().validate(series, context)

    chain = rb.ModelChain([Sees(name="only")], name="c", quantity="wind-speed")
    chain.run(make_series([1.0]), quantity=rb.Quantity("wind-speed", "m/s", 0.0, 40.0))
    chain.run(make_series([1.0]))
    assert [q.maximum for q in seen] == [40.0, 70.0]
