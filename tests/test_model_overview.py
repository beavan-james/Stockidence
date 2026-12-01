"""GET /api/model/overview: the persisted walk-forward validation metrics.

The retrain notebook appends one mart.model_validation row per run; the
overview serves the newest and must degrade to None before the first run
that records it.
"""

from __future__ import annotations

import pytest

from stockidence.service import ranking
from stockidence.storage import Warehouse

_COLS = (
    "run_at, as_of, quarters, test_rows, rank_ic, top10_excess, top10_t, top10_hit,"
    " top25_excess, top25_t, top25_hit, topq_excess, topq_t, topq_hit,"
    " precision10, precision10_random, precision25, precision25_random,"
    " train_rows, train_tickers, train_first, train_last"
)


def _warehouse(tmp_path, monkeypatch):
    wh = Warehouse(tmp_path / "w.duckdb")
    wh.init_schema()
    monkeypatch.setenv("STOCKIDENCE_DB", str(tmp_path / "w.duckdb"))
    return wh


def _insert(wh, run_at, rank_ic, train_rows):
    with wh.connect() as con:
        con.execute(
            f"INSERT INTO mart.model_validation ({_COLS}) VALUES"
            " (?, '2026-09-30', 26, 7691, ?, 0.0425, 1.51, 0.62, 0.0413, 1.91, 0.62,"
            " 0.0262, 1.82, 0.62, 0.146, 0.034, 0.218, 0.085, ?, 380,"
            " '2012-09-30', '2026-06-30')",
            [run_at, rank_ic, train_rows],
        )


def test_overview_serves_latest_validation_run(tmp_path, monkeypatch):
    wh = _warehouse(tmp_path, monkeypatch)
    _insert(wh, "2026-07-01 03:30:00", 0.1634, 15874)
    _insert(wh, "2026-10-03 23:53:00", 0.1424, 15916)

    v = ranking.get_model_overview()["validation"]

    assert v["rank_ic"] == 0.1424
    assert v["train_rows"] == 15916
    assert v["train_tickers"] == 380
    assert v["test_rows"] == 7691
    assert v["precision10_random"] == 0.034
    # Dates are JSON-ready strings, like the rest of the overview.
    assert v["as_of"] == "2026-09-30"
    assert v["train_first"] == "2012-09-30"
    assert v["run_at"].startswith("2026-10-03T23:53")


def test_overview_validation_is_none_before_first_recorded_run(tmp_path, monkeypatch):
    _warehouse(tmp_path, monkeypatch)

    overview = ranking.get_model_overview()

    assert overview["validation"] is None
    assert overview["track_record"] == []


def _track(wh, rows):
    with wh.connect() as con:
        con.executemany(
            "INSERT INTO mart.model_track_record"
            " (quarter, top20_return, universe_return, spx_return, n_stocks, source)"
            " VALUES (?, ?, ?, ?, 400, 'backtest')",
            rows,
        )


def test_summary_leads_over_the_index_and_the_list_with_beta_and_alpha(tmp_path, monkeypatch):
    wh = _warehouse(tmp_path, monkeypatch)
    # The top 20 moves 1.5x the S&P plus 1 pp a quarter; the list trails it.
    spx = [0.05, -0.04, 0.03, 0.10]
    _track(
        wh,
        [
            (f"2025-{m:02d}-{d}", 0.01 + 1.5 * s, s - 0.02, s)
            for (m, d), s in zip([(3, 31), (6, 30), (9, 30), (12, 31)], spx)
        ],
    )

    s = ranking.get_model_overview()["summary"]

    assert s["quarters"] == 4
    assert s["avg_excess_vs_spx"] == pytest.approx(0.01 + 0.5 * sum(spx) / 4)
    assert s["hit_rate_vs_spx"] == 0.75
    assert s["avg_excess_vs_universe"] == pytest.approx(0.03 + 0.5 * sum(spx) / 4)
    assert s["hit_rate_vs_universe"] == 1.0
    assert s["beta"] == pytest.approx(1.5)
    assert s["alpha"] == pytest.approx(0.01)


def test_summary_is_empty_before_the_first_track_record(tmp_path, monkeypatch):
    _warehouse(tmp_path, monkeypatch)

    s = ranking.get_model_overview()["summary"]

    assert s["quarters"] == 0
    assert s["avg_excess_vs_universe"] is None
    assert s["beta"] is None and s["alpha"] is None


def test_overview_serves_the_per_quarter_ic_once_a_run_records_it(tmp_path, monkeypatch):
    wh = _warehouse(tmp_path, monkeypatch)
    _insert(wh, "2026-10-03 23:53:00", 0.1424, 15916)
    assert ranking.get_model_overview()["validation"]["quarter_ic"] is None

    with wh.connect() as con:
        con.execute(
            f"INSERT INTO mart.model_validation ({_COLS}, quarter_ic, quarter_ic_t, seeds) VALUES"
            " ('2026-12-01 04:04:00', '2026-09-30', 26, 10780, 0.0965, 0.0222, 1.25, 0.54,"
            " 0.0213, 1.37, 0.58, 0.0107, 1.11, 0.5, 0.109, 0.024, 0.151, 0.060, 20870, 544,"
            " '2012-09-30', '2026-06-30', 0.0239, 0.64, 3)"
        )

    v = ranking.get_model_overview()["validation"]
    assert v["quarter_ic"] == 0.0239
    assert v["seeds"] == 3
