from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from rebase import links
from rebase.links import LinkError, OpenLink, build_link, follow, parse_link


def write_config(path: Path, workspaces: dict[str, object], **extra: object) -> Path:
    path.write_text(json.dumps({"workspaces": workspaces, **extra}), encoding="utf-8")
    return path


def marked(folder: Path, workspace: str) -> Path:
    (folder / ".rebase").mkdir(parents=True)
    (folder / ".rebase" / "config.json").write_text(json.dumps({"workspace": workspace}), encoding="utf-8")
    return folder


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], Path | None]] = []

    def __call__(self, argv: Sequence[str], cwd: Path | None) -> None:
        self.calls.append((list(argv), cwd))


def everything(name: str) -> bool:
    return True


def nothing(name: str) -> None:
    return None


def test_link_round_trips() -> None:
    url = build_link("rebase-wind", "terminal", path="tools/sdbt", repo="github.com/rebase-energy/rebase-wind")
    assert (
        url
        == "rebase://open?workspace=rebase-wind&in=terminal&path=tools/sdbt&repo=github.com/rebase-energy/rebase-wind"
    )
    assert parse_link(url) == OpenLink("rebase-wind", "terminal", "tools/sdbt", "github.com/rebase-energy/rebase-wind")


def test_target_defaults_to_the_file_manager() -> None:
    assert parse_link("rebase://open?workspace=w").target == "finder"


@pytest.mark.parametrize(
    "url",
    [
        "https://open?workspace=w",
        "rebase://run?workspace=w",
        "rebase://open",
        "rebase://open?workspace=",
        "rebase://open?workspace=w;rm",
        "rebase://open?workspace=w&in=shell",
        "rebase://open?workspace=w&in=finder&in=terminal",
        "rebase://open?workspace=w&path=../..",
        "rebase://open?workspace=w&path=a/../b",
        "rebase://open?workspace=w&path=a%20b",
        "rebase://open?workspace=w&repo=owner/name",
        "rebase://open?workspace=w&repo=github.com/owner/na$me",
        "rebase://open?workspace=w&command=ls",
    ],
)
def test_links_that_are_refused(url: str) -> None:
    with pytest.raises(LinkError):
        parse_link(url)


def test_recorded_folder_wins_over_search_paths(tmp_path: Path) -> None:
    recorded = tmp_path / "recorded"
    recorded.mkdir()
    other = marked(tmp_path / "other", "w")
    config = write_config(tmp_path / "c.json", {"w": {"folder": str(recorded), "search_paths": [str(other)]}})
    assert links.workspace_folder("w", path=config) == recorded


def test_search_path_counts_only_with_this_workspaces_marker(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    foreign = marked(tmp_path / "foreign", "someone-else")
    mine = marked(tmp_path / "mine", "w")
    config = write_config(tmp_path / "c.json", {"w": {"search_paths": [str(plain), str(foreign), str(mine)]}})
    assert links.workspace_folder("w", path=config) == mine
    assert links.workspace_folder("unknown", path=config) is None
    assert links.known_folders(path=config) == {"w": mine}


def test_set_workspace_folder_keeps_other_settings(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    config = write_config(tmp_path / "c.json", {"w": {"environment": "dev"}}, default_profile="p")
    links.set_workspace_folder("w", folder, path=config)
    data = json.loads(config.read_text())
    assert data["workspaces"]["w"] == {"environment": "dev", "folder": str(folder.resolve())}
    assert data["default_profile"] == "p"
    with pytest.raises(LinkError):
        links.set_workspace_folder("w", tmp_path / "missing", path=config)


def test_finder_and_terminal_on_macos(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    (folder / "tools").mkdir(parents=True)
    config = write_config(tmp_path / "c.json", {"w": {"folder": str(folder)}}, terminal="Ghostty")
    run = Recorder()
    common = {"config": config, "platform": "darwin", "which": nothing, "app_exists": everything, "run": run}

    follow(OpenLink("w", "finder"), **common)
    follow(OpenLink("w", "terminal", "tools"), **common)

    inner = (folder / "tools").resolve()
    assert run.calls == [
        (["open", str(folder.resolve())], None),
        (["open", "-a", "Ghostty", str(inner)], inner),
    ]


def test_terminal_falls_back_when_the_configured_app_is_gone(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    config = write_config(tmp_path / "c.json", {"w": {"folder": str(folder)}}, terminal="Gone")
    run = Recorder()
    follow(
        OpenLink("w", "terminal"),
        config=config,
        platform="darwin",
        which=nothing,
        app_exists=lambda name: False,
        run=run,
    )
    assert run.calls[0][0][:3] == ["open", "-a", "Terminal"]


def test_linux_terminal_starts_in_the_folder(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    config = write_config(tmp_path / "c.json", {"w": {"folder": str(folder)}})
    run = Recorder()
    follow(
        OpenLink("w", "terminal"),
        config=config,
        platform="linux",
        which=lambda name: f"/usr/bin/{name}" if name == "konsole" else None,
        app_exists=everything,
        run=run,
    )
    assert run.calls == [(["konsole"], folder.resolve())]


def test_editor_opens_the_folder_or_offers_to_clone(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    config = write_config(tmp_path / "c.json", {"w": {"folder": str(folder)}})
    run = Recorder()
    common = {"config": config, "platform": "darwin", "which": nothing, "app_exists": everything, "run": run}

    follow(OpenLink("w", "cursor"), **common)
    follow(OpenLink("elsewhere", "vscode", repo="github.com/o/n"), **common)

    assert run.calls == [
        (["open", "-a", "Cursor", str(folder.resolve())], None),
        (["open", "vscode://vscode.git/clone?url=https%3A%2F%2Fgithub.com%2Fo%2Fn.git"], None),
    ]


def test_unknown_folder_says_what_to_do(tmp_path: Path) -> None:
    config = write_config(tmp_path / "c.json", {})
    run = Recorder()
    with pytest.raises(LinkError, match="rebase link here"):
        follow(OpenLink("w", "terminal"), config=config, platform="darwin", run=run)
    assert run.calls == []


def test_path_must_exist_inside_the_folder(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (folder / "escape").symlink_to(outside)
    config = write_config(tmp_path / "c.json", {"w": {"folder": str(folder)}})
    run = Recorder()
    for path in ("missing", "escape"):
        with pytest.raises(LinkError):
            follow(OpenLink("w", "finder", path), config=config, platform="darwin", run=run)
    assert run.calls == []


def test_applescript_only_passes_the_link_on() -> None:
    script = links._applescript("/opt/my env/bin/python")
    expected = """do shell script "'/opt/my env/bin/python' -m rebase.links " & quoted form of theURL"""
    assert expected in script
    assert "on open location theURL" in script


def test_main_reports_a_refused_link(capsys: pytest.CaptureFixture[str]) -> None:
    assert links.main(["rebase://run?x=1"]) == 1
    assert "cannot follow" in capsys.readouterr().err
    assert links.main([]) == 2
