"""DuckDB persistence: schema bootstrap, raw landing, watermark tracking.

Layers follow ARCHITECTURE.md:
  raw      — landed API responses at their natural grain (e.g. one row per
             price bar), payload kept as an untouched JSON blob
  staging  — typed / cleaned / deduped (next phase)
  mart     — scored output read by the frontend
  control  — pipeline metadata (watermarks)

The raw layer doubles as the staleness-aware cache: table PKs are the
watermark grain, so re-landing the same key overwrites idempotently, and
control.watermarks records when each (endpoint, dimension) was last fetched.

Single-writer rule: all writes go through this module (i.e. through Dagster).
Readers (frontend) open their own read-only connections.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb

from .config import repo_root

_REPO_ROOT = repo_root()
# Calendar days between consecutive daily bars that count as a history hole.
PRICE_GAP_DAYS = 10

DEFAULT_DB_PATH = os.environ.get("STOCKIDENCE_DB", str(_REPO_ROOT / "data" / "stockidence.duckdb"))

# artifact table -> key columns (name, duckdb type). payload + fetched_at are
# appended to every table. Keys match the registry watermark/artifact names.
RAW_SCHEMA: dict[str, list[tuple[str, str]]] = {
    "raw_commodities": [("nominal", "VARCHAR"), ("date", "DATE")],
    "raw_macro_indicators": [("indicator", "VARCHAR"), ("date", "DATE")],
    "raw_quotes": [("ticker", "VARCHAR")],
    "raw_prices_daily": [("ticker", "VARCHAR"), ("date", "DATE")],
    "raw_stock_symbols": [("mic", "VARCHAR"), ("symbol", "VARCHAR")],
    # bucket (top_gainers / top_losers / most_actively_traded) is part of the
    # grain: a ticker can sit in two lists the same day, and keying on
    # (ticker, date) alone kept only whichever list was written last.
    "raw_gainers_losers": [("ticker", "VARCHAR"), ("date", "DATE"), ("bucket", "VARCHAR")],
    "raw_ipo_calendar": [("symbol", "VARCHAR"), ("date", "DATE")],
    "raw_earnings_calendar": [("symbol", "VARCHAR"), ("quarter", "INTEGER"), ("year", "INTEGER")],
    "raw_news_articles": [("article_id", "VARCHAR")],
    "news_ticker_sentiment": [("article_id", "VARCHAR"), ("ticker", "VARCHAR")],
    # one row per ticker whose deep news history has been backfilled; the
    # staleness gate reads it as the ticker_news watermark (the shared
    # article/junction tables can't serve that role — their leading key is
    # article_id, and the daily market_news job writes into them too)
    "ticker_news_fetches": [("ticker", "VARCHAR")],
    "raw_company_profile": [("ticker", "VARCHAR")],
    # /stock/metrics lands one row PER metric per period: the metric is part
    # of the natural grain, otherwise rows in the same (quarter, year) would
    # clobber each other on the PK.
    "raw_basic_financials": [
        ("ticker", "VARCHAR"),
        ("quarter", "INTEGER"),
        ("year", "INTEGER"),
        ("metric", "VARCHAR"),
    ],
    "raw_financials_reported": [
        ("ticker", "VARCHAR"),
        ("quarter", "INTEGER"),
        ("year", "INTEGER"),
    ],
    # SEC companyfacts balance sheets, one row per filing. Keyed on the
    # filing's accession number, the same id Finnhub's filings carry, so
    # staging matches the two exactly.
    "raw_sec_balance_sheets": [("ticker", "VARCHAR"), ("accession_number", "VARCHAR")],
    "raw_eps_surprises": [("ticker", "VARCHAR"), ("quarter", "INTEGER"), ("year", "INTEGER")],
    "raw_transcript_segments": [
        ("ticker", "VARCHAR"),
        ("quarter", "INTEGER"),
        ("year", "INTEGER"),
        ("speaker_sequence", "INTEGER"),
    ],
    "raw_insider_sentiment": [("ticker", "VARCHAR"), ("year", "INTEGER"), ("month", "INTEGER")],
    "raw_recommendation_trends": [("ticker", "VARCHAR"), ("period", "DATE")],
    "raw_peers": [("ticker", "VARCHAR")],
    # market-wide index series from FRED — keyed (series, date), not per ticker
    "raw_fred_market": [("series", "VARCHAR"), ("date", "DATE")],
    # SEC's ticker -> CIK list (files/company_tickers.json), one row per
    # ticker; a snapshot, so a landing bumps one watermark
    "raw_sec_company_tickers": [("ticker", "VARCHAR")],
    # index membership spells, keyed like the source list: a ticker re-added
    # after a removal gets a second row. index_name leads so one fetch bumps
    # one watermark ("SP500"), not one per ticker.
    "raw_sp500_membership": [
        ("index_name", "VARCHAR"),
        ("ticker", "VARCHAR"),
        ("start_date", "DATE"),
    ],
}


def _migrate_gainers_losers_bucket(con) -> None:
    """One-off: rebuild raw_gainers_losers keyed on (ticker, date, bucket).

    Tables created before bucket joined the key have no bucket column, and
    CREATE TABLE IF NOT EXISTS leaves them as they are. The bucket was always
    in the payload, so existing rows keep it. Idempotent: a no-op once the
    column exists.
    """
    has_bucket = con.execute(
        "SELECT COUNT(*) FROM information_schema.columns"
        " WHERE table_schema = 'raw' AND table_name = 'raw_gainers_losers'"
        " AND column_name = 'bucket'"
    ).fetchone()[0]
    if has_bucket:
        return
    # One transaction: a crash mid-rebuild leaves the old table untouched
    # rather than a half-built _v2 that would block the next attempt.
    con.execute("BEGIN TRANSACTION")
    con.execute(
        """
        CREATE TABLE raw.raw_gainers_losers_v2 (
            ticker     VARCHAR,
            date       DATE,
            bucket     VARCHAR,
            payload    JSON NOT NULL,
            fetched_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (ticker, date, bucket)
        )
        """
    )
    con.execute(
        """
        INSERT INTO raw.raw_gainers_losers_v2
        SELECT ticker, date,
               COALESCE(json_extract_string(payload, '$.bucket'), 'unknown'),
               payload, fetched_at
        FROM raw.raw_gainers_losers
        """
    )
    con.execute("DROP TABLE raw.raw_gainers_losers")
    con.execute("ALTER TABLE raw.raw_gainers_losers_v2 RENAME TO raw_gainers_losers")
    con.execute("COMMIT")


# Columns added to tables after they were first created: CREATE TABLE IF
# NOT EXISTS leaves an existing table as it is, so each is added here when
# missing. Appended, so they follow the table's original columns.
_ADDED_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "staging.stg_news_articles": [("feed", "VARCHAR"), ("items", "VARCHAR[]")],
    "mart.news_digests": [("sp500_return", "DOUBLE"), ("vix", "DOUBLE")],
    "mart.news_digest_stories": [("event", "DOUBLE"), ("size", "DOUBLE")],
    # rank_ic stays the pooled correlation earlier runs recorded;
    # quarter_ic is the within-quarter one the Model page shows.
    "mart.model_validation": [
        ("quarter_ic", "DOUBLE"),
        ("quarter_ic_t", "DOUBLE"),
        ("seeds", "INTEGER"),
    ],
}


def _add_missing_columns(con) -> None:
    for table, columns in _ADDED_COLUMNS.items():
        for name, typ in columns:
            con.execute(f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS "{name}" {typ}')


@dataclass(frozen=True)
class Watermark:
    """Most recent fetch of one (endpoint, dimension)."""

    endpoint: str
    dimension_key: str
    fetched_at: datetime
    high_watermark: str | None = None


def one_row(cursor: duckdb.DuckDBPyConnection) -> tuple[Any, ...]:
    """The row of a query that always returns exactly one: an aggregate with
    no GROUP BY (COUNT, MAX) or an INSERT's row count."""
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("expected one row, the query returned none")
    return row


