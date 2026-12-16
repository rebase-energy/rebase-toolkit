"""Models copied into your own repository: ``rebase add``, ``rebase update``, ``rebase status``.

A model from the ``rebase-models`` repository is not installed as a package. Its folder is
copied into yours, and the code is yours to read and change. Each release has a fingerprint
made from the files alone, so a copy can be recognised later, and an update is a three-way
merge between the release a copy started as, the new release, and the copy as it is now.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import requests

REPOSITORY = "rebase-energy/rebase-models"
#: Another GitHub repository (``owner/name``), or the path of a local clone.
SOURCE_ENV = "REBASE_MODELS_SOURCE"
DEFAULT_DIRECTORY = "models"
TIMEOUT_SECONDS = 30

Status = Literal["supported", "outdated", "modified", "custom"]

# Made by tools while working, and never part of a model.
_IGNORED = {"__pycache__", ".pytest_cache", ".ruff_cache", ".ipynb_checkpoints", ".DS_Store"}
_NAME = re.compile(r"[a-z][a-z0-9]*(-[a-z0-9]+)*")
_COMMIT = re.compile(r"[0-9a-f]{40}")


class CopiedModelError(Exception):
    """Something that keeps a model from being added or updated, as a sentence."""


# --- Fingerprints

#: A model's files: path inside its folder -> content and whether it can be executed.
Files = dict[str, tuple[bytes, bool]]


def _git_object(kind: str, content: bytes) -> bytes:
    return hashlib.sha1(f"{kind} {len(content)}\0".encode() + content, usedforsecurity=False).digest()


def fingerprint(files: Files) -> str:
    """Git's tree hash of the files: what ``git rev-parse HEAD:<folder>`` gives."""

    def tree(inside: Files) -> bytes:
        folders: dict[str, Files] = {}
        entries: list[tuple[bytes, bytes]] = []
        for path, (content, executable) in inside.items():
            first, _, rest = path.partition("/")
            if rest:
                folders.setdefault(first, {})[rest] = (content, executable)
                continue
            mode, name = (b"100755" if executable else b"100644"), first.encode()
            entries.append((name, mode + b" " + name + b"\0" + _git_object("blob", content)))
        for folder, held in folders.items():
            name = folder.encode()
            entries.append((name + b"/", b"40000 " + name + b"\0" + tree(held)))
        return _git_object("tree", b"".join(entry for _, entry in sorted(entries)))

    return tree(files).hex()


def read_files(folder: Path) -> Files:
    files: Files = {}
    for path in sorted(folder.rglob("*")):
        inside = path.relative_to(folder)
        if _IGNORED.intersection(inside.parts) or path.is_dir():
            continue
        if path.is_symlink():
            raise CopiedModelError(f"{path} is a link; a model holds plain files")
        # As Git stores them: a checkout on Windows may have CRLF line endings.
        content = path.read_bytes()
        if b"\0" not in content:
            content = content.replace(b"\r\n", b"\n")
        files[inside.as_posix()] = (content, bool(path.stat().st_mode & 0o100))
    return files


def _write_files(folder: Path, files: Files, *, before: Files) -> None:
    for gone in before.keys() - files.keys():
        (folder / gone).unlink(missing_ok=True)
    for inside, (content, executable) in files.items():
        path = folder / inside
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(0o755 if executable else 0o644)


# --- Releases


