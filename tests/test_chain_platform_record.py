"""Recording a run on the platform: which runs are recorded, what is sent, and that recording
never gets in the run's way."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
import requests

import rebase as rb
from rebase.chain_platform.client import PlatformError
from rebase.chain_platform.models import recorded_chain
from rebase.chain_platform.record import (
    MAX_NAME,
    MAX_REASON,
    MAX_SENTENCE,
    MAX_SERIES,
    RunRecord,
    entries,
    is_recorded,
    trigger,
)
from rebase.chain_platform.run import SeriesReport, StepReport
from tests.chain_platform_fakes import Bounds

RUN_ID = "0b6c4d1e-0000-4000-8000-0000000000aa"
START = datetime(2026, 12, 1, tzinfo=UTC)
END = datetime(2026, 12, 8, tzinfo=UTC)
CHAIN = rb.ModelChain(
    [Bounds(name="physical"), Bounds(name="tight", max_value=25)], name="wind-speed-default", quantity="wind-speed"
)


class FakeSink:
    """A platform that records what it is asked and raises what it is told to: ``start``
    the errors in the list, one per call, then answers, and ``finish`` the same."""

    def __init__(
        self, *, start: Exception | list[Exception] | None = None, finish: list[Exception] | None = None
    ) -> None:
        self.start_errors = [start] if isinstance(start, Exception) else list(start or [])
        self.finish_errors = list(finish or [])
        self.calls: list[tuple[str, Any]] = []

    def start_run(self, **fields: Any) -> str:
        self.calls.append(("start", fields))
        if self.start_errors:
            raise self.start_errors.pop(0)
        return RUN_ID

    def finish_run(self, run_id: str, *, series: Any = None, error: str | None = None) -> None:
        self.calls.append(("finish", {"run_id": run_id, "series": series, "error": error}))
        if self.finish_errors:
            raise self.finish_errors.pop(0)


def _record(sink: FakeSink | None) -> tuple[RunRecord, list[str]]:
    said: list[str] = []
    return RunRecord(sink, say=said.append), said


def _start(record: RunRecord, **overrides: Any) -> None:
    fields: dict[str, Any] = {
        "chain": CHAIN,
        "mode": "write",
        "trigger": "manual",
        "trigger_ref": None,
        "start": START,
        "end": END,
    }
    record.start(**(fields | overrides))


@pytest.mark.parametrize(
    ("mode", "trigger", "recorded"),
    [
        ("dryrun", "toolkit", True),
        ("write", "toolkit", True),
        ("dryrun", "manual", False),
        ("write", "manual", True),
    ],
)
def test_which_runs_are_recorded(mode, trigger, recorded):
    assert is_recorded(mode, trigger, None) is recorded


@pytest.mark.parametrize("mode", ["dryrun", "write"])
@pytest.mark.parametrize("trigger", ["manual", "toolkit"])
def test_a_run_with_as_of_is_never_recorded(mode, trigger):
    assert is_recorded(mode, trigger, START) is False


RAN = StepReport(
    step="physical",
    validator="bounds",
    status="ran",
    flagged=2,
    result_type="ws.physical",
    result_new=False,
    sent=10,
    written=8,
    unchanged=2,
    issues=("warning duplicate_points: 2 identical points",),
)
FAILED = StepReport(step="tight", validator="bounds", status="failed", reason="validator failed: ValueError: boom")


def test_entries_are_the_reports_in_the_shape_the_platform_takes():
    reports = [
        SeriesReport("r1", "WTG01", "ws", rows=10, steps=(RAN, FAILED)),
        SeriesReport("r2", None, "ws", rows=0, error="read failed: timed out"),
    ]
    assert entries(reports) == [
        {
            "record": "r1",
            "record_name": "WTG01",
            "series": "ws",
            "rows": 10,
            "error": None,
            "steps": [
                {
                    "step": "physical",
                    "validator": "bounds",
                    "status": "ran",
                    "reason": None,
                    "error": None,
                    "flagged": 2,
                    "output": "ws.physical",
                    "output_new": False,
                    "sent": 10,
                    "written": 8,
                    "unchanged": 2,
                    "issues": ["warning duplicate_points: 2 identical points"],
                },
                {
                    "step": "tight",
                    "validator": "bounds",
                    "status": "failed",
                    "reason": "validator failed: ValueError: boom",
                    "error": None,
                    "flagged": 0,
                    "output": None,
                    "output_new": None,
                    "sent": 0,
                    "written": 0,
                    "unchanged": 0,
                    "issues": [],
                },
            ],
        },
        {
            "record": "r2",
            "record_name": None,
            "series": "ws",
            "rows": 0,
            "error": "read failed: timed out",
            "steps": [],
        },
    ]


def test_entries_cut_a_long_sentence_and_keep_at_most_100_issues():
    long = "x" * 2_500
    step = StepReport(
        step="a",
        validator="bounds",
        status="failed",
        reason=long,
        error=long,
        issues=tuple(f"i{n}" for n in range(150)),
    )
    [entry] = entries([SeriesReport("r1", None, "ws", rows=0, steps=(step,), error=long)])
    cut = "x" * (MAX_SENTENCE - 1) + "…"
    assert MAX_SENTENCE == 2_000 and len(cut) == 2_000
    assert entry["error"] == cut
    assert entry["steps"][0]["reason"] == cut
    assert entry["steps"][0]["error"] == cut
    assert entry["steps"][0]["issues"] == [f"i{n}" for n in range(100)]


def test_entries_cut_a_long_issue():
    step = StepReport(step="a", validator="bounds", status="ran", issues=("y" * 2_001,))
    [entry] = entries([SeriesReport("r1", None, "ws", rows=0, steps=(step,))])
    assert entry["steps"][0]["issues"] == ["y" * 1_999 + "…"]


def test_entries_cut_names_to_200_characters_and_drop_nul_characters():
    long = "n" * 250
    step = StepReport(
        step=long,
        validator=long,
        status="ran",
        result_type=long,
        reason="a\x00b",
        issues=("c\x00d",),
    )
    [entry] = entries([SeriesReport("r1", long, long, rows=0, steps=(step,), error="e\x00f")])
    cut = "n" * (MAX_NAME - 1) + "…"
    assert MAX_NAME == 200 and len(cut) == 200
    assert (entry["record_name"], entry["series"]) == (cut, cut)
    [got] = entry["steps"]
    assert (got["step"], got["validator"], got["output"]) == (cut, cut, cut)
    assert (entry["error"], got["reason"], got["issues"]) == ("ef", "ab", ["cd"])


def test_a_run_is_started_then_finished_with_the_same_id():
    sink = FakeSink()
    record, said = _record(sink)
    _start(record, trigger="toolkit", trigger_ref="tk-1")
    record.finish([SeriesReport("r1", "WTG01", "ws", rows=10, steps=(FAILED,))])
    assert [name for name, _ in sink.calls] == ["start", "finish"]
    assert sink.calls[0][1] == {
        "chain_id": "wind-speed-default",
        "chain": {
            "id": "wind-speed-default",
            "quantity": "wind-speed",
            "steps": [
                {"id": "physical", "validator": "bounds", "parameters": {}},
                {"id": "tight", "validator": "bounds", "parameters": {"max_value": 25.0}},
            ],
        },
        "mode": "write",
        "trigger": "toolkit",
        "trigger_ref": "tk-1",
        "window_start": START,
        "window_end": END,
    }
    assert sink.calls[1][1]["run_id"] == RUN_ID
    assert sink.calls[1][1]["series"][0]["steps"][0]["step"] == "tight"
    assert sink.calls[1][1]["error"] is None
    assert said == []


def test_a_run_that_could_not_be_done_fails_with_the_sentence():
    sink = FakeSink()
    record, said = _record(sink)
    _start(record)
    record.fail("platform error 401: invalid API key")
    assert sink.calls[1][1] == {"run_id": RUN_ID, "series": None, "error": "platform error 401: invalid API key"}
    assert said == []


def test_a_finished_run_is_not_finished_again():
    sink = FakeSink()
    record, _ = _record(sink)
    _start(record)
    record.finish([])
    record.fail("boom")
    assert [name for name, _ in sink.calls] == ["start", "finish"]


def test_a_start_the_platform_refuses_says_so_once_and_nothing_follows():
    sink = FakeSink(start=PlatformError(404, "Not Found"))
    record, said = _record(sink)
    _start(record)
    record.finish([])
    record.fail("boom")
    assert said == ["this run is not recorded: platform error 404: Not Found"]
    assert [name for name, _ in sink.calls] == ["start"]


def test_a_start_that_fails_for_any_reason_does_not_raise():
    sink = FakeSink(start=KeyError("id"))
    record, said = _record(sink)
    _start(record)
    record.finish([])
    assert said == ["this run is not recorded: KeyError: 'id'"]


def test_a_report_of_more_series_than_the_platform_keeps_is_not_sent():
    sink = FakeSink()
    record, said = _record(sink)
    _start(record)
    record.finish([SeriesReport("r", None, "ws", rows=0)] * (MAX_SERIES + 1))
    assert MAX_SERIES == 10_000
    assert [name for name, _ in sink.calls] == ["start", "finish"]
    too_large = "the run was done, but its report was too large to keep (10001 series)"
    assert sink.calls[1][1] == {"run_id": RUN_ID, "series": None, "error": too_large}
    assert said == [f"this run's report could not be recorded: {too_large}"]


def test_a_report_of_10000_series_is_sent():
    sink = FakeSink()
    record, _ = _record(sink)
    _start(record)
    record.finish([SeriesReport("r", None, "ws", rows=0)] * MAX_SERIES)
    assert len(sink.calls[1][1]["series"]) == MAX_SERIES


def test_a_report_the_platform_refuses_is_finished_again_with_its_reason():
    sink = FakeSink(finish=[PlatformError(422, "series[0].steps[0].status: not one of the statuses")])
    record, said = _record(sink)
    _start(record)
    record.finish([SeriesReport(f"r{n}", None, "ws", rows=0) for n in range(3)])
    assert [name for name, _ in sink.calls] == ["start", "finish", "finish"]
    reason = "platform error 422: series[0].steps[0].status: not one of the statuses"
    assert sink.calls[2][1] == {
        "run_id": RUN_ID,
        "series": None,
        "error": f"the run was done, but the platform refused its report: {reason}",
    }
    assert said == [f"this run's report could not be recorded: {reason}"]


def test_a_413_is_too_large_to_keep():
    sink = FakeSink(finish=[PlatformError(413, "Request Entity Too Large")])
    record, _ = _record(sink)
    _start(record)
    record.finish([SeriesReport(f"r{n}", None, "ws", rows=0) for n in range(2)])
    assert sink.calls[2][1]["error"] == "the run was done, but its report was too large to keep (2 series)"


def test_a_long_refusal_is_cut_to_300_characters_wherever_it_goes():
    """FastAPI's own 422 echoes what it was sent: for a large report, megabytes."""
    sink = FakeSink(finish=[PlatformError(422, "x" * 50_000)])
    record, said = _record(sink)
    _start(record)
    record.finish([])
    reason = ("platform error 422: " + "x" * 50_000)[: MAX_REASON - 1] + "…"
    assert MAX_REASON == 300 and len(reason) == 300
    assert sink.calls[2][1]["error"] == f"the run was done, but the platform refused its report: {reason}"
    assert said == [f"this run's report could not be recorded: {reason}"]