def make_dimension_key(values: dict[str, Any], order: tuple[str, ...]) -> str:
    """Join watermark fields into a stable string key, e.g. ('AAPL',)."""
    return "|".join(str(values[k]) for k in order)


# staging-derived tables: registry derivations land here (stg_*). Staging is
# cleaning only — typed, deduped, validated. Unlike raw tables (whose dicts
# ARE the natural keys), STAGING_SCHEMA lists the full column layout — the PK
# is the (ticker, date) grain, kept separate below so rebuilds can legally
# write NULLs (first-bar returns).
STAGING_SCHEMA: dict[str, list[tuple[str, str]]] = {
    "stg_prices_daily": [
        ("ticker", "VARCHAR"),
        ("date", "DATE"),
        ("open", "DOUBLE"),
        ("high", "DOUBLE"),
        ("low", "DOUBLE"),
        ("close", "DOUBLE"),
        ("volume", "DOUBLE"),
        ("return_1d", "DOUBLE"),
    ],
    # typed FRED values: raw's "value" is a string (and "." is the missing
    # sentinel); staging casts to DOUBLE and keeps only numeric observations.
    # The PK is (series, date) — market-wide, not per ticker.
    "stg_fred_market": [
        ("series", "VARCHAR"),
        ("date", "DATE"),
        ("value", "DOUBLE"),
    ],
    # S&P 500 membership spells: one per spell the source list holds, split
    # where a ticker changed companies. `ticker` is the company's ticker
    # today; end_date is the first day out (NULL for a current member). The
    # PK is the source grain, (listed_ticker, start_date).
    "stg_sp500_membership": [
        ("listed_ticker", "VARCHAR"),
        ("start_date", "DATE"),
        ("end_date", "DATE"),
        ("ticker", "VARCHAR"),
    ],
    # one row per Finnhub filing, its empty balance sheet filled from SEC
    # (bs_source says which). The PK is (ticker, accession_number).
    "stg_financials_reported": [
        ("ticker", "VARCHAR"),
        ("accession_number", "VARCHAR"),
        ("year", "INTEGER"),
        ("quarter", "INTEGER"),
        ("form", "VARCHAR"),
        ("filed_date", "DATE"),
        ("end_date", "DATE"),
        ("bs_source", "VARCHAR"),
        ("payload", "JSON"),
    ],
    # one row per article, every source typed into the same columns.
    # published_at is UTC; tickers are the stocks the article is about.
    # fetched_at carries over from raw and is the incremental rebuild's high
    # watermark. feed says where the article came from (finnhub_general,
    # finnhub_company, alpha_vantage, sec_8k, fed, bls, sec_press, ftc);
    # items are an 8-K's item numbers. The PK is article_id alone.
    "stg_news_articles": [
        ("article_id", "VARCHAR"),
        ("published_at", "TIMESTAMP"),
        ("provider", "VARCHAR"),
        ("source", "VARCHAR"),
        ("headline", "VARCHAR"),
        ("summary", "VARCHAR"),
        ("url", "VARCHAR"),
        ("tickers", "VARCHAR[]"),
        ("fetched_at", "TIMESTAMPTZ"),
        ("feed", "VARCHAR"),
        ("items", "VARCHAR[]"),
    ],
    # main text of each fetched article page (raw.news_article_pages), cut to
    # the first MAX_WORDS words; `words` counts the whole article, and
    # `truncated` says the text was cut. `extractor` names the extraction
    # library and version, so a new version re-extracts every page.
    "stg_news_article_text": [
        ("url", "VARCHAR"),
        ("text", "VARCHAR"),
        ("words", "INTEGER"),
        ("truncated", "BOOLEAN"),
        ("extractor", "VARCHAR"),
        ("extracted_at", "TIMESTAMPTZ"),
    ],
}

# Staging tables whose PK isn't their first two columns.
_STAGING_PK: dict[str, tuple[str, ...]] = {
    "stg_news_articles": ("article_id",),
    "stg_news_article_text": ("url",),
}


