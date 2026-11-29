"""`rebase://` links: open a workspace's folder on this machine from a web page.

A workspace is one folder on disk. The Rebase Platform shows that folder but
cannot reach it: a browser neither knows where it is nor may open Finder or a
terminal. A `rebase://open?workspace=<id>&in=<target>` link closes the gap. The
operating system hands the link to this module, which looks up where the
workspace's folder is on this machine and opens it in the target.

A link can come from any web page, so it is treated as untrusted input:

* it names a workspace and a target from a fixed list, nothing else that runs;
* the folder comes from this machine's own config, never from the link;
* `path` may only narrow to a directory inside that folder;
* `repo` is only ever turned into an editor's own "clone this" link.

Everything environmental (the platform, `PATH`, the process runner) arrives as
an argument with a real default, so the logic is tested without opening anything.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from rebase.config import (
    LOCAL_CONFIG_DIRNAME,
    LOCAL_CONFIG_FILENAME,
    _write_config,
    config_path,
    read_config,
    search_paths,
    workspace_settings,
)

SCHEME = "rebase"
TARGETS = ("finder", "terminal", "vscode", "cursor")

#: Editors: the macOS app name, the command-line name, and the scheme of the
#: editor's own links.
EDITORS: dict[str, tuple[str, str, str]] = {
    "vscode": ("Visual Studio Code", "code", "vscode"),
    "cursor": ("Cursor", "cursor", "cursor"),
}

#: `TERM_PROGRAM` of the terminals that open a folder with `open -a <app> <dir>`.
MACOS_TERMINALS = {
    "Apple_Terminal": "Terminal",
    "iTerm.app": "iTerm",
    "ghostty": "Ghostty",
    "WarpTerminal": "Warp",
}
DEFAULT_MACOS_TERMINAL = "Terminal"
LINUX_TERMINALS = ("x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal", "kitty", "alacritty", "xterm")

APP_NAME = "Rebase Link"
BUNDLE_ID = "energy.rebase.link"

_WORKSPACE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$")
_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")
_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")

Runner = Callable[[Sequence[str], Path | None], None]


class LinkError(Exception):
    """A link that cannot be followed; the message is shown to the person who clicked."""


@dataclass(frozen=True)
class OpenLink:
    workspace: str
    target: str
    #: A directory inside the workspace folder, "" for the folder itself.
    path: str = ""
    #: "host/owner/name" of the workspace's root repository, for the editors'
    #: clone links when the folder is not on this machine yet.
    repo: str | None = None


def _one(query: Mapping[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    if len(values) > 1:
        raise LinkError(f"The link gives `{key}` more than once.")
    return values[0]


def _relative_path(text: str) -> str:
    cleaned = text.strip().replace("\\", "/").strip("/")
    if cleaned in {"", "."}:
        return ""
    for segment in cleaned.split("/"):
        if segment in {"", ".", ".."} or not _SEGMENT.match(segment):
            raise LinkError("The link's path is not a folder inside the workspace.")
    return cleaned


def _repo(text: str) -> str:
    segments = text.strip().strip("/").split("/")
    if len(segments) < 3 or not _HOST.match(segments[0].lower()):
        raise LinkError("The link's repository is not of the form host/owner/name.")
    for segment in segments[1:]:
        if segment in {".", ".."} or not _SEGMENT.match(segment):
            raise LinkError("The link's repository is not of the form host/owner/name.")
    return "/".join([segments[0].lower(), *segments[1:]])


def parse_link(url: str) -> OpenLink:
    """Read a `rebase://open?...` link, refusing anything it does not spell out."""
    parts = urlsplit(url.strip())
    if parts.scheme != SCHEME:
        raise LinkError("Not a rebase:// link.")
    action = parts.netloc or parts.path.strip("/")
    if action != "open":
        raise LinkError(f"This version of the Rebase Toolkit cannot follow rebase://{action} links.")
    query = parse_qs(parts.query, keep_blank_values=True, max_num_fields=8)
    unknown = sorted(set(query) - {"workspace", "in", "path", "repo"})
    if unknown:
        raise LinkError(f"The link carries something this version does not know: {', '.join(unknown)}.")
    workspace = _one(query, "workspace") or ""
    if not _WORKSPACE.match(workspace):
        raise LinkError("The link does not name a workspace.")
    target = _one(query, "in") or "finder"
    if target not in TARGETS:
        raise LinkError(f"The link asks to open in `{target}`; this version knows {', '.join(TARGETS)}.")
    repo = _one(query, "repo")
    return OpenLink(
        workspace=workspace,
        target=target,
        path=_relative_path(_one(query, "path") or ""),
        repo=_repo(repo) if repo else None,
    )


def build_link(workspace: str, target: str, *, path: str = "", repo: str | None = None) -> str:
    """The link the platform's menu puts behind "Open in ..."."""
    query = [f"workspace={quote(workspace, safe='')}", f"in={quote(target, safe='')}"]
    if path:
        query.append(f"path={quote(path, safe='/')}")
    if repo:
        query.append(f"repo={quote(repo, safe='/')}")
    return f"{SCHEME}://open?{'&'.join(query)}"


