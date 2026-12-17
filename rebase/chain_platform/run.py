"""Run a chain over every series tagged with its quantity in one workspace.

A first version: the report and the two modes are open to change.

The report lists, per series, what became of each step: whether it ran, how many values it
flagged, and what was done with its result. That depends on the run's mode:

- ``dryrun`` (the default): each step's result is placed as a write would place it, and the
  platform is asked what writing it would run into; nothing is stored.
  The platform is not asked in a dry run with ``as_of``, since a write does not take it, nor
  after it refused the ask for want of permission (a key without ``timeseries:write``): the
  steps are then only run and reported.
- ``write``: each step's result is written as a series of its own on the same asset record.

What a step's series is called and tagged, and how flags are stored, is decided in
``rebase.chain_platform.results``. A run writes only to series it made: never to a raw
series, and never to a series that holds a step's name without being that step's.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal, Protocol, get_args

import polars as pl

from rebase.chain_platform.client import (
    NETWORK_ERRORS,
    PartialWriteError,
    PlatformError,
    PlatformQuantity,
    WriteOutcome,
)
from rebase.chain_platform.results import is_result, output_name, result_points, step_of, step_tags
from rebase.chain_platform.units import IncompatibleUnit, to_quantity_unit
from rebase.validation import ModelChain, StepOutcome, UnusableInput

QUANTITY_TAG = "rebase.quantity"
# What a read can fail with: the platform's answer, or no answer at all.
READ_ERRORS = (PlatformError, *NETWORK_ERRORS)
WRITE_ERRORS = READ_ERRORS

Mode = Literal["dryrun", "write"]

# Why a mode does not take ``as_of``. A mode that is not listed here does.
AS_OF_REFUSED: dict[str, str] = {
    "write": (
        "{as_of} cannot be combined with {mode}: the result would be made from an older view of "
        "the source and stored as the result's newest revision"
    ),
}

# The platform's answer to a key that lacks a permission. In a dry run it ends the asking.
FORBIDDEN = 403
NOT_ASKED = (
    "this dry run could not ask the platform what storing the results would run into: {error}"
    " (the key needs timeseries:write for that)"
)


class SeriesSource(Protocol):
    """The reads and the write a run needs; PlatformClient provides them."""

    def list_records(self, object_type: str) -> list[dict[str, Any]]: ...

    def catalog(self, records: Sequence[str], *, tags: Mapping[str, str] | None = None) -> list[dict[str, Any]]: ...

    def read_series(
        self, record: str, series_type: str, *, start: datetime, end: datetime, as_of: datetime | None = None
    ) -> pl.DataFrame: ...

    def write_series(
        self,
        record: str,
        series_type: str,
        *,
        unit: str,
        points: pl.DataFrame,
        tags: Mapping[str, str],
        check_only: bool = False,
    ) -> WriteOutcome: ...


@dataclass(frozen=True)
class StepReport:
    """One step of the chain, for one series.

    ``status`` is ``ran``, ``skipped``, ``failed`` or ``not-run`` (``rebase.StepOutcome``),
    and ``reason`` says why for the last three. ``flagged`` counts the values this step
    flagged itself.

    The rest is set for a step that ran, in a write and in a dry run that asks the platform:
    the name of its series, whether that series is new, the points sent, how many the platform stored and how many it
    already held unchanged, and what its checks found. A dry run stores nothing, so ``written``
    and ``unchanged`` are 0 then. ``error`` says why a result was not written, or why the dry
    run could not ask about it.
    """

    step: str
    validator: str
    status: str
    flagged: int = 0
    reason: str | None = None
    error: str | None = None
    result_type: str | None = None
    result_new: bool | None = None
    sent: int = 0
    written: int = 0
    unchanged: int = 0
    issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class SeriesReport:
    """One series tagged with the chain's quantity, and what became of each step for it."""

    record: str
    record_name: str | None
    series_type: str
    rows: int
    steps: tuple[StepReport, ...] = ()
    # Why the series could not be cleaned at all: no step ran.
    error: str | None = None

    @property
    def flagged(self) -> int:
        return sum(step.flagged for step in self.steps)

    @property
    def failed(self) -> bool:
        """Whether something went wrong for this series: it could not be read, a step
        failed, or a step's result could not be written, or in a dry run could not be asked
        about. A skipped step is not a failure."""
        return self.error is not None or any(step.status == "failed" or step.error for step in self.steps)


