"""Recording a run in the workspace's history of cleaning runs on the platform.

A first version, open to change: which runs are recorded (``is_recorded``: every run inside a
toolkit run, and a write from anywhere else), what a run's record holds and the sentences said
when it cannot be kept.

Recording never gets in the way of a run. A run that cannot be started on the platform (data
cleaning off for the workspace, a key without the permission, a platform without the routes,
no network) says ``this run is not recorded: <reason>`` once and goes on as it would have;
a start the platform refuses for its chain (422) is tried once more without the chain, and
says ``this run is recorded without its chain: <reason>``. A run whose report cannot be kept
says ``this run's report could not be recorded: <reason>``. A reason is cut to
``MAX_REASON`` characters. Nothing here raises into the run, and the run's result stays its
own.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from typing import Any, Protocol

from rebase.chain_platform.client import NETWORK_ERRORS, PlatformError
from rebase.chain_platform.models import recorded_chain
from rebase.chain_platform.run import SeriesReport, StepReport
from rebase.runtime import current_run
from rebase.validation import ModelChain

# The platform's limits on a sentence, the issues of one step, the series of one report and
# a name. They repeat the platform's own on purpose (MAX_SENTENCE, MAX_ISSUES, MAX_SERIES and
# MAX_NAME in the platform's backend/app/cleaning/runs.py): the two cannot import each other.
# A longer sentence or name is cut here, and a report of more series is not sent, so the
# platform does not refuse the report.
MAX_SENTENCE = 2_000
MAX_ISSUES = 100
MAX_SERIES = 10_000
MAX_NAME = 200

# Characters of a reason this module says or sends: the platform's answer to a large report
# can echo megabytes of it.
MAX_REASON = 300

# A finish refused because the body is larger than the platform, or a proxy in front of it,
# takes. Any other refusal of a report (422) is recorded with the platform's reason.
TOO_LARGE = 413
# A start the platform refuses for what is in it: when it held a chain, it is tried once more
# without one.
REFUSED = 422


class RunSink(Protocol):
    """Where runs are recorded: ``PlatformClient`` is one."""

    def start_run(
        self,
        *,
        chain_id: str,
        chain: Mapping[str, Any] | None,
        mode: str,
        trigger: str,
        trigger_ref: str | None,
        window_start: datetime,
        window_end: datetime,
    ) -> str: ...

    def finish_run(
        self, run_id: str, *, series: Sequence[Mapping[str, Any]] | None = None, error: str | None = None
    ) -> None: ...


def trigger() -> tuple[str, str | None]:
    """What started this run, and its reference: ``("toolkit", <the toolkit run's id>)``
    inside a toolkit run (``rebase.current_run``), ``("manual", None)`` anywhere else."""
    run = current_run()
    return ("toolkit", run.run_id) if run is not None else ("manual", None)


def is_recorded(mode: str, trigger: str, as_of: datetime | None) -> bool:
    """Whether a run is recorded. Every run inside a toolkit run is, a dry run as a write, so
    that "did the chain run last night" has an answer. From anywhere else a write is, but
    not a dry run, which is a look from a terminal. A run with ``as_of`` never is."""
    if as_of is not None:
        return False
    return trigger == "toolkit" or mode == "write"


def _cut(text: str, limit: int) -> str:
    """``text`` without NUL characters, which the platform cannot store, and cut to ``limit``
    characters, the last of them ``…``, when it is longer."""
    text = text.replace("\x00", "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _sentence(text: str | None) -> str | None:
    return None if text is None else _cut(text, MAX_SENTENCE)


def _name(text: str | None) -> str | None:
    return None if text is None else _cut(text, MAX_NAME)


def _step_entry(step: StepReport) -> dict[str, Any]:
    return {
        "step": _name(step.step),
        "validator": _name(step.validator),
        "status": step.status,
        "reason": _sentence(step.reason),
        "error": _sentence(step.error),
        "flagged": step.flagged,
        "output": _name(step.result_type),
        "output_new": step.result_new,
        "sent": step.sent,
        "written": step.written,
        "unchanged": step.unchanged,
        "issues": [_sentence(issue) for issue in step.issues[:MAX_ISSUES]],
    }


def entries(reports: Sequence[SeriesReport]) -> list[dict[str, Any]]:
    """The run's report as the platform takes it: one entry per source series, its type as
    ``series`` and each step's series as ``output``. Long sentences and names are cut, NUL
    characters dropped, and a step keeps its first ``MAX_ISSUES`` issues."""
    return [
        {
            "record": report.record,
            "record_name": _name(report.record_name),
            "series": _name(report.series_type),
            "rows": report.rows,
            "error": _sentence(report.error),
            "steps": [_step_entry(step) for step in report.steps],
        }
        for report in reports
    ]


def _why(exc: Exception) -> str:
    """An error as a reason, cut to ``MAX_REASON`` characters: the platform's and the
    network's say what they are; anything else is named by its type."""
    if isinstance(exc, (PlatformError, *NETWORK_ERRORS)) and str(exc):
        return _cut(str(exc), MAX_REASON)
    return _cut(f"{type(exc).__name__}: {exc}", MAX_REASON)


class RunRecord:
    """One run's record on the platform: started once, then finished with the report or
    failed with a sentence. Made with ``sink=None`` (a run that is not recorded) it does
    nothing. No method raises: what goes wrong is told through ``say``, once."""

    def __init__(self, sink: RunSink | None, *, say: Callable[[str], None]) -> None:
        self._sink = sink
        self._say = say
        self._run_id: str | None = None

    def start(
        self,
        *,
        chain: ModelChain,
        mode: str,
        trigger: str,
        trigger_ref: str | None,
        start: datetime,
        end: datetime,
    ) -> None:
        """Start the run. The chain is sent as ``recorded_chain`` gives it. A start the
        platform refuses (422), such as for a chain over a limit of the platform's, is tried
        once more without the chain. When the platform does not take it, nothing later is
        sent."""
        sink = self._sink
        if sink is None:
            return

        def _start(*, with_chain: bool) -> str:
            return sink.start_run(
                chain_id=chain.name,
                chain=recorded_chain(chain) if with_chain else None,
                mode=mode,
                trigger=trigger,
                trigger_ref=trigger_ref,
                window_start=start,
                window_end=end,
            )

        try:
            self._run_id = _start(with_chain=True)
            return
        except Exception as exc:
            if not (isinstance(exc, PlatformError) and exc.status == REFUSED):
                self._tell(f"this run is not recorded: {_why(exc)}")
                return
            refused = exc
        try:
            self._run_id = _start(with_chain=False)
        except Exception as exc:
            self._tell(f"this run is not recorded: {_why(exc)}")
            return
        self._tell(f"this run is recorded without its chain: {_why(refused)}")

    def finish(self, reports: Sequence[SeriesReport]) -> None:
        """Finish the run with its report. A report of more series than the platform keeps
        is not sent: the run is finished with an error saying so. A report the platform
        refuses is finished again with an error saying why, so the run does not stay
        running."""
        sink, run_id = self._take()
        if sink is None or run_id is None:
            return
        too_large = f"the run was done, but its report was too large to keep ({len(reports)} series)"
        if len(reports) > MAX_SERIES:
            try:
                sink.finish_run(run_id, error=too_large)
            except Exception as exc:
                self._tell(f"this run's report could not be recorded: {_why(exc)}")
            else:
                self._tell(f"this run's report could not be recorded: {too_large}")
            return
        try:
            sink.finish_run(run_id, series=entries(reports))
        except Exception as exc:
            if isinstance(exc, PlatformError) and exc.status in (TOO_LARGE, REFUSED):
                error = (
                    too_large
                    if exc.status == TOO_LARGE
                    else f"the run was done, but the platform refused its report: {_why(exc)}"
                )
                with suppress(Exception):  # the line below says the report was not kept either way
                    sink.finish_run(run_id, error=error)
            self._tell(f"this run's report could not be recorded: {_why(exc)}")

    def fail(self, error: str) -> None:
        """Finish the run with ``error``, the sentence saying why it could not be done."""
        sink, run_id = self._take()
        if sink is None or run_id is None:
            return
        try:
            sink.finish_run(run_id, error=_sentence(error))
        except Exception as exc:
            self._tell(f"this run's report could not be recorded: {_why(exc)}")

    def _take(self) -> tuple[RunSink | None, str | None]:
        """The sink and the started run's id, once: a run is finished only one time."""
        run_id, self._run_id = self._run_id, None
        return self._sink, run_id

    def _tell(self, line: str) -> None:
        with suppress(Exception):  # a closed stderr must not stop the run either
            self._say(line)