def test_a_long_reason_for_a_start_is_cut_too():
    sink = FakeSink(start=PlatformError(500, "y" * 10_000))
    record, said = _record(sink)
    _start(record)
    [line] = said
    assert line == "this run is not recorded: " + ("platform error 500: " + "y" * 10_000)[: MAX_REASON - 1] + "…"


def test_a_start_refused_for_its_chain_is_started_again_without_it():
    sink = FakeSink(start=PlatformError(422, "the description is longer than 2000 characters"))
    record, said = _record(sink)
    _start(record)
    record.finish([])
    assert [name for name, _ in sink.calls] == ["start", "start", "finish"]
    first, again = sink.calls[0][1], sink.calls[1][1]
    assert first["chain"] == recorded_chain(CHAIN)
    assert again == first | {"chain": None}
    assert again["chain_id"] == CHAIN.name
    assert sink.calls[2][1]["run_id"] == RUN_ID
    assert said == [
        "this run is recorded without its chain: platform error 422: the description is longer than 2000 characters"
    ]


def test_a_start_refused_again_without_its_chain_is_not_recorded():
    sink = FakeSink(start=[PlatformError(422, "a chain has at most 50 steps"), PlatformError(422, "still no")])
    record, said = _record(sink)
    _start(record)
    record.finish([])
    record.fail("boom")
    assert [name for name, _ in sink.calls] == ["start", "start"]
    assert said == ["this run is not recorded: platform error 422: still no"]


