"""How many platform bucket transfers this process has under way (the pool's "protecting long steps").

Every upload to or download from a platform bucket or volume (`Bucket`, `Volume`) runs inside `transfer()`. The
count is told, at each change, to the pool sandbox's step process when there is one: its bootstrap module
`app.pool.worker` offers `transfers_changed(count)`, and its executor holds back a snapshot of the sandbox while a
transfer is under way (a snapshot pauses a transfer harmlessly; a later restore from it would break the transfer).

Nothing here depends on the pool: outside a sandbox, and in a sandbox from before this hook, there is no such
function and nothing is told; a hook that fails is ignored. Transfers made by other libraries (pandas, gcsfs,
s3fs, obstore, the user's own clients) are not counted here; the sandbox's network rate covers those.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress

# Where the pool's step process offers the hook, and its name.
HOOK_MODULE = "app.pool.worker"
HOOK_NAME = "transfers_changed"

_lock = threading.Lock()
_count = 0


def in_flight() -> int:
    """How many transfers of this process are under way now."""
    return _count


@contextmanager
def transfer() -> Iterator[None]:
    """One transfer: counted from entering to leaving, whatever happens inside (an error included)."""
    _change(1)
    try:
        yield
    finally:
        _change(-1)


def _change(delta: int) -> None:
    global _count
    # Told under the lock, so that the count each change tells arrives in the order the changes were made.
    with _lock:
        _count = max(0, _count + delta)
        _tell(_count)


def _tell(count: int) -> None:
    module = sys.modules.get(HOOK_MODULE)
    hook = getattr(module, HOOK_NAME, None) if module is not None else None
    if not callable(hook):
        return
    with suppress(Exception):  # the step's transfer goes on whatever the sandbox makes of it
        hook(count)
