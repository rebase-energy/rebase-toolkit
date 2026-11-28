"""A workspace's data model as Python: one dataclass per record type.

The Rebase Platform holds a workspace's data model as JSON: each record type with its
fields, the links it holds to other types and the totals it computes. This module is
the same model written as code, so it can live in a Git repository, and the two
directions between them:

- ``render_model`` writes the Python file for a model read from the platform
  (``rebase datamodel pull``);
- ``load_model`` reads a Python file back into the platform's JSON;
- ``diff_models`` says what applying a file would change (``rebase datamodel plan``);
- ``apply_model`` makes the workspace hold the file's model (``rebase datamodel apply``).

The two are exact inverses: a file rendered from a workspace loads back to the model
it was rendered from. That round trip is what lets Git be the source of truth.

A model file looks like this::

    from __future__ import annotations

    from rebase.datamodel import Geometry, field, parts, record_type, total


    @record_type("wind-farms", singular="Wind farm", plural="Wind farms", icon="🌬️")
    class WindFarm:
        capacity_mw: float | None = field("Capacity (MW)")
        location: Geometry | None = field("Location")
        turbines: list[WindTurbine] = parts("Turbines")
        turbines_capacity_kw: float = total("turbines.capacity_kw")

An attribute's name is its slug, its annotation its type (``| None`` unless the
platform requires a value), and the helper it is assigned says what it is: a value
(``field``, ``select``), a link (``link``, ``links``: a record that stands on its
own; ``part``, ``parts``: one that belongs to this one and is deleted with it), the
two ends of a connecting type (``between``) or a computed total (``total``).
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import keyword
import os
import re
import sys
import types
import typing
from datetime import date, datetime
from pathlib import Path
from typing import Any

import requests

DEFAULT_PLATFORM_API = "https://api-v3.rebase.energy/platform/v3"
_SPEC = "rebase"
_TYPE = "__rebase_type__"


class Geometry(dict):
    """A GeoJSON geometry: a point, a line or an area."""


class Record:
    """Any record, of whichever type: what a link holds when it names no type."""


class DataModelError(ValueError):
    """A model file that cannot be read as a data model, with what is wrong and where."""


# ---- Declaring a model -------------------------------------------------------------------------------------------


def record_type(
    slug: str,
    *,
    singular: str,
    plural: str,
    icon: str | None = None,
    description: str | None = None,
    standard: str | None = None,
    template_version: int | None = None,
    active: bool = True,
) -> typing.Callable[[type], type]:
    """Declare a class as a record type. ``slug`` is the type's name in URLs and in the API.

    ``standard`` names the platform template a standard type comes from (sites, wind
    turbines); such a type can be extended but its locked fields stay as they are.
    """

    def decorate(cls: type) -> type:
        setattr(
            cls,
            _TYPE,
            {
                "name": slug,
                "singular": singular,
                "plural": plural,
                "description": description,
                "icon": icon,
                "kind": "standard" if standard else "custom",
                "template": standard,
                "template_version": template_version,
                "active": active,
            },
        )
        # Keyword-only, so a field with a default may come before one without.
        return dataclasses.dataclass(kw_only=True)(cls)

    return decorate


def _declare(kind: str, title: str | None, *, default: Any = None, factory: Any = None, **spec: Any) -> Any:
    metadata = {_SPEC: {"kind": kind, "title": title, **spec}}
    if factory is not None:
        return dataclasses.field(default_factory=factory, metadata=metadata)
    return dataclasses.field(default=default, metadata=metadata)


def field(
    title: str,
    *,
    description: str | None = None,
    locked: bool = False,
    inherit: bool = False,
    slug: str | None = None,
) -> Any:
    """A value: text, a number, a yes/no, a date, a time or a geometry, by its annotation.

    ``inherit``: a part with no value of its own shows its owner's under the same slug.
    ``slug`` is only needed when the slug is not a Python name.
    """
    return _declare("value", title, description=description, locked=locked, inherit=inherit, slug=slug)


def select(
    title: str,
    options: list[str] | None,
    *,
    description: str | None = None,
    locked: bool = False,
    inherit: bool = False,
    slug: str | None = None,
) -> Any:
    """One of a fixed list of options."""
    return _declare(
        "select", title, options=options, description=description, locked=locked, inherit=inherit, slug=slug
    )


def _link(kind: str, relation: str, many: bool) -> typing.Callable[..., Any]:
    def declare(
        title: str,
        *,
        description: str | None = None,
        locked: bool = False,
        targets: list[str] | None = None,
        slug: str | None = None,
    ) -> Any:
        return _declare(
            kind,
            title,
            factory=list if many else None,
            relation=relation,
            many=many,
            description=description,
            locked=locked,
            targets=targets,
            slug=slug,
        )

    return declare


link = _link("link", "reference", many=False)
link.__doc__ = "One other record that stands on its own."
links = _link("link", "reference", many=True)
links.__doc__ = "A list of other records that stand on their own."
part = _link("link", "part", many=False)
part.__doc__ = "One record that belongs to this one and is deleted with it."
parts = _link("link", "part", many=True)
parts.__doc__ = "The records that belong to this one and are deleted with it."


def between(
    title: str,
    *,
    directed: bool = False,
    ends: tuple[str, str] | None = None,
    description: str | None = None,
    locked: bool = False,
    targets: list[str] | None = None,
    slug: str | None = None,
) -> Any:
    """The two records a record of this type sits between: a line between two substations.

    Annotated ``tuple[A, B]``. ``ends`` names the two positions when they play different roles.
    """
    return _declare(
        "between",
        title,
        directed=directed,
        ends=ends,
        description=description,
        locked=locked,
        targets=targets,
        slug=slug,
    )


def total(sum: str) -> Any:  # noqa: A002 - the platform's own word for it
    """A number the platform computes over a record's parts: ``"turbines.capacity_kw"``."""
    return dataclasses.field(default=0.0, init=False, metadata={_SPEC: {"kind": "total", "sum": sum}})


