"""The call itself: one chain, run on the workspace a platform key belongs to."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

from requests.adapters import BaseAdapter

from rebase.chain_platform.client import PlatformClient, PlatformError
from rebase.chain_platform.record import RunRecord, entries, is_recorded, trigger
from rebase.chain_platform.run import (
    AS_OF_REFUSED,
    QUANTITY_TAG,
    Mode,
    SeriesReport,
    StepReport,
    quantity_problem,
    run_chain,
)
from rebase.validation import UNSPECIFIED, ModelChain

API_KEY_ENV = "REBASE_PLATFORM_API_KEY"
API_BASE_ENV = "REBASE_PLATFORM_API_BASE"
DEFAULT_API_BASE = "https://api-v3.rebase.energy/platform/v3"
# The name a chain has until it is given one. A chain's series and its runs are recognised by
# its name, so a run needs a chain with a name of its own.
DEFAULT_CHAIN_NAME = "chain"
NOT_FOUND = 404


@dataclass(frozen=True)
class PlatformRunReport:
    """What a run did: one entry per source series, each with what became of every step.
    Printed, it is the report for a terminal. A first version, open to change."""

    chain: str
    quantity: str
    mode: str
    start: datetime
    end: datetime
    series: tuple[SeriesReport, ...]

    @property
    def failed(self) -> bool:
        """Whether something went wrong for a series: it could not be read, a step failed,
        or a step's result could not be written (in a dry run: asked about). A skipped step
        is not a failure."""
        return any(report.failed for report in self.series)

    def failures(self) -> list[str]:
        """One sentence per series something went wrong for, naming the asset and the series."""
        return [
            f"{report.record_name or report.record} {report.series_type}: {_what_failed(report)}"
            for report in self.series
            if report.failed
        ]

    def raise_for_failures(self) -> None:
        """Raise ``RuntimeError`` when something went wrong for a series, so that a workflow
        step fails with it; do nothing otherwise."""
        failures = self.failures()
        if failures:
            raise RuntimeError("series with failures: " + "; ".join(failures))

    def to_dict(self) -> dict[str, Any]:
        """The report as plain data, as a step can return it: the series in the shape the
        platform keeps for the run (long sentences and names cut as there)."""
        return {
            "chain": self.chain,
            "quantity": self.quantity,
            "mode": self.mode,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "failed": self.failed,
            "series": entries(self.series),
        }

    def __str__(self) -> str:
        if not self.series:
            return f"No series tagged {QUANTITY_TAG}={self.quantity} found."
        return "\n".join(line for report in self.series for line in _lines(report, self.mode))


def _what_failed(report: SeriesReport) -> str:
    if report.error is not None:
        return report.error
    found = []
    for step in report.steps:
        if step.status == "failed":
            found.append(f'step "{step.step}" failed' + (f": {step.reason}" if step.reason else ""))
        elif step.error:
            found.append(f'step "{step.step}": {step.error}')
    return "; ".join(found)


def _step_line(step: StepReport, mode: str) -> str:
    line = f"\t{step.step}\t{step.validator}\t{step.status}"
    if step.status != "ran":
        return line + (f": {step.reason}" if step.reason else "")
    line += f"\tflagged={step.flagged}"
    if step.result_type is not None:
        line += f"\t-> {step.result_type}"
        if step.result_new is not None:
            line += " (new)" if step.result_new else " (exists)"
        line += f"\tsent={step.sent}"
        if mode == "write":  # a dry run stores nothing, so it has no counts to show
            line += f"\twritten={step.written}\tunchanged={step.unchanged}"
    return line + (f"\terror: {step.error}" if step.error else "")


def _lines(report: SeriesReport, mode: str) -> list[str]:
    """What is shown for one series: its own line, one line per step, and under a step the
    issues the platform's checks found."""
    name = report.record_name or report.record
    first = f"{name}\t{report.series_type}\trows={report.rows}\tflagged={report.flagged}"
    lines = [first + (f"\terror: {report.error}" if report.error else "")]
    for step in report.steps:
        lines.append(_step_line(step, mode))
        lines += [f"\t\t{issue}" for issue in step.issues]
    return lines


