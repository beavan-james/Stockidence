"""Walk-forward metrics for the quarterly ranking model: rank IC is measured
within each quarter, and seeds are averaged within a quarter before any
mean, t-stat or hit rate is taken over quarters."""

from __future__ import annotations

import pandas as pd
import pytest

from stockidence.ranking_metrics import beta_alpha, pooled_ic, quarter_results, validation_summary


def _quarter(date: str, preds: list[float], reals: list[float], seed: int = 42) -> pd.DataFrame:
    return pd.DataFrame({"seed": seed, "date": pd.Timestamp(date), "pred": preds, "real": reals})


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


def test_seeds_are_averaged_within_the_quarter():
    reals = [0.01 * i for i in range(25)]
    best_first = [float(i) for i in range(25)]
    worst_first = [float(-i) for i in range(25)]
    scored = pd.concat(
        [
            _quarter("2021-01-01", best_first, reals, seed=42),
            _quarter("2021-01-01", worst_first, reals, seed=7),
        ]
    )

    quarters = quarter_results(scored)

    assert len(quarters) == 1
    assert quarters["n"].iloc[0] == 25
    universe = sum(reals) / 25
    top10_best = sum(reals[-10:]) / 10 - universe
    top10_worst = sum(reals[:10]) / 10 - universe
    assert quarters["top10_exc"].iloc[0] == pytest.approx((top10_best + top10_worst) / 2)
    assert quarters["ic"].iloc[0] == pytest.approx(0.0)


def test_summary_counts_quarters_not_seed_quarters():
    reals = [0.01 * i for i in range(20)]
    scored = pd.concat(
        [
            _quarter(date, [float(i) for i in range(20)], reals, seed=seed)
            for date in ("2022-01-01", "2022-04-01", "2022-07-01")
            for seed in (42, 7, 123)
        ]
    )

    summary = validation_summary(quarter_results(scored), seeds=3)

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