# ---- Where a workspace's folder is on this machine ------------------------


def marker_workspace(directory: Path) -> str | None:
    """The workspace a directory's own `.rebase/config.json` marker names."""
    marker = directory / LOCAL_CONFIG_DIRNAME / LOCAL_CONFIG_FILENAME
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    workspace = data.get("workspace") if isinstance(data, dict) else None
    return workspace if isinstance(workspace, str) and workspace else None


def workspace_folder(workspace: str, *, path: Path | None = None) -> Path | None:
    """The workspace's folder on this machine, or None when it is not known.

    The folder recorded for the workspace wins. Without one, a registered search
    path whose marker names this workspace is the folder: search paths alone say
    where projects are declared, which may be several repositories, so only the
    marker makes one of them *the* folder.
    """
    recorded = workspace_settings(workspace, path=path).get("folder")
    if isinstance(recorded, str) and recorded and Path(recorded).is_dir():
        return Path(recorded)
    for entry in search_paths(workspace, path=path):
        candidate = Path(entry)
        if candidate.is_dir() and marker_workspace(candidate) == workspace:
            return candidate
    return None


def set_workspace_folder(workspace: str, folder: str | Path, *, path: Path | None = None) -> Path:
    """Record where the workspace's folder is on this machine."""
    resolved_path = path or config_path()
    resolved = Path(folder).expanduser().resolve()
    if not resolved.is_dir():
        raise LinkError(f"{resolved} is not a folder.")
    data = read_config(resolved_path)
    workspaces = data.get("workspaces")
    if not isinstance(workspaces, dict):
        workspaces = {}
    settings = workspaces.get(workspace)
    if not isinstance(settings, dict):
        settings = {}
    settings["folder"] = str(resolved)
    workspaces[workspace] = settings
    data["workspaces"] = workspaces
    _write_config(data, resolved_path)
    return resolved


def known_folders(*, path: Path | None = None) -> dict[str, Path]:
    """Every workspace whose folder this machine can open, by workspace id."""
    workspaces = read_config(path).get("workspaces")
    found: dict[str, Path] = {}
    if isinstance(workspaces, dict):
        for workspace in workspaces:
            folder = workspace_folder(workspace, path=path) if isinstance(workspace, str) else None
            if folder is not None:
                found[workspace] = folder
    return found


# ---- The terminal to open --------------------------------------------------


def terminal_setting(*, path: Path | None = None) -> str | None:
    value = read_config(path).get("terminal")
    return value if isinstance(value, str) and value.strip() else None


def set_terminal(app: str, *, path: Path | None = None) -> None:
    resolved_path = path or config_path()
    data: dict[str, Any] = read_config(resolved_path)
    data["terminal"] = app.strip()
    _write_config(data, resolved_path)


def detect_terminal(env: Mapping[str, str] | None = None) -> str | None:
    """The macOS terminal app this process runs in, when it is one that opens a folder."""
    environment = os.environ if env is None else env
    return MACOS_TERMINALS.get(environment.get("TERM_PROGRAM", ""))