# mart tables: aggregations and derivations the scoring layer reads — resampled
# OHLCV, technical indicators, rolling/advanced analytics. Keyed (ticker, date);
# rebuilt per ticker, never appended.
MART_SCHEMA: dict[str, list[tuple[str, str]]] = {
    "m_prices_weekly": [
        ("ticker", "VARCHAR"),
        ("date", "DATE"),
        ("open", "DOUBLE"),
        ("high", "DOUBLE"),
        ("low", "DOUBLE"),
        ("close", "DOUBLE"),
        ("volume", "DOUBLE"),
    ],
    "m_prices_monthly": [
        ("ticker", "VARCHAR"),
        ("date", "DATE"),
        ("open", "DOUBLE"),
        ("high", "DOUBLE"),
        ("low", "DOUBLE"),
        ("close", "DOUBLE"),
        ("volume", "DOUBLE"),
    ],
    "m_technical_indicators": [
        ("ticker", "VARCHAR"),
        ("date", "DATE"),
        ("sma_20", "DOUBLE"),
        ("sma_50", "DOUBLE"),
        ("sma_200", "DOUBLE"),
        ("ema_12", "DOUBLE"),
        ("ema_26", "DOUBLE"),
        ("macd", "DOUBLE"),
        ("macd_signal", "DOUBLE"),
        ("macd_hist", "DOUBLE"),
        ("rsi_14", "DOUBLE"),
        ("atr_14", "DOUBLE"),
        ("adx_14", "DOUBLE"),
        ("plus_di_14", "DOUBLE"),
        ("minus_di_14", "DOUBLE"),
        ("stoch_k_14", "DOUBLE"),
        ("stoch_d_14", "DOUBLE"),
        ("cci_20", "DOUBLE"),
        ("ad", "DOUBLE"),
        ("obv", "DOUBLE"),
        ("bb_upper_20", "DOUBLE"),
        ("bb_mid_20", "DOUBLE"),
        ("bb_lower_20", "DOUBLE"),
    ],
    "m_advanced_analytics": [
        ("ticker", "VARCHAR"),
        ("date", "DATE"),
        ("close", "DOUBLE"),
        ("min_252", "DOUBLE"),
        ("max_252", "DOUBLE"),
        ("mean_252", "DOUBLE"),
        ("stddev_252", "DOUBLE"),
        ("variance_252", "DOUBLE"),
        ("max_drawdown_252", "DOUBLE"),
        ("min_all", "DOUBLE"),
        ("max_all", "DOUBLE"),
        ("mean_all", "DOUBLE"),
    ],
    # market-wide regime table (no ticker): VIX + S&P500 levels with
    # close-to-close momentum over the horizons the dataset snapshots as-of.
    # NULL before the series' history (S&P500 starts ~2016 on FRED).
    "m_fred_market": [
        ("date", "DATE"),
        ("spx", "DOUBLE"),
        ("vix", "DOUBLE"),
        ("spx_ret_5d", "DOUBLE"),
        ("spx_ret_21d", "DOUBLE"),
        ("spx_ret_63d", "DOUBLE"),
        ("spx_ret_126d", "DOUBLE"),
        ("spx_ret_252d", "DOUBLE"),
        ("vix_chg_5d", "DOUBLE"),
        ("vix_chg_21d", "DOUBLE"),
    ],
}


# mart snapshot tables: one row per ticker, latest run wins (like the
# company-profile raw table). Written by the scoring asset on every ticker
# score; `computed_at` stamps the run for the frontend. m_rating_components
# is keyed per (ticker, category, component) — one run replaces a ticker's
# whole component set, so the key just needs to pin one row per component.
MART_SNAPSHOT_SCHEMA: dict[str, list[tuple[str, str]]] = {
    "m_confidence_ratings": [
        ("ticker", "VARCHAR"),
        ("computed_at", "TIMESTAMPTZ"),
        ("confidence_score", "DOUBLE"),
        ("rating", "VARCHAR"),
        ("valuation_score", "DOUBLE"),
        ("trend_score", "DOUBLE"),
        ("sentiment_score", "DOUBLE"),
        ("moat_score", "DOUBLE"),
        ("volatility_score", "DOUBLE"),
        ("fair_value", "DOUBLE"),
        ("target_price", "DOUBLE"),
        ("valuation_override_applied", "BOOLEAN"),
    ],
    "m_rating_components": [
        ("ticker", "VARCHAR"),
        ("computed_at", "TIMESTAMPTZ"),
        ("category", "VARCHAR"),
        ("component", "VARCHAR"),
        ("value", "DOUBLE"),
        ("weight", "DOUBLE"),
        ("source", "VARCHAR"),
    ],
    "m_buy_plans": [
        ("ticker", "VARCHAR"),
        ("computed_at", "TIMESTAMPTZ"),
        ("advised_buy_price", "DOUBLE"),
        ("stop_loss", "DOUBLE"),
        ("holding_style", "VARCHAR"),
    ],
}