def _order(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


@dataclass(frozen=True)
class Release:
    name: str
    version: str
    fingerprint: str
    path: str
    commit: str
    supported: bool


class Library:
    """The released models, read from the public repository or from a local clone."""

    def __init__(self, source: str | None = None) -> None:
        self.source = source or os.environ.get(SOURCE_ENV) or REPOSITORY
        self._local = Path(self.source).expanduser() if Path(self.source).expanduser().is_dir() else None
        try:
            found = json.loads(self._index())
            self.releases: dict[str, dict[str, Release]] = {
                name: {
                    version: Release(
                        name, version, item["fingerprint"], item["path"], item["commit"], bool(item["supported"])
                    )
                    for version, item in versions.items()
                }
                for name, versions in found.items()
            }
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise CopiedModelError(f"the list of models in {self.source} cannot be read") from exc

    def _get(self, url: str) -> bytes:
        try:
            response = requests.get(url, timeout=TIMEOUT_SECONDS)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise CopiedModelError(f"could not reach {self.source} on GitHub: {type(exc).__name__}") from exc
        return response.content

    def _index(self) -> bytes:
        if self._local is not None:
            return (self._local / "releases.json").read_bytes()
        return self._get(f"https://raw.githubusercontent.com/{self.source}/{self._newest()}/releases.json")

    def _newest(self) -> str:
        """The newest commit. GitHub serves a file on a branch from a cache for some minutes, so
        a model just released would be missing; a file at a commit is never out of date. Without
        Git, or when it gets no answer, the branch will do."""
        command = ["git", "ls-remote", f"https://github.com/{self.source}.git", "refs/heads/main"]
        quiet = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, env=quiet)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return "main"
        commit = done.stdout.partition("\t")[0]
        return commit if _COMMIT.fullmatch(commit) else "main"

    def latest(self, name: str) -> Release:
        if name not in self.releases:
            known = ", ".join(sorted(self.releases)) or "none"
            raise CopiedModelError(f'there is no model "{name}". Available: {known}')
        versions = self.releases[name]
        return versions[max(versions, key=_order)]

    def release(self, name: str, version: str | None = None) -> Release:
        latest = self.latest(name)
        if version is None:
            return latest
        found = self.releases[name].get(version)
        if found is None:
            raise CopiedModelError(f"{name} has no version {version}. It has {', '.join(self.releases[name])}")
        return found

    def by_fingerprint(self, found: str) -> Release | None:
        for versions in self.releases.values():
            for release in versions.values():
                if release.fingerprint == found:
                    return release
        return None

    def files(self, release: Release) -> Files:
        """The release's files, checked against its fingerprint before anything uses them."""
        if not _COMMIT.fullmatch(release.commit):
            raise CopiedModelError(f"the commit of {release.name} {release.version} is not one")
        if self._local is not None:
            done = subprocess.run(
                ["git", "archive", "--format=tar", "--prefix=x/", release.commit, release.path],
                cwd=self._local,
                capture_output=True,
            )
            if done.returncode:
                raise CopiedModelError(f"{self.source} does not hold the commit of {release.name} {release.version}")
            archive = done.stdout
        else:
            archive = self._get(f"https://codeload.github.com/{self.source}/tar.gz/{release.commit}")
        files: Files = {}
        wanted = PurePosixPath(release.path)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            for member in tar:
                path = PurePosixPath(*PurePosixPath(member.name).parts[1:])  # without the archive's own folder
                if not member.isfile() or not path.is_relative_to(wanted) or ".." in path.parts:
                    continue
                held = tar.extractfile(member)
                assert held is not None
                files[path.relative_to(wanted).as_posix()] = (held.read(), bool(member.mode & 0o100))
        if fingerprint(files) != release.fingerprint:
            raise CopiedModelError(
                f"{release.name} {release.version} as downloaded does not have the fingerprint it was released with"
            )
        return files


# --- Copies


@dataclass(frozen=True)
class Copy:
    """One model folder in your repository, and what it was recognised as."""

    folder: Path
    status: Status
    #: The release it is, or was before it was changed.
    release: Release | None = None
    latest: Release | None = None

    @property
    def update_available(self) -> bool:
        return self.release is not None and self.latest is not None and self.release.version != self.latest.version


def _manifest(files: Files) -> dict[str, Any]:
    try:
        return tomllib.loads(files["model.toml"][0].decode())
    except (KeyError, ValueError):
        return {}


def recognise(folder: Path, library: Library) -> Copy:
    """Goes by the files: model.toml only says what a changed copy started as."""
    files = read_files(folder)
    release = library.by_fingerprint(fingerprint(files))
    if release is not None:
        return Copy(folder, "supported" if release.supported else "outdated", release, library.latest(release.name))
    manifest = _manifest(files)
    name, version = manifest.get("name"), manifest.get("version")
    if isinstance(name, str) and name in library.releases:
        started = library.releases[name].get(version) if isinstance(version, str) else None
        return Copy(folder, "modified", started, library.latest(name))
    return Copy(folder, "custom")


def find_copies(directory: Path, library: Library) -> list[Copy]:
    if not directory.is_dir():
        return []
    folders = [path for path in sorted(directory.iterdir()) if path.is_dir() and path.name not in _IGNORED]
    return [recognise(path, library) for path in folders if any(path.glob("*.py"))]