# ---- Reading a model file ----------------------------------------------------------------------------------------

_VALUE_TYPES: dict[Any, str] = {
    str: "text",
    float: "number",
    int: "number",
    bool: "boolean",
    date: "date",
    datetime: "timestamp",
    Geometry: "geometry",
}


def _attribute(**given: Any) -> dict[str, Any]:
    """An attribute as the platform returns it, every key present."""
    return {
        "slug": given["slug"],
        "title": given["title"],
        "type": given["type"],
        "required": given.get("required", False),
        "options": given.get("options"),
        "targets": given.get("targets"),
        "relation": given.get("relation"),
        "directed": given.get("directed", False),
        "ends": given.get("ends"),
        "description": given.get("description"),
        "locked": given.get("locked", False),
        "inherit": given.get("inherit", False),
    }


def _members(hint: Any) -> list[Any]:
    """The alternatives of ``A | B``; a plain type is its own only alternative."""
    if typing.get_origin(hint) in (types.UnionType, typing.Union):
        return list(typing.get_args(hint))
    return [hint]


def _targets(hint: Any, where: str) -> list[str] | None:
    """The record types an annotation names, by slug; None for ``Record`` (any type)."""
    slugs: list[str] = []
    for member in _members(hint):
        if member is Record:
            return None
        declared = getattr(member, _TYPE, None)
        if declared is None:
            raise DataModelError(f"{where}: {member!r} is not a record type; a link holds classes declared here")
        slugs.append(declared["name"])
    return slugs


