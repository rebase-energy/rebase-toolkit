"""``chain.run_on_platform(...)`` from the outside: one chain, one workspace on a fake platform."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import polars as pl
import pytest
import requests

import rebase as rb
from rebase import chain_platform
from rebase.chain_platform import PlatformRunReport, run_on_platform
from rebase.chain_platform.client import PlatformError
from tests.chain_platform_fakes import FakePlatform, Request, body, reply

BASE = "https://api.test/platform/v3"
T1 = "6b1f6c3e-0000-4000-8000-000000000001"
NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
QUANTITIES = {
    "wind-speed": {
        "id": "wind-speed",
        "title": "Wind speed",
        "unit": "m/s",
        "kind": "measurement",
        "bounds": {"min": 0, "max": 70},
        "asset_types": ["wind-turbines"],
    },
    "wind-direction": {
        "id": "wind-direction",
        "title": "Wind direction",
        "unit": "deg",
        "kind": "measurement",
        "bounds": {"min": 0, "max": 360},
        "asset_types": ["wind-turbines"],
    },
}


class AboveMaximum(rb.Validator):
    id = "above_maximum"
    title = "Above maximum"

    def validate(self, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
        bad = pl.col("value") > context.quantity.maximum
        flags = series.filter(bad).select("valid_time", flag=pl.lit("high"), reason=pl.format("{} is high", "value"))
        return rb.CleaningResult(series.with_columns(value=pl.when(bad).then(None).otherwise(pl.col("value"))), flags)


CHAIN = rb.ModelChain([AboveMaximum(name="physical")], name="clean-wind-speed", quantity="wind-speed")


class Platform:
    """One workspace: a turbine with a raw wind speed series ``ws`` of six points, one of them
    95.4 m/s. It keeps what is written (``stored``) and the runs recorded (``runs``)."""

    def __init__(self) -> None:
        self.adapter = FakePlatform(self._answer)
        self.stored: dict[tuple[str, str], dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any]] = []
        self.quantity_ids = ["wind-speed", "wind-direction"]
        self.quantities_status = 200
        self.read_status = 200
        self.runs_status = 201

    def _answer(self, request: Request) -> requests.Response:
        path = request.url.path.removeprefix("/platform/v3")
        if path == "/cleaning/quantities":
            if self.quantities_status != 200:
                return reply(self.quantities_status, json={"detail": "Not Found"})
            return reply(200, json={"items": [QUANTITIES[name] for name in self.quantity_ids]})
        if path == "/objects/wind-turbines":
            record = {"id": T1, "object": "wind-turbines", "name": "WTG01", "values": {"capacity_kw": 3000}}
            return reply(200, json={"items": [record], "next_cursor": None})
        if path == "/timeseries/catalog":
            raw = {
                "type": "ws",
                "shape": "singleindex",
                "unit": "m/s",
                "columns": [],
                "tags": {"rebase.quantity": "wind-speed"},
            }
            made = [
                {"type": name, "shape": "singleindex", "unit": held["unit"], "columns": [], "tags": held["tags"]}
                for (_, name), held in self.stored.items()
            ]
            return reply(200, json={"items": [{"record": T1, "object": "wind-turbines", "series": [raw, *made]}]})
        if path == "/timeseries/read":
            self.reads.append(body(request))
            if self.read_status != 200:
                return reply(self.read_status, json={"detail": "boom"})
            times = [(NOW - timedelta(hours=6 - n)).isoformat() for n in range(6)]
            values = {"value": [5.0, 6.1, 95.4, 7.0, None, 8.2]}
            return reply(200, json={"items": [{"record": T1, "type": "ws", "times": times, "values": values}]})
        if path == "/timeseries/write":
            [entry] = body(request)["series"]
            if "check_only" not in request.url.params:
                self.stored[(entry["record"], entry["type"])] = entry
            written = 0 if "check_only" in request.url.params else len(entry["points"])
            answer = {"points_written": written, "points_skipped": 0, "knowledge_time": None, "issues": []}
            return reply(201, json=answer)
        if path == "/cleaning/runs":
            if self.runs_status != 201:
                return reply(self.runs_status, json={"detail": "Not Found"})
            self.runs.append({"start": body(request)})
            return reply(201, json={"id": "run-1", "status": "running"})
        if path == "/cleaning/runs/run-1":
            self.runs[-1]["finish"] = body(request)
            return reply(200, json={"id": "run-1"})
        return reply(404, json={"detail": f"no route {path}"})


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> Platform:
    for name in ("REBASE_PLATFORM_API_KEY", "REBASE_PLATFORM_API_BASE", "REBASE_RUN_ID"):
        monkeypatch.delenv(name, raising=False)
    return Platform()


def _run(platform: Platform, chain: rb.ModelChain = CHAIN, **arguments: Any) -> PlatformRunReport:
    given: dict[str, Any] = {"days": 7, "api_key": "key", "api_base": BASE} | arguments
    return run_on_platform(chain, adapter=platform.adapter, **given)


def test_a_dry_run_reports_and_stores_nothing(platform):
    report = _run(platform)
    [series] = report.series
    step = series.steps[0]
    assert (series.record, series.series_type, series.rows) == (T1, "ws", 6)
    assert (step.step, step.validator, step.flagged, step.result_type, step.sent) == (
        "physical",
        "above_maximum",
        1,
        "ws.physical",
        6,
    )
    assert platform.stored == {} and platform.runs == []  # a dry run from a terminal is not recorded
    assert not report.failed
    assert (report.chain, report.mode) == ("clean-wind-speed", "dryrun")


def test_a_write_stores_each_steps_series_with_its_tags_and_records_the_run(platform):
    report = _run(platform, mode="write")
    stored = platform.stored[(T1, "ws.physical")]
    assert stored["tags"] == {
        "rebase.stage": "cleaned",
        "rebase.cleaning.quantity": "wind-speed",
        "rebase.cleaning.source": "ws",
        "rebase.cleaning.chain": "clean-wind-speed",
        "rebase.cleaning.step": "physical",
        "rebase.cleaning.validator": "above_maximum",
    }
    assert [point["value"] for point in stored["points"]] == [5.0, 6.1, None, 7.0, None, 8.2]
    assert [point.get("annotation") for point in stored["points"]][2] == "high: 95.4 is high"
    [run] = platform.runs
    start = run["start"]
    assert (start["chain_id"], start["mode"], start["trigger"], start["trigger_ref"]) == (
        "clean-wind-speed",
        "write",
        "manual",
        None,
    )
    assert start["chain"] == CHAIN.to_dict()
    assert run["finish"]["series"][0]["steps"][0]["output"] == "ws.physical"
    assert report.to_dict()["series"][0]["steps"][0]["flagged"] == 1


def test_a_second_write_goes_to_the_series_the_first_made(platform):
    _run(platform, mode="write")
    [series] = _run(platform, mode="write").series
    assert (series.steps[0].result_new, series.steps[0].error) == (False, None)
    assert list(platform.stored) == [(T1, "ws.physical")]


def test_the_window_is_the_days_before_now_or_start_to_end(platform):
    before = datetime.now(UTC)
    report = _run(platform)
    assert before <= report.end <= datetime.now(UTC)
    assert report.end - report.start == timedelta(days=7)
    start, end = NOW - timedelta(days=2), NOW
    report = _run(platform, days=None, start=start, end=end)
    assert (report.start, report.end) == (start, end)
    assert (platform.reads[-1]["start"], platform.reads[-1]["end"]) == (start.isoformat(), end.isoformat())


def test_inside_a_toolkit_run_a_dry_run_is_recorded_with_the_runs_id(platform, monkeypatch):
    monkeypatch.setenv("REBASE_RUN_ID", "run-123")
    _run(platform)
    assert [(r["start"]["trigger"], r["start"]["trigger_ref"], r["start"]["mode"]) for r in platform.runs] == [
        ("toolkit", "run-123", "dryrun")
    ]
    assert platform.runs[0]["finish"]["series"][0]["series"] == "ws"
    assert platform.stored == {}


def test_a_run_as_of_is_not_recorded_and_reads_the_source_as_it_was_known(platform, monkeypatch):
    monkeypatch.setenv("REBASE_RUN_ID", "run-123")
    as_of = NOW - timedelta(days=1)
    report = _run(platform, as_of=as_of)
    assert platform.runs == []
    assert platform.reads[0]["as_of"] == as_of.isoformat()
    assert report.series[0].steps[0].result_type is None


def test_the_key_and_the_address_come_from_the_environment(platform, monkeypatch):
    monkeypatch.setenv("REBASE_PLATFORM_API_KEY", "env-key")
    monkeypatch.setenv("REBASE_PLATFORM_API_BASE", BASE)
    run_on_platform(CHAIN, days=7, adapter=platform.adapter)
    assert platform.adapter.requests[0].headers["Authorization"] == "ApiKey env-key"


def test_without_an_address_it_is_the_hosted_platform(monkeypatch):
    seen: list[str] = []

    class Stop(Exception):
        pass

    def client(base_url: str, api_key: str, **more: Any) -> Any:
        seen.append(base_url)
        raise Stop

    monkeypatch.delenv("REBASE_PLATFORM_API_BASE", raising=False)
    monkeypatch.setattr("rebase.chain_platform.call.PlatformClient", client)
    with pytest.raises(Stop):
        run_on_platform(CHAIN, days=7, api_key="key")
    assert seen == ["https://api-v3.rebase.energy/platform/v3"]


def test_without_a_key_nothing_is_sent(platform):
    with pytest.raises(ValueError, match="set REBASE_PLATFORM_API_KEY to a platform API key of the workspace"):
        _run(platform, api_key=None)
    assert platform.adapter.requests == []


@pytest.mark.parametrize(
    ("arguments", "sentence"),
    [
        ({"days": None}, "give the window as days, or as start and end"),
        ({"start": NOW}, "give the window as days, or as start and end"),
        ({"days": None, "end": NOW}, "give the window as days, or as start and end"),
        ({"days": 0}, "days must be 1 or more"),
        ({"days": None, "start": NOW, "end": NOW}, "start must be before end"),
        ({"days": None, "start": datetime(2026, 12, 1), "end": NOW}, "start, end and as_of must carry a timezone"),
        ({"as_of": datetime(2026, 12, 1)}, "start, end and as_of must carry a timezone"),
        ({"mode": "report"}, "mode must be one of dryrun, write"),
        ({"mode": "write", "as_of": NOW}, "as_of cannot be combined with mode write"),
    ],
)
def test_what_is_refused_before_anything_is_sent(platform, arguments, sentence):
    with pytest.raises(ValueError, match=sentence):
        _run(platform, **arguments)
    assert platform.adapter.requests == []


def test_a_chain_without_a_name_of_its_own_is_refused(platform):
    unnamed = rb.ModelChain([AboveMaximum()], quantity="wind-speed")
    with pytest.raises(ValueError, match="give the chain a name of its own"):
        _run(platform, unnamed)
    assert platform.adapter.requests == []


def test_a_chain_without_a_quantity_is_refused(platform):
    without = rb.ModelChain([AboveMaximum()], name="clean-wind-speed")
    with pytest.raises(ValueError, match="give the chain a quantity"):
        _run(platform, without)
    assert platform.adapter.requests == []


def test_a_platform_without_the_quantities_route_says_so(platform):
    platform.quantities_status = 404
    with pytest.raises(PlatformError, match="the platform has no data cleaning for this workspace") as refused:
        _run(platform, mode="write")
    assert refused.value.status == 404
    assert platform.runs == []


def test_a_quantity_the_platform_does_not_have_is_refused(platform):
    platform.quantity_ids = ["wind-direction"]
    with pytest.raises(ValueError, match='the platform has no quantity "wind-speed" \\(it has wind-direction\\)'):
        _run(platform, mode="write")
    assert platform.runs == []


def test_a_series_that_failed_is_raised_for_only_when_asked(platform):
    platform.read_status = 500
    report = _run(platform)
    assert report.failed
    assert report.failures() == ["WTG01 ws: read failed: platform error 500: boom"]
    with pytest.raises(RuntimeError, match="series with failures: WTG01 ws: read failed: platform error 500: boom"):
        report.raise_for_failures()


def test_a_run_without_failures_raises_nothing_when_asked(platform):
    report = _run(platform)
    assert report.failures() == []
    report.raise_for_failures()


def test_a_run_that_cannot_be_recorded_still_runs(platform, capsys):
    platform.runs_status = 404
    report = _run(platform, mode="write")
    assert (T1, "ws.physical") in platform.stored and not report.failed
    assert "this run is not recorded: platform error 404: Not Found" in capsys.readouterr().err


def test_a_run_that_stops_is_failed_in_its_record_and_raised(platform, monkeypatch):
    def stops(*args: Any, **more: Any) -> Any:
        raise RuntimeError("no luck")

    monkeypatch.setattr("rebase.chain_platform.call.run_chain", stops)
    with pytest.raises(RuntimeError, match="no luck"):
        _run(platform, mode="write")
    assert platform.runs[0]["finish"] == {"error": "the job stopped: RuntimeError: no luck"}


def test_what_the_run_has_to_say_goes_where_it_is_told(platform):
    platform.runs_status = 404
    said: list[str] = []
    _run(platform, mode="write", say=said.append)
    assert said == ["this run is not recorded: platform error 404: Not Found"]


def test_the_report_reads_in_a_terminal(platform):
    assert str(_run(platform)).splitlines() == [
        "WTG01\tws\trows=6\tflagged=1",
        "\tphysical\tabove_maximum\tran\tflagged=1\t-> ws.physical (new)\tsent=6",
    ]
    assert str(_run(platform, mode="write")).splitlines()[1] == (
        "\tphysical\tabove_maximum\tran\tflagged=1\t-> ws.physical (new)\tsent=6\twritten=6\tunchanged=0"
    )
    platform.read_status = 500
    assert str(_run(platform)) == "WTG01\tws\trows=0\tflagged=0\terror: read failed: platform error 500: boom"


def test_a_report_without_series_says_what_was_looked_for(platform):
    direction = rb.ModelChain([AboveMaximum(name="a")], name="clean-direction", quantity=rb.Quantity("wind-direction"))
    assert str(_run(platform, direction)) == "No series tagged rebase.quantity=wind-direction found."


def test_the_report_as_data_is_plain_json(platform):
    import json

    data = _run(platform, mode="write").to_dict()
    assert json.loads(json.dumps(data)) == data
    assert (data["chain"], data["quantity"], data["mode"], data["failed"]) == (
        "clean-wind-speed",
        "wind-speed",
        "write",
        False,
    )
    assert data["end"] > data["start"]
    assert data["series"][0]["steps"][0] == {
        "step": "physical",
        "validator": "above_maximum",
        "status": "ran",
        "reason": None,
        "error": None,
        "flagged": 1,
        "output": "ws.physical",
        "output_new": True,
        "sent": 6,
        "written": 6,
        "unchanged": 0,
        "issues": [],
    }


def test_the_chains_own_method_passes_everything_on(monkeypatch):
    seen: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(chain_platform, "run_on_platform", lambda chain, **given: seen.append((chain, given)) or "r")
    assert CHAIN.run_on_platform(days=3, mode="write", api_key="k", api_base=BASE) == "r"
    assert seen == [
        (
            CHAIN,
            {"days": 3, "start": None, "end": None, "as_of": None, "mode": "write", "api_key": "k", "api_base": BASE},
        )
    ]


def test_without_what_the_extra_installs_it_says_what_to_install():
    code = (
        "import sys; sys.modules['pint'] = None\n"
        "try:\n"
        "    import rebase.chain_platform\n"
        "except ImportError as exc:\n"
        "    print(exc)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert 'pip install "rebase-toolkit[validation]"' in done.stdout


def test_a_key_with_a_line_break_around_it_is_used_without_it(platform):
    _run(platform, api_key="  key\n")
    assert {request.headers["Authorization"] for request in platform.adapter.requests} == {"ApiKey key"}


@pytest.mark.parametrize("key", ["SECRET\nKEY123", "SECRET KEY123", "SECRET\x00KEY123", "SECRETKEY123 é"])
def test_a_key_that_cannot_be_one_is_refused_without_being_repeated(platform, key):
    with pytest.raises(ValueError, match="REBASE_PLATFORM_API_KEY") as refused:
        _run(platform, api_key=key)
    assert "SECRET" not in str(refused.value) and "KEY123" not in str(refused.value)
    assert platform.adapter.requests == []


def test_a_key_from_the_environment_with_a_line_break_is_used_without_it(platform, monkeypatch):
    monkeypatch.setenv("REBASE_PLATFORM_API_KEY", "key\n")
    _run(platform, api_key=None)
    assert platform.adapter.requests[0].headers["Authorization"] == "ApiKey key"
