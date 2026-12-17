"""Which model a step of a chain was, for the run's record.

A model copied into a repository with ``rebase add`` lives in a folder of its own with a
``model.toml`` (``rebase.copied``). A step whose validator's class is defined in such a
folder is recorded with the model's name and version, as that file says them, and the
folder's fingerprint. Nothing is looked up over the network and nothing is judged here:
whether a fingerprint is a supported release is the catalog's answer.

A first version, open to change.
"""

from __future__ import annotations

import inspect
import tomllib
from pathlib import Path
from typing import Any

from rebase.copied import fingerprint, read_files
from rebase.validation import ModelChain, Validator

MODEL_FILE = "model.toml"


def step_model(model: Validator) -> dict[str, str | None] | None:
    """The model a validator is, as ``name``, ``version`` and ``fingerprint``, or None for a
    validator whose class is not defined in a model's folder (one written in the
    repository itself, in a notebook, or on the spot).

    ``name`` and ``version`` are None when the folder's ``model.toml`` does not say them or
    cannot be read; ``fingerprint`` is None when the folder's cannot be taken.
    """
    try:
        source = inspect.getsourcefile(type(model))
    except (TypeError, OSError):  # a class without a file: made in a notebook cell or on the spot
        return None
    if not source:
        return None
    folder = Path(source).parent
    described = folder / MODEL_FILE
    # The top of a repository is not a model's folder, also when it holds a ``model.toml``:
    # taking its fingerprint would read the whole repository.
    if not described.is_file() or (folder / ".git").exists():
        return None
    try:
        data: dict[str, Any] = tomllib.loads(described.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # unreadable, not UTF-8 or not TOML
        data = {}
    try:
        found: str | None = fingerprint(read_files(folder))
    except Exception:  # a folder that holds a link, or a file that cannot be read
        found = None
    return {"name": _text(data.get("name")), "version": _text(data.get("version")), "fingerprint": found}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def recorded_chain(chain: ModelChain) -> dict[str, Any]:
    """The chain as a run records it: ``chain.to_dict()``, each step also saying which model
    it was (``model``) when its validator is one."""
    data = chain.to_dict()
    for step, model in zip(data["steps"], chain.models, strict=True):
        described = step_model(model)
        if described is not None:
            step["model"] = described
    return data
