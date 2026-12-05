"""The bucket transfer counter (`rebase._transfers`): what a pool sandbox's executor weighs before it snapshots."""

from __future__ import annotations

import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest
from http_stub import patch_client_http

from rebase import _transfers
from rebase.client import Bucket, Client, RebaseWorkflowError, Volume


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """A stand-in for the pool's step process: a module `app.pool.worker` offering the hook, which records."""
    told: list[int] = []
    module = types.ModuleType(_transfers.HOOK_MODULE)
    setattr(module, _transfers.HOOK_NAME, told.append)
    monkeypatch.setitem(sys.modules, _transfers.HOOK_MODULE, module)
    return told


def test_nested_transfers_count_each_and_tell_every_change_in_order(hook: list[int]) -> None:
    assert _transfers.in_flight() == 0
    with _transfers.transfer():
        assert _transfers.in_flight() == 1
        with _transfers.transfer():
            assert _transfers.in_flight() == 2
        assert _transfers.in_flight() == 1
    assert _transfers.in_flight() == 0
    assert hook == [1, 2, 1, 0]


def test_a_transfer_that_raises_is_counted_out(hook: list[int]) -> None:
    with pytest.raises(OSError), _transfers.transfer():
        raise OSError("connection reset")
    assert _transfers.in_flight() == 0 and hook == [1, 0]


def test_outside_a_sandbox_and_in_an_older_one_nothing_is_told_and_nothing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, _transfers.HOOK_MODULE, raising=False)
    with _transfers.transfer():
        assert _transfers.in_flight() == 1
    # An older sandbox: its step process module exists, without the hook.
    monkeypatch.setitem(sys.modules, _transfers.HOOK_MODULE, types.ModuleType(_transfers.HOOK_MODULE))
    with _transfers.transfer():
        assert _transfers.in_flight() == 1
    assert _transfers.in_flight() == 0


def test_a_hook_that_fails_never_fails_the_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType(_transfers.HOOK_MODULE)

    def broken(count: int) -> None:
        raise RuntimeError("the channel is gone")

    setattr(module, _transfers.HOOK_NAME, broken)
    monkeypatch.setitem(sys.modules, _transfers.HOOK_MODULE, module)
    with _transfers.transfer():
        assert _transfers.in_flight() == 1
    assert _transfers.in_flight() == 0


def test_threads_count_together_and_end_at_zero(hook: list[int]) -> None:
    start = threading.Barrier(8)

    def one() -> None:
        start.wait()
        for _ in range(50):
            with _transfers.transfer():
                pass

    threads = [threading.Thread(target=one) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert _transfers.in_flight() == 0 and hook[-1] == 0 and len(hook) == 800
    assert max(hook) <= 8


class _Response:
    def __init__(self, status_code: int = 200, content: bytes = b"", payload: Any = None) -> None:
        self.status_code = status_code
        self.text = ""
        self.content = content
        self.payload = payload if payload is not None else {}

    def json(self) -> Any:
        return self.payload

    def raise_for_status(self) -> None:
        return None

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def iter_content(self, chunk_size: int = 1) -> Any:
        yield self.content


def test_every_bucket_and_volume_transfer_is_counted_while_it_runs(
    monkeypatch: pytest.MonkeyPatch, hook: list[int], tmp_path: Path
) -> None:
    """The SDK's seven platform transfers (Bucket put / put_file / put_directory / get / download, Volume put_file /
    read_file) each run inside the counter, an error response included."""

    def fake_request(method: str, url: str, **kwargs: Any) -> Any:
        if url.endswith("/signed-urls"):
            paths = (kwargs.get("json") or {})["paths"]
            return _Response(payload={"urls": [{"path": p, "url": f"https://signed/{p}"} for p in paths]})
        return _Response(payload={"name": "x", "uri": "gs://rb-x", "url": "https://signed/volume"})

    patch_client_http(monkeypatch, fake_request)
    seen: list[int] = []

    def fake_put(url: str, data: Any = None, headers: Any = None, timeout: Any = None) -> _Response:
        seen.append(_transfers.in_flight())
        return _Response(status_code=500 if url.endswith("broken") else 200)

    def fake_get(url: str, timeout: Any = None, stream: bool = False) -> _Response:
        seen.append(_transfers.in_flight())
        return _Response(content=b"hello")

    monkeypatch.setattr("requests.put", fake_put)
    monkeypatch.setattr("requests.get", fake_get)
    client = Client(api_key="rbw_test", api_url="https://workflows.example.com")
    bucket = Bucket("forecasts", client=client)
    source = tmp_path / "a.txt"
    source.write_text("hello")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "b.txt").write_text("b")
    bucket.put("a.txt", b"hello")
    bucket.put_file(source, "a.txt")
    bucket.put_directory(tree)
    bucket.get("a.txt")
    bucket.download("a.txt", tmp_path / "out" / "a.txt")
    volume = Volume("vol", client=client)
    volume.put_file(source)
    volume.read_file("a.txt")
    with pytest.raises(RebaseWorkflowError):
        bucket.put("broken", b"x")
    assert seen == [1] * 8
    assert _transfers.in_flight() == 0
    assert hook == [1, 0] * 8