def _read_attribute(owner: str, name: str, hint: Any, spec: dict[str, Any]) -> dict[str, Any]:
    where = f"{owner}.{name}"
    slug = spec.get("slug") or name
    members = _members(hint)
    optional = type(None) in members
    inner = [m for m in members if m is not type(None)]
    common = {"slug": slug, "title": spec["title"], "description": spec.get("description"), "locked": spec["locked"]}

    if spec["kind"] in ("value", "select"):
        if len(inner) != 1 or inner[0] not in _VALUE_TYPES:
            raise DataModelError(
                f"{where}: a field is annotated str, float, bool, date, datetime or Geometry, with | None when optional"
            )
        if spec["kind"] == "select":
            if inner[0] is not str:
                raise DataModelError(f"{where}: a select is annotated str")
            return _attribute(
                **common, type="select", required=not optional, options=spec["options"], inherit=spec["inherit"]
            )
        return _attribute(**common, type=_VALUE_TYPES[inner[0]], required=not optional, inherit=spec["inherit"])

    if spec["kind"] == "link":
        if spec["many"]:
            if typing.get_origin(hint) is not list:
                raise DataModelError(f"{where}: links and parts are annotated list[...]")
            (held,) = typing.get_args(hint)
            targets = spec["targets"] if spec["targets"] is not None else _targets(held, where)
            return _attribute(**common, type="objects", targets=targets, relation=spec["relation"])
        union = inner[0] if len(inner) == 1 else typing.Union[tuple(inner)]  # noqa: UP007 - built from a list
        targets = spec["targets"] if spec["targets"] is not None else _targets(union, where)
        return _attribute(**common, type="object", required=not optional, targets=targets, relation=spec["relation"])

    # between
    if typing.get_origin(hint) is not tuple or len(typing.get_args(hint)) != 2:
        raise DataModelError(f"{where}: between is annotated tuple[A, B]")
    first, second = typing.get_args(hint)
    if spec["ends"] is None:
        targets = spec["targets"] if spec["targets"] is not None else _targets(first, where)
        return _attribute(**common, type="between", required=True, targets=targets, directed=spec["directed"])
    ends = [
        {"title": title, "targets": _targets(side, where)}
        for title, side in zip(spec["ends"], (first, second), strict=True)
    ]
    return _attribute(
        **common, type="between", required=True, targets=spec["targets"], directed=spec["directed"], ends=ends
    )


def model_of(classes: list[type]) -> list[dict[str, Any]]:
    """The platform's JSON for record-type classes, in the order given."""
    model = []
    namespace = {cls.__name__: cls for cls in classes}
    for cls in classes:
        declared = dict(getattr(cls, _TYPE))
        try:
            hints = typing.get_type_hints(cls, localns=namespace)
        except NameError as exc:
            raise DataModelError(
                f"{cls.__name__}: {exc}; a link holds a record type declared in the same file"
            ) from exc
        attributes, stats = [], []
        for f in dataclasses.fields(cls):
            spec = f.metadata.get(_SPEC)
            if spec is None:
                raise DataModelError(f"{cls.__name__}.{f.name}: assign field(), select(), a link helper or total()")
            if spec["kind"] == "total":
                stats.append({"name": f.name, "sum": spec["sum"]})
            else:
                attributes.append(_read_attribute(cls.__name__, f.name, hints[f.name], spec))
        model.append({**declared, "attributes": attributes, "stats": stats})
    return model


def load_model(path: str | Path) -> list[dict[str, Any]]:
    """Read a model file: the record types it declares, as the platform's JSON, in file order."""
    path = Path(path)
    name = f"_rebase_datamodel_{abs(hash(str(path.resolve())))}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise DataModelError(f"{path}: not a Python file")
    module = importlib.util.module_from_spec(spec)
    # Present while it runs: dataclasses look their module up to resolve annotations.
    sys.modules[name] = module
    try:
        try:
            spec.loader.exec_module(module)
        except DataModelError:
            raise
        except Exception as exc:  # the file is the user's own code: any mistake in it is reported, not thrown
            line = exc.__traceback__.tb_next.tb_lineno if exc.__traceback__ and exc.__traceback__.tb_next else None
            at = f"{path}:{line}" if line else str(path)
            raise DataModelError(f"{at}: {type(exc).__name__}: {exc}") from exc
        classes = [v for v in vars(module).values() if isinstance(v, type) and _TYPE in vars(v)]
        return model_of(classes)
    finally:
        sys.modules.pop(name, None)


