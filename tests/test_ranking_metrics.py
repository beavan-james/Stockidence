"""Walk-forward metrics for the quarterly ranking model: each quarter is one
ranking, the seeds' scores averaged per stock, and rank IC is measured
within each quarter."""

from __future__ import annotations

import pandas as pd
import pytest

from stockidence.ranking_metrics import (
    beta_alpha,
    pooled_ic,
    quarter_results,
    seed_ensemble,
    validation_summary,
)


def _quarter(date: str, preds: list[float], reals: list[float], seed: int = 42) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "seed": seed,
            "date": pd.Timestamp(date),
            "ticker": [f"T{i:02d}" for i in range(len(preds))],
            "pred": preds,
            "real": reals,
        }
    )


def test_rank_ic_is_within_each_quarter_not_pooled():
    # Within each quarter the order is exactly backwards, but the scores run
    # high in the quarter whose returns were high: pooling calls that skill.
    scored = pd.concat(
        [
            _quarter("2020-01-01", [1, 2, 3, 4, 5], [0.04, 0.03, 0.02, 0.01, 0.00]),
            _quarter("2020-04-01", [11, 12, 13, 14, 15], [0.24, 0.23, 0.22, 0.21, 0.20]),
        ]
    )

    quarters = quarter_results(scored)

    assert quarters["ic"].tolist() == pytest.approx([-1.0, -1.0])
    assert validation_summary(quarters, seeds=1)["quarter_ic"] == pytest.approx(-1.0)
    assert pooled_ic(scored) > 0.5


def test_the_ensemble_ranks_by_each_stocks_average_score():
    # Each seed puts a different stock first; on average T01 leads.
    reals = [0.01, 0.05, 0.02]
    scored = pd.concat(
        [
            _quarter("2021-01-01", [1.0, 0.6, 0.0], reals, seed=42),
            _quarter("2021-01-01", [0.0, 0.6, 1.0], reals, seed=7),
        ]
    )

    ranked = seed_ensemble(scored)

    assert ranked["ticker"].tolist() == ["T00", "T01", "T02"]
    assert ranked["pred"].tolist() == pytest.approx([0.5, 0.6, 0.5])
    assert ranked["real"].tolist() == pytest.approx(reals)
    assert ranked.sort_values("pred", ascending=False)["ticker"].iloc[0] == "T01"
    quarters = quarter_results(ranked)
    assert len(quarters) == 1
    assert quarters["n"].iloc[0] == 3


def test_summary_counts_stocks_and_quarters_not_seeds():
    reals = [0.01 * i for i in range(20)]
    scored = pd.concat(
        [
            _quarter(date, [float(i) for i in range(20)], reals, seed=seed)
            for date in ("2022-01-01", "2022-04-01", "2022-07-01")
            for seed in (42, 7, 123)
        ]
    )

    summary = validation_summary(quarter_results(seed_ensemble(scored)), seeds=3)

    assert summary["quarters"] == 3
    assert summary["test_rows"] == 60
    assert summary["seeds"] == 3
    assert summary["precision10"] == pytest.approx(1.0)
    assert summary["precision10_random"] == pytest.approx(0.5)


def test_beta_and_alpha_of_a_leveraged_pick():
    bench = [0.05, -0.02, 0.03, 0.10, -0.06]
    picks = [0.01 + 1.5 * b for b in bench]

    beta, alpha = beta_alpha(picks, bench)

    assert beta == pytest.approx(1.5)
    assert alpha == pytest.approx(0.01)


def test_beta_and_alpha_need_three_quarters_and_a_moving_benchmark():
    assert beta_alpha([0.1, 0.2], [0.05, 0.06]) == (None, None)
    assert beta_alpha([0.1, 0.2, 0.3], [0.05, 0.05, 0.05]) == (None, None)