def _json_default(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


class Warehouse:
    """DuckDB store for the pipeline. All writes funnel through here.

    With `create_schema`, the first connection bootstraps the schema. Building
    the store never touches the file, so a Dagster resource can hold one
    without taking the write lock before its op has the warehouse pool slot.
    """

    def __init__(self, path: str | Path | None = None, *, create_schema: bool = False) -> None:
        self.path = Path(path) if path else Path(DEFAULT_DB_PATH)
        self._schema_pending = create_schema

    def connect(
        self,
        read_only: bool = False,
        *,
        max_attempts: int = 40,
        base_delay: float = 0.2,
    ) -> duckdb.DuckDBPyConnection:
        """Open a connection to the DuckDB file.

        DuckDB's file lock is exclusive per process: while ANY process holds
        the file open read-write, even read_only opens are refused, and while
        any process holds it read-only, writers are refused. Parallel Dagster
        steps (and the frontend) all funnel through this store, so opens can
        transiently hit "Could not set lock on file". Both modes retry with
        backoff until the lock frees instead of crashing the run.
        """
        if self._schema_pending:
            self._schema_pending = False  # init_schema connects too
            try:
                self.init_schema()
            except BaseException:
                self._schema_pending = True  # the next connection tries again
                raise
        last_error: Exception | None = None
        for attempt in range(max_attempts):
            try:
                return duckdb.connect(str(self.path), read_only=read_only)
            except duckdb.IOException as exc:  # lock held by another process
                last_error = exc
                time.sleep(base_delay * (attempt + 1))
        raise last_error or RuntimeError("warehouse connect failed")

    def init_schema(self) -> None:
        """Idempotent bootstrap of schemas, raw tables, and watermarks."""
        with self.connect() as con:
            for schema in ("raw", "staging", "mart", "control"):
                con.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS control.watermarks (
                    endpoint       VARCHAR NOT NULL,
                    dimension_key  VARCHAR NOT NULL,
                    fetched_at     TIMESTAMPTZ NOT NULL,
                    high_watermark VARCHAR,
                    PRIMARY KEY (endpoint, dimension_key)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS control.ticker_requests (
                    ticker       VARCHAR NOT NULL,
                    requested_at TIMESTAMPTZ NOT NULL,
                    status       VARCHAR NOT NULL DEFAULT 'pending',
                    PRIMARY KEY (ticker)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS control.pipeline_failures (
                    run_id        VARCHAR NOT NULL,
                    job_name      VARCHAR NOT NULL,
                    failed_at     TIMESTAMPTZ NOT NULL,
                    error_message VARCHAR,
                    PRIMARY KEY (run_id)
                )
                """
            )
            for table, keys in RAW_SCHEMA.items():
                cols = ", ".join(f'"{name}" {typ}' for name, typ in keys)
                pk = ", ".join(f'"{name}"' for name, _ in keys)
                con.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS raw."{table}" (
                        {cols},
                        payload    JSON NOT NULL,
                        fetched_at TIMESTAMPTZ NOT NULL,
                        PRIMARY KEY ({pk})
                    )
                    """
                )
            _migrate_gainers_losers_bucket(con)
            # Publisher pages behind the digest's links (ingest.articles), one
            # row per URL. Not an API response, so not the payload/fetched_at
            # layout above: each fetch attempt updates the row in place.
            # robots is the robots.txt verdict for that URL (allowed /
            # disallowed / ai_optout / unreachable); html is null unless the
            # page came back as HTML from an allowed URL.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS raw.news_article_pages (
                    url VARCHAR NOT NULL,
                    domain VARCHAR NOT NULL,
                    robots VARCHAR NOT NULL,
                    http_status INTEGER,
                    final_url VARCHAR,
                    html VARCHAR,
                    error VARCHAR,
                    attempts INTEGER NOT NULL,
                    first_tried_at TIMESTAMPTZ NOT NULL,
                    last_tried_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (url)
                )
                """
            )
            for table, keys in STAGING_SCHEMA.items():
                cols = ", ".join(f'"{name}" {typ}' for name, typ in keys)
                # staging PK = the first two declared columns: (ticker, date)
                # for bars, (series, date) for the market-wide FRED table,
                # (ticker, accession_number) for filings. Exceptions are
                # listed in _STAGING_PK.
                pk_cols = _STAGING_PK.get(table, tuple(name for name, _ in keys[:2]))
                pk = ", ".join(f'"{name}"' for name in pk_cols)
                con.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS staging."{table}" (
                        {cols},
                        PRIMARY KEY ({pk})
                    )
                    """
                )
            for table, keys in MART_SCHEMA.items():
                cols = ", ".join(f'"{name}" {typ}' for name, typ in keys)
                if "ticker" in {name for name, _ in keys}:
                    pk = ", ".join(f'"{name}"' for name in ("ticker", "date"))
                else:
                    # market-wide table (m_fred_market): one row per date
                    pk = f'"{keys[0][0]}"'
                con.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS mart."{table}" (
                        {cols},
                        PRIMARY KEY ({pk})
                    )
                    """
                )
            for table, keys in MART_SNAPSHOT_SCHEMA.items():
                if table == "m_rating_components":
                    pk = ", ".join(f'"{name}"' for name in ("ticker", "category", "component"))
                else:
                    pk = "ticker"
                cols = ", ".join(f'"{name}" {typ}' for name, typ in keys)
                con.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS mart."{table}" (
                        {cols},
                        PRIMARY KEY ({pk})
                    )
                    """
                )
            # Presentation views over the mart snapshots: the documented
            # frontend contract (as_of/company_name mapped from the raw
            # profile snapshot, advice aliasing the rating label, and the
            # buy-plan column name from the README). The m_* tables stay the
            # storage layer; these views are the read API for the UI.
            con.execute(
                """
                CREATE OR REPLACE VIEW mart.confidence_ratings AS
                SELECT cr.ticker,
                       COALESCE(p.company_name, cr.ticker) AS company_name,
                       p.logo,
                       cr.computed_at AS as_of,
                       cr.confidence_score,
                       -- ratings are stored as 'Strong Buy' etc.; the read
                       -- contract is UPPER_SNAKE (frontend Advice enum)
                       REPLACE(UPPER(cr.rating), ' ', '_') AS advice,
                       cr.volatility_score,
                       cr.fair_value,
                       cr.target_price
                FROM mart.m_confidence_ratings cr
                LEFT JOIN (
                    SELECT ticker,
                           json_extract_string(payload, '$.name') AS company_name,
                           json_extract_string(payload, '$.logo') AS logo
                    FROM raw.raw_company_profile
                ) p USING (ticker)
                """
            )
            con.execute(
                """
                CREATE OR REPLACE VIEW mart.rating_components AS
                SELECT ticker, computed_at AS as_of, category, component,
                       value AS score, weight, source
                FROM mart.m_rating_components
                """
            )
            con.execute(
                """
                CREATE OR REPLACE VIEW mart.buy_plans AS
                SELECT ticker, computed_at AS as_of, advised_buy_price,
                       stop_loss AS stop_loss_price, holding_style
                FROM mart.m_buy_plans
                """
            )
            con.execute(
                """
                CREATE OR REPLACE VIEW mart.ticker_request_status AS
                SELECT ticker, requested_at, status
                FROM control.ticker_requests
                """
            )
            # Model category weights for the confidence blend — provisional,
            # held in the warehouse so the frontend never
            # hardcodes the scoring spec.
            con.execute(
                "CREATE TABLE IF NOT EXISTS mart.model_weights (category VARCHAR PRIMARY KEY, weight DOUBLE)"
            )
            # CONFIDENCE_WEIGHTS (mart.scoring) is the single source of truth;
            # seeded here via a lazy import because scoring imports this module.
            # Upsert on every schema init so an already-provisioned warehouse
            # tracks the current spec instead of serving a stale snapshot.
            from .mart.scoring import CONFIDENCE_WEIGHTS

            _seed_rows = ", ".join(
                f"('{cat}', {float(w)!r})" for cat, w in CONFIDENCE_WEIGHTS.items()
            )
            con.execute(
                f"""
                INSERT INTO mart.model_weights (category, weight) VALUES {_seed_rows}
                ON CONFLICT (category) DO UPDATE SET weight = excluded.weight
                """
            )
            # Static model-ranking snapshot for the screening UI: one ranked
            # cohort (rank, ticker, sector, score) per as_of quarter. Seeded
            # once from Model/artifacts/latest_rankings.json while the table
            # is empty; the future Dagster ranking job owns writes after that
            # and this seed never clobbers its rows.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.model_rankings (
                    as_of DATE NOT NULL,
                    rank INTEGER NOT NULL,
                    ticker VARCHAR NOT NULL,
                    sector VARCHAR,
                    score DOUBLE,
                    PRIMARY KEY (as_of, ticker)
                )
                """
            )
            # Written by the retrain notebook alongside model_rankings: each
            # ranked stock's model inputs and per-input SHAP contributions
            # (score = base_score + sum of contributions), the cohort-wide
            # input weights, and the walk-forward / live track record.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.model_contributions (
                    as_of DATE NOT NULL,
                    ticker VARCHAR NOT NULL,
                    feature VARCHAR NOT NULL,
                    value DOUBLE,
                    contribution DOUBLE NOT NULL,
                    PRIMARY KEY (as_of, ticker, feature)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.model_feature_importance (
                    as_of DATE NOT NULL,
                    feature VARCHAR NOT NULL,
                    mean_abs_contribution DOUBLE NOT NULL,
                    base_score DOUBLE,
                    PRIMARY KEY (as_of, feature)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.model_track_record (
                    quarter DATE NOT NULL PRIMARY KEY,
                    top20_return DOUBLE,
                    universe_return DOUBLE,
                    spx_return DOUBLE,
                    n_stocks INTEGER,
                    source VARCHAR NOT NULL
                )
                """
            )
            # Walk-forward ranking quality, one row per retrain. The notebook
            # used to only print these, and its output lives in a container
            # every deploy recreates, so they were lost between retrains.
            # Excess returns are vs the cohort's equal-weight mean; hit rates
            # are the share of quarters with positive excess. Each quarter is
            # ranked by the training seeds' average score (ranking_metrics).
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.model_validation (
                    run_at TIMESTAMP NOT NULL PRIMARY KEY,
                    as_of DATE,
                    quarters INTEGER,
                    test_rows INTEGER,
                    rank_ic DOUBLE,
                    top10_excess DOUBLE,
                    top10_t DOUBLE,
                    top10_hit DOUBLE,
                    top25_excess DOUBLE,
                    top25_t DOUBLE,
                    top25_hit DOUBLE,
                    topq_excess DOUBLE,
                    topq_t DOUBLE,
                    topq_hit DOUBLE,
                    precision10 DOUBLE,
                    precision10_random DOUBLE,
                    precision25 DOUBLE,
                    precision25_random DOUBLE,
                    train_rows INTEGER,
                    train_tickers INTEGER,
                    train_first DATE,
                    train_last DATE
                )
                """
            )
            if one_row(con.execute("SELECT COUNT(*) FROM mart.model_rankings"))[0] == 0:
                snapshot = _REPO_ROOT / "Model" / "artifacts" / "latest_rankings.json"
                if snapshot.exists():
                    payload = json.loads(snapshot.read_text())
                    rows = [
                        (payload["as_of"], r["rank"], r["ticker"], r.get("sector"), r.get("score"))
                        for r in payload["items"]
                    ]
                    con.executemany(
                        "INSERT INTO mart.model_rankings (as_of, rank, ticker, sector, score)"
                        " VALUES (?, ?, ?, ?, ?)",
                        rows,
                    )
            # Published model dates moved from the dataset's quarter-start
            # labels to snapshot (quarter-end) dates: 2026-07-01 -> 2026-09-30.
            # Idempotent: only quarter-start dates are rewritten.
            for table, col in (
                ("model_rankings", "as_of"),
                ("model_contributions", "as_of"),
                ("model_feature_importance", "as_of"),
                ("model_track_record", "quarter"),
            ):
                con.execute(
                    f"""
                    UPDATE mart.{table}
                    SET {col} = CAST({col} + INTERVAL 3 MONTH - INTERVAL 1 DAY AS DATE)
                    WHERE day({col}) = 1 AND month({col}) IN (1, 4, 7, 10)
                    """
                )
            # Stocks of the Week, written by the Friday weekly_model_refresh
            # job (stockidence.weekly). as_of is the week's last trading day;
            # the list is for the week after it. realized_return (Monday open
            # to Friday close of that next week) stays NULL until the
            # following Friday's run, when the outcome is known.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.weekly_rankings (
                    as_of DATE NOT NULL,
                    rank INTEGER NOT NULL,
                    ticker VARCHAR NOT NULL,
                    sector VARCHAR,
                    score DOUBLE,
                    realized_return DOUBLE,
                    PRIMARY KEY (as_of, ticker)
                )
                """
            )
            # One row per week: the top 10's equal-weight return vs the whole
            # list and the S&P 500 (VOO, same Monday-open entry). 'backtest'
            # rows are the walk-forward, replaced every run; 'live' rows are
            # published lists whose week has played out.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.weekly_track_record (
                    week DATE NOT NULL,
                    source VARCHAR NOT NULL,
                    top10_return DOUBLE,
                    universe_return DOUBLE,
                    spx_return DOUBLE,
                    n_stocks INTEGER,
                    PRIMARY KEY (week, source)
                )
                """
            )
            # Walk-forward ranking quality, one row per weekly run. Excess is
            # vs the list's equal-weight mean; hit rates are the share of
            # weeks with positive excess.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.weekly_validation (
                    run_at TIMESTAMP NOT NULL PRIMARY KEY,
                    as_of DATE,
                    target VARCHAR,
                    weeks INTEGER,
                    test_rows INTEGER,
                    rank_ic DOUBLE,
                    top10_excess DOUBLE,
                    top10_t DOUBLE,
                    top10_hit DOUBLE,
                    top10_vs_spx DOUBLE,
                    top10_vs_spx_hit DOUBLE,
                    precision10 DOUBLE,
                    precision10_random DOUBLE,
                    train_rows INTEGER,
                    train_tickers INTEGER,
                    train_first DATE,
                    train_last DATE
                )
                """
            )
            # How much each input counts in a published list: mean |SHAP
            # contribution| across the stocks ranked that week.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.weekly_feature_importance (
                    as_of DATE NOT NULL,
                    feature VARCHAR NOT NULL,
                    mean_abs_contribution DOUBLE NOT NULL,
                    PRIMARY KEY (as_of, feature)
                )
                """
            )
            # News digest (stockidence.mart.news_digest), keyed by period
            # ('daily' or 'weekly') and the digest's date. news_digests holds
            # the window, how much news it saw and the market's move;
            # news_digest_stories the top stories with each score input
            # (event and size from primary sources; coverage and category
            # only on older digests, built from the news feed;
            # move_ticker 'S&P 500' when the market's move is the reaction);
            # news_digest_articles the articles grouped under each story;
            # news_digest_context the feed's headlines beside them. A
            # rebuild replaces the digest's rows in all four.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.news_digests (
                    period VARCHAR NOT NULL,
                    digest_date DATE NOT NULL,
                    window_start TIMESTAMP NOT NULL,
                    window_end TIMESTAMP NOT NULL,
                    articles INTEGER NOT NULL,
                    routine_dropped INTEGER NOT NULL,
                    commentary_dropped INTEGER NOT NULL,
                    stories INTEGER NOT NULL,
                    outlets INTEGER NOT NULL,
                    session_gap_minutes INTEGER,
                    built_at TIMESTAMPTZ NOT NULL,
                    sp500_return DOUBLE,
                    vix DOUBLE,
                    PRIMARY KEY (period, digest_date)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.news_digest_stories (
                    period VARCHAR NOT NULL,
                    digest_date DATE NOT NULL,
                    rank INTEGER NOT NULL,
                    headline VARCHAR NOT NULL,
                    summary VARCHAR,
                    url VARCHAR NOT NULL,
                    source VARCHAR,
                    published_at TIMESTAMP NOT NULL,
                    tickers VARCHAR[],
                    categories VARCHAR[],
                    n_articles INTEGER NOT NULL,
                    n_outlets INTEGER NOT NULL,
                    move_ticker VARCHAR,
                    move_return DOUBLE,
                    coverage DOUBLE NOT NULL,
                    reaction DOUBLE NOT NULL,
                    category DOUBLE NOT NULL,
                    on_site DOUBLE NOT NULL,
                    score DOUBLE NOT NULL,
                    event DOUBLE,
                    size DOUBLE,
                    PRIMARY KEY (period, digest_date, rank)
                )
                """
            )
            # The market context beside a digest's stories: the news feed's
            # most covered headlines (Finnhub's general feed), for the
            # summaries' market paragraph. Never stories themselves.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.news_digest_context (
                    period VARCHAR NOT NULL,
                    digest_date DATE NOT NULL,
                    rank INTEGER NOT NULL,
                    headline VARCHAR NOT NULL,
                    summary VARCHAR,
                    url VARCHAR NOT NULL,
                    source VARCHAR,
                    published_at TIMESTAMP NOT NULL,
                    n_articles INTEGER NOT NULL,
                    n_outlets INTEGER NOT NULL,
                    score DOUBLE NOT NULL,
                    PRIMARY KEY (period, digest_date, rank)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.news_digest_articles (
                    period VARCHAR NOT NULL,
                    digest_date DATE NOT NULL,
                    rank INTEGER NOT NULL,
                    article_id VARCHAR NOT NULL,
                    PRIMARY KEY (period, digest_date, article_id)
                )
                """
            )
            # News summaries (stockidence.summaries, NEWS_SUMMARIES.md).
            # news_story_cards: one fact card per story, keyed by the lead
            # article's id; status 'ok' (model, checked) or 'fallback' (the
            # feed's own summary). news_summaries: the daily paragraph (part
            # 0) and the weekly article (part 0 the overview, 1..n its
            # sections); status 'ok' or 'sources_only' (body null, the page
            # shows that part's sources). story_keys lead back to the cards.
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.news_story_cards (
                    story_key VARCHAR NOT NULL,
                    source_url VARCHAR,
                    card JSON NOT NULL,
                    status VARCHAR NOT NULL,
                    model VARCHAR,
                    prompt_version VARCHAR NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    seconds DOUBLE NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (story_key)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS mart.news_summaries (
                    period VARCHAR NOT NULL,
                    digest_date DATE NOT NULL,
                    part INTEGER NOT NULL,
                    heading VARCHAR,
                    body VARCHAR,
                    story_keys VARCHAR[] NOT NULL,
                    status VARCHAR NOT NULL,
                    model VARCHAR,
                    prompt_version VARCHAR NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (period, digest_date, part)
                )
                """
            )
            _add_missing_columns(con)
            # Category-level contract for the rating breakdown: one row per
            # (ticker, category) with the confidence blend's category weight —
            # NOT the component rows (which carry within-category sub-weights).
            con.execute(
                """
                CREATE OR REPLACE VIEW mart.category_scores AS
                SELECT cr.ticker, cr.computed_at AS as_of,
                       c.category,
                       CAST(CASE c.category
                           WHEN 'valuation' THEN cr.valuation_score
                           WHEN 'trend'     THEN cr.trend_score
                           WHEN 'sentiment' THEN cr.sentiment_score
                           WHEN 'moat'      THEN cr.moat_score
                       END AS DOUBLE) AS score,
                       COALESCE(w.weight, 0) AS weight
                FROM mart.m_confidence_ratings cr
                CROSS JOIN (
                    SELECT 'valuation' AS category
                    UNION ALL SELECT 'trend'
                    UNION ALL SELECT 'sentiment'
                    UNION ALL SELECT 'moat'
                ) c
                LEFT JOIN mart.model_weights w USING (category)
                """
            )

    def land(
        self,
        artifact: str,
        rows: list[dict[str, Any]],
        *,
        fetched_at: datetime | None = None,
        high_watermark: str | None = None,
        merge: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
        dimension_key: str | None = None,
    ) -> int:
        """Upsert raw rows idempotently keyed on the artifact's PK columns.

        Each row keeps its full original response fragment as JSON `payload`
        (raw is minimally transformed by design). With `merge`, a key that is
        already stored gets merge(incoming, stored) instead of the incoming
        payload (see raw_mapping.MERGERS). With `dimension_key` (a snapshot
        such as the SEC ticker list), the rows replace the whole table and
        one watermark for that dimension is bumped instead of one per leading
        key. Returns rows written.
        """
        if artifact not in RAW_SCHEMA:
            raise KeyError(f"unknown artifact table: {artifact}")
        keys = [name for name, _ in RAW_SCHEMA[artifact]]
        pk = ", ".join(f'"{name}"' for name in keys)
        fetched_at = fetched_at or datetime.now(UTC)
        if dimension_key is not None and merge is None:
            written = self._replace_snapshot(artifact, keys, rows, fetched_at)
            self.upsert_watermark(
                f"raw.{artifact}",
                dimension_key,
                fetched_at=fetched_at,
                high_watermark=high_watermark,
            )
            return written
        set_cols = ", ".join(f'"{name}" = excluded."{name}"' for name in ("payload", "fetched_at"))
        match = " AND ".join(f'"{name}" = ?' for name in keys)

        written = 0
        with self.connect() as con:
            for row in rows:
                missing = [k for k in keys if k not in row]
                if missing:
                    raise KeyError(f"{artifact}: rows missing key columns {missing}")
                values = [row[k] for k in keys]
                payload_json = row.get("payload", row)
                if merge is not None:
                    stored = con.execute(
                        f'SELECT payload FROM raw."{artifact}" WHERE {match}', values
                    ).fetchone()
                    if stored is not None:
                        payload_json = merge(payload_json, json.loads(stored[0]))
                con.execute(
                    f"""
                    INSERT INTO raw."{artifact}" ({", ".join(f'"{k}"' for k in keys)}, payload, fetched_at)
                    VALUES ({", ".join("?" for _ in keys)}, CAST(? AS JSON), ?)
                    ON CONFLICT ({pk}) DO UPDATE SET {set_cols}
                    """,
                    [*values, json.dumps(payload_json, default=_json_default), fetched_at],
                )
                written += 1

        if dimension_key is not None:
            self.upsert_watermark(
                f"raw.{artifact}",
                dimension_key,
                fetched_at=fetched_at,
                high_watermark=high_watermark,
            )
        else:
            self._touch_watermarks_for(artifact, keys, rows, high_watermark, fetched_at)
        return written

    _SNAPSHOT_CHUNK = 1000  # rows per multi-row INSERT

    def _replace_snapshot(
        self,
        artifact: str,
        keys: list[str],
        rows: list[dict[str, Any]],
        fetched_at: datetime,
    ) -> int:
        """Swap a snapshot table's contents for `rows` in one transaction.

        A key dropped from the source (a delisted ticker) disappears instead
        of lingering with stale data. Rows go in as multi-row INSERTs, so a
        ~10k-row list is a handful of statements, not one per row, and the
        write lock is held briefly. A repeated key keeps its last row, as the
        per-row upsert would.
        """
        by_key: dict[tuple[Any, ...], list[Any]] = {}
        for row in rows:
            missing = [k for k in keys if k not in row]
            if missing:
                raise KeyError(f"{artifact}: rows missing key columns {missing}")
            values = [row[k] for k in keys]
            payload_json = json.dumps(row.get("payload", row), default=_json_default)
            by_key[tuple(values)] = [*values, payload_json, fetched_at]
        records = list(by_key.values())
        columns = ", ".join(f'"{k}"' for k in [*keys, "payload", "fetched_at"])
        placeholder = "(" + ", ".join(["?"] * len(keys) + ["CAST(? AS JSON)", "?"]) + ")"
        with self.connect() as con:
            con.execute("BEGIN TRANSACTION")
            try:
                con.execute(f'DELETE FROM raw."{artifact}"')
                for start in range(0, len(records), self._SNAPSHOT_CHUNK):
                    chunk = records[start : start + self._SNAPSHOT_CHUNK]
                    con.execute(
                        f'INSERT INTO raw."{artifact}" ({columns}) VALUES '
                        + ", ".join([placeholder] * len(chunk)),
                        [value for record in chunk for value in record],
                    )
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
        return len(records)

    def _touch_watermarks_for(
        self,
        artifact: str,
        keys: list[str],
        rows: list[dict[str, Any]],
        high_watermark: str | None,
        fetched_at: datetime,
    ) -> None:
        """Maintain dimension-level watermarks from grain-level lands.

        One watermark per distinct leading key value (typically the ticker)
        among the rows just landed, so the staleness gate can look up
        (endpoint, "AAPL") instead of walking every grain row — e.g. landing
        prices.daily bars for AAPL bumps the ("raw.raw_prices_daily", "AAPL")
        watermark. A single fetch of 500 bars must not create 500 watermark
        rows, and must not touch other tickers' watermarks either.
        """
        for dim in sorted({str(row[keys[0]]) for row in rows}):
            self.upsert_watermark(
                f"raw.{artifact}",
                dim,
                fetched_at=fetched_at,
                high_watermark=high_watermark,
            )

    def resync_ticker_watermarks(self) -> dict[str, Any]:
        """Rebuild per-ticker watermarks from the raw rows actually stored.

        Repairs watermarks written by the old land() behaviour, which bumped
        every ticker in a table whenever any one ticker landed (marking all
        of them fresh and giving them another ticker's price high watermark).
        fetched_at becomes the newest landed row per ticker; for daily prices
        the high watermark becomes that ticker's latest bar. Cheap enough to
        run before every bulk refresh. Returns the number of watermarks
        written and the tickers whose price history has holes.
        """
        total = 0
        with self.connect() as con:
            for artifact, cols in RAW_SCHEMA.items():
                if cols[0][0] != "ticker":
                    continue
                if artifact == "raw_prices_daily":
                    select = (
                        "SELECT ?, ticker, MAX(fetched_at), CAST(MAX(date) AS VARCHAR)"
                        " FROM raw.raw_prices_daily GROUP BY ticker"
                    )
                    update = (
                        "fetched_at = excluded.fetched_at, high_watermark = excluded.high_watermark"
                    )
                else:
                    select = f'SELECT ?, ticker, MAX(fetched_at), NULL FROM raw."{artifact}" GROUP BY ticker'
                    update = "fetched_at = excluded.fetched_at"
                total += one_row(
                    con.execute(
                        f"""
                    INSERT INTO control.watermarks (endpoint, dimension_key, fetched_at, high_watermark)
                    {select}
                    ON CONFLICT (endpoint, dimension_key) DO UPDATE SET {update}
                    """,
                        [f"raw.{artifact}"],
                    )
                )[0]
            # The old high watermarks were other tickers' latest bars, and an
            # incremental fetch starts at the high watermark, so earlier
            # refreshes could skip weeks of a ticker's history. Drop the price
            # watermark of any ticker with a hole (> PRICE_GAP_DAYS between
            # bars; weekends + holidays never exceed ~5): the next refresh
            # then re-pulls its full history and the upsert fills the hole.
            gapped: list[str] = [
                t
                for (t,) in con.execute(
                    """
                SELECT DISTINCT ticker FROM (
                    SELECT ticker, date - LAG(date) OVER (PARTITION BY ticker ORDER BY date) AS gap
                    FROM raw.raw_prices_daily
                ) WHERE gap > ?
                """,
                    [PRICE_GAP_DAYS],
                ).fetchall()
            ]
            if gapped:
                con.execute(
                    "DELETE FROM control.watermarks WHERE endpoint = 'raw.raw_prices_daily'"
                    " AND dimension_key IN (SELECT UNNEST(?::VARCHAR[]))",
                    [gapped],
                )
        return {"watermarks": total, "gapped_tickers": gapped}

    def get_watermark(self, endpoint: str, dimension_key: str) -> Watermark | None:
        with self.connect(read_only=True) as con:
            row = con.execute(
                """
                SELECT endpoint, dimension_key, fetched_at, high_watermark
                FROM control.watermarks
                WHERE endpoint = ? AND dimension_key = ?
                """,
                [endpoint, dimension_key],
            ).fetchone()
        if row is None:
            return None
        fetched_at = row[2]
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=UTC)
        return Watermark(
            endpoint=row[0], dimension_key=row[1], fetched_at=fetched_at, high_watermark=row[3]
        )

    def upsert_watermark(
        self,
        endpoint: str,
        dimension_key: str,
        *,
        fetched_at: datetime | None = None,
        high_watermark: str | None = None,
    ) -> None:
        fetched_at = fetched_at or datetime.now(UTC)
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO control.watermarks (endpoint, dimension_key, fetched_at, high_watermark)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (endpoint, dimension_key)
                DO UPDATE SET fetched_at = excluded.fetched_at,
                              high_watermark = COALESCE(excluded.high_watermark, control.watermarks.high_watermark)
                """,
                [endpoint, dimension_key, fetched_at, high_watermark],
            )

    # --- ticker request queue (frontend -> Dagster sensor) ---

    def request_ticker(self, ticker: str, *, requested_at: datetime | None = None) -> None:
        """Queue a ticker lookup request; re-requesting resets it to pending.

        The frontend writes here (control metadata, exempt from the
        single-writer rule); the Dagster sensor consumes the queue.
        """
        requested_at = requested_at or datetime.now(UTC)
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO control.ticker_requests (ticker, requested_at, status)
                VALUES (?, ?, 'pending')
                ON CONFLICT (ticker)
                DO UPDATE SET requested_at = excluded.requested_at,
                              status = 'pending'
                """,
                [ticker, requested_at],
            )

    def pending_ticker_requests(self) -> list[str]:
        with self.connect(read_only=True) as con:
            rows = con.execute(
                """
                SELECT ticker FROM control.ticker_requests
                WHERE status = 'pending'
                ORDER BY requested_at
                """
            ).fetchall()
        return [row[0] for row in rows]

    def mark_ticker_requests_launched(self, tickers: list[str]) -> None:
        if not tickers:
            return
        with self.connect() as con:
            con.execute(
                """
                UPDATE control.ticker_requests
                SET status = 'launched'
                WHERE ticker = ANY(?)
                """,
                [tickers],
            )
