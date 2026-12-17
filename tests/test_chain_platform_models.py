"""Which model a step of a chain was: its name and version from the model's folder, and the
folder's fingerprint."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

import rebase as rb
from rebase import copied
from rebase.chain_platform.models import recorded_chain, step_model
from tests.chain_platform_fakes import Bounds

MODEL_SOURCE = """import rebase as rb


class ValidateDemo(rb.Validator):
    id = "demo"
    title = "Demo"

    def validate(self, series, context):
        return rb.CleaningResult(series, rb.empty_flags())
"""


@pytest.fixture
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repository with one copied model, ``models/validate_demo``; gives the folder and the class."""
    folder = tmp_path / "models" / "validate_demo"
    folder.mkdir(parents=True)
    (tmp_path / "models" / "__init__.py").write_text("")
    (folder / "__init__.py").write_text("from .model import ValidateDemo\n")
    (folder / "model.py").write_text(MODEL_SOURCE)
    (folder / "README.md").write_text("# Validate demo\n")
    (folder / "model.toml").write_text('name = "validate-demo"\nversion = "1.2.0"\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in [name for name in sys.modules if name == "models" or name.startswith("models.")]:
        monkeypatch.delitem(sys.modules, name)
    module = importlib.import_module("models.validate_demo")
    yield folder, module.ValidateDemo
    for name in [name for name in sys.modules if name == "models" or name.startswith("models.")]:
        sys.modules.pop(name, None)


def test_a_copied_model_is_named_with_its_version_and_its_folders_fingerprint(demo):
    folder, kind = demo
    first = step_model(kind())
    assert first == {
        "name": "validate-demo",
        "version": "1.2.0",
        "fingerprint": copied.fingerprint(copied.read_files(folder)),
    }
    assert first is not None and len(first["fingerprint"] or "") == 40
    (folder / "model.py").write_text(MODEL_SOURCE + "\n# changed\n")
    changed = step_model(kind())
    assert changed is not None and changed["fingerprint"] != first["fingerprint"]


def test_a_model_folder_that_does_not_say_its_name_or_version_gives_none_for_them(demo):
    folder, kind = demo
    (folder / "model.toml").write_text("")
    found = step_model(kind())
    assert found is not None
    assert (found["name"], found["version"]) == (None, None)
    assert found["fingerprint"] == copied.fingerprint(copied.read_files(folder))


def test_a_model_toml_that_cannot_be_read_still_gives_the_fingerprint(demo):
    folder, kind = demo
    (folder / "model.toml").write_text("name = [unfinished")
    found = step_model(kind())
    assert found is not None
    assert (found["name"], found["version"]) == (None, None)
    assert found["fingerprint"] is not None


def test_a_folder_whose_fingerprint_cannot_be_taken_keeps_name_and_version(demo):
    folder, kind = demo
    (folder / "link.md").symlink_to(folder / "README.md")  # a model holds plain files: read_files refuses a link
    assert step_model(kind()) == {"name": "validate-demo", "version": "1.2.0", "fingerprint": None}


def test_a_validator_outside_a_model_folder_has_no_model():
    assert step_model(Bounds()) is None


def test_a_validator_without_a_file_has_no_model(monkeypatch):
    made = type("Made", (rb.Validator,), {"id": "made", "title": "Made", "__module__": "made_in_a_notebook"})
    assert step_model(made()) is None


def test_the_recorded_chain_is_the_chains_own_data_with_each_steps_model(demo):
    _, kind = demo
    chain = rb.ModelChain([kind(name="a"), Bounds(name="b", max_value=3)], name="c", quantity="wind-speed")
    recorded = recorded_chain(chain)
    assert recorded["steps"][0].pop("model") == step_model(kind())
    assert recorded == chain.to_dict()
    assert "model" not in recorded["steps"][1]


def test_a_repository_root_with_a_model_toml_is_not_a_models_folder(tmp_path, monkeypatch):
    """A validator written in a file at the top of a repository that happens to hold a
    ``model.toml``: the repository is not read and the step has no model."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / "model.toml").write_text('name = "my-thing"\nversion = "0.1.0"\n')
    (tmp_path / "own_chain_validators.py").write_text(MODEL_SOURCE)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "own_chain_validators", raising=False)
    module = importlib.import_module("own_chain_validators")
    try:
        assert step_model(module.ValidateDemo()) is None
    finally:
        sys.modules.pop("own_chain_validators", None)
