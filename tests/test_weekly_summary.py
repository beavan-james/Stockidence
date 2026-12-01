"""The weekly track record's summary: the top 10's lead over the S&P 500 and
the whole list, and its beta and alpha vs the S&P."""

from __future__ import annotations

import pytest

from stockidence.service import weekly


def test_summary_fits_the_top_10s_beta_and_alpha_on_the_index():
    spx = [0.01, -0.02, 0.03, 0.00]
    # Top 10 = 1.5 × the index + 0.2% a week; the list is irrelevant to the fit.
    rows = [(1.5 * s + 0.002, 0.0, s) for s in spx]
    s = weekly._summary(rows)
    assert s["beta"] == pytest.approx(1.5)
    assert s["alpha"] == pytest.approx(0.002)
    assert s["weeks"] == 4
    assert s["hit_rate_vs_spx"] == pytest.approx(0.75)  # the -2% week trails it


def test_weeks_missing_a_return_are_left_out_of_the_fit():
    rows = [
        (0.02, 0.0, 0.01),
        (None, 0.0, 0.02),
        (0.035, 0.0, 0.02),
        (0.005, 0.0, 0.0),
        (0.01, 0.0, None),
    ]
    s = weekly._summary(rows)
    assert s["beta"] == pytest.approx(1.5)
    assert s["alpha"] == pytest.approx(0.005)


def test_too_few_weeks_leave_beta_and_alpha_blank():
    s = weekly._summary([(0.01, 0.0, 0.01), (0.02, 0.0, 0.02)])
    assert s["beta"] is None and s["alpha"] is None