# ---- Writing a model file ----------------------------------------------------------------------------------------

_ANNOTATION = {
    "text": "str",
    "number": "float",
    "boolean": "bool",
    "date": "date",
    "timestamp": "datetime",
    "geometry": "Geometry",
    "select": "str",
}


def _class_name(singular: str, slug: str, taken: set[str]) -> str:
    """``Wind farm`` -> ``WindFarm``; an acronym keeps its capitals (``PV system`` -> ``PVSystem``)."""
    words = re.findall(r"[A-Za-z0-9]+", singular) or re.findall(r"[A-Za-z0-9]+", slug) or ["Type"]
    name = "".join(w[0].upper() + w[1:] for w in words)
    if name[0].isdigit():
        name = f"Type{name}"
    base, n = name, 2
    while name in taken or keyword.iskeyword(name):
        name, n = f"{base}{n}", n + 1
    taken.add(name)
    return name


class _Literal(str):
    """Text written into the file as it is, not as a quoted string."""


_OFF = _Literal("False")


def _text(value: Any) -> str:
    """A Python literal for a string, a list of strings, a number, a boolean or None."""
    if isinstance(value, _Literal):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_text(v) for v in value)
        return f"({inner})" if isinstance(value, tuple) else f"[{inner}]"
    return repr(value)


_LINE = 120


def _call(prefix: str, helper: str, *positional: Any, **keywords: Any) -> str:
    """``prefix helper("Title", key=value)``, leaving out keywords at their default.

    On one line when it fits, else one argument to a line, as a formatter would leave it.
    """
    args = [_text(p) for p in positional]
    args += [f"{k}={_text(v)}" for k, v in keywords.items() if v is not None and v is not False]
    line = f"{prefix}{helper}({', '.join(args)})"
    if len(line) <= _LINE:
        return line
    indent = " " * (len(prefix) - len(prefix.lstrip(" ")))
    inner = "".join(f"{indent}    {arg},\n" for arg in args)
    return f"{prefix}{helper}(\n{inner}{indent})"