# ---- Following a link ------------------------------------------------------


def _run(argv: Sequence[str], cwd: Path | None) -> None:
    subprocess.Popen(  # noqa: S603 - argv is built from fixed names and a validated folder
        list(argv),
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _macos_app_exists(name: str) -> bool:
    prefixes = ("/Applications", "/System/Applications", "/System/Applications/Utilities", Path.home() / "Applications")
    return any((Path(prefix) / f"{name}.app").exists() for prefix in prefixes)


def _file_manager_argv(directory: Path, platform: str) -> list[str]:
    if platform == "darwin":
        return ["open", str(directory)]
    if platform.startswith("win"):
        return ["explorer", str(directory)]
    return ["xdg-open", str(directory)]


def _terminal_argv(
    directory: Path,
    *,
    platform: str,
    configured: str | None,
    which: Callable[[str], str | None],
    app_exists: Callable[[str], bool],
) -> list[str]:
    if platform == "darwin":
        app = configured if configured and app_exists(configured) else DEFAULT_MACOS_TERMINAL
        return ["open", "-a", app, str(directory)]
    if platform.startswith("win"):
        return ["cmd", "/c", "start", "cmd", "/k", f"cd /d {directory}"]
    if configured:
        # A configured command starts in the folder: every terminal opens in its working directory.
        return shlex.split(configured)
    for name in LINUX_TERMINALS:
        if which(name):
            return [name]
    raise LinkError("No terminal was found. Set one with `rebase link install --terminal <command>`.")


def _editor_argv(
    target: str,
    directory: Path,
    *,
    platform: str,
    which: Callable[[str], str | None],
    app_exists: Callable[[str], bool],
) -> list[str]:
    app, command, _scheme = EDITORS[target]
    if platform == "darwin" and app_exists(app):
        return ["open", "-a", app, str(directory)]
    found = which(command)
    if found:
        return [found, str(directory)]
    raise LinkError(f"{app} was not found on this computer.")


def _editor_clone_argv(target: str, repo: str, platform: str) -> list[str]:
    scheme = EDITORS[target][2]
    link = f"{scheme}://vscode.git/clone?url={quote(f'https://{repo}.git', safe='')}"
    if platform == "darwin":
        return ["open", link]
    if platform.startswith("win"):
        return ["cmd", "/c", "start", "", link]
    return ["xdg-open", link]


def not_here_message(workspace: str) -> str:
    return (
        f"The folder of workspace {workspace} is not known on this computer.\n\n"
        f"If you have it, run this inside it:\n    rebase link here\n\n"
        f"If not, clone it first (the platform's menu has the commands)."
    )


def follow(
    link: OpenLink,
    *,
    config: Path | None = None,
    platform: str = sys.platform,
    which: Callable[[str], str | None] = shutil.which,
    app_exists: Callable[[str], bool] = _macos_app_exists,
    run: Runner = _run,
) -> str:
    """Open what the link asks for. Returns one line saying what was opened."""
    folder = workspace_folder(link.workspace, path=config)
    if folder is None:
        if link.target in EDITORS and link.repo:
            run(_editor_clone_argv(link.target, link.repo, platform), None)
            return f"Asked {EDITORS[link.target][0]} to clone {link.repo}"
        raise LinkError(not_here_message(link.workspace))

    directory = (folder / link.path).resolve() if link.path else folder.resolve()
    if not directory.is_dir() or not directory.is_relative_to(folder.resolve()):
        raise LinkError(f"{link.path or 'The folder'} was not found inside {folder}.")

    if link.target == "finder":
        run(_file_manager_argv(directory, platform), None)
    elif link.target == "terminal":
        argv = _terminal_argv(
            directory,
            platform=platform,
            configured=terminal_setting(path=config),
            which=which,
            app_exists=app_exists,
        )
        run(argv, directory)
    else:
        run(_editor_argv(link.target, directory, platform=platform, which=which, app_exists=app_exists), None)
    return f"Opened {directory} in {link.target}"


# ---- Registering the link type with the operating system -------------------


def macos_app_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / "Applications" / f"{APP_NAME}.app"


def linux_desktop_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".local" / "share" / "applications" / "rebase-link.desktop"


def _applescript(python: str) -> str:
    # macOS delivers a link as an event, not as an argument, so a script
    # application has to receive it. It only passes the link on, quoted, to this
    # module; a failure comes back as the message of a dialog.
    command = f"{shlex.quote(python)} -m rebase.links"
    return (
        "on open location theURL\n"
        "\ttry\n"
        f'\t\tdo shell script "{_applescript_string(command)} " & quoted form of theURL\n'
        "\ton error message\n"
        f'\t\tdisplay dialog message with title "Rebase" buttons {{"OK"}} default button 1\n'
        "\tend try\n"
        "end open location\n"
    )


def _applescript_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


LSREGISTER = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"


def install_macos(*, python: str = sys.executable, home: Path | None = None) -> Path:
    """Build the small app that owns `rebase://` and register it."""
    app = macos_app_path(home)
    app.parent.mkdir(parents=True, exist_ok=True)
    if app.exists():
        shutil.rmtree(app)
    subprocess.run(  # noqa: S603
        ["/usr/bin/osacompile", "-o", str(app), "-e", _applescript(python)],
        check=True,
        capture_output=True,
    )
    plist_path = app / "Contents" / "Info.plist"
    with plist_path.open("rb") as file:
        plist = plistlib.load(file)
    plist["CFBundleIdentifier"] = BUNDLE_ID
    plist["CFBundleName"] = APP_NAME
    # No Dock icon: the app lives for the moment it takes to pass a link on.
    plist["LSUIElement"] = True
    plist["CFBundleURLTypes"] = [{"CFBundleURLName": "Rebase link", "CFBundleURLSchemes": [SCHEME]}]
    with plist_path.open("wb") as file:
        plistlib.dump(plist, file)
    # The edit invalidates the signature osacompile gave the app.
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(app)], check=True, capture_output=True)  # noqa: S603
    subprocess.run([LSREGISTER, "-f", str(app)], check=False, capture_output=True)  # noqa: S603
    return app


