"""A thin client for the parts of the Rebase platform API a chain's run uses: the standard
quantities, the reads and writes of series, and the history of cleaning runs.

One client talks to one workspace: platform API keys are bound to a workspace.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

import polars as pl
import requests
from requests.adapters import BaseAdapter
from requests.auth import AuthBase

from rebase.validation import Quantity

# What a network failure is raised as: no answer came, so the request may have been done all the same.
NETWORK_ERRORS: tuple[type[Exception], ...] = (requests.RequestException,)

# What read_series returns: one row per point.
SERIES_SCHEMA: dict[str, pl.DataType] = {"valid_time": pl.Datetime("us", "UTC"), "value": pl.Float64()}

PAGE_SIZE = 200  # the API's maximum page size
CATALOG_CHUNK = 1000  # record ids per catalog request
WRITE_CHUNK = 100_000  # points per write request; the platform takes 1M values and 32 MB
# Bytes of JSON body per write request, well under the platform's 32 MB: a point's annotation
# can be long, so a request of WRITE_CHUNK points could pass that.
WRITE_BYTES = 8 * 1024 * 1024
# Seconds each phase of a request that records a run may take (connecting, and waiting for
# the answer, each on its own). Recording must never stretch a run much: a run route
# that hangs would otherwise hold the run for the client's whole timeout. A platform that does not
# answer costs about this much a call; a slow upload of a large report can take longer.
RUN_TIMEOUT = 10.0

# What write_series takes: one row per point, the annotation null when there is none.
POINTS_SCHEMA: dict[str, pl.DataType] = {
    "valid_time": pl.Datetime("us", "UTC"),
    "value": pl.Float64(),
    "annotation": pl.String(),
}


class PlatformError(Exception):
    """The platform answered with an error, for the whole request or for one series."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"platform error {status}: {detail}")
        self.status = status
        self.detail = detail


@dataclass(frozen=True)
class WriteOutcome:
    """What a write did, summed over its requests."""

    sent: int = 0
    written: int = 0
    # Points the platform dropped because it already held them, written by the same key.
    skipped: int = 0
    # What the platform's checks found: "<level> <code>: <message>", one per issue.
    issues: tuple[str, ...] = ()
    # Those of them at error level. A write with one is refused and raises, so these are
    # only ever set by a check, which the platform answers also when it would refuse the write.
    errors: tuple[str, ...] = ()
    # The stamp the points were stored with; None for a check, which stores nothing.
    knowledge_time: datetime | None = None


class PartialWriteError(PlatformError):
    """A write sent in several requests failed on a later one, after the earlier ones were
    stored. ``cause`` is what that request failed with, and the message is its message
    (with the error's type in front when it is neither the platform's refusal nor a network
    error). ``stored`` is what the answered requests did, and ``total`` the number of points
    the write was given. ``status`` is the platform's, or 0 when it did not refuse the request:
    then the request that failed may have been stored all the same (``refused`` is False), and
    ``stored`` is the least that was."""

    def __init__(self, cause: Exception, *, stored: WriteOutcome, total: int) -> None:
        platform = cause if isinstance(cause, PlatformError) else None
        message = (
            str(cause) if isinstance(cause, (PlatformError, *NETWORK_ERRORS)) else f"{type(cause).__name__}: {cause}"
        )
        super().__init__(platform.status if platform else 0, platform.detail if platform else message)
        self.args = (message,)
        self.refused = platform is not None
        self.cause = cause
        self.stored = stored
        self.total = total


def _issue_lines(issues: Any, level: str | None = None) -> tuple[str, ...]:
    """The platform's issues as lines; with ``level``, only those at that level."""
    if not isinstance(issues, list):
        return ()
    return tuple(
        f"{i.get('level')} {i.get('code')}: {i.get('message')}"
        for i in issues
        if isinstance(i, dict) and (level is None or i.get("level") == level)
    )


def _encoded(value: Any) -> bytes:
    """``value`` as the JSON body of a request. A value that is not finite is refused, not sent."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _json_size(value: Any) -> int:
    """The bytes of ``value`` as the client sends it in a JSON body."""
    return len(_encoded(value))


@dataclass(frozen=True)
class PlatformQuantity:
    """A standard quantity as the platform has it: its unit, the limits it cannot physically be
    outside, and the kinds of asset it is measured on. A first version, open to change."""

    id: str
    unit: str
    minimum: float | None = None
    maximum: float | None = None
    title: str = ""
    asset_types: tuple[str, ...] = ()

    def as_quantity(self) -> Quantity:
        """What a validator is told the series measures."""
        return Quantity(self.id, self.unit, self.minimum, self.maximum, self.title)


class _ApiKey(AuthBase):
    """Sends the platform key on every request. Set as the session's auth, it also keeps
    ``requests`` from putting a ``.netrc`` entry for the host in its place."""

    def __init__(self, api_key: str) -> None:
        self._header = f"ApiKey {api_key}"

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = self._header
        return r


def _request_end(sizes: Sequence[int], start: int, envelope: int) -> int:
    """Where the request that starts at point ``start`` ends: at most ``WRITE_CHUNK`` points
    and ``WRITE_BYTES`` bytes, ``envelope`` being the body's size without points and
    ``sizes`` each point's. It always takes at least one point."""
    size, end = envelope, start
    while end < len(sizes) and end - start < WRITE_CHUNK:
        more = sizes[end] + (end > start)  # the comma before every point but the first
        if end > start and size + more > WRITE_BYTES:
            break
        size, end = size + more, end + 1
    return end


class PlatformClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 60.0,
        adapter: BaseAdapter | None = None,
    ) -> None:
        """``adapter`` takes the place of the network for this client's requests: tests use it."""
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._http = requests.Session()
        self._http.auth = _ApiKey(api_key)
        if adapter is not None:
            self._http.mount(self._base, adapter)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def quantities(self) -> dict[str, PlatformQuantity]:
        """The platform's standard quantities, by id. Fields of the answer this client does
        not know are ignored. Any error is raised: a platform without the route, or with data
        cleaning off for the workspace, answers 404."""
        found: dict[str, PlatformQuantity] = {}
        for item in self._send("GET", "/cleaning/quantities")["items"]:
            bounds = item.get("bounds") or {}
            low, high = bounds.get("min"), bounds.get("max")
            found[item["id"]] = PlatformQuantity(
                id=item["id"],
                unit=item.get("unit") or "",
                minimum=None if low is None else float(low),
                maximum=None if high is None else float(high),
                title=item.get("title") or "",
                asset_types=tuple(item.get("asset_types") or ()),
            )
        return found

    def list_records(self, object_type: str) -> list[dict[str, Any]]:
        """Every record of an object type in the workspace (``id``, ``name``, ``values``, …)."""
        records: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": PAGE_SIZE}
            if cursor is not None:
                params["cursor"] = cursor
            page = self._send("GET", f"/objects/{object_type}", params=params)
            records.extend(page["items"])
            cursor = page.get("next_cursor")
            if not cursor:
                return records

    def catalog(self, records: Sequence[str], *, tags: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        """The series on these records, one item per record, each series with its tags.
        With ``tags``, only the series that carry all of them."""
        items: list[dict[str, Any]] = []
        for i in range(0, len(records), CATALOG_CHUNK):
            body: dict[str, Any] = {"records": list(records[i : i + CATALOG_CHUNK])}
            if tags:
                body["tags"] = dict(tags)
            items.extend(self._send("POST", "/timeseries/catalog", json=body)["items"])
        return items

    def read_series(
        self,
        record: str,
        series_type: str,
        *,
        start: datetime,
        end: datetime,
        as_of: datetime | None = None,
    ) -> pl.DataFrame:
        """One classic single-column series as ``valid_time`` (UTC) and ``value``.

        ``as_of`` reads the values as they were known at that instant.
        """
        body: dict[str, Any] = {
            "series": [{"record": record, "type": series_type}],
            "start": start.isoformat(),
            "end": end.isoformat(),
            "version": "latest",
            "format": "columns",
            "on_missing": "error",
        }
        if as_of is not None:
            body["as_of"] = as_of.isoformat()
        item = self._send("POST", "/timeseries/read", json=body)["items"][0]
        if item.get("error"):
            raise PlatformError(item["error"]["status"], item["error"]["detail"])
        times = [datetime.fromisoformat(t) for t in item.get("times") or []]
        values = (item.get("values") or {}).get("value", [])
        return pl.DataFrame({"valid_time": times, "value": values}, schema=SERIES_SCHEMA)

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
        """Write one classic single-column series: ``points`` has ``valid_time``, ``value``
        (null records a gap) and ``annotation`` (null for none), as in ``POINTS_SCHEMA``.

        Every request is sent with ``strict=true``, so the platform refuses data its checks
        call an error (two values for one time, a value that is not finite), and the
        refusal is raised as a ``PlatformError`` carrying the issues. ``tags`` are merged
        into the series' tags.

        ``check_only`` asks the platform what the write would run into and stores nothing.
        The platform answers a check before it compares with what is stored, so a check
        cannot say how many points would be written: ``written`` and ``skipped`` are 0.
        It also answers a check that a write would be refused for; the outcome's ``errors``
        then say why.

        A long series goes in several requests, each of at most ``WRITE_CHUNK`` points and
        ``WRITE_BYTES`` bytes of JSON body (a point larger than that alone goes in a request
        of its own). The first
        answer's ``knowledge_time`` is passed on the rest, so the whole write is one
        revision. A failure on a later request leaves the earlier ones stored, and is raised
        as a ``PartialWriteError`` that says what they stored (a check stores nothing, so
        its failures are raised as they came); sending the same points again stores only
        what is missing.
        """
        if points.is_empty():
            return WriteOutcome()
        params = {"strict": "true"}
        if check_only:
            params["check_only"] = "true"
        rows = [
            {"valid_time": time.isoformat(), "value": value}
            | ({} if annotation is None else {"annotation": annotation})
            for time, value, annotation in points.select("valid_time", "value", "annotation").iter_rows()
        ]
        written = skipped = 0
        issues: tuple[str, ...] = ()
        errors: tuple[str, ...] = ()
        knowledge_time: datetime | None = None
        sizes = [_json_size(row) for row in rows]
        i = 0
        while i < len(rows):
            entry: dict[str, Any] = {
                "record": record,
                "type": series_type,
                "shape": "singleindex",
                "unit": unit,
                "tags": dict(tags),
                "points": [],
            }
            if knowledge_time is not None:
                entry["knowledge_time"] = knowledge_time.isoformat()
            end = _request_end(sizes, i, _json_size({"series": [entry]}))
            entry["points"] = rows[i:end]
            try:
                answer = self._send("POST", "/timeseries/write", params=params, json={"series": [entry]})
            except Exception as exc:  # whatever it is, the requests before it were stored
                if i == 0 or check_only:  # nothing was stored before it
                    raise
                stored = WriteOutcome(
                    sent=i, written=written, skipped=skipped, issues=issues, knowledge_time=knowledge_time
                )
                raise PartialWriteError(exc, stored=stored, total=len(rows)) from exc
            written += answer.get("points_written", 0)
            skipped += answer.get("points_skipped", 0)
            issues += _issue_lines(answer.get("issues"))
            errors += _issue_lines(answer.get("issues"), level="error")
            if knowledge_time is None and answer.get("knowledge_time"):
                knowledge_time = datetime.fromisoformat(answer["knowledge_time"])
            i = end
        return WriteOutcome(
            sent=len(rows),
            written=written,
            skipped=skipped,
            issues=issues,
            errors=errors,
            knowledge_time=knowledge_time,
        )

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
    ) -> str:
        """Start a run in the workspace's history of cleaning runs, and return its id.

        A first version, open to change. ``chain`` is the chain as plain data, or None for
        a run recorded without its chain. Each phase of the request (connect, wait for the
        answer) waits at most ``RUN_TIMEOUT`` seconds, not the client's timeout. Any error is
        raised: a platform without these routes, or with data cleaning off for the workspace,
        answers 404; one that cannot read the chain, 422.
        """
        body = {
            "chain_id": chain_id,
            "chain": None if chain is None else dict(chain),
            "mode": mode,
            "trigger": trigger,
            "trigger_ref": trigger_ref,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
        }
        return self._send("POST", "/cleaning/runs", json=body, timeout=RUN_TIMEOUT)["id"]

    def finish_run(
        self, run_id: str, *, series: Sequence[Mapping[str, Any]] | None = None, error: str | None = None
    ) -> None:
        """Finish a started run with its report (``series``, one entry per source series;
        an empty list is a report) or with ``error``, the sentence saying why the run could
        not be done. Exactly one of the two is given. Like ``start_run``, each phase of the
        request waits at most ``RUN_TIMEOUT`` seconds. The platform answers with the run
        without its report, which is not read. Any error is raised: a run that is already
        finished answers 409, a report the platform will not keep 422 (or 413 from a proxy)."""
        if (series is None) == (error is None):
            raise ValueError("finish_run takes either series or error, and not both")
        body = {"error": error} if series is None else {"series": [dict(entry) for entry in series]}
        self._send("PUT", f"/cleaning/runs/{quote(run_id, safe='')}", json=body, timeout=RUN_TIMEOUT)

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        response = self._http.request(
            method,
            f"{self._base}{path}",
            params=dict(params) if params else None,
            data=None if json is None else _encoded(json),
            headers=None if json is None else {"Content-Type": "application/json"},
            timeout=self._timeout if timeout is None else timeout,
            # A redirect is never followed: the request would be sent again, key and body,
            # to an address the caller did not give, and a ``Location`` without the query
            # would drop what says that a dry run stores nothing.
            allow_redirects=False,
        )
        if response.is_redirect or response.is_permanent_redirect:
            raise PlatformError(
                response.status_code,
                f"the address redirects to {response.headers.get('Location')}, which is not followed:"
                " give the platform's own address as the API base",
            )
        if response.status_code >= 400:
            try:
                answer = _read(response)
            except ValueError:
                answer = None
            detail = answer.get("detail", response.text) if isinstance(answer, dict) else response.text
            text = detail if isinstance(detail, str) else str(detail)
            # A strict refusal says what the checks found; without that the detail is only a count.
            found = _issue_lines(answer.get("issues")) if isinstance(answer, dict) else ()
            raise PlatformError(response.status_code, "; ".join([text, *found]))
        return _read(response)


def _read(response: requests.Response) -> Any:
    """The answer's JSON. One that is not JSON raises ``json.JSONDecodeError``, which is a
    ``ValueError`` and not a network error: an answer did come."""
    return json.loads(response.content.decode("utf-8", errors="replace"))
