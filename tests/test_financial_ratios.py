"""Fundamental ratios: which XBRL lines count as cash and as capex, both
shapes a filing's report sections come in, and income and cash-flow lines
scaled to a year by the span they cover.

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

# The FILINGS above are Q2 10-Qs holding six months, so their flows count twice.
SIX_MONTHS = 2

# One fiscal year at an even yearly rate: net income 10 a year on assets of
# 100, filed year to date (Q1 three months, Q2 six, Q3 nine).
YEAR_TO_DATE = [
    (1, "2026-01-01", "2026-03-31", 2.5),
    (2, "2026-01-01", "2026-06-30", 5.0),
    (3, "2026-01-01", "2026-09-30", 7.5),
]
# Some 10-Qs hold three months only (87 Q2 filings on the prod warehouse).
THREE_MONTHS = (2, "2026-04-01", "2026-06-30", 2.5)


def earnings(net_income, *balance_sheet):
    return {"bs": [ASSETS, *balance_sheet], "ic": [item("NetIncomeLoss", net_income)]}


@pytest.fixture(scope="module")
def ratios(tmp_path_factory):
    wh = Warehouse(tmp_path_factory.mktemp("ratios") / "ratios.duckdb")
    wh.init_schema()
    filings = [(t, 2, "2026-01-01", "2026-06-30", r) for t, r in FILINGS.items()]
    filings += [("YTD", q, s, e, earnings(ni)) for q, s, e, ni in YEAR_TO_DATE]
    filings.append(("THREE", *THREE_MONTHS[:3], earnings(THREE_MONTHS[3])))
    cash = item("CashAndCashEquivalentsAtCarryingValue", 8.0)
    filings.append(("NOSPAN", 2, None, "2026-06-30", earnings(5.0, cash)))
    with wh.connect() as con:
        for i, (ticker, quarter, start, end, report) in enumerate(filings):
            payload = {
                "filedDate": "2026-11-01 00:00:00",
                "endDate": f"{end} 00:00:00",
                "report": report,
            }
            if start:
                payload["startDate"] = f"{start} 00:00:00"
            con.execute(
                "INSERT INTO staging.stg_financials_reported VALUES (?, ?, 2026, ?, '10-Q', '2026-11-01', ?, 'finnhub', ?)",
                [ticker, f"accn-{i}", quarter, end, json.dumps(payload)],
            )
    return _build_dataset_module()._load_financials(wh)


@pytest.fixture(scope="module")
def by_ticker(ratios):
    return ratios.drop_duplicates("ticker", keep="last").set_index("ticker")


def test_cash_with_restricted_cash_counts(by_ticker):
    assert by_ticker.loc["RESTRICTED", "cash_to_assets"] == pytest.approx(0.10)


def test_plain_cash_line_wins(by_ticker):
    assert by_ticker.loc["BOTH", "cash_to_assets"] == pytest.approx(0.08)


def test_bank_cash(by_ticker):
    assert by_ticker.loc["BANK", "cash_to_assets"] == pytest.approx(0.05)


def test_capex_is_the_sum_of_its_lines(by_ticker):
    assert by_ticker.loc["PARTS", "fcf_to_assets"] == pytest.approx((50 - 25) / 100 * SIX_MONTHS)


def test_total_capex_line_wins(by_ticker):
    assert by_ticker.loc["TOTAL", "fcf_to_assets"] == pytest.approx((50 - 12) / 100 * SIX_MONTHS)


def test_unpaid_capex_is_not_capex(by_ticker):
    assert pd.isna(by_ticker.loc["UNPAID", "fcf_to_assets"])


def test_an_old_filing_with_object_sections_still_parses(by_ticker):
    row = by_ticker.loc["OBJECTS"]
    assert row["cash_to_assets"] == pytest.approx(0.10)
    assert row["fcf_to_assets"] == pytest.approx((30 - 10) / 200 * SIX_MONTHS)
    assert row["roa"] == pytest.approx(4 / 200 * SIX_MONTHS)


def test_year_to_date_filings_give_the_same_yearly_rate(ratios):
    ytd = ratios[ratios["ticker"] == "YTD"].sort_values("end_date")
    assert ytd["roa"].tolist() == pytest.approx([0.10, 0.10, 0.10])
    # so the change between quarters is the business, not the months summed
    assert ytd["roa_chg_qoq"].dropna().tolist() == pytest.approx([0.0, 0.0])


def test_a_three_month_filing_is_scaled_by_four(by_ticker):
    assert by_ticker.loc["THREE", "roa"] == pytest.approx(0.10)


def test_a_filing_without_a_span_keeps_levels_but_not_flows(by_ticker):
    assert pd.isna(by_ticker.loc["NOSPAN", "roa"])
    assert by_ticker.loc["NOSPAN", "cash_to_assets"] == pytest.approx(0.08)


@pytest.mark.parametrize(
    ("start", "end", "factor"),
    [
        ("2026-01-01", "2026-03-31", 4.0),
        ("2026-01-01", "2026-06-30", 2.0),
        ("2026-01-01", "2026-09-30", 4 / 3),
        ("2025-09-28", "2026-09-26", 1.0),
        ("2026-06-30", "2026-06-30", None),  # no span
        ("2025-01-01", "2026-06-30", None),  # six quarters
        (None, "2026-06-30", None),
        ("", "2026-06-30", None),
    ],
)
def test_flow_annualizer(start, end, factor):
    got = _build_dataset_module()._flow_annualizer(start, end)
    assert got == (pytest.approx(factor) if factor is not None else None)


def test_section_items_reads_both_shapes_and_skips_junk():
    assert report_section_items([ASSETS, "Assets", {"value": 1.0}]) == [ASSETS]
    assert report_section_items({"Assets": 1.0}) == [{"concept": "Assets", "value": 1.0}]
    assert report_section_items(None) == []
    assert report_section_items("Assets") == []


def test_fair_value_reads_object_sections():
    concepts = {d["concept"]: d["value"] for d in _reported_concepts({"report": OLD_FORMAT})}
    assert concepts["NetIncomeLoss"] == 4.0
    assert concepts["Assets"] == 200.0
