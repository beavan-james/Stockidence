"""Training and the live lists keep a row whose roe, debt_equity or
current_ratio is blank (undefined for banks, insurers and negative-equity
firms) and still drop a row missing any other input. The quarterly notebook
and the weekly module keep the same list."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

import pandas as pd

from stockidence import weekly

NOTEBOOK = (
    Path(__file__).resolve().parents[1] / "Model" / "notebooks" / "production_ranking_model.ipynb"
)


def _cohort(n: int = 25) -> pd.DataFrame:
    rows = [
        {
            "date": pd.Timestamp("2025-06-02"),
            "ticker": f"T{i:02d}",
            "sector": "Financials",
            weekly.TARGET: 0.01 * i,
            **{f: 1.0 + 0.1 * ((i * (k + 3)) % 7) for k, f in enumerate(weekly.FEATURES)},
            "in_index": True,
            "sp500_status": "current",
        }
        for i in range(n)
    ]
    return pd.DataFrame(rows)


def test_training_keeps_rows_with_the_three_ratios_blank():
    df = _cohort()
    df.loc[0, "roe"] = None  # negative equity
    df.loc[1, "debt_equity"] = None
    df.loc[2, "current_ratio"] = None  # a bank: no current assets or liabilities
    assert len(weekly.training_frame(df)) == 25


def test_training_drops_a_row_missing_any_other_input():
    df = _cohort()
    df.loc[0, "roa"] = None
    df.loc[1, "return_3m"] = None
    assert set(weekly.training_frame(df)["ticker"]) == {f"T{i:02d}" for i in range(2, 25)}


def test_live_list_ranks_a_bank_without_a_current_ratio():
    df = _cohort(3)
    df.loc[0, "current_ratio"] = None
    df.loc[1, "cash_to_assets"] = None
    assert weekly._rankable(df)["ticker"].tolist() == ["T00", "T02"]


def test_a_blank_ratio_still_gets_a_score():
    df = _cohort()
    df.loc[::3, "current_ratio"] = None
    bst = weekly.fit_ranker(weekly.training_frame(df))
    ranked = weekly.rank_cohort(bst, df).set_index("ticker")
    assert len(ranked) == 25
    assert math.isfinite(ranked.loc["T00", "score"])


def test_notebook_keeps_the_same_list():
    cells = json.loads(NOTEBOOK.read_text())["cells"]
    source = "".join("".join(c["source"]) for c in cells if c["cell_type"] == "code")
    found = re.search(r"^MAY_BE_BLANK = (\[.*?\])$", source, re.MULTILINE)
    assert found, "the notebook defines MAY_BE_BLANK"
    assert json.loads(found.group(1)) == list(weekly.MAY_BE_BLANK)
