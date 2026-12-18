"""Validators: check a time series value by value, and flag or remove what should not be there.

This module is the framework. The validators themselves are models, and live in the
``rebase-models`` repository, from which their code is copied into your own.

A validator is a class with no I/O. It says what it is, declares its settings as typed
attributes, and does its work in one method::

    import polars as pl
    import rebase as rb


    class ValidateNotNegative(rb.Validator):
        id = "not_negative"
        title = "Validate not negative"

        tolerance: float = rb.setting("Tolerance", "How far below zero is accepted.", default=0.0)

        def validate(self, series, context):
            bad = pl.col("value") < -self.tolerance
            flags = series.filter(bad).select(
                "valid_time", flag=pl.lit("negative"), reason=pl.format("{} is below zero", "value")
            )
            cleaned = series.with_columns(value=pl.when(bad).then(None).otherwise(pl.col("value")))
            return rb.CleaningResult(cleaned=cleaned, flags=flags)

``series`` is a polars frame with the columns ``valid_time`` (UTC) and ``value``, in the
quantity's unit. The result is the cleaned series with the same columns, and one flag
(``valid_time``, ``flag``, ``reason``) per finding. A ``ModelChain`` runs several in order.

polars is needed to run a validator, not to import this module:
``pip install "rebase-toolkit[validation]"``.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType, NoneType, UnionType
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Union, get_args, get_origin, get_type_hints

from rebase._optional import optional_module

if TYPE_CHECKING:
    from datetime import datetime

    import polars as pl

    from rebase.chain_platform import PlatformRunReport


def _polars() -> Any:
    return optional_module("polars", "validation")


# --- Quantities -------------------------------------------------------------------------


@dataclass(frozen=True)
class Quantity:
    """What a series measures: its unit, and the limits it cannot physically be outside
    (both inclusive, in that unit). None is no limit."""

    id: str
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    title: str = ""


#: The standard quantities, by id. Use a ``Quantity`` of your own for anything else.
QUANTITIES: Mapping[str, Quantity] = MappingProxyType(
    {
        item.id: item
        for item in (
            Quantity("active-power", "kW", title="Active power"),
            Quantity("wind-speed", "m/s", 0.0, 70.0, title="Wind speed"),
            Quantity("wind-direction", "degree", 0.0, 360.0, title="Wind direction"),
            Quantity("nacelle-direction", "degree", 0.0, 360.0, title="Nacelle direction"),
            Quantity("ambient-temperature", "degC", -60.0, 60.0, title="Ambient temperature"),
            Quantity("operating-state", "dimensionless", title="Operating state"),
        )
    }
)

#: The quantity of a series nobody said anything about: no unit and no limits.
UNSPECIFIED = Quantity("unspecified")


def _quantity(value: Quantity | str | None) -> Quantity:
    if value is None:
        return UNSPECIFIED
    if isinstance(value, Quantity):
        return value
    if value not in QUANTITIES:
        raise ValueError(
            f'no standard quantity "{value}" (there is {", ".join(QUANTITIES)}); pass a rebase.Quantity for another one'
        )
    return QUANTITIES[value]


# --- What a validator takes and returns -------------------------------------------------


@dataclass(frozen=True)
class ValidatorInput:
    """Another series a validator asks for, declared in its ``inputs`` under a name of its
    own and read as ``context.others[name]``."""

    quantity: str
    # False: the validator runs without it when there is no such series.
    required: bool = True


@dataclass(frozen=True)
class UnusableInput:
    """A series a validator may ask for that is there but cannot be used, and why: two
    series for the quantity, a read that failed, a unit that cannot be converted. Given to
    ``ModelChain.run`` in place of the series, it fails the step that asks for it."""

    reason: str


@dataclass(frozen=True)
class SeriesContext:
    """What is known about the series being validated."""

    quantity: Quantity = UNSPECIFIED
    # Facts about the asset it belongs to, e.g. {"capacity_kw": 3000}.
    asset: Mapping[str, Any] = field(default_factory=dict)
    # The validator's declared inputs that were found, by the names it gave them.
    others: Mapping[str, pl.DataFrame] = field(default_factory=dict)


@dataclass(frozen=True)
class CleaningResult:
    """The cleaned series, and one row in ``flags`` per finding. A validator that only
    flags returns the series as it was."""

    cleaned: pl.DataFrame
    flags: pl.DataFrame


def _series_schema() -> dict[str, Any]:
    pl = _polars()
    return {"valid_time": pl.Datetime("us", "UTC"), "value": pl.Float64()}


def _flags_schema() -> dict[str, Any]:
    pl = _polars()
    return {"valid_time": pl.Datetime("us", "UTC"), "flag": pl.String(), "reason": pl.String()}


def empty_flags() -> pl.DataFrame:
    """The flags of a validator that found nothing."""
    return _polars().DataFrame(schema=_flags_schema())


def _frame_problem(frame: Any, schema: Mapping[str, Any], what: str) -> str | None:
    if not isinstance(frame, _polars().DataFrame):
        return f"{what} must be a polars DataFrame, not {type(frame).__name__}"
    missing = [name for name in schema if name not in frame.columns]
    if missing:
        return f"{what} has no column {', '.join(missing)}"
    for name, wanted in schema.items():
        if frame.schema[name] != wanted:
            return f"{what}: {name} has the type {frame.schema[name]!r}, not {wanted!r}"
    if frame["valid_time"].null_count():
        return f"{what} has a row without a valid_time"
    return None


def _result_problem(result: object) -> str | None:
    """Why what a validator returned cannot be used, or None when it can."""
    if not isinstance(result, CleaningResult):
        return f"the validator returned {type(result).__name__}, not a CleaningResult"
    problem = _frame_problem(result.cleaned, _series_schema(), "the cleaned series")
    if problem is not None:
        return problem
    # Flags without rows are no flags, whatever the types of their columns.
    if isinstance(result.flags, _polars().DataFrame) and result.flags.is_empty():
        return None
    return _frame_problem(result.flags, _flags_schema(), "the flags")


# --- Settings ---------------------------------------------------------------------------

ParameterKind = Literal["number", "integer", "boolean", "text"]
ParameterValue = float | int | bool | str | None


@dataclass(frozen=True)
class Parameter:
    """One setting of a validator, described so that a form can be drawn for it and a value
    checked without reading the validator's code. Made from ``setting(...)``."""

    kind: ParameterKind
    title: str
    description: str = ""
    default: ParameterValue = None
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()
    in_quantity_unit: bool = False