def render_model(model: list[dict[str, Any]], *, workspace: str | None = None) -> str:
    """The Python file for a model read from the platform. Deterministic: the same model, the same text."""
    taken: set[str] = set()
    class_of = {t["name"]: _class_name(t["singular"], t["name"], taken) for t in model}
    used: set[str] = {"record_type"}
    dates: set[str] = set()

    def held(targets: list[str] | None) -> tuple[str, list[str] | None]:
        """The annotation for what a link holds, and the targets to spell out when it cannot say them."""
        if not targets:
            used.add("Record")
            return "Record", targets if targets == [] else None
        if any(t not in class_of for t in targets):
            used.add("Record")
            return "Record", targets
        return " | ".join(class_of[t] for t in targets), None

    blocks = []
    for t in model:
        lines = []
        names: set[str] = set()

        def attr_name(slug: str, names: set[str] = names) -> tuple[str, str | None]:
            """A Python name for a slug, and the slug itself when the name had to differ."""
            name = re.sub(r"\W", "_", slug)
            if not name or name[0].isdigit() or keyword.iskeyword(name) or name in names:
                name = f"field_{name}"
            while name in names:
                name += "_"
            names.add(name)
            return name, (slug if name != slug else None)

        for a in t["attributes"]:
            name, slug = attr_name(a["slug"])
            shared = {"description": a["description"], "locked": a["locked"], "slug": slug}
            kind = a["type"]
            if kind in ("object", "objects"):
                annotation, spelled = held(a["targets"])
                helper = {
                    ("object", "part"): "part",
                    ("objects", "part"): "parts",
                    ("object", "reference"): "link",
                    ("objects", "reference"): "links",
                }[(kind, a["relation"] or "reference")]
                if kind == "objects":
                    annotation = f"list[{annotation}]"
                elif not a["required"]:
                    annotation += " | None"
                call = (helper, (a["title"],), {**shared, "targets": spelled})
            elif kind == "between":
                helper = "between"
                if a["ends"]:
                    sides = [held(e.get("targets"))[0] for e in a["ends"]]
                    ends: tuple[str, ...] | None = tuple(e["title"] for e in a["ends"])
                    spelled = a["targets"]
                else:
                    side, spelled = held(a["targets"])
                    sides, ends = [side, side], None
                annotation = f"tuple[{', '.join(sides)}]"
                keywords = {"directed": a["directed"], "ends": ends, **shared, "targets": spelled}
                call = (helper, (a["title"],), keywords)
            else:
                if kind not in _ANNOTATION:
                    raise DataModelError(f"{t['name']}.{a['slug']}: attribute type {kind!r} is not known")
                helper = "select" if kind == "select" else "field"
                annotation = _ANNOTATION[kind] + ("" if a["required"] else " | None")
                if kind in ("date", "timestamp"):
                    dates.add(_ANNOTATION[kind])
                if kind == "geometry":
                    used.add("Geometry")
                positional = (a["title"], a["options"]) if kind == "select" else (a["title"],)
                call = (helper, positional, {**shared, "inherit": a["inherit"]})
            used.add(helper)
            lines.append(_call(f"    {name}: {annotation} = ", call[0], *call[1], **call[2]))
        for s in t["stats"]:
            name, _ = attr_name(s["name"])
            used.add("total")
            lines.append(_call(f"    {name}: float = ", "total", s["sum"]))

        decorator = _call(
            "@",
            "record_type",
            t["name"],
            singular=t["singular"],
            plural=t["plural"],
            icon=t["icon"],
            description=t["description"],
            standard=t["template"],
            template_version=t["template_version"],
            # Only said when a type is switched off.
            active=None if t["active"] else _OFF,
        )
        body = "\n".join(lines) if lines else "    pass"
        blocks.append(f"{decorator}\nclass {class_of[t['name']]}:\n{body}\n")

    title = f"Data model of the {workspace} workspace." if workspace else "Data model of the workspace."
    header = [
        f'"""{title}',
        "",
        "One class per record type. Written by `rebase datamodel pull`; `rebase datamodel plan`",
        'says what the file would change in the workspace."""',
        "",
        "from __future__ import annotations",
        "",
    ]
    if dates:
        header += [f"from datetime import {', '.join(sorted(dates))}", ""]
    # Classes before functions, each in alphabetical order: how an import sorter leaves them.
    imported = sorted(used, key=lambda n: (n[0].islower(), n))
    header += [f"from rebase.datamodel import {', '.join(imported)}", "", "", ""]
    return "\n".join(header) + "\n\n".join(blocks)


# ---- What a file would change ------------------------------------------------------------------------------------

_TYPE_PROPERTIES = ("singular", "plural", "icon", "description", "kind", "template", "template_version", "active")
_ATTRIBUTE_PROPERTIES = (
    "title",
    "type",
    "required",
    "options",
    "targets",
    "relation",
    "directed",
    "ends",
    "description",
    "locked",
    "inherit",
)