def _to_stderr(line: str) -> None:
    print(line, file=sys.stderr)


def _window(days: int | None, start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    """The run's window, or ``ValueError`` with why what was asked for is not one."""
    if (days is None) == (start is None) or (days is not None and end is not None):
        raise ValueError("give the window as days, or as start and end")
    if days is not None:
        if days < 1:
            raise ValueError("days must be 1 or more")
        now = datetime.now(UTC)
        return now - timedelta(days=days), now
    assert start is not None  # the first check
    end = end if end is not None else datetime.now(UTC)
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("start, end and as_of must carry a timezone")
    if start >= end:
        raise ValueError("start must be before end")
    return start, end


def _may_be_a_key(key: str) -> bool:
    """Whether ``key`` can be sent as a header at all: visible ASCII and nothing else."""
    return key.isascii() and key.isprintable() and " " not in key


def run_on_platform(
    chain: ModelChain,
    *,
    days: int | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    as_of: datetime | None = None,
    mode: Mode = "dryrun",
    api_key: str | None = None,
    api_base: str | None = None,
    say: Callable[[str], None] | None = None,
    adapter: BaseAdapter | None = None,
) -> PlatformRunReport:
    """Run ``chain`` on every series tagged with its quantity in the workspace the platform
    key belongs to. ``ModelChain.run_on_platform`` is this call; its docstring says what the
    arguments mean.

    ``say`` takes what the run has to say apart from its report (that it could not be
    recorded, that a dry run could not ask the platform): a line on stderr without it.
    ``adapter`` takes the place of the network, for tests.
    """
    if mode not in get_args(Mode):
        raise ValueError(f"mode must be one of {', '.join(get_args(Mode))}, not {mode!r}")
    if as_of is not None and mode in AS_OF_REFUSED:
        raise ValueError(AS_OF_REFUSED[mode].format(as_of="as_of", mode=f"mode {mode}"))
    if as_of is not None and as_of.utcoffset() is None:
        raise ValueError("start, end and as_of must carry a timezone")
    start, end = _window(days, start, end)
    if chain.name == DEFAULT_CHAIN_NAME:
        raise ValueError("give the chain a name of its own: its series and its runs are recognised by it")
    if chain.quantity == UNSPECIFIED:
        raise ValueError("give the chain a quantity: its series are found by it")
    key = (api_key or os.environ.get(API_KEY_ENV) or "").strip()  # a pasted key often ends in a line break
    if not key:
        raise ValueError(f"set {API_KEY_ENV} to a platform API key of the workspace, or pass api_key")
    if not _may_be_a_key(key):
        # Said here, without the key: the network library's own refusal repeats it.
        raise ValueError(
            f"{API_KEY_ENV} (or api_key) is not a platform API key: it holds a space, a line break"
            " or another character a key cannot have"
        )
    base = api_base or os.environ.get(API_BASE_ENV) or DEFAULT_API_BASE
    say = say or _to_stderr

    with PlatformClient(base, key, adapter=adapter) as client:
        try:
            quantities = client.quantities()
        except PlatformError as exc:
            if exc.status == NOT_FOUND:
                raise PlatformError(
                    NOT_FOUND,
                    "the platform has no data cleaning for this workspace: the feature is off,"
                    " or this platform is older than the toolkit",
                ) from exc
            raise
        problem = quantity_problem(chain, quantities)
        if problem is not None:
            raise ValueError(problem)
        kind, reference = trigger()
        record = RunRecord(client if is_recorded(mode, kind, as_of) else None, say=say)
        record.start(chain=chain, mode=mode, trigger=kind, trigger_ref=reference, start=start, end=end)
        try:
            reports = run_chain(
                client, chain=chain, quantities=quantities, start=start, end=end, as_of=as_of, mode=mode, say=say
            )
        except Exception as exc:
            record.fail(f"the job stopped: {type(exc).__name__}: {exc}")
            raise
        record.finish(reports)
    return PlatformRunReport(
        chain=chain.name, quantity=chain.quantity.id, mode=mode, start=start, end=end, series=tuple(reports)
    )
