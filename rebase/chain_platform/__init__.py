"""Run a ``ModelChain`` on the series of a Rebase platform workspace.

    wind_speed = rb.ModelChain(
        [ValidateValuesBetween(name="physical"), ValidateNoSpikes(name="spikes", max_jump=8)],
        name="clean-wind-speed",
        quantity="wind-speed",
    )
    print(wind_speed.run_on_platform(days=7))                  # a dry run: stores nothing
    print(wind_speed.run_on_platform(days=7, mode="write"))

The workspace is the one the platform API key belongs to (``REBASE_PLATFORM_API_KEY``, and
``REBASE_PLATFORM_API_BASE`` for a platform that is not the hosted one). A run finds every
series tagged ``rebase.quantity`` with the chain's quantity, converts it to the quantity's
unit, runs the chain, and places each step's result as a series of its own on the same
asset: ``<source>.<step name>``, tagged with what it was made from and by which step of
which chain, its flags in the points' annotations. It writes only to series it made. A write,
and every run inside a toolkit run, is recorded in the workspace's history of cleaning runs,
with each step's model (name, version and fingerprint) when it is a copied one.

A first version: the call, the report, and the names and tags of result series are open to
change. ``rebase.chain_platform.results`` is where those names and tags are decided.

Needs what the ``validation`` extra installs: ``pip install "rebase-toolkit[validation]"``.
"""

from rebase._optional import optional_module

for _needed in ("polars", "pint"):
    optional_module(_needed, "validation")

from rebase.chain_platform.call import PlatformRunReport, run_on_platform  # noqa: E402
from rebase.chain_platform.client import PlatformError  # noqa: E402
from rebase.chain_platform.run import SeriesReport, StepReport  # noqa: E402

__all__ = ["PlatformError", "PlatformRunReport", "SeriesReport", "StepReport", "run_on_platform"]
