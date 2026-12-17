"""What the chain_platform tests share: a fake platform (a ``requests`` adapter that hands
every request to a handler and answers with what the handler returns, or raises what it
raises), and series to test with."""

from __future__ import annotations

import json as _json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import polars as pl
import requests
from requests.adapters import BaseAdapter

import rebase as rb
from rebase.chain_platform.client import PlatformQuantity
from rebase.validation import Parameter, ParameterValue

_NONE: Any = object()

START = datetime(2026, 11, 1, tzinfo=UTC)
SERIES_SCHEMA = {"valid_time": pl.Datetime("us", "UTC"), "value": pl.Float64()}
FLAGS_SCHEMA = {"valid_time": pl.Datetime("us", "UTC"), "flag": pl.String(), "reason": pl.String()}


def make_series(
    values: list[float | None], start: datetime = START, step: timedelta = timedelta(minutes=10)
) -> pl.DataFrame:
    """One series in the validator input shape: 10-minute steps from START."""
    return pl.DataFrame(
        {"valid_time": [start + i * step for i in range(len(values))], "value": values}, schema=SERIES_SCHEMA
    )


@dataclass(frozen=True)
class Url:
    path: str  # decoded
    raw_path: str  # as it was sent
    params: Mapping[str, str]


@dataclass(frozen=True)
class Request:
    """One request as the platform would see it."""

    method: str
    url: Url
    headers: Mapping[str, str]
    content: bytes
    timeout: Any


Handler = Callable[[Request], requests.Response]


def reply(status: int, *, json: Any = _NONE, text: str = "") -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.encoding = "utf-8"
    if json is not _NONE:
        response.headers["Content-Type"] = "application/json"
        response._content = _json.dumps(json).encode("utf-8")
    else:
        response._content = text.encode("utf-8")
    return response


def body(request: Request) -> Any:
    """The JSON a request carried."""
    return _json.loads(request.content)


def path(request: Request) -> str:
    return request.url.path


class FakePlatform(BaseAdapter):
    def __init__(self, handler: Handler) -> None:
        super().__init__()
        self._handler = handler
        self.requests: list[Request] = []

    def send(
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> requests.Response:
        parts = urlsplit(request.url or "")
        sent = request.body or b""
        seen = Request(
            method=request.method or "",
            url=Url(unquote(parts.path), parts.path, dict(parse_qsl(parts.query))),
            headers={str(name): str(value) for name, value in request.headers.items()},
            content=sent.encode("utf-8") if isinstance(sent, str) else bytes(sent),  # ty: ignore[invalid-argument-type]
            timeout=timeout,
        )
        self.requests.append(seen)
        response = self._handler(seen)
        response.request = request
        response.url = request.url or ""
        return response

    def close(self) -> None:
        return None


# --- validators to test with -----------------------------------------------------------------

Run = Callable[[pl.DataFrame, rb.SeriesContext], rb.CleaningResult]


def same(series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
    return rb.CleaningResult(cleaned=series, flags=rb.empty_flags())


class Capture:
    """The work of a validator that keeps what it was given and changes nothing: the
    series and the context of each call in ``seen``, the settings it had in ``settings``."""

    def __init__(self) -> None:
        self.seen: list[tuple[pl.DataFrame, rb.SeriesContext]] = []
        self.settings: list[dict[str, ParameterValue]] = []

    def __call__(self, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
        self.seen.append((series, context))
        return rb.CleaningResult(cleaned=series, flags=rb.empty_flags())


def validator(
    run: Run = same,
    *,
    title: str = "T",
    description: str = "d",
    parameters: Mapping[str, Parameter] | None = None,
    inputs: Mapping[str, rb.ValidatorInput] | None = None,
) -> type[rb.Validator]:
    """A validator made on the spot from a function and described settings, for a test
    that is about something else. It has no id: the test gives it one."""

    def _run(self: rb.Validator, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
        if isinstance(run, Capture):
            run.settings.append(self.settings)
        return run(series, context)

    return type(
        "OnTheSpot",
        (rb.Validator,),
        {
            "title": title,
            "description": description,
            "parameters": parameters or {},
            "inputs": inputs or {},
            "validate": _run,
        },
    )


class Bounds(rb.Validator):
    """Sets values outside the limits (inclusive) to null and flags them: the step's own
    limits when given, the quantity's when not. A stand-in for the library's validator."""

    id = "bounds"
    title = "Expect values to be between"

    min_value: float | None = rb.setting("Minimum", in_quantity_unit=True)
    max_value: float | None = rb.setting("Maximum", in_quantity_unit=True)

    def validate(self, series: pl.DataFrame, context: rb.SeriesContext) -> rb.CleaningResult:
        own = context.quantity
        minimum = self.min_value if self.min_value is not None else own.minimum
        maximum = self.max_value if self.max_value is not None else own.maximum
        unit = own.unit
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ValueError(f"min {minimum} {unit} is above max {maximum} {unit}, so no value could pass")
        if (minimum is None and maximum is None) or series.is_empty():
            return rb.CleaningResult(cleaned=series, flags=rb.empty_flags())
        value = pl.col("value")
        low = value < minimum if minimum is not None else pl.lit(False)
        high = value > maximum if maximum is not None else pl.lit(False)
        outside = (low | high) & value.is_not_null() & value.is_not_nan()
        marked = series.with_columns(
            _outside=outside,
            _reason=pl.when(high)
            .then(pl.format("{} above max {} {}", value, pl.lit(maximum), pl.lit(unit)))
            .otherwise(pl.format("{} below min {} {}", value, pl.lit(minimum), pl.lit(unit))),
        )
        flags = marked.filter(pl.col("_outside")).select(
            "valid_time", flag=pl.lit("out-of-bounds", dtype=pl.String), reason=pl.col("_reason")
        )
        cleaned = marked.select("valid_time", value=pl.when(pl.col("_outside")).then(None).otherwise(value))
        return rb.CleaningResult(cleaned=cleaned, flags=flags)


def make_quantity(**overrides: Any) -> PlatformQuantity:
    fields: dict[str, Any] = {
        "id": "wind-speed",
        "title": "Wind speed",
        "asset_types": ("wind-turbines",),
        "unit": "m/s",
        "minimum": 0.0,
        "maximum": 70.0,
    }
    fields.update(overrides)
    return PlatformQuantity(**fields)