def install_linux(*, python: str = sys.executable, home: Path | None = None) -> Path:
    desktop = linux_desktop_path(home)
    desktop.parent.mkdir(parents=True, exist_ok=True)
    desktop.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_NAME}\n"
        f"Exec={shlex.quote(python)} -m rebase.links %u\n"
        "NoDisplay=true\n"
        f"MimeType=x-scheme-handler/{SCHEME};\n",
        encoding="utf-8",
    )
    subprocess.run(  # noqa: S603, S607
        ["xdg-mime", "default", desktop.name, f"x-scheme-handler/{SCHEME}"], check=False, capture_output=True
    )
    return desktop


def install(*, python: str = sys.executable, platform: str = sys.platform, home: Path | None = None) -> Path:
    if platform == "darwin":
        return install_macos(python=python, home=home)
    if platform.startswith("linux"):
        return install_linux(python=python, home=home)
    raise LinkError("rebase:// links are set up on macOS and Linux for now.")


def installed_path(*, platform: str = sys.platform, home: Path | None = None) -> Path | None:
    candidate = macos_app_path(home) if platform == "darwin" else linux_desktop_path(home)
    return candidate if candidate.exists() else None


def uninstall(*, platform: str = sys.platform, home: Path | None = None) -> Path | None:
    existing = installed_path(platform=platform, home=home)
    if existing is None:
        return None
    if platform == "darwin":
        subprocess.run([LSREGISTER, "-u", str(existing)], check=False, capture_output=True)  # noqa: S603
        shutil.rmtree(existing)
    else:
        existing.unlink()
    return existing


def main(argv: Sequence[str] | None = None) -> int:
    """What the operating system runs with a clicked link: `python -m rebase.links <link>`."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m rebase.links 'rebase://open?workspace=<id>&in=<target>'", file=sys.stderr)
        return 2
    try:
        print(follow(parse_link(args[0])))
    except LinkError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