@dataclass
class _Run:
    """What one run was asked to do, the same for every series in it."""

    source: SeriesSource
    chain: ModelChain
    quantity: PlatformQuantity
    quantities: Mapping[str, PlatformQuantity]
    # The id of each step's validator, by the step's name.
    validators: Mapping[str, str]
    mode: Mode
    start: datetime
    end: datetime
    as_of: datetime | None
    # The quantities the chain's steps take as extra inputs, each once.
    input_quantities: tuple[str, ...]
    # Whether a step's result is placed and the platform asked about it (written, in a write).
    # Always in a write; in a dry run not with ``as_of``, and no longer once the platform
    # refused the ask for want of permission.
    asks: bool
    # Where a dry run says, once, that it could not ask the platform.
    say: Callable[[str], None] | None
    # The series on each record, name -> catalog entry, kept current through the run: the
    # catalog answer predates it, so what the run creates is added here. In a dry
    # run too, so a dry run and a write of the same chain agree.
    views: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)


def run_chain(
    source: SeriesSource,
    *,
    chain: ModelChain,
    quantities: Mapping[str, PlatformQuantity],
    start: datetime,
    end: datetime,
    as_of: datetime | None = None,
    mode: Mode = "dryrun",
    say: Callable[[str], None] | None = None,
) -> list[SeriesReport]:
    """One report per series tagged with the chain's quantity. A series that cannot be read
    or converted gets a report with ``error`` set; a step that fails or cannot be written
    says so in its own report. Either way the run goes on. A failure to list the
    workspace's records or its catalog is raised: nothing can be cleaned then.

    A dry run whose ask the platform refuses for want of permission (403) does not count
    that as a step's error: it stops asking for the rest of the run and says so once through
    ``say``, and its steps are reported as a dry run with ``as_of`` reports them.

    ``quantities`` is what the platform has (``PlatformClient.quantities``): its unit, limits
    and asset types for the chain's quantity are the ones used, and only the id of the chain's
    own quantity is read.

    Three things raise ``ValueError`` before anything is read: a mode that is neither of the
    two; ``as_of`` together with ``write``, since the result would be made from an older
    view of the source and stored as the newest revision; and a chain whose quantity the
    platform does not have.
    """
    if mode not in get_args(Mode):
        raise ValueError(f"mode must be one of {', '.join(get_args(Mode))}, not {mode!r}")
    if as_of is not None and mode in AS_OF_REFUSED:
        raise ValueError(AS_OF_REFUSED[mode].format(as_of="as_of", mode=f"mode {mode}"))
    problem = quantity_problem(chain, quantities)
    if problem is not None:
        raise ValueError(problem)
    quantity = quantities[chain.quantity.id]
    wanted = [item.quantity for model in chain.models for item in model.inputs.values()]
    run = _Run(
        source=source,
        chain=chain,
        quantity=quantity,
        quantities=quantities,
        validators={name: type(model).id for name, model in zip(chain.step_names, chain.models, strict=True)},
        mode=mode,
        start=start,
        end=end,
        as_of=as_of,
        input_quantities=tuple(dict.fromkeys(wanted)),
        asks=as_of is None,  # a write does not take as_of, so a dry run with it has nothing to ask
        say=say,
    )
    reports: list[SeriesReport] = []
    for asset_type in quantity.asset_types:
        try:
            listed = source.list_records(asset_type)
        except PlatformError as exc:
            if exc.status == 404:  # this workspace does not have the asset type
                continue
            raise
        records = {record["id"]: record for record in listed}
        if not records:
            continue
        # Every series on the records, not only the tagged ones: the steps' inputs and the
        # series earlier runs made are found in the same answer.
        for item in source.catalog(list(records)):
            record = records.get(item["record"], {})
            on_record = item["series"]
            run.views.setdefault(item["record"], {}).update({info["type"]: dict(info) for info in on_record})
            for info in on_record:
                if _is_raw(info, quantity.id):
                    reports.append(_clean_series(run, item["record"], record, info, on_record))
    return reports


