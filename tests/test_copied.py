from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rebase import copied
from rebase.cli import app

runner = CliRunner()
MODEL = '"""A check."""\n\n\ndef one():\n    return 1\n\n\ndef two():\n    return 2\n\n\ndef three():\n    return 3\n'


def git(root: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
    return subprocess.run(
        ["git", *identity, *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(root: Path) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-qm", "x")
    return git(root, "rev-parse", "HEAD")


class Ours:
    """A stand-in for the rebase-models repository."""

    def __init__(self, root: Path) -> None:
        self.root, self.folder = root, root / "validators" / "a_check"
        self.folder.mkdir(parents=True)
        git(root, "init", "-q")
        self.index: dict = {"a-check": {}}

    def release(self, version: str, model: str, *, drop: str | None = None, supported: bool = True) -> None:
        for name, text in (
            ("__init__.py", ""),
            ("model.py", model),
            ("notes.md", "notes\n"),
            ("model.toml", f'name = "a-check"\nversion = "{version}"\ndependencies = ["polars>=1.30"]\n'),
        ):
            (self.folder / name).write_text(text)
        if drop:
            (self.folder / drop).unlink()
        at = commit(self.root)
        self.index["a-check"][version] = {
            "fingerprint": git(self.root, "rev-parse", "HEAD:validators/a_check"),
            "path": "validators/a_check",
            "commit": at,
            "supported": supported,
        }
        self.save()

    def save(self) -> None:
        (self.root / "releases.json").write_text(json.dumps(self.index))


@pytest.fixture
def ours(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Ours:
    (tmp_path / "ours").mkdir()
    made = Ours(tmp_path / "ours")
    made.release("1.0.0", MODEL)
    monkeypatch.setenv(copied.SOURCE_ENV, str(made.root))
    return made


@pytest.fixture
def theirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ours: Ours) -> Path:
    """A customer's repository with version 1.0.0 added and committed."""
    root = tmp_path / "theirs"
    root.mkdir()
    git(root, "init", "-q")
    monkeypatch.chdir(root)
    result = runner.invoke(app, ["add", "a-check"])
    assert result.exit_code == 0, result.output
    assert "Added a-check 1.0.0 to models/a_check" in result.output
    assert "Needs: polars>=1.30" in result.output
    commit(root)
    return root


def statuses() -> list[tuple[str, str | None, str | None]]:
    result = runner.invoke(app, ["status", "--json"])
    assert result.exit_code == 0, result.output
    return [(item["status"], item["version"], item["latest"]) for item in json.loads(result.output)]


def edit(root: Path, old: str, new: str) -> Path:
    path = root / "models" / "a_check" / "model.py"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    return path


def test_a_copy_has_gits_fingerprint_and_is_recognised(theirs: Path, ours: Ours) -> None:
    expected = ours.index["a-check"]["1.0.0"]["fingerprint"]
    assert git(theirs, "rev-parse", "HEAD:models/a_check") == expected
    assert (theirs / "models" / "__init__.py").exists()
    assert statuses() == [("supported", "1.0.0", "1.0.0")]


def test_the_fingerprint_follows_gits_order_of_names(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    folder = tmp_path / "m"
    for name in ("a/x.py", "a.py", "a-b.py", "Z.md", "deep/er/y.py", "å.txt"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(name)
    (folder / "run.sh").write_text("true\n")
    (folder / "run.sh").chmod(0o755)
    commit(tmp_path)
    (folder / "__pycache__").mkdir()
    (folder / "__pycache__" / "x.pyc").write_bytes(b"1")
    assert copied.fingerprint(copied.read_files(folder)) == git(tmp_path, "rev-parse", "HEAD:m")


def test_windows_line_endings_are_not_a_change(theirs: Path) -> None:
    path = theirs / "models" / "a_check" / "model.py"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert statuses()[0][0] == "supported"


def test_a_changed_copy_and_one_of_your_own(theirs: Path) -> None:
    edit(theirs, "return 1", "return 10")
    (theirs / "models" / "mine").mkdir()
    (theirs / "models" / "mine" / "model.py").write_text("x = 1\n")
    assert statuses() == [("modified", "1.0.0", "1.0.0"), ("custom", None, None)]
    edit(theirs, "return 10", "return 1")
    assert statuses()[0] == ("supported", "1.0.0", "1.0.0")


def test_an_unchanged_copy_that_is_too_old(theirs: Path, ours: Ours) -> None:
    ours.index["a-check"]["1.0.0"]["supported"] = False
    ours.save()
    assert statuses()[0][0] == "outdated"


def test_update_of_an_unchanged_copy_is_the_new_release(theirs: Path, ours: Ours) -> None:
    ours.release("1.1.0", MODEL.replace("return 3", "return 33"), drop="notes.md")
    assert statuses() == [("supported", "1.0.0", "1.1.0")]
    result = runner.invoke(app, ["update"])
    assert result.exit_code == 0, result.output
    assert "Updated a_check 1.0.0 → 1.1.0" in result.output
    assert not (theirs / "models" / "a_check" / "notes.md").exists()
    assert statuses() == [("supported", "1.1.0", "1.1.0")]
    assert "already the latest" in runner.invoke(app, ["update"]).output


def test_update_keeps_your_changes(theirs: Path, ours: Ours) -> None:
    path = edit(theirs, "return 1\n", "return 10\n")
    commit(theirs)
    ours.release("1.1.0", MODEL.replace("return 3", "return 33"))
    result = runner.invoke(app, ["update", "a-check"])
    assert result.exit_code == 0, result.output
    assert "with your changes kept" in result.output
    assert "return 10\n" in path.read_text()
    assert "return 33\n" in path.read_text()
    assert statuses() == [("modified", "1.1.0", "1.1.0")]


def test_the_same_lines_changed_by_both_is_a_conflict(theirs: Path, ours: Ours) -> None:
    path = edit(theirs, "return 3", "return 30")
    commit(theirs)
    ours.release("1.1.0", MODEL.replace("return 3", "return 33"))
    result = runner.invoke(app, ["update"])
    assert result.exit_code == 1
    assert "Conflict in model.py" in result.output
    text = path.read_text()
    assert "<<<<<<< yours" in text
    assert ">>>>>>> a-check 1.1.0" in text


def test_a_file_we_dropped_and_you_changed_is_a_conflict_and_kept(theirs: Path, ours: Ours) -> None:
    notes = theirs / "models" / "a_check" / "notes.md"
    notes.write_text("my notes\n")
    commit(theirs)
    ours.release("1.1.0", MODEL, drop="notes.md")
    result = runner.invoke(app, ["update"])
    assert result.exit_code == 1
    assert "Conflict in notes.md" in result.output
    assert notes.read_text() == "my notes\n"


def test_a_file_of_your_own_survives_an_update(theirs: Path, ours: Ours) -> None:
    extra = theirs / "models" / "a_check" / "extra.py"
    extra.write_text("y = 2\n")
    commit(theirs)
    ours.release("1.1.0", MODEL.replace("return 3", "return 33"))
    assert runner.invoke(app, ["update"]).exit_code == 0
    assert extra.read_text() == "y = 2\n"


def test_update_does_not_touch_what_is_not_committed(theirs: Path, ours: Ours) -> None:
    path = edit(theirs, "return 1\n", "return 10\n")
    ours.release("1.1.0", MODEL.replace("return 3", "return 33"))
    result = runner.invoke(app, ["update"])
    assert result.exit_code == 1
    assert "not committed" in result.output
    assert "return 33" not in path.read_text()
    assert runner.invoke(app, ["update", "--force"]).exit_code == 0
    assert "return 33" in path.read_text()


def test_add_refuses_what_it_cannot_do(theirs: Path) -> None:
    for spec, said in (
        ("a-check", "already exists"),
        ("b-check", 'there is no model "b-check". Available: a-check'),
        ("a-check@2.0.0", "already exists"),
        ("../evil", "is not a model's name"),
    ):
        result = runner.invoke(app, ["add", spec])
        if spec == "a-check@2.0.0":
            assert "has no version 2.0.0" in result.output
        else:
            assert said in result.output
        assert result.exit_code == 1


def test_add_an_older_version_and_list(theirs: Path, ours: Ours) -> None:
    ours.release("1.1.0", MODEL.replace("return 3", "return 33"))
    assert runner.invoke(app, ["add", "a-check@1.0.0", "--directory", "other"]).exit_code == 0
    assert "return 3\n" in (theirs / "other" / "a_check" / "model.py").read_text()
    listed = runner.invoke(app, ["add"]).output
    assert "a-check" in listed and "1.1.0" in listed and "validators" in listed


def test_files_that_do_not_match_their_fingerprint_are_refused(theirs: Path, ours: Ours) -> None:
    ours.release("1.1.0", MODEL.replace("return 3", "return 33"))
    ours.index["a-check"]["1.1.0"]["fingerprint"] = "0" * 40
    ours.save()
    result = runner.invoke(app, ["update"])
    assert result.exit_code == 1
    assert "does not have the fingerprint" in result.output
    assert statuses()[0][0] == "supported"


def test_without_the_network_it_says_so(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import requests

    def offline(*args: object, **kwargs: object) -> None:
        raise requests.ConnectionError("no route")

    monkeypatch.delenv(copied.SOURCE_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(requests, "get", offline)
    result = runner.invoke(app, ["add", "a-check"])
    assert result.exit_code == 1
    assert "could not reach rebase-energy/rebase-models on GitHub" in result.output


def test_add_copies_all_or_nothing(theirs: Path) -> None:
    result = runner.invoke(app, ["add", "a-check", "b-check", "-d", "other"])
    assert result.exit_code == 1
    assert not (theirs / "other").exists()


@pytest.mark.parametrize(("answer", "read_at"), [("c" * 40 + "\trefs/heads/main\n", "c" * 40), ("", "main")])
def test_the_list_is_read_at_the_newest_commit(monkeypatch: pytest.MonkeyPatch, answer: str, read_at: str) -> None:
    import requests

    seen: list[str] = []

    class Response:
        content = b"{}"

        def raise_for_status(self) -> None: ...

    def get(url: str, **kwargs: object) -> Response:
        seen.append(url)
        return Response()

    monkeypatch.delenv(copied.SOURCE_ENV, raising=False)
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=answer))
    copied.Library()
    assert seen == [f"https://raw.githubusercontent.com/rebase-energy/rebase-models/{read_at}/releases.json"]


def test_leftovers_of_a_removed_copy_are_not_in_the_way(theirs: Path) -> None:
    cache = theirs / "other" / "a_check" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "model.pyc").write_bytes(b"1")
    result = runner.invoke(app, ["add", "a-check", "-d", "other"])
    assert result.exit_code == 0, result.output