@dataclass(frozen=True)
class _Declared:
    """What ``setting(...)`` leaves on a class until the class is made."""

    title: str
    description: str
    default: ParameterValue
    minimum: float | None
    maximum: float | None
    in_quantity_unit: bool


def setting(
    title: str,
    description: str = "",
    *,
    default: ParameterValue = None,
    minimum: float | None = None,
    maximum: float | None = None,
    in_quantity_unit: bool = False,
) -> Any:
    """Declare one setting of a validator, on an attribute with a type::

        max_value: float | None = rb.setting("Maximum", "Values above it are removed.")
        window: int = rb.setting("Window", "Hours to look back.", default=6, minimum=1)

    The type is ``float``, ``int``, ``bool``, ``str`` or a ``Literal`` of texts, with or
    without None. Without a ``default`` the setting is None until it is given, so its type
    has to allow None. ``in_quantity_unit`` says the number is in the series' unit.
    """
    return _Declared(title, description, default, minimum, maximum, in_quantity_unit)


_KINDS: dict[object, ParameterKind] = {bool: "boolean", int: "integer", float: "number", str: "text"}
_KIND_WANTS: dict[str, str] = {
    "number": "a number",
    "integer": "a whole number",
    "boolean": "true or false",
    "text": "text",
}
# What a validator already has; a setting cannot take one of these names.
_TAKEN = frozenset({"id", "title", "description", "inputs", "parameters", "settings", "name", "validate"})


def _kind_of(annotation: object) -> tuple[ParameterKind, tuple[str, ...], bool] | None:
    """A setting's kind, its choices and whether it can be None, from its type; None for a
    type a setting cannot have."""
    options = get_args(annotation) if get_origin(annotation) in (Union, UnionType) else (annotation,)
    rest = [option for option in options if option is not NoneType]
    if len(rest) != 1:
        return None
    optional = len(rest) < len(options)
    if get_origin(rest[0]) is Literal:
        choices = get_args(rest[0])
        return ("text", choices, optional) if all(isinstance(choice, str) for choice in choices) else None
    kind = _KINDS.get(rest[0])
    return (kind, (), optional) if kind is not None else None


