"""PlatformClient against a fake platform: response shapes mirror the API on main
(RecordPage, CatalogOut, BatchReadOut)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import polars as pl
import pytest
import requests

import rebase as rb
from rebase.chain_platform import client as platform
from rebase.chain_platform.client import (
    POINTS_SCHEMA,
    SERIES_SCHEMA,
    PartialWriteError,
    PlatformClient,
    PlatformError,
    WriteOutcome,
)
from tests.chain_platform_fakes import FakePlatform, Request, body, path, reply

BASE = "https://api.test/platform/v3"
RECORD = "6b1f6c3e-0000-4000-8000-000000000001"


def _client(handler: Callable[[Request], requests.Response]) -> PlatformClient:
    return PlatformClient(BASE, "rbk_test", adapter=FakePlatform(handler))


def _record(i: int) -> dict:
    return {
        "id": f"6b1f6c3e-0000-4000-8000-{i:012d}",
        "object": "wind-turbines",
        "name": f"WTG{i:02d}",
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-11-01T00:00:00Z",
        "parent_id": None,
        "parent_name": None,
        "stats": {},
        "values": {"capacity_kw": 3000, "hub_height_m": 105},
        "can": None,
    }


def _read_item(**overrides) -> dict:
    item = {
        "index": 0,
        "record": RECORD,
        "collection": None,
        "type": "ws",
        "name": None,
        "error": None,
        "series_first": None,
        "series_last": None,
        "times": [],
        "knowledge_times": None,
        "values": {},
        "change_times": None,
        "names": None,
        "changed_by": None,
        "annotations": None,
    }
    item.update(overrides)
    return item


WINDOW = {"start": datetime(2026, 11, 1, tzinfo=UTC), "end": datetime(2026, 11, 2, tzinfo=UTC)}


def test_sends_api_key_header():
    seen: list[str] = []

    def handler(request: Request) -> requests.Response:
        seen.append(request.headers["Authorization"])
        return reply(200, json={"items": [], "next_cursor": None})

    with _client(handler) as client:
        client.list_records("wind-turbines")
    assert seen == ["ApiKey rbk_test"]


def test_list_records_follows_cursor():
    requests: list[Request] = []

    def handler(request: Request) -> requests.Response:
        requests.append(request)
        if "cursor" not in request.url.params:
            return reply(200, json={"items": [_record(i) for i in range(200)], "next_cursor": "c1"})
        return reply(200, json={"items": [_record(i) for i in range(200, 205)], "next_cursor": None})

    with _client(handler) as client:
        records = client.list_records("wind-turbines")
    assert len(records) == 205
    assert records[204]["name"] == "WTG204"
    assert requests[0].url.path == "/platform/v3/objects/wind-turbines"
    assert requests[1].url.params["cursor"] == "c1"
    assert all(r.url.params["limit"] == "200" for r in requests)


def test_catalog_sends_tags_and_chunks():
    bodies: list[dict] = []

    def handler(request: Request) -> requests.Response:
        body = json.loads(request.content)
        bodies.append(body)
        items = [{"record": r, "object": "wind-turbines", "series": []} for r in body["records"]]
        return reply(200, json={"items": items})

    ids = [f"6b1f6c3e-0000-4000-8000-{i:012d}" for i in range(1500)]
    with _client(handler) as client:
        items = client.catalog(ids, tags={"rebase.quantity": "wind-speed"})
    assert [len(b["records"]) for b in bodies] == [1000, 500]
    assert all(b["tags"] == {"rebase.quantity": "wind-speed"} for b in bodies)
    assert [i["record"] for i in items] == ids


def test_catalog_without_tags_sends_no_tag_filter():
    bodies: list[dict] = []

    def handler(request: Request) -> requests.Response:
        bodies.append(json.loads(request.content))
        return reply(200, json={"items": []})

    _client(handler).catalog([RECORD])
    assert bodies == [{"records": [RECORD]}]


def test_read_series_builds_utc_frame():
    bodies: list[dict] = []

    def handler(request: Request) -> requests.Response:
        bodies.append(json.loads(request.content))
        item = _read_item(
            times=["2026-11-01T00:00:00Z", "2026-11-01T01:10:00+01:00"],
            values={"value": [5.0, None]},
        )
        return reply(200, json={"items": [item]})

    with _client(handler) as client:
        frame = client.read_series(RECORD, "ws", **WINDOW)
    assert dict(frame.schema) == SERIES_SCHEMA
    assert frame["valid_time"].to_list() == [
        datetime(2026, 11, 1, 0, 0, tzinfo=UTC),
        datetime(2026, 11, 1, 0, 10, tzinfo=UTC),
    ]
    assert frame["value"].to_list() == [5.0, None]
    body = bodies[0]
    assert body["series"] == [{"record": RECORD, "type": "ws"}]
    assert (body["format"], body["version"], body["on_missing"]) == ("columns", "latest", "error")
    assert body["start"] == "2026-11-01T00:00:00+00:00" and body["end"] == "2026-11-02T00:00:00+00:00"
    assert "as_of" not in body


def test_read_series_sends_as_of():
    bodies: list[dict] = []

    def handler(request: Request) -> requests.Response:
        bodies.append(json.loads(request.content))
        return reply(200, json={"items": [_read_item()]})

    with _client(handler) as client:
        client.read_series(RECORD, "ws", **WINDOW, as_of=datetime(2026, 11, 3, 12, tzinfo=UTC))
    assert bodies[0]["as_of"] == "2026-11-03T12:00:00+00:00"


def test_read_series_empty():
    with _client(lambda request: reply(200, json={"items": [_read_item()]})) as client:
        frame = client.read_series(RECORD, "ws", **WINDOW)
    assert frame.height == 0
    assert dict(frame.schema) == SERIES_SCHEMA


def test_http_error_raises():
    with (
        _client(lambda request: reply(403, json={"detail": "forbidden"})) as client,
        pytest.raises(PlatformError) as caught,
    ):
        client.list_records("wind-turbines")
    assert caught.value.status == 403
    assert caught.value.detail == "forbidden"


def test_item_error_raises():
    item = _read_item(error={"status": 404, "detail": "no such series"})
    with (
        _client(lambda request: reply(200, json={"items": [item]})) as client,
        pytest.raises(PlatformError) as caught,
    ):
        client.read_series(RECORD, "ws", **WINDOW)
    assert caught.value.status == 404
    assert caught.value.detail == "no such series"


# ---- write_series ---------------------------------------------------------

KT = datetime(2026, 12, 8, 12, tzinfo=UTC)
FLAGGED = "out-of-bounds: 80.0 above max 70.0 m/s"
Seen = list[tuple[str, dict[str, str], dict]]


def _points(values: list[float | None], annotations: list[str | None] | None = None) -> pl.DataFrame:
    times = [datetime(2026, 11, 1, tzinfo=UTC) + i * timedelta(minutes=10) for i in range(len(values))]
    return pl.DataFrame(
        {"valid_time": times, "value": values, "annotation": annotations or [None] * len(values)},
        schema=POINTS_SCHEMA,
    )


def _write_answer(
    written: int = 0, skipped: int = 0, knowledge_time: datetime | None = None, issues: tuple[dict, ...] = ()
) -> dict:
    return {
        "items": [],
        "points_written": written,
        "points_skipped": skipped,
        "knowledge_time": knowledge_time.isoformat() if knowledge_time else None,
        "issues": list(issues),
    }


def _issue(code: str, level: str, message: str) -> dict:
    return {
        "code": code,
        "level": level,
        "message": message,
        "index": 0,
        "type": "ws.bounds",
        "count": 2,
        "examples": [],
    }


def _writer(answers: list[requests.Response]) -> tuple[PlatformClient, Seen]:
    """A client whose requests are answered in turn, and what it sent."""
    seen: Seen = []
    replies = iter(answers)

    def handler(request: Request) -> requests.Response:
        seen.append((request.url.path, dict(request.url.params), json.loads(request.content)))
        return next(replies)

    return _client(handler), seen


def _write(client: PlatformClient, points: pl.DataFrame, **kwargs) -> WriteOutcome:
    return client.write_series(
        RECORD, "ws.bounds", unit="m/s", points=points, tags={"rebase.stage": "cleaned"}, **kwargs
    )


def test_write_series_sends_one_strict_entry():
    client, seen = _writer([reply(201, json=_write_answer(written=2, knowledge_time=KT))])
    outcome = _write(client, _points([5.0, None], [None, FLAGGED]))
    assert seen == [
        (
            "/platform/v3/timeseries/write",
            {"strict": "true"},
            {
                "series": [
                    {
                        "record": RECORD,
                        "type": "ws.bounds",
                        "shape": "singleindex",
                        "unit": "m/s",
                        "tags": {"rebase.stage": "cleaned"},
                        "points": [
                            {"valid_time": "2026-11-01T00:00:00+00:00", "value": 5.0},
                            {"valid_time": "2026-11-01T00:10:00+00:00", "value": None, "annotation": FLAGGED},
                        ],
                    }
                ]
            },
        )
    ]
    assert outcome == WriteOutcome(sent=2, written=2, skipped=0, issues=(), knowledge_time=KT)


def test_write_series_check_only_adds_the_parameter():
    client, seen = _writer([reply(200, json=_write_answer())])
    outcome = _write(client, _points([5.0, 6.0]), check_only=True)
    assert seen[0][1] == {"strict": "true", "check_only": "true"}
    assert outcome == WriteOutcome(sent=2)


def test_write_series_chunks_and_passes_knowledge_time_on(monkeypatch):
    monkeypatch.setattr(platform, "WRITE_CHUNK", 2)
    client, seen = _writer(
        [
            reply(201, json=_write_answer(written=2, knowledge_time=KT)),
            reply(201, json=_write_answer(written=1, skipped=1, knowledge_time=KT)),
            reply(201, json=_write_answer(written=1, knowledge_time=KT)),
        ]
    )
    outcome = _write(client, _points([1.0, 2.0, 3.0, 4.0, 5.0]))
    assert [len(body["series"][0]["points"]) for _, _, body in seen] == [2, 2, 1]
    assert ["knowledge_time" in body["series"][0] for _, _, body in seen] == [False, True, True]
    assert seen[1][2]["series"][0]["knowledge_time"] == KT.isoformat()
    assert outcome == WriteOutcome(sent=5, written=4, skipped=1, issues=(), knowledge_time=KT)


def _sizer(answer: dict) -> tuple[PlatformClient, list[tuple[int, dict]]]:
    """A client whose write requests are all answered with ``answer``, and each request's
    body size and body."""
    seen: list[tuple[int, dict]] = []

    def handler(request: Request) -> requests.Response:
        seen.append((len(request.content), json.loads(request.content)))
        return reply(201, json=answer)

    return _client(handler), seen


def test_the_write_byte_limit_is_eight_megabytes():
    assert platform.WRITE_BYTES == 8 * 1024 * 1024


def test_write_series_cuts_requests_by_their_size_in_bytes(monkeypatch):
    monkeypatch.setattr(platform, "WRITE_BYTES", 2000)
    values: list[float | None] = [float(i) for i in range(40)]
    annotations: list[str | None] = [f"out-of-bounds: {'é' * 150} {i}" for i in range(40)]  # é is two bytes in UTF-8
    client, seen = _sizer(_write_answer(written=1, knowledge_time=KT))
    outcome = _write(client, _points(values, annotations))
    assert len(seen) > 2
    assert all(size <= 2000 for size, _ in seen)
    sent = [point for _, body in seen for point in body["series"][0]["points"]]
    assert [point["value"] for point in sent] == values
    assert [point["annotation"] for point in sent] == annotations
    assert all("knowledge_time" in body["series"][0] for _, body in seen[1:])
    assert outcome.sent == 40


def test_write_series_sends_a_point_larger_than_the_limit_alone(monkeypatch):
    monkeypatch.setattr(platform, "WRITE_BYTES", 600)
    annotations = [None, "x" * 1000, None]
    client, seen = _sizer(_write_answer(written=1, knowledge_time=KT))
    _write(client, _points([1.0, 2.0, 3.0], annotations))
    assert [[point["value"] for point in body["series"][0]["points"]] for _, body in seen] == [[1.0], [2.0], [3.0]]


def test_write_series_keeps_the_point_count_cut_under_the_byte_limit(monkeypatch):
    monkeypatch.setattr(platform, "WRITE_CHUNK", 3)
    client, seen = _sizer(_write_answer(written=1, knowledge_time=KT))
    _write(client, _points([1.0] * 7))
    assert [len(body["series"][0]["points"]) for _, body in seen] == [3, 3, 1]


def test_write_series_check_of_several_chunks_passes_no_knowledge_time(monkeypatch):
    monkeypatch.setattr(platform, "WRITE_CHUNK", 2)
    client, seen = _writer([reply(200, json=_write_answer()), reply(200, json=_write_answer())])
    outcome = _write(client, _points([1.0, 2.0, 3.0]), check_only=True)
    assert len(seen) == 2
    assert all("knowledge_time" not in body["series"][0] for _, _, body in seen)
    assert outcome == WriteOutcome(sent=3)


def test_write_series_empty_sends_nothing():
    client, seen = _writer([])
    assert _write(client, _points([])) == WriteOutcome()
    assert seen == []


def test_write_series_returns_the_platforms_issues():
    answer = _write_answer(
        written=2, knowledge_time=KT, issues=(_issue("duplicate_points", "warning", "2 identical points"),)
    )
    client, _ = _writer([reply(201, json=answer)])
    assert _write(client, _points([1.0, 1.0])).issues == ("warning duplicate_points: 2 identical points",)


def test_write_series_refusal_raises_with_the_issues():
    refusal = {
        "detail": "1 errors in the data; nothing was written",
        "issues": [_issue("conflicting_duplicates", "error", "2 values for one time")],
    }
    client, _ = _writer([reply(422, json=refusal)])
    with pytest.raises(PlatformError) as caught:
        _write(client, _points([1.0, 2.0]))
    assert caught.value.status == 422
    assert "nothing was written" in str(caught.value)
    assert "error conflicting_duplicates: 2 values for one time" in str(caught.value)


def test_write_series_error_on_a_later_chunk_says_what_was_stored(monkeypatch):
    monkeypatch.setattr(platform, "WRITE_CHUNK", 2)
    client, seen = _writer(
        [
            reply(201, json=_write_answer(written=2, knowledge_time=KT)),
            reply(201, json=_write_answer(written=1, skipped=1, knowledge_time=KT)),
            reply(503, json={"detail": "unavailable"}),
        ]
    )
    with pytest.raises(PartialWriteError) as caught:
        _write(client, _points([1.0, 2.0, 3.0, 4.0, 5.0]))
    assert len(seen) == 3
    assert isinstance(caught.value, PlatformError)
    assert caught.value.status == 503
    assert str(caught.value) == "platform error 503: unavailable"
    assert caught.value.stored == WriteOutcome(sent=4, written=3, skipped=1, knowledge_time=KT)
    assert caught.value.total == 5


def test_write_series_timeout_on_a_later_chunk_says_what_was_stored(monkeypatch):
    monkeypatch.setattr(platform, "WRITE_CHUNK", 2)
    answers = iter([reply(201, json=_write_answer(written=2, knowledge_time=KT))])

    def handler(request: Request) -> requests.Response:
        found = next(answers, None)
        if found is None:
            raise requests.ReadTimeout("timed out")
        return found

    with pytest.raises(PartialWriteError) as caught:
        _write(_client(handler), _points([1.0, 2.0, 3.0]))
    assert str(caught.value) == "timed out"
    assert isinstance(caught.value.cause, requests.ReadTimeout)
    assert (caught.value.stored.written, caught.value.stored.skipped, caught.value.total) == (2, 0, 3)
    assert caught.value.refused is False  # no answer: the request that timed out may have been stored


def test_write_series_answer_that_cannot_be_read_on_a_later_chunk_still_says_what_was_stored(monkeypatch):
    monkeypatch.setattr(platform, "WRITE_CHUNK", 2)
    client, _ = _writer([reply(201, json=_write_answer(written=2, knowledge_time=KT)), reply(201, text="not json")])
    with pytest.raises(PartialWriteError) as caught:
        _write(client, _points([1.0, 2.0, 3.0]))
    assert str(caught.value).startswith("JSONDecodeError: ")
    assert (caught.value.stored.written, caught.value.total, caught.value.refused) == (2, 3, False)


def test_write_series_error_on_the_first_chunk_is_raised_as_it_came(monkeypatch):
    monkeypatch.setattr(platform, "WRITE_CHUNK", 2)
    client, _ = _writer([reply(503, json={"detail": "unavailable"})])
    with pytest.raises(PlatformError) as caught:
        _write(client, _points([1.0, 2.0, 3.0]))
    assert not isinstance(caught.value, PartialWriteError)


def test_write_series_check_that_fails_on_a_later_chunk_is_raised_as_it_came(monkeypatch):
    # A check stores nothing, so there is nothing to say was stored.
    monkeypatch.setattr(platform, "WRITE_CHUNK", 2)
    client, _ = _writer([reply(200, json=_write_answer()), reply(503, json={"detail": "x"})])
    with pytest.raises(PlatformError) as caught:
        _write(client, _points([1.0, 2.0, 3.0]), check_only=True)
    assert not isinstance(caught.value, PartialWriteError)


def test_write_series_check_answer_keeps_the_error_level_issues_apart():
    # A check is answered 200 also when a write of the same points would be refused.
    answer = _write_answer(
        issues=(
            _issue("conflicting_duplicates", "error", "2 values for one time"),
            _issue("duplicate_points", "warning", "2 identical points"),
        )
    )
    client, _ = _writer([reply(200, json=answer)])
    outcome = _write(client, _points([1.0, 2.0]), check_only=True)
    assert outcome.errors == ("error conflicting_duplicates: 2 values for one time",)
    assert outcome.issues == (
        "error conflicting_duplicates: 2 values for one time",
        "warning duplicate_points: 2 identical points",
    )


RUN_ID = "0b6c4d1e-0000-4000-8000-0000000000aa"


def test_start_run_posts_the_run_with_iso_times_and_returns_its_id():
    seen: list[Request] = []

    def handler(request: Request) -> requests.Response:
        seen.append(request)
        return reply(201, json={"id": RUN_ID, "status": "running"})

    chain = {"id": "mine", "title": "Mine", "description": "", "quantity": "wind-speed", "steps": []}
    with _client(handler) as client:
        run_id = client.start_run(
            chain_id="mine",
            chain=chain,
            mode="write",
            trigger="toolkit",
            trigger_ref=None,
            window_start=datetime(2026, 12, 1, tzinfo=UTC),
            window_end=datetime(2026, 12, 8, tzinfo=UTC),
        )
    assert run_id == RUN_ID
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/platform/v3/cleaning/runs"
    assert json.loads(seen[0].content) == {
        "chain_id": "mine",
        "chain": chain,
        "mode": "write",
        "trigger": "toolkit",
        "trigger_ref": None,
        "window_start": "2026-12-01T00:00:00+00:00",
        "window_end": "2026-12-08T00:00:00+00:00",
    }


def _finisher() -> tuple[PlatformClient, list[Request]]:
    seen: list[Request] = []

    def handler(request: Request) -> requests.Response:
        seen.append(request)
        return reply(200, json={"id": RUN_ID, "status": "succeeded"})

    return _client(handler), seen


def test_finish_run_puts_only_the_field_given():
    client, seen = _finisher()
    with client:
        client.finish_run(RUN_ID, series=[])
        client.finish_run(RUN_ID, error="the job stopped")
    assert [request.method for request in seen] == ["PUT", "PUT"]
    assert {request.url.path for request in seen} == {f"/platform/v3/cleaning/runs/{RUN_ID}"}
    assert json.loads(seen[0].content) == {"series": []}
    assert json.loads(seen[1].content) == {"error": "the job stopped"}


def test_a_404_on_the_run_routes_raises_with_its_status():
    with _client(lambda request: reply(404, json={"detail": "Not Found"})) as client:
        with pytest.raises(PlatformError) as started:
            client.start_run(
                chain_id="mine",
                chain=None,
                mode="dryrun",
                trigger="manual",
                trigger_ref=None,
                window_start=datetime(2026, 12, 1, tzinfo=UTC),
                window_end=datetime(2026, 12, 8, tzinfo=UTC),
            )
        with pytest.raises(PlatformError) as finished:
            client.finish_run(RUN_ID, error="x")
    assert started.value.status == 404
    assert finished.value.status == 404


def test_the_run_calls_wait_ten_seconds_and_the_others_the_clients_timeout():
    seen: list[Request] = []

    def handler(request: Request) -> requests.Response:
        seen.append(request)
        if request.url.path.endswith("/cleaning/runs"):
            return reply(201, json={"id": RUN_ID})
        return reply(200, json={"items": [], "next_cursor": None})

    with _client(handler) as client:
        client.start_run(
            chain_id="mine",
            chain=None,
            mode="dryrun",
            trigger="manual",
            trigger_ref=None,
            window_start=datetime(2026, 12, 1, tzinfo=UTC),
            window_end=datetime(2026, 12, 8, tzinfo=UTC),
        )
        client.finish_run(RUN_ID, series=[])
        client.list_records("wind-turbines")
    assert platform.RUN_TIMEOUT == 10.0
    # One number is the wait for connecting and for the answer, each on its own.
    assert [request.timeout for request in seen] == [10.0, 10.0, 60.0]


START, END = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)


def test_the_quantities_come_by_id_with_their_limits_and_asset_types():
    items = [
        {
            "id": "wind-speed",
            "title": "Wind speed",
            "unit": "m/s",
            "kind": "measurement",
            "bounds": {"min": 0, "max": 70},
            "asset_types": ["wind-turbines"],
            "spellings": ["ws"],
        },
        {
            "id": "operating-state",
            "title": "Operating state",
            "unit": "dimensionless",
            "kind": "state-code",
            "bounds": None,
            "asset_types": ["wind-turbines"],
        },
    ]
    seen = FakePlatform(lambda request: reply(200, json={"items": items}))
    with PlatformClient(BASE, "key", adapter=seen) as client:
        found = client.quantities()
    assert (seen.requests[0].method, path(seen.requests[0])) == ("GET", "/platform/v3/cleaning/quantities")
    assert seen.requests[0].headers["Authorization"] == "ApiKey key"
    speed = found["wind-speed"]
    assert (speed.unit, speed.minimum, speed.maximum, speed.asset_types) == ("m/s", 0.0, 70.0, ("wind-turbines",))
    assert found["operating-state"].as_quantity() == rb.Quantity(
        "operating-state", "dimensionless", title="Operating state"
    )


def test_a_start_sends_neither_an_owner_nor_a_library_version():
    seen = FakePlatform(lambda request: reply(201, json={"id": "run-1"}))
    with PlatformClient(BASE, "key", adapter=seen) as client:
        run_id = client.start_run(
            chain_id="c",
            chain={"id": "c"},
            mode="dryrun",
            trigger="manual",
            trigger_ref=None,
            window_start=START,
            window_end=END,
        )
    assert run_id == "run-1"
    assert set(body(seen.requests[0])) == {
        "chain_id",
        "chain",
        "mode",
        "trigger",
        "trigger_ref",
        "window_start",
        "window_end",
    }


def test_a_netrc_entry_for_the_host_does_not_take_the_keys_place(tmp_path, monkeypatch):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine api.test login someone password secret\n")
    monkeypatch.setenv("NETRC", str(netrc))
    seen = FakePlatform(lambda request: reply(200, json={"items": [], "next_cursor": None}))
    with PlatformClient(BASE, "key", adapter=seen) as client:
        client.list_records("wind-turbines")
    assert seen.requests[0].headers["Authorization"] == "ApiKey key"


def test_a_value_that_is_not_finite_is_refused_and_not_sent():
    seen = FakePlatform(lambda request: reply(200, json={}))
    with PlatformClient(BASE, "key", adapter=seen) as client, pytest.raises(ValueError):
        client.finish_run("run-1", series=[{"rows": float("nan")}])
    assert seen.requests == []


def test_a_redirect_is_not_followed_and_says_where_it_led():
    """Following one would send the request again without its query, and that is where a
    dry run says that nothing may be stored."""

    def moved(request: Request) -> requests.Response:
        answer = reply(308)
        answer.headers["Location"] = "https://elsewhere.test/platform/v3/timeseries/write"
        return answer

    seen = FakePlatform(moved)
    points = pl.DataFrame(
        {"valid_time": [datetime(2026, 12, 1, tzinfo=UTC)], "value": [1.0], "annotation": [None]},
        schema=POINTS_SCHEMA,
    )
    with PlatformClient(BASE, "key", adapter=seen) as client, pytest.raises(PlatformError) as refused:
        client.write_series(RECORD, "ws.physical", unit="m/s", points=points, tags={}, check_only=True)
    assert len(seen.requests) == 1
    assert refused.value.status == 308
    assert "redirects to https://elsewhere.test/platform/v3/timeseries/write" in str(refused.value)
    assert "not followed" in str(refused.value)