def test_a_start_refused_otherwise_is_not_tried_again():
    sink = FakeSink(start=PlatformError(403, "missing permission"))
    record, said = _record(sink)
    _start(record)
    assert [name for name, _ in sink.calls] == ["start"]
    assert said == ["this run is not recorded: platform error 403: missing permission"]


def test_a_finish_lost_to_the_network_says_so():
    sink = FakeSink(finish=[requests.ConnectionError("connection refused")])
    record, said = _record(sink)
    _start(record)
    record.finish([])
    assert said == ["this run's report could not be recorded: connection refused"]
    assert [name for name, _ in sink.calls] == ["start", "finish"]


def test_a_failed_fail_says_so():
    sink = FakeSink(finish=[PlatformError(500, "boom")])
    record, said = _record(sink)
    _start(record)
    record.fail("the job stopped: ValueError: x")
    assert said == ["this run's report could not be recorded: platform error 500: boom"]


def test_a_long_error_is_cut_to_a_sentence():
    sink = FakeSink()
    record, _ = _record(sink)
    _start(record)
    record.fail("z" * 3_000)
    assert sink.calls[1][1]["error"] == "z" * (MAX_SENTENCE - 1) + "…"


def test_without_a_sink_nothing_is_asked_or_said():
    record, said = _record(None)
    _start(record)
    record.finish([])
    record.fail("boom")
    assert said == []


def test_a_chain_that_cannot_be_put_as_data_is_a_run_that_is_not_recorded():
    class Odd(rb.ModelChain):
        def to_dict(self) -> dict[str, Any]:
            raise RuntimeError("no data")

    sink = FakeSink()
    record, said = _record(sink)
    _start(record, chain=Odd([Bounds(name="a")], name="odd", quantity="wind-speed"))
    assert (sink.calls, said) == ([], ["this run is not recorded: RuntimeError: no data"])


def test_a_run_inside_the_toolkit_is_the_toolkits_with_its_run_id(monkeypatch):
    monkeypatch.setenv("REBASE_RUN_ID", "run-123")
    assert trigger() == ("toolkit", "run-123")
    monkeypatch.delenv("REBASE_RUN_ID")
    assert trigger() == ("manual", None)