def add(specs: list[str], directory: Path, library: Library) -> list[tuple[Path, Release, list[str]]]:
    """Copy releases (``name`` or ``name@1.0.0``) into ``directory``: all of them, or none when
    one cannot be. Returns each one's folder, release, and the packages it needs."""
    chosen: dict[Path, tuple[Release, Files]] = {}
    for spec in specs:
        name, _, version = spec.partition("@")
        if not _NAME.fullmatch(name):
            raise CopiedModelError(f'"{name}" is not a model\'s name; they look like validate-values-between')
        release = library.release(name, version or None)
        folder = directory / name.replace("-", "_")
        if folder.exists() and (not folder.is_dir() or read_files(folder)):  # leftovers such as __pycache__ are nothing
            raise CopiedModelError(f"{folder} already exists. Use `rebase update {name}` to get a newer version")
        chosen[folder] = release, library.files(release)
    for folder, (_, files) in chosen.items():
        _write_files(folder, files, before={})
    package = directory / "__init__.py"
    if not package.exists():  # so that the folder is found when it is deployed
        package.touch()
    return [
        (folder, release, [str(item) for item in _manifest(files).get("dependencies", [])])
        for folder, (release, files) in chosen.items()
    ]


@dataclass
class Update:
    folder: Path
    before: Release
    after: Release
    #: Whether the copy had changes of its own, which were merged with ours.
    merged: bool = False
    conflicts: list[str] = field(default_factory=list)


def _merge(mine: bytes, base: bytes, theirs: bytes, labels: tuple[str, str, str]) -> tuple[bytes, bool]:
    """Git's own three-way merge of one file; True when both changed the same lines."""
    with tempfile.TemporaryDirectory() as held:
        paths = [Path(held) / name for name in ("mine", "base", "theirs")]
        for path, content in zip(paths, (mine, base, theirs), strict=True):
            path.write_bytes(content)
        command = ["git", "merge-file", "-p"]
        for label in labels:
            command += ["-L", label]
        try:
            done = subprocess.run([*command, *map(str, paths)], capture_output=True)
        except FileNotFoundError as exc:
            raise CopiedModelError("git is needed to merge an update with your changes, and was not found") from exc
    if done.returncode < 0 or done.returncode > 127:
        raise CopiedModelError(f"git could not merge the update: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout, done.returncode > 0


def uncommitted(folder: Path) -> bool:
    """Whether Git knows of changes in the folder that are not committed. Not in a Git
    repository, or without Git: there is no way back to the files as they are, so also True."""
    try:
        done = subprocess.run(["git", "status", "--porcelain", "--", "."], cwd=folder, capture_output=True, text=True)
    except FileNotFoundError:
        return True
    return done.returncode != 0 or bool(done.stdout.strip())


def update(copy: Copy, library: Library) -> Update | None:
    """Bring a copy to the latest release. None when it already is. Changes of its own are
    kept; where both changed the same lines the file gets Git's conflict markers."""
    if copy.status == "custom" or copy.latest is None:
        raise CopiedModelError(f"{copy.folder} is not a copy of one of our models")
    if copy.release is None:
        raise CopiedModelError(
            f"{copy.folder}: its model.toml names no version we released, so there is no common start"
        )
    if not copy.update_available:
        return None
    mine, theirs = read_files(copy.folder), library.files(copy.latest)
    done = Update(copy.folder, copy.release, copy.latest, merged=copy.status == "modified")
    if not done.merged:
        _write_files(copy.folder, theirs, before=mine)
        return done

    base = library.files(copy.release)
    labels = ("yours", f"{copy.release.name} {copy.release.version}", f"{copy.latest.name} {copy.latest.version}")
    result: Files = {}
    for path in sorted(mine.keys() | theirs.keys()):
        in_mine, in_base, in_theirs = mine.get(path), base.get(path), theirs.get(path)
        if in_mine == in_base:  # you did not touch it: ours, also when it is gone
            kept = in_theirs
        elif in_theirs in (in_base, in_mine):  # we did not touch it, or did the same
            kept = in_mine
        elif in_mine is None or in_theirs is None:  # one side deleted what the other changed
            done.conflicts.append(path)
            kept = in_mine or in_theirs
        else:
            content, conflict = _merge(in_mine[0], in_base[0] if in_base else b"", in_theirs[0], labels)
            if conflict:
                done.conflicts.append(path)
            kept = (content, in_theirs[1])
        if kept is not None:
            result[path] = kept
    _write_files(copy.folder, result, before=mine)
    return done