def _is_kind(value: object, kind: str) -> bool:
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "text":
        return isinstance(value, str)
    if isinstance(value, bool):  # a bool is an int in Python, and is not a number here
        return False
    if isinstance(value, int):
        return kind == "integer" or abs(value) <= 2**53  # a float holds it exactly
    return kind == "number" and isinstance(value, float) and math.isfinite(value)


def _resolve(
    declared: Mapping[str, Parameter], given: Mapping[str, Any]
) -> tuple[dict[str, ParameterValue], list[str]]:
    """Every declared setting with the value given or its default, and what is wrong with
    the ones given, as sentences: all of them, not only the first."""
    values: dict[str, ParameterValue] = {name: item.default for name, item in declared.items()}
    problems: list[str] = []
    for name, value in given.items():
        item = declared.get(name)
        shown = json.dumps(value, default=str)
        if item is None:
            problems.append(f'no setting named "{name}"')
        elif value is None:
            continue
        elif not _is_kind(value, item.kind):
            problems.append(f'"{name}" takes {_KIND_WANTS[item.kind]}, not {shown}')
        elif item.minimum is not None and item.kind != "text" and value < item.minimum:
            problems.append(f'"{name}" is {shown}, below its minimum {item.minimum}')
        elif item.maximum is not None and item.kind != "text" and value > item.maximum:
            problems.append(f'"{name}" is {shown}, above its maximum {item.maximum}')
        elif item.choices and value not in item.choices:
            problems.append(f'"{name}" is {shown}, not one of {", ".join(item.choices)}')
        else:
            values[name] = float(value) if item.kind == "number" else value
    return values, problems


# --- The validator ----------------------------------------------------------------------


class Validator:
    """One validator: what it is, its settings, and the method that does the work. An
    object is the validator with its settings filled in. See the module's docstring."""

    #: Names the validator wherever a chain is stored, so it should not change.
    id: ClassVar[str] = ""
    title: ClassVar[str] = ""
    description: ClassVar[str] = ""
    #: The other series it takes, each under a name the validator chose.
    inputs: ClassVar[Mapping[str, ValidatorInput]] = MappingProxyType({})
    #: Its settings, built from the attributes declared with ``setting(...)``.
    parameters: ClassVar[Mapping[str, Parameter]] = MappingProxyType({})

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        declared = {name: item for name, item in vars(cls).items() if isinstance(item, _Declared)}
        if not declared:
            return
        types = get_type_hints(cls)
        parameters = dict(cls.parameters)
        for name, item in declared.items():
            where = f'{cls.__name__}: the setting "{name}"'
            if name in _TAKEN:
                raise TypeError(f"{where} has a name every validator already uses")
            found = _kind_of(types.get(name))
            if found is None:
                raise TypeError(
                    f"{where} needs a type that is float, int, bool, str or a Literal of texts, with or without None"
                )
            kind, choices, optional = found
            if item.default is None and not optional:
                raise TypeError(f"{where} has no default, so its type has to allow None")
            default = item.default
            if kind == "number" and _is_kind(default, kind) and isinstance(default, int):
                default = float(default)
            parameter = Parameter(
                kind,
                title=item.title,
                description=item.description,
                default=default,
                minimum=item.minimum,
                maximum=item.maximum,
                choices=choices,
                in_quantity_unit=item.in_quantity_unit,
            )
            problems = _resolve({name: parameter}, {name: default})[1]
            if problems:
                raise TypeError(f"{cls.__name__}: the default of {problems[0]}")
            parameters[name] = parameter
            setattr(cls, name, default)
        cls.parameters = MappingProxyType(parameters)

    def __init__(self, *, name: str | None = None, **settings: ParameterValue) -> None:
        """The validator with these settings. One left out, or given as None, has its
        default; one that does not fit raises ``ValueError`` with every problem. ``name``
        is what its step is called in a chain."""
        values, problems = _resolve(type(self).parameters, settings)
        if problems:
            raise ValueError(f"{type(self).__name__}: {'; '.join(problems)}")
        self.name = name
        for key, value in values.items():
            setattr(self, key, value)

    @property
    def settings(self) -> dict[str, ParameterValue]:
        """Every declared setting with the value this object has for it."""
        return {name: getattr(self, name) for name in type(self).parameters}

    def __repr__(self) -> str:
        shown = {**({"name": self.name} if self.name is not None else {}), **self.settings}
        return f"{type(self).__name__}({', '.join(f'{key}={value!r}' for key, value in shown.items())})"

    def validate(self, series: pl.DataFrame, context: SeriesContext) -> CleaningResult:
        raise NotImplementedError(f"{type(self).__name__} has no validate method")