def quantity_problem(chain: ModelChain, quantities: Mapping[str, PlatformQuantity]) -> str | None:
    """Why the chain cannot be run on a platform with these quantities, or None when it can."""
    if chain.quantity.id in quantities:
        return None
    return f'the platform has no quantity "{chain.quantity.id}" (it has {", ".join(quantities)})'


def _is_raw(info: Mapping[str, Any], quantity_id: str) -> bool:
    """A series tagged with the quantity that is not a cleaning result: a result is never
    read as an input, also when someone has put the quantity tag on it."""
    tags = info.get("tags") or {}
    return tags.get(QUANTITY_TAG) == quantity_id and not is_result(tags)


def _is_classic(info: Mapping[str, Any]) -> bool:
    """The classic single-column singleindex form, the only one read and written."""
    return info.get("shape") == "singleindex" and not info.get("columns")


def _find_input(
    run: _Run, record_id: str, quantity_id: str, on_record: Sequence[Mapping[str, Any]]
) -> pl.DataFrame | UnusableInput | None:
    """The series a step may take as an extra input for this record, in its quantity's unit;
    why it cannot be used; or None when the asset has no series for the quantity, or the
    platform does not have the quantity. Where an input is looked for is decided here: today
    on the same asset only."""
    quantity = run.quantities.get(quantity_id)
    found = [info for info in on_record if _is_raw(info, quantity_id)]
    if quantity is None or not found:
        return None
    if len(found) > 1:
        names = ", ".join(info["type"] for info in found)
        return UnusableInput(f"this asset has {len(found)} series for it: {names}")
    info = found[0]
    if not _is_classic(info):
        return UnusableInput(
            f"{info['type']} is {info.get('shape')} with columns {info.get('columns')};"
            " only classic single-column series are read"
        )
    try:
        frame = run.source.read_series(record_id, info["type"], start=run.start, end=run.end, as_of=run.as_of)
    except READ_ERRORS as exc:
        return UnusableInput(f"read of {info['type']} failed: {exc}")
    try:
        return to_quantity_unit(frame, info["unit"], quantity.unit)
    except IncompatibleUnit as exc:
        return UnusableInput(str(exc))


def _clean_series(
    run: _Run,
    record_id: str,
    record: Mapping[str, Any],
    info: Mapping[str, Any],
    on_record: Sequence[Mapping[str, Any]],
) -> SeriesReport:
    series_type = info["type"]

    def failed(error: str) -> SeriesReport:
        return SeriesReport(record_id, record.get("name"), series_type, rows=0, error=error)

    if not _is_classic(info):
        return failed(
            f"only classic single-column series are cleaned; this one is {info.get('shape')}"
            f" with columns {info.get('columns')}"
        )
    try:
        stored = run.source.read_series(record_id, series_type, start=run.start, end=run.end, as_of=run.as_of)
    except READ_ERRORS as exc:
        return failed(f"read failed: {exc}")
    try:
        frame = to_quantity_unit(stored, info["unit"], run.quantity.unit)
    except IncompatibleUnit as exc:
        return failed(str(exc))
    inputs: dict[str, pl.DataFrame | UnusableInput] = {}
    for quantity_id in run.input_quantities:
        found = _find_input(run, record_id, quantity_id, on_record)
        if found is not None:
            inputs[quantity_id] = found
    outcomes = run.chain.run(frame, asset=record.get("values", {}), inputs=inputs, quantity=run.quantity.as_quantity())
    steps: list[StepReport] = []
    not_stored: str | None = None  # the step whose result could not be turned into points
    for outcome in outcomes:
        step = StepReport(
            step=outcome.name,
            validator=run.validators[outcome.name],
            status=outcome.status,
            flagged=outcome.flagged,
            reason=outcome.reason,
        )
        if outcome.status == "ran" and run.asks:
            if not_stored is not None:
                step = replace(step, error=f'not written: step "{not_stored}" could not be stored')
            else:
                step, usable = _place(run, record_id, info, outcome, step, stored=stored, given=frame)
                if not usable:
                    not_stored = outcome.name
        steps.append(step)
    return SeriesReport(record_id, record.get("name"), series_type, rows=frame.height, steps=tuple(steps))


