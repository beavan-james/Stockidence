"""Fundamental ratios: which XBRL lines count as cash and as capex, and
both shapes a filing's report sections come in.

No network: the warehouse is a temporary DuckDB file holding staged filings."""

from __future__ import annotations

import json

import pandas as pd
import pytest

from stockidence.mart.scoring import _reported_concepts
from stockidence.staging.staging import report_section_items
from stockidence.storage import Warehouse
from stockidence.weekly import _build_dataset_module


def item(concept, value):
    return {"concept": f"us-gaap_{concept}", "unit": "usd", "label": concept, "value": value}


ASSETS = item("Assets", 100.0)
OCF = item("NetCashProvidedByUsedInOperatingActivities", 50.0)

# An old filing with each section as one {concept: value} object (ECHO's
# 2012 10-Q), which stopped the whole dataset build on 2026-11-30.
OLD_FORMAT = {
    "bs": {"Assets": 200.0, "CashAndCashEquivalentsAtCarryingValue": 20.0},
    "cf": {
        "NetCashProvidedByUsedInOperatingActivities": 30.0,
        "PaymentsToAcquirePropertyPlantAndEquipment": 10.0,
    },
    "ic": {"NetIncomeLoss": 4.0, "echo:OtherExpense": 1.0},
}

FILINGS = {
    # cash shown only with restricted cash included (CVX, GE, DHR)
    "RESTRICTED": {
        "bs": [ASSETS, item("CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", 10.0)]
    },
    # the plain line still wins when both are there
    "BOTH": {
        "bs": [
            ASSETS,
            item("CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", 10.0),
            item("CashAndCashEquivalentsAtCarryingValue", 8.0),
        ]
    },
    "BANK": {"bs": [ASSETS, item("CashAndDueFromBanks", 5.0)]},
    # no total capex line: flight equipment + other, acquisitions left out (DAL)
    "PARTS": {
        "bs": [ASSETS],
        "cf": [
            OCF,
            item("PaymentsForFlightEquipment", 20.0),
            item("PaymentsToAcquireOtherProductiveAssets", 5.0),
            item("PaymentsToAcquireBusinessesNetOfCashAcquired", 30.0),
        ],
    },
    # a total line wins over the parts
    "TOTAL": {
        "bs": [ASSETS],
        "cf": [
            OCF,
            item("PaymentsToAcquirePropertyPlantAndEquipment", 12.0),
            item("PaymentsForCapitalImprovements", 3.0),
        ],
    },
    # unpaid capex is a non-cash disclosure, not capex
    "UNPAID": {"bs": [ASSETS], "cf": [OCF, item("CapitalExpendituresIncurredButNotYetPaid", 4.0)]},
    "OBJECTS": OLD_FORMAT,
}


@pytest.fixture(scope="module")
def ratios(tmp_path_factory):
    wh = Warehouse(tmp_path_factory.mktemp("ratios") / "ratios.duckdb")
    wh.init_schema()
    with wh.connect() as con:
        for i, (ticker, report) in enumerate(FILINGS.items()):
            payload = {
                "filedDate": "2026-08-01 00:00:00",
                "endDate": "2026-06-30 00:00:00",
                "report": report,
            }
            con.execute(
                "INSERT INTO staging.stg_financials_reported VALUES (?, ?, 2026, 2, '10-Q', '2026-08-01', '2026-06-30', 'finnhub', ?)",
                [ticker, f"accn-{i}", json.dumps(payload)],
            )
    return _build_dataset_module()._load_financials(wh).set_index("ticker")


def test_cash_with_restricted_cash_counts(ratios):
    assert ratios.loc["RESTRICTED", "cash_to_assets"] == pytest.approx(0.10)


def test_plain_cash_line_wins(ratios):
    assert ratios.loc["BOTH", "cash_to_assets"] == pytest.approx(0.08)


def test_bank_cash(ratios):
    assert ratios.loc["BANK", "cash_to_assets"] == pytest.approx(0.05)


def test_capex_is_the_sum_of_its_lines(ratios):
    assert ratios.loc["PARTS", "fcf_to_assets"] == pytest.approx((50 - 25) / 100)


def test_total_capex_line_wins(ratios):
    assert ratios.loc["TOTAL", "fcf_to_assets"] == pytest.approx((50 - 12) / 100)


def test_unpaid_capex_is_not_capex(ratios):
    assert pd.isna(ratios.loc["UNPAID", "fcf_to_assets"])


def test_an_old_filing_with_object_sections_still_parses(ratios):
    row = ratios.loc["OBJECTS"]
    assert row["cash_to_assets"] == pytest.approx(0.10)
    assert row["fcf_to_assets"] == pytest.approx((30 - 10) / 200)
    assert row["roa"] == pytest.approx(4 / 200)


def test_section_items_reads_both_shapes_and_skips_junk():
    assert report_section_items([ASSETS, "Assets", {"value": 1.0}]) == [ASSETS]
    assert report_section_items({"Assets": 1.0}) == [{"concept": "Assets", "value": 1.0}]
    assert report_section_items(None) == []
    assert report_section_items("Assets") == []


def test_fair_value_reads_object_sections():
    concepts = {d["concept"]: d["value"] for d in _reported_concepts({"report": OLD_FORMAT})}
    assert concepts["NetIncomeLoss"] == 4.0
    assert concepts["Assets"] == 200.0