# --- The chain --------------------------------------------------------------------------

StepStatus = Literal["ran", "skipped", "failed", "not-run"]
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


@dataclass(frozen=True)
class StepOutcome:
    """What became of one step of a chain.

    - ``ran``: ``result.cleaned`` is the series after it, and ``result.flags`` the flags of
      every step so far. ``flagged`` counts this step's own.
    - ``skipped``: a series it needs was not given. The chain goes on without it.
    - ``failed``: it raised, or what it returned cannot be used. The steps before it keep
      their results, and every step after it is ``not-run``.
    """

    name: str
    status: StepStatus
    reason: str | None = None
    result: CleaningResult | None = None
    flagged: int = 0


class ModelChain:
    """Validators in order, each working on the result of the one before::

        chain = rb.ModelChain(
            [ValidateValuesBetween(name="physical"), ValidateValuesBetween(name="site", max_value=30)],
            name="clean-wind-speed",
            quantity="wind-speed",
        )
        outcomes = chain.run(series)

    ``quantity`` is the id of a standard quantity or a ``Quantity``; it gives the validators
    the unit and the physical limits. A validator without a ``name`` is called after its id.
    """

    def __init__(
        self, models: Iterable[Validator], *, name: str = "chain", quantity: Quantity | str | None = None
    ) -> None:
        self.models = tuple(models)
        self.name = name
        self.quantity = _quantity(quantity)
        if not self.models:
            raise ValueError("a chain needs at least one model")
        for model in self.models:
            if not isinstance(model, Validator):
                raise TypeError(f"a chain holds validators, and {model!r} is not one")
            kind = type(model)
            if not kind.id or not kind.title:
                raise TypeError(f"{kind.__name__} needs an id and a title")
            if kind.validate is Validator.validate:
                raise TypeError(f"{kind.__name__} has no validate method")
        given = [model.name for model in self.models if model.name is not None]
        for step in (name, *given):
            if not _NAME.fullmatch(step):
                raise ValueError(f'"{step}" is not a name: use lowercase letters, digits and "-", at most 63')
        twice = {step for step in given if given.count(step) > 1}
        if twice:
            raise ValueError(f'two models are named "{min(twice)}"')
        self.step_names = self._step_names(set(given))

    def _step_names(self, taken: set[str]) -> tuple[str, ...]:
        names: list[str] = []
        for model in self.models:
            if model.name is not None:
                names.append(model.name)
                continue
            base = type(model).id.replace("_", "-")
            found, count = base, 2
            while found in taken:
                found, count = f"{base}-{count}", count + 1
            taken.add(found)
            names.append(found)
        return tuple(names)

    def to_dict(self) -> dict[str, Any]:
        """The chain as plain data: each step's name, its validator's id and its settings."""
        return {
            "id": self.name,
            "quantity": self.quantity.id,
            "steps": [
                {
                    "id": step,
                    "validator": type(model).id,
                    "parameters": {key: value for key, value in model.settings.items() if value is not None},
                }
                for step, model in zip(self.step_names, self.models, strict=True)
            ],
        }

    def run(
        self,
        series: pl.DataFrame,
        *,
        asset: Mapping[str, Any] | None = None,
        inputs: Mapping[str, pl.DataFrame | UnusableInput] | None = None,
        quantity: Quantity | None = None,
    ) -> list[StepOutcome]:
        """Run every step on ``series`` and return one outcome per step. Nothing is read or
        stored, and ``series`` is left as it is.

        ``inputs`` holds the other series the validators may ask for, by quantity id. One
        that is there but cannot be used is given as an ``UnusableInput``: the step that
        asks for it fails with its reason, required or not, and the steps after it do not
        run. ``quantity`` is what the validators are told the series measures, for this
        run; without it, the chain's own."""
        pl = _polars()
        problem = _frame_problem(series, _series_schema(), "the series")
        if problem is not None:
            raise ValueError(problem)
        inputs = inputs or {}
        outcomes: list[StepOutcome] = []
        current, flags = series, empty_flags()
        failed: str | None = None
        for name, model in zip(self.step_names, self.models, strict=True):
            if failed is not None:
                outcomes.append(StepOutcome(name, "not-run", f'step "{failed}" failed'))
                continue
            others: dict[str, pl.DataFrame] = {}
            unusable: str | None = None
            for key, item in model.inputs.items():
                found = inputs.get(item.quantity)
                if isinstance(found, UnusableInput):
                    unusable = f"{key} ({item.quantity}): {found.reason}"
                    break
                if found is not None:
                    others[key] = found
            if unusable is not None:
                failed = name
                outcomes.append(StepOutcome(name, "failed", unusable))
                continue
            needs = [key for key, item in model.inputs.items() if item.required and item.quantity not in inputs]
            if needs:
                outcomes.append(StepOutcome(name, "skipped", f"needs {', '.join(needs)}, which was not given"))
                continue
            context = SeriesContext(
                quantity=quantity if quantity is not None else self.quantity, asset=asset or {}, others=others
            )
            try:
                result = model.validate(current, context)
                reason = _result_problem(result)
            except Exception as exc:  # one step that fails must not lose the steps before it
                result, reason = None, f"{type(exc).__name__}: {exc}"
            if reason is not None or result is None:
                failed = name
                outcomes.append(StepOutcome(name, "failed", reason))
                continue
            own = result.flags.select("valid_time", "flag", "reason") if result.flags.height else empty_flags()
            current, flags = result.cleaned, pl.concat([flags, own])
            outcomes.append(StepOutcome(name, "ran", result=CleaningResult(current, flags), flagged=own.height))
        return outcomes

    def remote(
        self,
        *,
        days: int | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        as_of: datetime | None = None,
        mode: Literal["dryrun", "write"] = "dryrun",
        api_key: str | None = None,
        api_base: str | None = None,
    ) -> PlatformRunReport:
        """Run the chain in its workspace: on every series of the Rebase platform workspace
        that is tagged with the chain's quantity. ``run`` is the same chain on a series you
        hand it, here and reading nothing. A first version, open to change, the name too.

        For now the chain runs here, in this process, reading and writing the workspace with
        the platform key; once a chain can be deployed it is meant to run in the workspace
        itself, as ``.remote()`` on a toolkit function does.

        - ``days``: the window, this many days back from now. Or ``start`` (and ``end``,
          which is now when left out) instead. One of the two is needed.
        - ``mode``: ``"dryrun"`` (the default) stores nothing: each step's result is placed
          as a write would place it, and the platform is asked what writing it would run
          into. ``"write"`` stores each step's result as a series of its own on the same
          asset, named ``<source>.<step name>``.
        - ``as_of``: read the source as it was known at that time. Dry run only.
        - ``api_key`` and ``api_base``: the platform API key and address. Without them, the
          environment's ``REBASE_PLATFORM_API_KEY`` and ``REBASE_PLATFORM_API_BASE``, and
          the hosted platform for the address. The workspace is the one the key belongs to.

        The chain needs a name of its own and a quantity the platform has: the platform's
        unit and limits for it are what the validators get. The report says, per series,
        what became of each step; print it, or use ``failed``, ``raise_for_failures()`` and
        ``to_dict()``. A failure for one series does not stop the others, and is not raised.

        Needs the ``validation`` extra. ``rebase.chain_platform`` has the whole of it.
        """
        from rebase import chain_platform

        return chain_platform.remote(
            self, days=days, start=start, end=end, as_of=as_of, mode=mode, api_key=api_key, api_base=api_base
        )