def diff_models(wanted: list[dict[str, Any]], live: list[dict[str, Any]]) -> list[str]:
    """What applying ``wanted`` (a file) to ``live`` (the workspace) would change, one line each.

    An empty list means the two are the same model. Lines that remove something start
    with ``-``, additions with ``+`` and changes with ``~``, so a removal is easy to spot.
    """
    lines: list[str] = []
    have = {t["name"]: t for t in live}
    want = {t["name"]: t for t in wanted}
    for slug, t in want.items():
        if slug not in have:
            lines.append(f"+ type {slug} ({t['plural']}) with {len(t['attributes'])} attributes")
            continue
        old = have[slug]
        for key in _TYPE_PROPERTIES:
            if t[key] != old[key]:
                lines.append(f"~ type {slug}: {key} {old[key]!r} -> {t[key]!r}")
        before = {a["slug"]: a for a in old["attributes"]}
        after = {a["slug"]: a for a in t["attributes"]}
        for name, a in after.items():
            if name not in before:
                lines.append(f"+ {slug}.{name} ({a['type']}, {a['title']!r})")
                continue
            for key in _ATTRIBUTE_PROPERTIES:
                if a[key] != before[name][key]:
                    lines.append(f"~ {slug}.{name}: {key} {before[name][key]!r} -> {a[key]!r}")
        for name in before:
            if name not in after:
                lines.append(f"- {slug}.{name}: no longer a field (its stored values stay, hidden)")
        kept = [n for n in before if n in after]
        if kept != [n for n in after if n in before]:
            lines.append(f"~ type {slug}: attributes reordered")
        old_stats = {s["name"]: s["sum"] for s in old["stats"]}
        new_stats = {s["name"]: s["sum"] for s in t["stats"]}
        for name, expr in new_stats.items():
            if name not in old_stats:
                lines.append(f"+ {slug}.{name} = total of {expr}")
            elif expr != old_stats[name]:
                lines.append(f"~ {slug}.{name}: total of {old_stats[name]} -> {expr}")
        lines += [f"- {slug}.{name}: total removed" for name in old_stats if name not in new_stats]
    for slug, t in have.items():
        if slug not in want:
            lines.append(f"- type {slug} ({t['plural']}): not in the file")
    return lines


# ---- The workspace's own model -----------------------------------------------------------------------------------


