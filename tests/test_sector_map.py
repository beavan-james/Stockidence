"""Sector labels: every Finnhub industry in the warehouse maps to one of the
coarse sectors, because the model drops rows that have no sector.

No network: the warehouse is a temporary DuckDB file."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from stockidence.storage import Warehouse
from stockidence.weekly import _build_dataset_module

NOW = datetime(2026, 11, 30, tzinfo=UTC)

SECTORS = {
    "Technology",
    "Energy",
    "Financials",
    "Healthcare",
    "Consumer Discretionary",
    "Consumer Staples",
    "Industrials",
    "Materials",
    "Communication Services",
    "Real Estate",
    "Utilities",
}

# Industries that fell through the map until 2026-11-30, with a ticker each.
ADDED = [
    ("TSLA", "Automobiles", "Consumer Discretionary"),
    ("APTV", "Auto Components", "Consumer Discretionary"),
    ("GPC", "Distributors", "Consumer Discretionary"),
    ("HAS", "Leisure Products", "Consumer Discretionary"),
    ("HRB", "Diversified Consumer Services", "Consumer Discretionary"),
    ("MO", "Tobacco", "Consumer Staples"),
    ("UAL", "Airlines", "Industrials"),
    ("CARR", "Building", "Industrials"),
    ("GWW", "Trading Companies & Distributors", "Industrials"),
]


@pytest.fixture(scope="module")
def bd():
    return _build_dataset_module()


def test_every_entry_is_a_known_sector(bd):
    assert set(bd.SECTOR_MAP.values()) <= SECTORS


def test_profiles_get_their_sector(bd, tmp_path):
    wh = Warehouse(tmp_path / "sectors.duckdb")
    wh.init_schema()
    with wh.connect() as con:
        for ticker, industry, _ in ADDED:
            con.execute(
                "INSERT INTO raw.raw_company_profile VALUES (?, ?, ?)",
                [ticker, json.dumps({"finnhubIndustry": industry}), NOW],
            )
        # no industry in the profile: still no sector
        con.execute(
            "INSERT INTO raw.raw_company_profile VALUES ('NOIND', ?, ?)",
            [json.dumps({"name": "No Industry Inc"}), NOW],
        )

    sectors = bd._load_company_profile(wh).set_index("ticker")["sector"]

    for ticker, _, sector in ADDED:
        assert sectors[ticker] == sector, ticker
    assert sectors.isna()["NOIND"]
