"""The weekly model's two short-term inputs, built in the weekly dataset:
last week's move against its sector (rev_1w_sector) and 12-1 momentum
(mom_12_1), the past year's return without its latest four weeks."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from stockidence import weekly

bd = weekly._build_dataset_module()
MONDAY = pd.Timestamp("2025-06-02")


def test_every_weekly_input_is_built_by_the_weekly_dataset():
    assert set(weekly.FEATURES) <= set(bd.WEEKLY_ALL_FEATURES)
    assert {"rev_1w_sector", "mom_12_1"} <= set(weekly.FEATURES)


def test_last_weeks_move_is_measured_against_its_sector():
    df = pd.DataFrame(
        {
            "date": [MONDAY] * 5,
            "sector": ["Technology", "Technology", "Technology", "Energy", None],
            "return_1w": [0.01, 0.02, 0.06, -0.03, 0.05],
        }
    )
    rel = bd._sector_relative(df, "return_1w")
    # Technology's median is 2%; Energy is its own sector; the stock without
    # a sector against the whole week's median (2%).
    assert rel.tolist() == pytest.approx([-0.01, 0.0, 0.04, 0.0, 0.03])


def test_sectors_are_compared_within_their_own_week():
    df = pd.DataFrame(
        {
            "date": [MONDAY, MONDAY, MONDAY + pd.Timedelta(weeks=1)],
            "sector": ["Energy"] * 3,
            "return_1w": [0.01, 0.03, 0.10],
        }
    )
    assert bd._sector_relative(df, "return_1w").tolist() == pytest.approx([-0.01, 0.01, 0.0])


def _weekly_rows(closes: list[float]) -> pd.DataFrame:
    n = len(closes)
    return pd.DataFrame(
        {
            "ticker": "AAA",
            "sector": "Technology",
            "date": pd.date_range(MONDAY, periods=n, freq="W-MON"),
            "close": closes,
            "high": closes,
            "low": closes,
            "volume": 1_000.0,
            "max_252": max(closes),
            "macd_hist": 0.0,
            "bb_upper_20": np.array(closes) + 1,
            "bb_lower_20": np.array(closes) - 1,
        }
    )


def test_12_1_momentum_leaves_out_the_latest_four_weeks():
    closes = [100 * 1.01**i for i in range(60)]
    out = bd._add_weekly_features(_weekly_rows(closes)).reset_index(drop=True)
    # Week 59 over week 55 is left out: the close 4 weeks back over the
    # close 52 weeks back, 48 weeks of 1% a week.
    assert out.loc[59, "mom_12_1"] == pytest.approx(1.01**48 - 1)
    assert out.loc[59, "return_12m"] == pytest.approx(1.01**52 - 1)
    assert out["mom_12_1"].iloc[:52].isna().all()  # under a year of history
