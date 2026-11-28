"""A workspace's data model as Python: one dataclass per record type.

The Rebase Platform holds a workspace's data model as JSON: each record type with its
fields, the links it holds to other types and the totals it computes. This module is
the same model written as code, so it can live in a Git repository, and the two
directions between them:

- ``render_model`` writes the Python file for a model read from the platform
  (``rebase datamodel pull``);
- ``load_model`` reads a Python file back into the platform's JSON, by parsing it:
  a model file is never run, so one that came from a repository is safe to read;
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

import ast
import dataclasses
import json
import keyword
import os
import re
import typing
from pathlib import Path
from typing import Any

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
#
# A model file is read, never run. It is parsed and only what a model is made of is
# accepted: record-type classes whose body is annotated fields assigned one of the
# helpers above, with plain literals as arguments. That keeps a file a description
# rather than a program, and lets a server read a file from a repository without
# executing code it was sent.

_VALUE_TYPES = {
    "str": "text",
    "float": "number",
    "int": "number",
    "bool": "boolean",
    "date": "date",
    "datetime": "timestamp",
    "Geometry": "geometry",
}
_HELPERS = ("field", "select", "link", "links", "part", "parts", "between", "total")
_HELPER_POSITIONAL = {"select": ("title", "options"), "total": ("sum",)}
_HELPER_KEYWORDS = {
    "field": {"description", "locked", "inherit", "slug"},
    "select": {"description", "locked", "inherit", "slug"},
    "link": {"description", "locked", "targets", "slug"},
    "between": {"directed", "ends", "description", "locked", "targets", "slug"},
    "total": set(),
}
_TYPE_KEYWORDS = {"singular", "plural", "icon", "description", "standard", "template_version", "active"}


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


class _Reader:
    """One model file being read: its source, and where in it a complaint points."""

    def __init__(self, source: str, filename: str) -> None:
        self.filename = filename
        try:
            self.tree = ast.parse(source, filename=filename)
        except SyntaxError as exc:
            raise DataModelError(f"{filename}:{exc.lineno}: {exc.msg}") from exc
        # What each helper is called here: `from rebase.datamodel import field as f`.
        self.helpers: dict[str, str] = {}
        self.modules: set[str] = set()
        for node in self.tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "rebase.datamodel":
                for alias in node.names:
                    self.helpers[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "rebase.datamodel" and alias.asname:
                        self.modules.add(alias.asname)

    def fail(self, node: ast.AST, message: str) -> typing.NoReturn:
        raise DataModelError(f"{self.filename}:{getattr(node, 'lineno', '?')}: {message}")

    def helper(self, func: ast.expr) -> str | None:
        """Which of this module's helpers a call names, if any."""
        if isinstance(func, ast.Name):
            return self.helpers.get(func.id)
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in self.modules:
            return func.attr
        return None

    def literal(self, node: ast.expr, what: str) -> Any:
        try:
            return ast.literal_eval(node)
        except ValueError:
            self.fail(node, f"{what} must be written out as a plain value, not computed")

    def arguments(self, call: ast.Call, what: str) -> tuple[list[Any], dict[str, Any]]:
        if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
            self.fail(call, f"{what}: arguments are written out one by one, without * or **")
        positional = [self.literal(a, what) for a in call.args]
        keywords = {str(k.arg): self.literal(k.value, f"{what}: {k.arg}") for k in call.keywords}
        return positional, keywords

    # -- annotations

    def alternatives(self, node: ast.expr) -> list[str | None]:
        """The names an annotation offers: ``A | B | None`` -> ``["A", "B", None]``."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return self.alternatives(node.left) + self.alternatives(node.right)
        if isinstance(node, ast.Constant) and node.value is None:
            return [None]
        if isinstance(node, ast.Constant) and isinstance(node.value, str):  # a quoted forward reference
            try:
                return self.alternatives(ast.parse(node.value, mode="eval").body)
            except SyntaxError:
                self.fail(node, f"{node.value!r} is not a type")
        if isinstance(node, ast.Name):
            return [node.id]
        if isinstance(node, ast.Attribute):  # datetime.date
            return [node.attr]
        self.fail(node, "an annotation is a type, a union of types with |, list[...] or tuple[A, B]")

    def subscript(self, node: ast.expr, container: str) -> ast.expr | None:
        """The inside of ``list[...]`` or ``tuple[...]``, when the annotation is one."""
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == container:
            return node.slice
        return None

    def targets(self, names: list[str | None], slugs: dict[str, str], node: ast.AST, where: str) -> list[str] | None:
        """The record types an annotation names, by slug; None for ``Record`` (any type)."""
        out: list[str] = []
        for name in names:
            if name == "Record":
                return None
            if name is None or name not in slugs:
                self.fail(node, f"{where}: {name} is not a record type declared in this file")
            out.append(slugs[name])
        return out

    # -- one attribute

    def attribute(self, owner: str, stmt: ast.AnnAssign, slugs: dict[str, str]) -> tuple[str, dict[str, Any]]:
        """``("attribute", {...})`` or ``("total", {...})`` for one line of a class."""
        name = stmt.target.id if isinstance(stmt.target, ast.Name) else "?"
        where = f"{owner}.{name}"
        call = stmt.value
        helper = self.helper(call.func) if isinstance(call, ast.Call) else None
        if not isinstance(call, ast.Call) or helper not in _HELPERS:
            self.fail(
                stmt,
                f"{where}: assign field(), select(), link(), links(), part(), parts(), between() or total(), "
                "imported from rebase.datamodel",
            )
        positional, keywords = self.arguments(call, where)
        names = _HELPER_POSITIONAL.get(helper, ("title",))
        if len(positional) > len(names):
            self.fail(call, f"{where}: {helper}() takes {', '.join(names)} and keywords")
        given = dict(zip(names, positional, strict=False)) | keywords
        allowed = _HELPER_KEYWORDS["link" if helper in ("link", "links", "part", "parts") else helper]
        unknown = set(given) - allowed - set(names)
        missing = [n for n in names if n not in given]
        if unknown or missing:
            problem = f"does not take {', '.join(sorted(unknown))}" if unknown else f"needs {', '.join(missing)}"
            self.fail(call, f"{where}: {helper}() {problem}")

        if helper == "total":
            return "total", {"name": name, "sum": given["sum"]}

        annotation = stmt.annotation
        common = {
            "slug": given.get("slug") or name,
            "title": given["title"],
            "description": given.get("description"),
            "locked": given.get("locked", False),
        }
        if helper in ("field", "select"):
            names_ = self.alternatives(annotation)
            inner = [n for n in names_ if n is not None]
            if len(inner) != 1 or inner[0] not in _VALUE_TYPES:
                self.fail(
                    stmt,
                    f"{where}: a field is annotated str, float, bool, date, datetime or Geometry, "
                    "with | None when optional",
                )
            required = None not in names_
            inherit = given.get("inherit", False)
            if helper == "select":
                if inner[0] != "str":
                    self.fail(stmt, f"{where}: a select is annotated str")
                return "attribute", _attribute(
                    **common, type="select", required=required, options=given["options"], inherit=inherit
                )
            return "attribute", _attribute(**common, type=_VALUE_TYPES[inner[0]], required=required, inherit=inherit)

        spelled = given.get("targets")
        if helper in ("link", "links", "part", "parts"):
            relation = "part" if helper.startswith("part") else "reference"
            if helper.endswith("s"):
                held = self.subscript(annotation, "list")
                if held is None:
                    self.fail(stmt, f"{where}: {helper}() is annotated list[...]")
                targets = spelled if spelled is not None else self.targets(self.alternatives(held), slugs, stmt, where)
                return "attribute", _attribute(**common, type="objects", targets=targets, relation=relation)
            names_ = self.alternatives(annotation)
            inner = [n for n in names_ if n is not None]
            targets = spelled if spelled is not None else self.targets(list(inner), slugs, stmt, where)
            return "attribute", _attribute(
                **common, type="object", required=None not in names_, targets=targets, relation=relation
            )

        sides = self.subscript(annotation, "tuple")
        if not isinstance(sides, ast.Tuple) or len(sides.elts) != 2:
            self.fail(stmt, f"{where}: between() is annotated tuple[A, B]")
        first, second = sides.elts
        directed = given.get("directed", False)
        if given.get("ends") is None:
            targets = spelled if spelled is not None else self.targets(self.alternatives(first), slugs, stmt, where)
            return "attribute", _attribute(**common, type="between", required=True, targets=targets, directed=directed)
        if len(given["ends"]) != 2:
            self.fail(call, f"{where}: ends names the two positions")
        ends = [
            {"title": title, "targets": self.targets(self.alternatives(side), slugs, stmt, where)}
            for title, side in zip(given["ends"], (first, second), strict=True)
        ]
        return "attribute", _attribute(
            **common, type="between", required=True, targets=spelled, directed=directed, ends=ends
        )

    # -- the file

    def model(self) -> list[dict[str, Any]]:
        declared: list[tuple[ast.ClassDef, dict[str, Any]]] = []
        for node in self.tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            calls = [d for d in node.decorator_list if isinstance(d, ast.Call) and self.helper(d.func) == "record_type"]
            if not calls:
                continue
            positional, keywords = self.arguments(calls[0], f"{node.name}: record_type()")
            unknown = set(keywords) - _TYPE_KEYWORDS - {"slug"}
            if len(positional) > 1 or unknown:
                self.fail(calls[0], f"{node.name}: record_type() takes the slug and keywords, not {sorted(unknown)}")
            slug = positional[0] if positional else keywords.get("slug")
            if not isinstance(slug, str) or "singular" not in keywords or "plural" not in keywords:
                self.fail(calls[0], f"{node.name}: record_type() needs the slug, singular and plural")
            standard = keywords.get("standard")
            declared.append(
                (
                    node,
                    {
                        "name": slug,
                        "singular": keywords["singular"],
                        "plural": keywords["plural"],
                        "description": keywords.get("description"),
                        "icon": keywords.get("icon"),
                        "kind": "standard" if standard else "custom",
                        "template": standard,
                        "template_version": keywords.get("template_version"),
                        "active": keywords.get("active", True),
                    },
                )
            )
        slugs = {node.name: head["name"] for node, head in declared}
        model = []
        for node, head in declared:
            attributes, stats = [], []
            for stmt in node.body:
                if isinstance(stmt, ast.Pass) or (
                    isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)  # a docstring
                ):
                    continue
                if not isinstance(stmt, ast.AnnAssign) or stmt.value is None:
                    self.fail(stmt, f"{node.name}: a record type holds fields only, each `name: type = helper(...)`")
                kind, read = self.attribute(node.name, stmt, slugs)
                (stats if kind == "total" else attributes).append(read)
            model.append({**head, "attributes": attributes, "stats": stats})
        return model


def load_model_source(source: str, *, filename: str = "datamodel.py") -> list[dict[str, Any]]:
    """Read a model file's text: the record types it declares, as the platform's JSON, in file order.

    The text is parsed, not run, so it is safe to read a file that came from somewhere else.
    """
    return _Reader(source, filename).model()


def load_model(path: str | Path) -> list[dict[str, Any]]:
    """Read a model file: the record types it declares, as the platform's JSON, in file order."""
    path = Path(path)
    return load_model_source(path.read_text(encoding="utf-8"), filename=str(path))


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
        # Imported here: reading, writing and comparing models needs nothing beyond the standard library.
        import requests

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
