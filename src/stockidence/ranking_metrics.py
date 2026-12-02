"""Walk-forward metrics for the quarterly ranking model.

The notebook fits every test quarter once per training seed and averages
the seeds' scores for each stock (a seed ensemble), so each quarter has one
ranking, built the same way as the live list. One seed's top 20 shares
about two thirds of its names with another seed's; two 15-seed ensembles
share about nine tenths. Means, t-stats and hit rates count quarters.

The rank IC is per quarter: the Spearman correlation between the model's
order and the order stocks finished in, within one quarter's cohort, then
averaged over quarters. One correlation pooled over every stock-quarter
mostly rewards scores that run high in quarters that went on to rise
(volatile cohorts after a sell-off), which is market timing, not ranking.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pandas as pd


def seed_ensemble(scored: pd.DataFrame) -> pd.DataFrame:
    """One row per (date, stock), its score averaged over the seeds.

    `scored` holds one row per (seed, date, ticker): `pred` is that seed's
    score and `real` the realized next-quarter return.
    """
    return scored.groupby(["date", "ticker"], as_index=False, sort=True).agg(
        pred=("pred", "mean"), real=("real", "first")
    )


def _one_quarter(g: pd.DataFrame) -> dict:
    """Metrics for one ranking of one quarter's cohort."""
    g = g.sort_values("pred", ascending=False)
    real = g["real"]
    universe = real.mean()
    finished = real.rank(ascending=False, method="first")  # 1 = highest realized return
    return {
        "n": len(g),
        "universe": universe,
        "top20": real.head(20).mean(),
        "top10_exc": real.head(10).mean() - universe,
        "top25_exc": real.head(25).mean() - universe,
        "topq_exc": real.head(len(g) // 5).mean() - universe,
        "prec10": (finished.head(10) <= 10).mean(),
        "prec25": (finished.head(25) <= 25).mean(),
        "ic": g["pred"].corr(real, method="spearman"),
    }


def quarter_results(ranked: pd.DataFrame) -> pd.DataFrame:
    """One row per test quarter. `ranked` holds one row per (date, stock):
    `pred` is the model's score (seed_ensemble's average) and `real` the
    realized next-quarter return."""
    import pandas as pd

    return pd.DataFrame([{"date": d, **_one_quarter(g)} for d, g in ranked.groupby("date")])


def tstat(values: pd.Series) -> float:
    return float(values.mean() / (values.std(ddof=1) / math.sqrt(len(values))))


def pooled_ic(ranked: pd.DataFrame) -> float:
    """The old headline IC, one correlation over every stock-quarter.
    Recorded for comparison with earlier runs only."""
    return float(ranked["pred"].corr(ranked["real"], method="spearman"))


def validation_summary(quarters: pd.DataFrame, seeds: int) -> dict:
    """Headline walk-forward numbers from quarter_results' output. Excess is
    vs the cohort's equal-weight mean; a hit is a quarter with positive excess."""
    out = {
        "quarters": len(quarters),
        "test_rows": int(quarters["n"].sum()),
        "seeds": seeds,
        "quarter_ic": float(quarters["ic"].mean()),
        "quarter_ic_t": tstat(quarters["ic"]),
    }
    for head in ("top10", "top25", "topq"):
        excess = quarters[f"{head}_exc"]
        out[f"{head}_excess"] = float(excess.mean())
        out[f"{head}_t"] = tstat(excess)
        out[f"{head}_hit"] = float((excess > 0).mean())
    for k in (10, 25):
        out[f"precision{k}"] = float(quarters[f"prec{k}"].mean())
        out[f"precision{k}_random"] = float((k / quarters["n"]).mean())
    return out


def beta_alpha(picks: Sequence[float], bench: Sequence[float]) -> tuple[float | None, float | None]:
    """Least-squares fit of the picks' return on the benchmark's, one pair
    per period (a quarter for the quarterly model, a week for the weekly).

    beta is how far the picks move per point the benchmark moves; alpha is
    their average return per period beyond what that beta explains. None
    when there are too few periods or the benchmark never moved.
    """
    n = len(picks)
    if n != len(bench) or n < 3 or max(bench) == min(bench):
        return None, None
    mean_p, mean_b = sum(picks) / n, sum(bench) / n
    var_b = sum((b - mean_b) ** 2 for b in bench)
    beta = sum((p - mean_p) * (b - mean_b) for p, b in zip(picks, bench)) / var_b
    return beta, mean_p - beta * mean_b
