from __future__ import annotations

import re
import subprocess
import sys

import pytest

from rebase.chain_platform.units import IncompatibleUnit, from_quantity_unit, to_quantity_unit
from tests.chain_platform_fakes import make_series


def test_mw_to_kw():
    assert to_quantity_unit(make_series([2.5, None]), "MW", "kW")["value"].to_list() == [2500.0, None]


def test_offset_units_convert():
    converted = to_quantity_unit(make_series([32.0, 212.0]), "degF", "degC")["value"].to_list()
    assert converted == pytest.approx([0.0, 100.0])


def test_same_unit_unchanged():
    series = make_series([1.0])
    assert to_quantity_unit(series, "kW", "kW").equals(series)


def test_dimensionless_unchanged():
    series = make_series([3.0])
    assert to_quantity_unit(series, "dimensionless", "kW").equals(series)


def test_incompatible_raises():
    with pytest.raises(IncompatibleUnit, match="m/s"):
        to_quantity_unit(make_series([1.0]), "m/s", "kW")


def test_unknown_unit_raises():
    with pytest.raises(IncompatibleUnit, match="furlongs-ish"):
        to_quantity_unit(make_series([1.0]), "furlongs-ish", "kW")


# The platform stores unit strings as given, so a series can carry one pint cannot even parse.
@pytest.mark.parametrize("unit", ["(kW", "kW/0"], ids=["unbalanced-parenthesis", "division-by-zero"])
def test_malformed_unit_raises_incompatible(unit):
    with pytest.raises(IncompatibleUnit, match=re.escape(unit)):
        to_quantity_unit(make_series([1.0]), unit, "kW")


def test_from_quantity_unit_kw_to_mw():
    assert from_quantity_unit(make_series([2500.0, None]), "kW", "MW")["value"].to_list() == [2.5, None]


def test_from_quantity_unit_offset_units():
    converted = from_quantity_unit(make_series([0.0, 100.0]), "degC", "degF")["value"].to_list()
    assert converted == pytest.approx([32.0, 212.0])


def test_from_quantity_unit_same_or_dimensionless_unchanged():
    series = make_series([1.0])
    assert from_quantity_unit(series, "kW", "kW").equals(series)
    assert from_quantity_unit(series, "kW", "dimensionless").equals(series)


def test_from_quantity_unit_incompatible_raises():
    with pytest.raises(IncompatibleUnit):
        from_quantity_unit(make_series([1.0]), "kW", "m/s")


def test_importing_rebase_does_not_import_what_a_run_needs():
    code = (
        "import sys, rebase, rebase.validation; "
        "print([m for m in ('polars', 'pint', 'rebase.chain_platform') if m in sys.modules])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"