def _place(
    run: _Run,
    record_id: str,
    info: Mapping[str, Any],
    outcome: StepOutcome,
    report: StepReport,
    *,
    stored: pl.DataFrame,
    given: pl.DataFrame,
) -> tuple[StepReport, bool]:
    """Write one step's result as a series of its own (or, in a dry run, ask what that
    would run into), and add what happened to the step's report. The second value is False
    when the result could not be turned into points: the steps after it built on it.

    A dry run whose ask the platform refuses for want of permission gives back the report it
    was given, and asks no more (``_stop_asking``).

    Whose series it is goes by the series' tags: a name held by a series whose tags do not
    say it is this step's is the step's error, and nothing is written to it. Nothing is
    renamed: a step that is given another name is a new step, with a new series.
    """
    assert outcome.result is not None  # a step that ran has a result
    unplaced = report
    series_type = info["type"]
    step_name, validator = outcome.name, run.validators[outcome.name]
    view = run.views[record_id]
    name = output_name(step_name, series_type)
    report = replace(report, result_type=name)

    existing: dict[str, Any] | None = view.get(name)
    if existing is not None and not (
        _is_classic(existing) and step_of(existing.get("tags") or {}, series_type, run.chain.name) == step_name
    ):
        return replace(report, error=f"a series named {name} already exists and was not made by this job"), True
    report = replace(report, result_new=existing is None)
    # A step's series keeps the unit it was created with, which is its source's stored unit.
    unit = existing["unit"] if existing is not None else info["unit"]
    try:
        points = result_points(
            stored, given, outcome.result, quantity_unit=run.quantity.unit, source_unit=info["unit"], to_unit=unit
        )
    except Exception as exc:  # a result a validator got wrong must not lose the others' reports
        return replace(report, error=f"result not usable: {type(exc).__name__}: {exc}"), False
    tags = step_tags(run.quantity.id, series_type, run.chain.name, step_name, validator)
    if existing is None:
        view[name] = {"type": name, "shape": "singleindex", "unit": unit, "columns": [], "tags": tags}
    if points.is_empty():
        return report, True
    doing = "dry run" if run.mode == "dryrun" else "write"  # a dry run writes nothing, so its failure says so
    try:
        written = run.source.write_series(
            record_id, name, unit=unit, points=points, tags=tags, check_only=run.mode == "dryrun"
        )
    except PartialWriteError as exc:  # the requests before the one that failed were stored
        done = exc.stored
        report = replace(report, sent=done.sent, written=done.written, unchanged=done.skipped, issues=done.issues)
        # Without a refusal the request that failed may have been stored too.
        least = "" if exc.refused else "at least "
        error = f"{doing} failed after {least}{done.written + done.skipped} of {exc.total} points were stored: {exc}"
        return replace(report, error=error), True
    except WRITE_ERRORS as exc:
        if _stop_asking(run, exc):
            return unplaced, True
        return replace(report, error=f"{doing} failed: {exc}"), True
    except Exception as exc:  # points the client could not send must not lose the others' reports
        return replace(report, error=f"{doing} failed: {type(exc).__name__}: {exc}"), True
    report = replace(
        report, sent=written.sent, written=written.written, unchanged=written.skipped, issues=written.issues
    )
    if written.errors:
        # The platform answers a dry run also when it would refuse the write; say so, so that
        # a dry run and a write of the same result agree.
        return replace(report, error=f"the platform would refuse this write: {'; '.join(written.errors)}"), True
    return report, True


def _stop_asking(run: _Run, exc: Exception) -> bool:
    """Whether ``exc`` is the platform refusing a dry run's ask for want of permission. Then
    the run asks no more, and says so once; any other failure is the step's error."""
    if run.mode != "dryrun" or not isinstance(exc, PlatformError) or exc.status != FORBIDDEN:
        return False
    run.asks = False
    if run.say is not None:
        run.say(NOT_ASKED.format(error=exc))
    return True