class Workspace:
    """The platform API of the one workspace a key is bound to.

    The key and base come from ``REBASE_PLATFORM_API_KEY`` and ``REBASE_PLATFORM_API_BASE``
    when not given.
    """

    def __init__(self, *, api_key: str | None = None, api_base: str | None = None) -> None:
        key = api_key or os.environ.get("REBASE_PLATFORM_API_KEY")
        if not key:
            raise DataModelError("set REBASE_PLATFORM_API_KEY to a platform API key bound to the workspace")
        self.base = (api_base or os.environ.get("REBASE_PLATFORM_API_BASE") or DEFAULT_PLATFORM_API).rstrip("/")
        self._headers = {"Authorization": f"ApiKey {key}"}

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = requests.request(method, f"{self.base}{path}", headers=self._headers, timeout=60, **kwargs)
        except requests.RequestException as exc:
            raise DataModelError(f"{method} {path}: {exc}") from exc
        if not response.ok:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = response.text[:300]
            raise DataModelError(f"{method} {path}: {response.status_code} {detail}")
        return response.json() if response.content else None

    def identity(self) -> str:
        """The workspace the key is bound to, by id, for saying where a change is about to land."""
        return str(self.call("GET", "/identity/me/access").get("workspace_id"))

    def model(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            page = self.call("GET", "/objects", params={"limit": 200, **({"cursor": cursor} if cursor else {})})
            if isinstance(page, list):
                return page
            items += page["items"]
            cursor = page.get("next_cursor")
            if not cursor:
                return items


def fetch_model(*, api_key: str | None = None, api_base: str | None = None) -> list[dict[str, Any]]:
    """The data model of the workspace a platform API key is bound to."""
    return Workspace(api_key=api_key, api_base=api_base).model()


# ---- Making the workspace hold a file's model --------------------------------------------------------------------


class ModelStore(typing.Protocol):
    """What an apply needs of a workspace: its model, and requests to change it."""

    def model(self) -> list[dict[str, Any]]: ...

    def call(self, method: str, path: str, **kwargs: Any) -> Any: ...


@dataclasses.dataclass(frozen=True)
class Step:
    """One request of an apply, and what it does in words."""

    summary: str
    method: str
    path: str
    body: dict[str, Any] | None = None


_LINK_TYPES = ("object", "objects")


def plan_apply(
    wanted: list[dict[str, Any]], live: list[dict[str, Any]], *, prune: bool = False
) -> tuple[list[Step], list[str]]:
    """The requests that turn ``live`` into ``wanted``, in order, and what stands in the way.

    A new type is created with its values first and given its links in a second
    request, once every type a link may hold exists. A type the file leaves out stays
    unless ``prune``; the platform itself refuses to delete one that still has records.

    The second list is what no request can do: a standard type that is missing, a type
    whose origin differs, a ``between`` that would change shape. Nothing is applied
    while it is not empty.
    """
    have = {t["name"]: t for t in live}
    steps: list[Step] = []
    problems: list[str] = []
    after_create: dict[str, dict[str, Any]] = {}

    def between_of(t: dict[str, Any]) -> dict[str, Any] | None:
        return next((a for a in t["attributes"] if a["type"] == "between"), None)

    # A type whose records sit between two others is created after the types it connects.
    for t in sorted((t for t in wanted if t["name"] not in have), key=lambda t: between_of(t) is not None):
        slug = t["name"]
        if t["template"]:
            problems.append(
                f"{slug}: a standard type ({t['template']}) the workspace does not have; add it in the platform"
            )
            continue
        first = [a for a in t["attributes"] if a["type"] not in _LINK_TYPES]
        if any(a["locked"] for a in t["attributes"]):
            problems.append(f"{slug}: only the platform's standard types have locked fields")
            continue
        body = {k: t[k] for k in ("name", "singular", "plural", "description", "icon")} | {"attributes": first}
        steps.append(Step(f"create type {slug} ({t['plural']})", "POST", "/objects", body))
        after_create[slug] = {**t, "attributes": first, "stats": [], "active": True}

    for t in wanted:
        slug = t["name"]
        old = have.get(slug) or after_create.get(slug)
        if old is None:
            continue
        for key in ("kind", "template", "template_version"):
            if t[key] != old[key]:
                problems.append(f"{slug}: {key} is {old[key]!r} in the workspace and cannot be set to {t[key]!r}")
        before, now = between_of(old), between_of(t)
        shape = lambda a: a and {k: v for k, v in a.items() if k not in ("title", "description")}  # noqa: E731
        if shape(before) != shape(now):
            problems.append(f"{slug}: what its records sit between cannot change once the type exists")
        body = {k: t[k] for k in ("singular", "plural", "description", "icon", "active") if t[k] != old[k]}
        if t["attributes"] != old["attributes"]:
            body["attributes"] = t["attributes"]
        if t["stats"] != old["stats"]:
            body["stats"] = t["stats"]
        if body:
            what = "its links and totals" if slug in after_create else ", ".join(body)
            steps.append(Step(f"update type {slug}: {what}", "PATCH", f"/objects/{slug}", body))

    wanted_slugs = {t["name"] for t in wanted}
    for slug, t in have.items():
        if slug in wanted_slugs:
            continue
        if not prune:
            continue
        if t["template"]:
            problems.append(f"{slug}: a standard type cannot be deleted; switch it off with active=False instead")
        else:
            steps.append(Step(f"delete type {slug} ({t['plural']})", "DELETE", f"/objects/{slug}"))
    return steps, problems


def apply_model(
    wanted: list[dict[str, Any]],
    workspace: ModelStore,
    *,
    prune: bool = False,
    on_step: typing.Callable[[Step], None] | None = None,
) -> list[str]:
    """Make the workspace hold ``wanted``. Returns what still differs afterwards (ideally nothing).

    Stops at the first request the platform refuses, leaving the earlier ones applied;
    every step is safe to run again, so a second apply continues where the first stopped.
    """
    steps, problems = plan_apply(wanted, workspace.model(), prune=prune)
    if problems:
        raise DataModelError("cannot apply:\n" + "\n".join(f"  {p}" for p in problems))
    for step in steps:
        if on_step:
            on_step(step)
        workspace.call(step.method, step.path, **({"json": step.body} if step.body is not None else {}))
    left = diff_models(wanted, workspace.model())
    # A type the file leaves out is left in place on purpose unless pruning.
    return left if prune else [line for line in left if not line.startswith("- type ")]
