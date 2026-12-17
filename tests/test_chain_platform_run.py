"""The run of a chain over a workspace's series, against a fake platform. Expected values are worked by hand."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

import polars as pl
import pytest
import requests

import rebase as rb
from rebase.chain_platform.client import PartialWriteError, PlatformError, PlatformQuantity, WriteOutcome
from rebase.chain_platform.results import step_tags
from rebase.chain_platform.run import Mode, SeriesReport, StepReport, run_chain
from rebase.validation import CleaningResult, Parameter, SeriesContext, Validator, empty_flags
from rebase.validation import ValidatorInput as Input
from tests.chain_platform_fakes import SERIES_SCHEMA, Bounds, Capture, make_quantity, validator
from tests.chain_platform_fakes import same as _same

VALIDATORS: Mapping[str, type[Validator]] = {"bounds": Bounds}

START = datetime(2026, 11, 1, tzinfo=UTC)
END = datetime(2026, 11, 2, tzinfo=UTC)
AS_OF = datetime(2026, 11, 3, tzinfo=UTC)
T1 = "6b1f6c3e-0000-4000-8000-000000000001"
T2 = "6b1f6c3e-0000-4000-8000-000000000002"


def _record(record_id: str, name: str) -> dict[str, Any]:
    return {
        "id": record_id,
        "object": "wind-turbines",
        "name": name,
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-11-01T00:00:00Z",
        "parent_id": None,
        "parent_name": None,
        "stats": {},
        "values": {"capacity_kw": 3000, "hub_height_m": 105},
        "can": None,
    }


def _series(series_type: str, unit: str, quantity: str, **overrides: Any) -> dict[str, Any]:
    info = {
        "type": series_type,
        "shape": "singleindex",
        "unit": unit,
        "columns": [],
        "tags": {"rebase.quantity": quantity},
    }
    info.update(overrides)
    return info


def _frame(values: list[float | None]) -> pl.DataFrame:
    times = [datetime(2026, 11, 1, 0, 10 * i, tzinfo=UTC) for i in range(len(values))]
    return pl.DataFrame({"valid_time": times, "value": values}, schema=SERIES_SCHEMA)


class FakeSource:
    """PlatformClient as a run uses it, answering from fixed data and recording each call."""

    def __init__(
        self,
        records: Mapping[str, list[dict[str, Any]]],
        catalog: list[dict[str, Any]],
        frames: Mapping[tuple[str, str], pl.DataFrame],
    ) -> None:
        self.records = records
        self.catalog_items = catalog
        self.frames = frames
        self.calls: list[tuple[str, Any]] = []
        # What to raise instead of answering: per object type, and per (record, series type).
        self.list_errors: dict[str, Exception] = {}
        self.read_errors: dict[tuple[str, str], Exception] = {}
        # Every write asked for, what to raise instead, and the issues a write answers with.
        self.writes: list[dict[str, Any]] = []
        self.write_errors: dict[tuple[str, str], Exception] = {}
        self.write_issues: tuple[str, ...] = ()
        self.write_refusals: tuple[str, ...] = ()  # error-level issues a check answers with

    def list_records(self, object_type: str) -> list[dict[str, Any]]:
        self.calls.append(("list_records", object_type))
        if object_type in self.list_errors:
            raise self.list_errors[object_type]
        return self.records.get(object_type, [])

    def catalog(self, records: Sequence[str], *, tags: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        self.calls.append(("catalog", (list(records), dict(tags or {}))))
        return self.catalog_items

    def read_series(
        self, record: str, series_type: str, *, start: datetime, end: datetime, as_of: datetime | None = None
    ) -> pl.DataFrame:
        self.calls.append(("read_series", (record, series_type, start, end, as_of)))
        if (record, series_type) in self.read_errors:
            raise self.read_errors[(record, series_type)]
        return self.frames[(record, series_type)]

    def write_series(
        self,
        record: str,
        series_type: str,
        *,
        unit: str,
        points: pl.DataFrame,
        tags: Mapping[str, str],
        check_only: bool = False,
    ) -> WriteOutcome:
        self.writes.append(
            {
                "record": record,
                "type": series_type,
                "unit": unit,
                "values": points["value"].to_list(),
                "annotations": points["annotation"].to_list(),
                "tags": dict(tags),
                "check_only": check_only,
            }
        )
        if (record, series_type) in self.write_errors:
            raise self.write_errors[(record, series_type)]
        written = 0 if check_only else points.height
        issues = self.write_issues + self.write_refusals
        return WriteOutcome(sent=points.height, written=written, issues=issues, errors=self.write_refusals)


def _two_turbines(unit: str = "m/s", quantity: str = "wind-speed") -> FakeSource:
    return FakeSource(
        records={"wind-turbines": [_record(T1, "WTG01"), _record(T2, "WTG02")]},
        catalog=[
            {"record": T1, "object": "wind-turbines", "series": [_series("wind-speed-avg", unit, quantity)]},
            {"record": T2, "object": "wind-turbines", "series": [_series("wind-speed-avg", unit, quantity)]},
        ],
        frames={(T1, "wind-speed-avg"): _frame([5.0, 80.0, 12.0]), (T2, "wind-speed-avg"): _frame([3.0, 4.0])},
    )


POWER = make_quantity(id="active-power", unit="kW", minimum=None, maximum=None)
POWER_MAX_5000 = make_quantity(id="active-power", unit="kW", minimum=0.0, maximum=5000.0)
QUANTITIES = {"wind-speed": make_quantity(), "active-power": POWER}
FLAGGED_80 = "out-of-bounds: 80.0 above max 70.0 m/s"
FLAGGED_12 = "out-of-bounds: 12.0 above max 10.0 m/s"


@dataclass(frozen=True)
class Written:
    """A chain as these tests write it: steps that name their validators. ``_run`` makes the
    ``rb.ModelChain`` from it, with the validators the test gives."""

    steps: tuple[dict[str, Any], ...]
    quantity: str
    chain_id: str

    def build(self, validators: Mapping[str, type[Validator]]) -> rb.ModelChain:
        models = []
        for step in self.steps:
            kind = validators[step["validator"]]
            if kind.id != step["validator"]:  # one made on the spot has no id of its own
                kind = type(kind.__name__, (kind,), {"id": step["validator"]})
            models.append(kind(name=step["id"], **step.get("parameters", {})))
        return rb.ModelChain(models, name=self.chain_id, quantity=rb.Quantity(self.quantity))


def _chain(*steps: dict[str, Any], quantity: str = "wind-speed", chain_id: str = "c1") -> Written:
    return Written(steps, quantity, chain_id)


def _step(step_id: str, validator: str = "bounds", **more: Any) -> dict[str, Any]:
    return {"id": step_id, "validator": validator, **more}


ONE = _chain(_step("bounds"))
TWO = _chain(_step("physical"), _step("tight", parameters={"max_value": 10}))
POWER_ONE = _chain(_step("bounds"), quantity="active-power")


def _spec(run: Any = _same, **more: Any) -> type[Validator]:
    return validator(run, **more)


WIND = {"wind": Input(quantity="wind-speed")}
WIND_IF_THERE = {"wind": Input(quantity="wind-speed", required=False)}


def _run(
    source: FakeSource,
    chain: Written = ONE,
    mode: Mode = "dryrun",
    as_of: datetime | None = None,
    validators: Mapping[str, type[Validator]] = VALIDATORS,
    quantities: Mapping[str, PlatformQuantity] = QUANTITIES,
    say: Callable[[str], None] | None = None,
) -> list[SeriesReport]:
    return run_chain(
        source,
        chain=chain.build(validators),
        quantities=quantities,
        start=START,
        end=END,
        as_of=as_of,
        mode=mode,
        say=say,
    )


def _tags(step: str, source: str = "wind-speed-avg", quantity: str = "wind-speed", validator: str = "bounds"):
    return step_tags(quantity, source, "c1", step, validator)


def _result(name: str, step: str, unit: str = "m/s", **tag_args: Any) -> dict[str, Any]:
    """A series a step of chain c1 made earlier, as the catalog lists it."""
    return {**_series(name, unit, "x"), "tags": _tags(step, **tag_args)}


# ---- what a run reports -------------------------------------------------------


def test_reports_each_tagged_series_with_its_steps():
    reports = _run(_two_turbines(), TWO, as_of=AS_OF)
    assert [(r.record, r.record_name, r.series_type, r.rows, r.flagged, r.error) for r in reports] == [
        (T1, "WTG01", "wind-speed-avg", 3, 2, None),
        (T2, "WTG02", "wind-speed-avg", 2, 0, None),
    ]
    assert reports[0].steps == (
        StepReport(step="physical", validator="bounds", status="ran", flagged=1),
        StepReport(step="tight", validator="bounds", status="ran", flagged=1),
    )
    assert not reports[0].failed


def test_a_dry_run_as_of_asks_nothing_and_names_no_result():
    source = _two_turbines()
    reports = _run(source, as_of=AS_OF)
    assert source.writes == []
    assert [(s.result_type, s.result_new, s.sent) for r in reports for s in r.steps] == [(None, None, 0)] * 2
    assert [s.flagged for r in reports for s in r.steps] == [1, 0]


def test_catalog_asks_for_every_series():
    source = _two_turbines()
    _run(source)
    assert ("catalog", ([T1, T2], {})) in source.calls


def test_only_series_tagged_with_the_chains_quantity_are_cleaned():
    source = _two_turbines()
    source.catalog_items[0]["series"].append(_series("power", "kW", "active-power"))
    source.catalog_items[0]["series"].append({**_series("notes", "m/s", "x"), "tags": {}})
    assert [(r.record, r.series_type) for r in _run(source)] == [(T1, "wind-speed-avg"), (T2, "wind-speed-avg")]


def test_reads_the_window_as_of():
    source = _two_turbines()
    as_of = datetime(2026, 11, 3, tzinfo=UTC)
    _run(source, as_of=as_of)
    reads = [args for name, args in source.calls if name == "read_series"]
    assert reads == [(T1, "wind-speed-avg", START, END, as_of), (T2, "wind-speed-avg", START, END, as_of)]


def test_no_tagged_series_returns_empty():
    source = FakeSource(
        records={"wind-turbines": [_record(T1, "WTG01")]},
        catalog=[{"record": T1, "object": "wind-turbines", "series": []}],
        frames={},
    )
    assert _run(source) == []


def test_no_records_skips_catalog():
    source = FakeSource(records={}, catalog=[], frames={})
    assert _run(source) == []
    assert [name for name, _ in source.calls] == ["list_records"]


def _one_power_series(*more: dict[str, Any]) -> FakeSource:
    """One turbine whose power is stored in MW: 2.5 MW, and 9 MW, which is above 5000 kW."""
    return FakeSource(
        records={"wind-turbines": [_record(T1, "WTG01")]},
        catalog=[{"record": T1, "object": "wind-turbines", "series": [_series("power", "MW", "active-power"), *more]}],
        frames={(T1, "power"): _frame([2.5, 9.0])},
    )


def test_converts_to_quantity_unit_and_passes_asset_attributes_and_settings():
    capture = Capture()
    library = {"keep": _spec(capture, parameters={"max": Parameter("number", title="Max", default=7)})}
    _run(_one_power_series(), _chain(_step("a", "keep"), quantity="active-power"), validators=library)
    series, context = capture.seen[0]
    assert series["value"].to_list() == [2500.0, 9000.0]
    assert context.asset == {"capacity_kw": 3000, "hub_height_m": 105}
    assert (context.quantity.id, context.quantity.unit) == ("active-power", "kW")
    assert capture.settings == [{"max": 7}]


def test_incompatible_unit_reported():
    source = FakeSource(
        records={"wind-turbines": [_record(T1, "WTG01"), _record(T2, "WTG02")]},
        catalog=[
            {"record": T1, "object": "wind-turbines", "series": [_series("power", "m/s", "active-power")]},
            {"record": T2, "object": "wind-turbines", "series": [_series("power", "kW", "active-power")]},
        ],
        frames={(T1, "power"): _frame([1.0]), (T2, "power"): _frame([1.0, 2.0])},
    )
    first, second = _run(source, POWER_ONE)
    assert first.error is not None
    assert "m/s" in first.error
    assert (first.rows, first.steps, first.failed) == (0, (), True)
    assert (second.rows, second.error) == (2, None)


@pytest.mark.parametrize(
    ("failure", "text"),
    [(PlatformError(404, "series not found"), "series not found"), (requests.ReadTimeout("timed out"), "timed out")],
    ids=["platform-error", "timeout"],
)
def test_unreadable_series_reported_and_rest_still_cleaned(failure, text):
    source = _two_turbines()
    source.read_errors = {(T1, "wind-speed-avg"): failure}
    first, second = _run(source)
    assert first.error is not None
    assert text in first.error
    assert (first.record, first.rows, first.steps) == (T1, 0, ())
    assert (second.rows, second.error, [s.status for s in second.steps]) == (2, None, ["ran"])


@pytest.mark.parametrize(
    "overrides", [{"shape": "multiindex"}, {"columns": ["power", "wind_speed"]}], ids=["multiindex", "named-columns"]
)
def test_non_classic_series_reported_not_read(overrides):
    series = _series("ws", "m/s", "wind-speed", **overrides)
    source = FakeSource(
        records={"wind-turbines": [_record(T1, "WTG01")]},
        catalog=[{"record": T1, "object": "wind-turbines", "series": [series]}],
        frames={},
    )
    (report,) = _run(source)
    assert report.error is not None
    assert "single-column" in report.error
    assert not [name for name, _ in source.calls if name == "read_series"]


def test_asset_type_missing_in_workspace_is_skipped():
    source = _two_turbines()
    source.list_errors = {"pv-systems": PlatformError(404, "Object type 'pv-systems' is not registered")}
    quantities = {"wind-speed": make_quantity(asset_types=("pv-systems", "wind-turbines"))}
    assert [report.record for report in _run(source, quantities=quantities)] == [T1, T2]


def test_refused_key_is_raised_not_skipped():
    source = _two_turbines()
    source.list_errors = {"wind-turbines": PlatformError(401, "invalid API key")}
    with pytest.raises(PlatformError, match="401"):
        _run(source)


# ---- what a run refuses before it reads anything -------------------------------


def test_unknown_mode_raises_before_any_read():
    source = _two_turbines()
    with pytest.raises(ValueError, match="Write"):
        _run(source, mode=cast(Mode, "Write"))
    assert source.calls == []


def test_a_write_with_as_of_raises_before_any_read():
    source = _two_turbines()
    with pytest.raises(ValueError, match="as_of cannot be combined with mode write"):
        _run(source, mode="write", as_of=AS_OF)
    assert source.calls == []


def test_a_quantity_the_platform_does_not_have_raises_before_any_read():
    source = _two_turbines()
    with pytest.raises(ValueError, match='the platform has no quantity "wind-speed" \\(it has active-power\\)'):
        _run(source, quantities={"active-power": POWER})
    assert source.calls == []


def test_the_platforms_limits_are_the_ones_a_validator_gets():
    # The toolkit's own wind speed stops at 70 m/s; this platform says 10.
    source = _two_turbines()
    first, _ = _run(source, quantities={"wind-speed": make_quantity(maximum=10.0)}, mode="write")
    assert first.steps[0].flagged == 2
    assert source.writes[0]["values"] == [5.0, None, None]


# ---- a step's inputs ----------------------------------------------------------


def _power_and_wind(wind: list[dict[str, Any]]) -> FakeSource:
    return FakeSource(
        records={"wind-turbines": [_record(T1, "WTG01")]},
        catalog=[{"record": T1, "object": "wind-turbines", "series": [_series("power", "MW", "active-power"), *wind]}],
        frames={(T1, "power"): _frame([2.5]), (T1, "ws"): _frame([36.0])},
    )


def _with_curve(capture: Capture | None = None, inputs: Mapping[str, Input] = WIND) -> dict[str, type[Validator]]:
    return {"keep": _spec(), "curve": _spec(capture or _same, inputs=inputs)}


CURVE = _chain(_step("first", "keep"), _step("curve", "curve"), _step("last", "keep"), quantity="active-power")


def test_a_steps_input_is_read_from_the_same_asset_in_its_own_unit():
    capture = Capture()
    _run(_power_and_wind([_series("ws", "km/h", "wind-speed")]), CURVE, validators=_with_curve(capture))
    series, context = capture.seen[0]
    assert series["value"].to_list() == [2500.0]
    assert list(context.others) == ["wind"]
    assert context.others["wind"]["value"].to_list() == pytest.approx([10.0])


def test_no_inputs_declared_reads_nothing_extra():
    source = _power_and_wind([_series("ws", "km/h", "wind-speed")])
    _run(source, POWER_ONE)
    assert [args[1] for name, args in source.calls if name == "read_series"] == ["power"]


def test_an_input_two_steps_use_is_read_once():
    source = _power_and_wind([_series("ws", "m/s", "wind-speed")])
    twice = _chain(_step("a", "curve"), _step("b", "curve"), quantity="active-power")
    _run(source, twice, validators=_with_curve())
    assert [args[1] for name, args in source.calls if name == "read_series"] == ["power", "ws"]


def test_a_skipped_step_writes_nothing_and_is_not_a_failure():
    source = _power_and_wind([])
    (report,) = _run(source, CURVE, mode="write", validators=_with_curve())
    assert [(s.step, s.status, s.result_type) for s in report.steps] == [
        ("first", "ran", "power.first"),
        ("curve", "skipped", None),
        ("last", "ran", "power.last"),
    ]
    assert report.steps[1].reason == "needs wind, which was not given"
    assert [w["type"] for w in source.writes] == ["power.first", "power.last"]
    assert not report.failed


def test_a_missing_optional_input_is_left_out_and_the_step_still_runs():
    capture = Capture()
    (report,) = _run(_power_and_wind([]), CURVE, validators=_with_curve(capture, WIND_IF_THERE))
    assert [s.status for s in report.steps] == ["ran", "ran", "ran"]
    assert capture.seen[0][1].others == {}


@pytest.mark.parametrize("inputs", [WIND, WIND_IF_THERE], ids=["required", "optional"])
def test_two_series_for_an_input_fail_the_step_and_later_steps_are_not_written(inputs):
    wind = [_series("ws", "m/s", "wind-speed"), _series("ws2", "m/s", "wind-speed")]
    source = _power_and_wind(wind)
    (report,) = _run(source, CURVE, mode="write", validators=_with_curve(inputs=inputs))
    assert [(s.step, s.status) for s in report.steps] == [("first", "ran"), ("curve", "failed"), ("last", "not-run")]
    assert report.steps[1].reason == "wind (wind-speed): this asset has 2 series for it: ws, ws2"
    assert report.steps[2].reason == 'step "curve" failed'
    assert [w["type"] for w in source.writes] == ["power.first"]
    assert report.failed


@pytest.mark.parametrize("inputs", [WIND, WIND_IF_THERE], ids=["required", "optional"])
def test_an_unreadable_input_fails_the_step(inputs):
    source = _power_and_wind([_series("ws", "m/s", "wind-speed")])
    source.read_errors = {(T1, "ws"): PlatformError(404, "series not found")}
    (report,) = _run(source, CURVE, validators=_with_curve(inputs=inputs))
    assert report.steps[1].status == "failed"
    assert report.steps[1].reason is not None
    assert report.steps[1].reason.startswith("wind (wind-speed): read of ws failed:")


def test_an_input_that_is_not_single_column_fails_the_step_and_is_not_read():
    source = _power_and_wind([_series("ws", "m/s", "wind-speed", shape="multiindex", columns=["q50"])])
    (report,) = _run(source, CURVE, validators=_with_curve())
    assert report.steps[1].reason is not None
    assert report.steps[1].reason.startswith("wind (wind-speed): ws is multiindex")
    assert [args[1] for name, args in source.calls if name == "read_series"] == ["power"]


def test_an_input_in_a_unit_that_cannot_be_converted_fails_the_step():
    source = _power_and_wind([_series("ws", "kW", "wind-speed")])
    (report,) = _run(source, CURVE, validators=_with_curve())
    assert report.steps[1].status == "failed"
    assert report.steps[1].reason is not None
    assert "kW" in report.steps[1].reason


def test_an_input_quantity_the_platform_does_not_have_is_an_input_that_is_not_there():
    source = _power_and_wind([_series("ws", "m/s", "wind-speed")])
    (report,) = _run(source, CURVE, validators=_with_curve(), quantities={"active-power": POWER})
    assert [(s.step, s.status) for s in report.steps] == [("first", "ran"), ("curve", "skipped"), ("last", "ran")]
    assert [args[1] for name, args in source.calls if name == "read_series"] == ["power"]


def test_result_series_are_not_inputs():
    source = _two_turbines()
    mine = _result("wind-speed-avg.bounds", "bounds")
    mine["tags"] = {**mine["tags"], "rebase.quantity": "wind-speed"}
    source.catalog_items[0]["series"].append(mine)
    reports = _run(source, mode="write")
    assert [(r.record, r.series_type) for r in reports] == [(T1, "wind-speed-avg"), (T2, "wind-speed-avg")]
    assert [w["type"] for w in source.writes] == ["wind-speed-avg.bounds", "wind-speed-avg.bounds"]


def test_result_series_are_not_passed_as_a_steps_input():
    cleaned_wind = _result("ws.bounds", "bounds", source="ws")
    cleaned_wind["tags"] = {**cleaned_wind["tags"], "rebase.quantity": "wind-speed"}
    source = _power_and_wind([_series("ws", "m/s", "wind-speed"), cleaned_wind])
    capture = Capture()
    (report,) = _run(source, CURVE, validators=_with_curve(capture))
    assert [s.status for s in report.steps] == ["ran", "ran", "ran"]
    assert capture.seen[0][1].others["wind"]["value"].to_list() == [36.0]


# ---- writing each step's result -------------------------------------------------


def test_write_mode_writes_one_series_per_step():
    source = _two_turbines()
    _run(source, TWO, mode="write")
    assert source.writes[:2] == [
        {
            "record": T1,
            "type": "wind-speed-avg.physical",
            "unit": "m/s",
            "values": [5.0, None, 12.0],
            "annotations": [None, FLAGGED_80, None],
            "tags": _tags("physical"),
            "check_only": False,
        },
        {
            "record": T1,
            "type": "wind-speed-avg.tight",
            "unit": "m/s",
            "values": [5.0, None, None],
            "annotations": [None, FLAGGED_80, FLAGGED_12],
            "tags": _tags("tight"),
            "check_only": False,
        },
    ]
    assert [(w["record"], w["type"], w["values"]) for w in source.writes[2:]] == [
        (T2, "wind-speed-avg.physical", [3.0, 4.0]),
        (T2, "wind-speed-avg.tight", [3.0, 4.0]),
    ]


def test_the_tags_say_what_a_series_was_made_from():
    assert _tags("tight") == {
        "rebase.stage": "cleaned",
        "rebase.cleaning.quantity": "wind-speed",
        "rebase.cleaning.source": "wind-speed-avg",
        "rebase.cleaning.chain": "c1",
        "rebase.cleaning.step": "tight",
        "rebase.cleaning.validator": "bounds",
    }


def test_write_mode_reports_what_was_stored():
    first, _ = _run(_two_turbines(), TWO, mode="write")
    assert first.steps == (
        StepReport(
            "physical", "bounds", "ran", 1, result_type="wind-speed-avg.physical", result_new=True, sent=3, written=3
        ),
        StepReport("tight", "bounds", "ran", 1, result_type="wind-speed-avg.tight", result_new=True, sent=3, written=3),
    )


def test_a_dry_run_asks_with_check_only_and_stores_nothing():
    source = _two_turbines()
    said: list[str] = []
    reports = _run(source, say=said.append)
    assert [(w["type"], w["check_only"]) for w in source.writes] == [
        ("wind-speed-avg.bounds", True),
        ("wind-speed-avg.bounds", True),
    ]
    assert said == []
    assert [(s.result_type, s.sent, s.written, s.unchanged) for r in reports for s in r.steps] == [
        ("wind-speed-avg.bounds", 3, 0, 0),
        ("wind-speed-avg.bounds", 2, 0, 0),
    ]


def test_new_series_is_written_in_the_sources_stored_unit():
    source = _one_power_series()
    _run(source, POWER_ONE, mode="write", quantities={"active-power": POWER_MAX_5000})
    assert (source.writes[0]["unit"], source.writes[0]["values"]) == ("MW", [2.5, None])


def test_existing_series_of_the_step_is_written_in_its_own_unit():
    existing = _result("power.bounds", "bounds", unit="kW", source="power", quantity="active-power")
    source = _one_power_series(existing)
    (report,) = _run(source, POWER_ONE, mode="write", quantities={"active-power": POWER_MAX_5000})
    assert (source.writes[0]["unit"], source.writes[0]["values"]) == ("kW", [2500.0, None])
    assert report.steps[0].result_new is False


def test_report_says_whether_a_steps_series_is_new():
    source = _two_turbines()
    source.catalog_items[1]["series"].append(_result("wind-speed-avg.bounds", "bounds"))
    assert [r.steps[0].result_new for r in _run(source)] == [True, False]
    assert [r.steps[0].result_new for r in _run(_two_turbines(), as_of=AS_OF)] == [None, None]


def test_series_with_the_name_not_made_by_the_job_is_not_written():
    source = _two_turbines()
    source.catalog_items[0]["series"].append({**_series("wind-speed-avg.physical", "m/s", "x"), "tags": {}})
    first, second = _run(source, TWO, mode="write")
    physical, tight = first.steps
    assert physical.error == "a series named wind-speed-avg.physical already exists and was not made by this job"
    assert (physical.status, physical.flagged, physical.result_type) == ("ran", 1, "wind-speed-avg.physical")
    assert tight.error is None
    assert [(w["record"], w["type"]) for w in source.writes] == [
        (T1, "wind-speed-avg.tight"),
        (T2, "wind-speed-avg.physical"),
        (T2, "wind-speed-avg.tight"),
    ]
    assert (first.failed, second.failed) == (True, False)


def test_a_series_of_another_chain_with_the_name_is_not_written():
    source = _two_turbines()
    theirs = _result("wind-speed-avg.bounds", "bounds")
    theirs["tags"] = {**theirs["tags"], "rebase.cleaning.chain": "c2"}
    source.catalog_items[0]["series"].append(theirs)
    first, _ = _run(source, mode="write")
    assert first.steps[0].error == "a series named wind-speed-avg.bounds already exists and was not made by this job"


def test_a_series_with_the_steps_tags_that_is_not_single_column_is_a_stranger():
    source = _two_turbines()
    odd = {**_result("wind-speed-avg.old", "bounds"), "shape": "multiindex", "columns": ["q50"]}
    taken = {**_result("wind-speed-avg.bounds", "bounds"), "columns": ["a", "b"]}
    source.catalog_items[0]["series"].append(odd)
    source.catalog_items[1]["series"].append(taken)
    first, second = _run(source, mode="write")
    assert (first.steps[0].result_type, first.steps[0].result_new, first.steps[0].error) == (
        "wind-speed-avg.bounds",
        True,
        None,
    )
    assert second.steps[0].error == "a series named wind-speed-avg.bounds already exists and was not made by this job"
    assert [w["record"] for w in source.writes] == [T1]


@pytest.mark.parametrize("mode", ["dryrun", "write"])
def test_two_sources_with_one_output_name_second_is_not_written(mode):
    series = [_series("Power Avg", "kW", "active-power"), _series("power-avg", "kW", "active-power")]
    source = FakeSource(
        records={"wind-turbines": [_record(T1, "WTG01")]},
        catalog=[{"record": T1, "object": "wind-turbines", "series": series}],
        frames={(T1, "Power Avg"): _frame([1.0]), (T1, "power-avg"): _frame([2.0])},
    )
    first, second = _run(source, POWER_ONE, mode=mode)
    assert [w["tags"]["rebase.cleaning.source"] for w in source.writes] == ["Power Avg"]
    assert first.steps[0].error is None
    assert second.steps[0].error == "a series named power-avg.bounds already exists and was not made by this job"


def test_empty_window_writes_nothing():
    source = FakeSource(
        records={"wind-turbines": [_record(T1, "WTG01")]},
        catalog=[{"record": T1, "object": "wind-turbines", "series": [_series("ws", "m/s", "wind-speed")]}],
        frames={(T1, "ws"): _frame([])},
    )
    (report,) = _run(source, mode="write")
    assert source.writes == []
    assert (report.steps[0].result_type, report.steps[0].sent, report.steps[0].error) == ("ws.bounds", 0, None)


def test_the_platforms_issues_are_in_the_report():
    source = _two_turbines()
    source.write_issues = ("warning duplicate_points: 2 identical points",)
    reports = _run(source, mode="write")
    assert reports[0].steps[0].issues == ("warning duplicate_points: 2 identical points",)


def test_a_dry_run_reports_a_write_the_platform_would_refuse():
    source = _two_turbines()
    source.write_refusals = ("error conflicting_duplicates: 2 values for one time",)
    first, _ = _run(source)
    step = first.steps[0]
    assert step.error == "the platform would refuse this write: error conflicting_duplicates: 2 values for one time"
    assert step.sent == 3
    assert first.failed


# ---- a step under another name --------------------------------------------------


def test_a_series_the_step_made_under_another_name_is_left_alone():
    # Nothing is renamed: the step's series is the one its name gives, and that one is new.
    source = _two_turbines()
    source.catalog_items[0]["series"].append(_result("wind-speed-avg.old", "bounds", unit="km/h"))
    first, _ = _run(source, mode="write")
    assert (first.steps[0].result_type, first.steps[0].result_new) == ("wind-speed-avg.bounds", True)
    assert (source.writes[0]["type"], source.writes[0]["unit"]) == ("wind-speed-avg.bounds", "m/s")
    assert {name for name, _ in source.calls} == {"list_records", "catalog", "read_series"}


def test_two_sources_whose_names_cut_the_same_do_not_share_a_series():
    long_a, long_b = "w" * 150 + "a", "w" * 150 + "b"
    source = FakeSource(
        records={"wind-turbines": [_record(T1, "WTG01")]},
        catalog=[
            {
                "record": T1,
                "object": "wind-turbines",
                "series": [_series(long_a, "m/s", "wind-speed"), _series(long_b, "m/s", "wind-speed")],
            }
        ],
        frames={(T1, long_a): _frame([1.0]), (T1, long_b): _frame([2.0])},
    )
    first, second = _run(source, _chain(_step("physical")), mode="write")
    name = "w" * 91 + ".physical"
    assert (first.steps[0].result_type, first.steps[0].error) == (name, None)
    assert second.steps[0].error == f"a series named {name} already exists and was not made by this job"
    assert [w["tags"]["rebase.cleaning.source"] for w in source.writes] == [long_a]


# ---- failures -------------------------------------------------------------------


def _breaks_on_three_rows(series: pl.DataFrame, context: SeriesContext) -> CleaningResult:
    if series.height == 3:
        raise ValueError("boom")
    return CleaningResult(cleaned=series, flags=empty_flags())


def test_a_step_the_validator_fails_on_stops_the_chain_for_that_series_only():
    library = {"keep": _spec(), "breaks": _spec(_breaks_on_three_rows)}
    given = _chain(_step("first", "keep"), _step("middle", "breaks"), _step("last", "keep"))
    source = _two_turbines()
    first, second = _run(source, given, mode="write", validators=library)
    assert [(s.step, s.status, s.reason) for s in first.steps] == [
        ("first", "ran", None),
        ("middle", "failed", "ValueError: boom"),
        ("last", "not-run", 'step "middle" failed'),
    ]
    assert [(w["record"], w["type"]) for w in source.writes] == [
        (T1, "wind-speed-avg.first"),
        (T2, "wind-speed-avg.first"),
        (T2, "wind-speed-avg.middle"),
        (T2, "wind-speed-avg.last"),
    ]
    assert (first.failed, second.failed) == (True, False)


def _values_as_text(series: pl.DataFrame, context: SeriesContext) -> CleaningResult:
    """A result with the right columns and the wrong type."""
    return CleaningResult(cleaned=series.with_columns(value=pl.lit("abc")), flags=empty_flags())


@pytest.mark.parametrize(("mode", "as_of"), [("dryrun", AS_OF), ("dryrun", None), ("write", None)])
def test_a_result_of_the_wrong_type_fails_the_step_in_every_mode(mode, as_of):
    library = {"keep": _spec(), "text": _spec(_values_as_text)}
    given = _chain(_step("first", "keep"), _step("odd", "text"), _step("last", "keep"))
    source = _two_turbines()
    first, _ = _run(source, given, mode=mode, as_of=as_of, validators=library)
    assert [(s.step, s.status) for s in first.steps] == [("first", "ran"), ("odd", "failed"), ("last", "not-run")]
    assert first.steps[1].reason == "the cleaned series: value has the type String, not Float64"
    asked = [] if as_of is not None else ["wind-speed-avg.first"]
    assert [w["type"] for w in source.writes if w["record"] == T1] == asked


def test_a_result_that_cannot_be_turned_into_points_is_reported_and_later_steps_are_not_written():
    # The step's own series is stored in a unit wind speed cannot be converted to.
    source = _two_turbines()
    source.catalog_items[0]["series"].append(_result("wind-speed-avg.odd", "odd", unit="kW"))
    given = _chain(_step("first"), _step("odd"), _step("last"))
    first, second = _run(source, given, mode="write")
    _, odd, last = first.steps
    assert odd.error is not None
    assert odd.error.startswith("result not usable:")
    assert last.error == 'not written: step "odd" could not be stored'
    assert [w["type"] for w in source.writes if w["record"] == T1] == ["wind-speed-avg.first"]
    assert (first.failed, second.failed) == (True, False)


@pytest.mark.parametrize(
    "failure",
    [PlatformError(422, "1 errors in the data"), requests.ReadTimeout("timed out")],
    ids=["refused", "timeout"],
)
def test_write_failure_reported_and_later_steps_still_written(failure):
    source = _two_turbines()
    source.write_errors = {(T1, "wind-speed-avg.physical"): failure}
    first, second = _run(source, TWO, mode="write")
    physical, tight = first.steps
    assert physical.error is not None
    assert physical.error.startswith("write failed:")
    assert (physical.result_type, physical.written) == ("wind-speed-avg.physical", 0)
    assert (tight.written, tight.error) == (3, None)
    assert (first.failed, second.failed) == (True, False)


def test_write_that_raises_anything_is_reported():
    source = _two_turbines()
    source.write_errors = {(T1, "wind-speed-avg.bounds"): RuntimeError("boom")}
    first, second = _run(source, mode="write")
    assert first.steps[0].error == "write failed: RuntimeError: boom"
    assert (second.steps[0].written, second.steps[0].error) == (2, None)


def test_limits_that_let_no_value_pass_fail_the_step_and_nothing_is_written_for_it():
    # The step's minimum is above the quantity's own maximum (70 m/s).
    given = _chain(_step("physical"), _step("impossible", parameters={"min_value": 80}), _step("last"))
    source = _two_turbines()
    first, second = _run(source, given, mode="write")
    for report in (first, second):
        assert [(s.step, s.status, s.reason) for s in report.steps] == [
            ("physical", "ran", None),
            (
                "impossible",
                "failed",
                "ValueError: min 80.0 m/s is above max 70.0 m/s, so no value could pass",
            ),
            ("last", "not-run", 'step "impossible" failed'),
        ]
        assert report.failed
    assert [(w["record"], w["type"]) for w in source.writes] == [
        (T1, "wind-speed-avg.physical"),
        (T2, "wind-speed-avg.physical"),
    ]


def test_a_write_that_fails_partway_says_what_was_stored():
    source = _two_turbines()
    stored = WriteOutcome(sent=2, written=1, skipped=1)
    failure = PartialWriteError(PlatformError(503, "unavailable"), stored=stored, total=3)
    source.write_errors = {(T1, "wind-speed-avg.physical"): failure}
    first, second = _run(source, TWO, mode="write")
    physical, tight = first.steps
    assert (physical.sent, physical.written, physical.unchanged) == (2, 1, 1)
    assert physical.error == "write failed after 2 of 3 points were stored: platform error 503: unavailable"
    assert (tight.written, tight.error) == (3, None)
    assert (first.failed, second.failed) == (True, False)


def test_a_write_that_got_no_answer_partway_says_at_least_what_was_stored():
    source = _two_turbines()
    stored = WriteOutcome(sent=2, written=2, skipped=0)
    failure = PartialWriteError(requests.ReadTimeout("timed out"), stored=stored, total=3)
    source.write_errors = {(T1, "wind-speed-avg.physical"): failure}
    first, _ = _run(source, TWO, mode="write")
    assert first.steps[0].error == "write failed after at least 2 of 3 points were stored: timed out"


@pytest.mark.parametrize(
    ("failure", "says"),
    [
        (PlatformError(500, "internal error"), "dry run failed: platform error 500: internal error"),
        (requests.ReadTimeout("timed out"), "dry run failed: timed out"),
        (RuntimeError("boom"), "dry run failed: RuntimeError: boom"),
    ],
    ids=["platform-error", "timeout", "anything"],
)
def test_a_dry_run_the_platform_cannot_answer_says_dry_run_failed(failure, says):
    source = _two_turbines()
    source.write_errors = {(T1, "wind-speed-avg.bounds"): failure}
    said: list[str] = []
    first, second = _run(source, say=said.append)
    assert first.steps[0].error == says
    assert first.failed
    assert (second.steps[0].sent, second.steps[0].error) == (2, None)
    assert said == []


NOT_ASKED = (
    "this dry run could not ask the platform what storing the results would run into:"
    " platform error 403: missing permission (the key needs timeseries:write for that)"
)


def test_a_dry_run_the_platform_does_not_let_ask_stops_asking_and_says_so_once():
    source = _two_turbines()
    source.write_errors = {(T1, "wind-speed-avg.physical"): PlatformError(403, "missing permission")}
    said: list[str] = []
    first, second = _run(source, TWO, say=said.append)
    assert said == [NOT_ASKED]
    assert [w["type"] for w in source.writes] == ["wind-speed-avg.physical"]
    # Every step is reported as a dry run that does not ask reports it: no error, no output.
    assert first.steps == (
        StepReport(step="physical", validator="bounds", status="ran", flagged=1),
        StepReport(step="tight", validator="bounds", status="ran", flagged=1),
    )
    assert second.steps == (
        StepReport(step="physical", validator="bounds", status="ran"),
        StepReport(step="tight", validator="bounds", status="ran"),
    )
    assert not first.failed and not second.failed


def test_a_write_the_platform_refuses_for_permission_is_the_steps_error():
    source = _two_turbines()
    source.write_errors = {(T1, "wind-speed-avg.bounds"): PlatformError(403, "missing permission")}
    said: list[str] = []
    first, second = _run(source, mode="write", say=said.append)
    assert first.steps[0].error == "write failed: platform error 403: missing permission"
    assert (second.steps[0].written, said) == (2, [])
