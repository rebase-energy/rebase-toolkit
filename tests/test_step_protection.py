"""Protecting long steps: ``resume_from_snapshot=`` and ``snapshot_every_min=`` on
``@project.step`` / ``rb.step``. Off by default; written into the step's node of
the workflow's step graph only when declared, so a graph without them is the graph
deployed before they existed; steps only, never the items of ``step.map``."""

from __future__ import annotations

import json
from typing import Any

import pytest

import rebase as rb
from rebase.client import SNAPSHOT_MIN_EVERY_MIN
from tests.test_client import _compiled_graph


def square(x: int) -> int:
    return x * x


def test_the_options_are_off_by_default_and_recorded_when_declared() -> None:
    project = rb.project("protected")
    plain = project.step()(square)
    protected = project.step(resume_from_snapshot=True)(square)
    every = project.step(resume_from_snapshot=True, snapshot_every_min=20)(square)
    public = rb.step(resume_from_snapshot=True, snapshot_every_min=5)(square)
    public_plain = rb.step(square)

    assert (plain.resume_from_snapshot, plain.snapshot_every_min) == (False, None)
    assert (protected.resume_from_snapshot, protected.snapshot_every_min) == (True, None)
    assert (every.resume_from_snapshot, every.snapshot_every_min) == (True, 20)
    assert (public.resume_from_snapshot, public.snapshot_every_min) == (True, 5)
    assert (public_plain.resume_from_snapshot, public_plain.snapshot_every_min) == (False, None)
    assert SNAPSHOT_MIN_EVERY_MIN == 5


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"resume_from_snapshot": True, "snapshot_every_min": 4}, "at least 5"),
        ({"resume_from_snapshot": True, "snapshot_every_min": 0}, "at least 5"),
        ({"resume_from_snapshot": True, "snapshot_every_min": 7.5}, "whole number"),
        ({"resume_from_snapshot": True, "snapshot_every_min": "15"}, "whole number"),
        ({"resume_from_snapshot": True, "snapshot_every_min": True}, "whole number"),
        ({"snapshot_every_min": 15}, "only meaningful with resume_from_snapshot=True"),
        ({"resume_from_snapshot": False, "snapshot_every_min": 15}, "only meaningful"),
        ({"resume_from_snapshot": "yes"}, "True or False"),
        ({"resume_from_snapshot": 1}, "True or False"),
    ],
)
def test_bad_options_fail_at_the_decorator(options: dict[str, Any], message: str) -> None:
    project = rb.project("protected")
    with pytest.raises(ValueError, match=message):
        project.step(**options)
    with pytest.raises(ValueError, match=message):
        rb.step(**options)
    with pytest.raises(ValueError, match=message):
        rb.Step(square, project="default", **options)


def test_the_promise_is_in_the_decorators_docstring() -> None:
    promise = (
        '"This step may be resumed from a snapshot up to N minutes old after its sandbox is lost. Everything it '
        "did since then runs again: writes, external calls, log lines. Connections and transfers open at that "
        'moment fail, and the step must retry them."'
    )
    for decorator in (rb.Project.step, rb.step):
        assert promise in " ".join((decorator.__doc__ or "").split()), decorator


def test_nodes_carry_the_options_only_when_declared_and_never_on_a_map(monkeypatch) -> None:
    def build(project: Any) -> None:
        @project.step(name="plain")
        def plain() -> list:
            return ["a", "b"]

        @project.step(name="long", resume_from_snapshot=True, snapshot_every_min=30)
        def long(site: str) -> dict:
            return {"site": site}

        @project.step(name="default_every", resume_from_snapshot=True)
        def default_every() -> int:
            return 1

        @project.workflow(name="w")
        def w() -> dict:
            sites = plain()
            return {"one": long("x"), "each": long.map(sites), "other": default_every()}

    nodes = {node["node_key"]: node for node in _compiled_graph(monkeypatch, build)["nodes"]}
    assert not {"resume_from_snapshot", "snapshot_every_min"} & nodes["plain"].keys()
    assert (nodes["long"]["resume_from_snapshot"], nodes["long"]["snapshot_every_min"]) == (True, 30)
    assert nodes["default_every"]["resume_from_snapshot"] is True
    assert "snapshot_every_min" not in nodes["default_every"]
    mapped = nodes["long_2"]
    assert mapped["kind"] == "map"
    assert not {"resume_from_snapshot", "snapshot_every_min"} & mapped.keys()


def test_a_graph_without_the_options_is_the_graph_of_before(monkeypatch) -> None:
    """A workflow none of whose steps opts in compiles to the same bytes with the options declared off."""

    def build(declared: bool) -> Any:
        def build_project(project: Any) -> None:
            options: dict[str, Any] = {"resume_from_snapshot": False} if declared else {}

            @project.step(name="a", retries=2, **options)
            def a() -> int:
                return 1

            @project.workflow(name="w")
            def w() -> dict:
                return {"a": a()}

        return build_project

    before = _compiled_graph(monkeypatch, build(False))
    after = _compiled_graph(monkeypatch, build(True))
    assert json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)
