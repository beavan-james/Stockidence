# Production Ranking Model

The website's screener is an **XGBoost `rank:ndcg` model** on the **quarterly**
grain. It does not predict returns, it **orders tickers within each quarter's
cohort** so the top of the list beats the bottom. Ranking (not regression)
because the signal proved strongest at the head of the list: top-ranked names
outperform while pooled return accuracy stays noisy.

## Model spec

- **Objective**: `rank:ndcg` — optimizes the head of the ranking
  (top-10 / top-25 / top quintile), which is what the screener needs
- **Grain**: quarterly; target is next-quarter return
- **Features (core-13, raw PIT columns, no engineering)**: price_to_sma200,
  stddev_252, max_drawdown_252, atr_pct, return_3m, return_12m,
  distance_from_52wk_high, roe, roa, debt_equity, current_ratio,
  cash_to_assets, fcf_to_assets (+ sector as display label, not a booster input;
  a row without a sector is still dropped, so every Finnhub industry needs a
  `SECTOR_MAP` entry in `build_dataset.py`). Cash falls back to cash with
  restricted cash, plain cash, or a bank's cash and due from banks. Capex
  falls back to the sum of a filing's capex lines (flight equipment, oil and
  gas, real estate development, capital improvements, other PP&E) when it
  has no total line; unpaid capex and acquisitions don't count
- **Yearly flows**: Finnhub's 10-Qs hold net income, operating cash flow
  and capex for the fiscal year to date (a Q3 filing holds nine months),
  and only 339 of about 27k filings are 10-Ks. Each filing's flows are
  scaled to a year by the span they cover (×4 for three months, ×2 for
  six, ×4/3 for nine), so roe, roa and fcf_to_assets are yearly rates in
  every quarter and the `*_chg_qoq` changes compare like with like. A
  filing without a readable span has no flows. Before 2026-12-01 the
  flows were used as filed. Adopted as a correctness fix: in a
  walk-forward on a copy of the prod warehouse (seeds 42, 7 and 123, same
  stocks) it moved the quarterly top 20 vs the S&P from +1.33 to +1.74
  pp/qtr (better in every seed, t 1.2 on the difference) and alpha from
  −0.16 to +0.08 pp/qtr; the weekly top 10 vs the list went from +11.4 to
  +9.4 bp/week, which is seed noise
- **Blank inputs**: roe, debt_equity and current_ratio may be blank
  (`MAY_BE_BLANK`). They're undefined for banks and insurers (no current
  assets or liabilities) and for negative-equity firms, and XGBoost sends a
  blank down each split's learned missing branch. A row missing any other
  input, or its sector, is dropped. Adopted 2026-11-30 for coverage, not
  edge: in a walk-forward on the prod warehouse (2019–2025, seeds 42, 7 and
  123) it took the cohort from 334 to 415 stocks a quarter, and on the same
  stocks it moved top-25 excess by +1.70, −0.37 and +0.50 pp/qtr, which is
  seed noise
- **Query groups**: one per quarter's cohort, graded into return quintiles;
  rows are sorted by date before `set_group`, which reads consecutive row
  counts
- **Hyperparameters**: 150 rounds, max_depth 3, eta 0.05, subsample 0.8,
  colsample_bytree 0.8, reg_alpha 0.1, reg_lambda 1.0; one model per seed
  (1–15), averaged (see Seeds)
- **Excluded tickers**: AMBP, BE, BRK.B, CRM, FI, NBIS (sparse/unusable history)
- **Universe (point in time)**: a stock counts in training and in the
  walk-forward only for the snapshots it was in the S&P 500 (`in_index`), so
  a stock that joined the index after a run-up doesn't bring the run-up with
  it. The live ranking holds today's members plus stocks never in the index
  that users looked up; former members and a renamed company's old ticker
  (MMC beside MRSH) are left out (`sp500_status`). Until the membership list
  has landed, every row counts
- **A/B note**: a 40-feature engineered variant (vol-scaled momentum,
  cross-sectional ranks, market-relative momentum) *halved* pooled IC and
  top-10 excess — dropped in favor of the raw core-13 set

## Training data

- Built by `Model/scripts/build_dataset.py` (`--freq quarterly`,
  optional `--tickers` / `--tickers-file Model/training_universe.txt`;
  no flag = every ticker in the warehouse)
- Each row carries `in_index` (the company was in the S&P 500 on the
  snapshot day) and `sp500_status` (where the ticker stands on today's list:
  `current`, `former`, `never`, or `duplicate` when another warehouse ticker
  stands for the same company), read from `staging.stg_sp500_membership`
  (fja05680/sp500, fetched monthly, renames resolved to today's ticker)
- Latest scored snapshot: **2026-09-30, 377 tickers** (the Q4 2026
  ranking; top: FEED, FNGR, SNDK, FISV, TTD), from the 2026-12-01 retrain
- Current fit (2026-12-01 retrain): **17,005 rows × 465 tickers**,
  snapshots 2012-09-30 → 2026-06-30 (outcomes through 2026-09-30). That
  retrain ran before blank ratios were allowed; with them the same data
  gives 20,870 rows × 544 tickers
- No news/sentiment features — history only goes back ~1 year, which would
  sparsify the dataset. Technicals + fundamentals only.

## Validation (walk-forward, 26 quarters 2019→2025)

Cutoffs every quarter from 2019-01-01 to 2025-04-01: train on the earlier
snapshots, rank that quarter's cohort, grade it on what it returned.

- **Seeds**: each cutoff is fitted with seeds 1 to 15 (`SEEDS`) and a
  stock's score is the 15 models' average, a seed ensemble; the production
  fit does the same, so the walk-forward measures the list that goes live.
  Means, t-stats and hit rates count quarters
  (`src/stockidence/ranking_metrics.py`). Adopted 2026-12-02 for a steadier
  list, not edge. On the prod dataset built 2026-12-01, two single seeds'
  top 20s share 67% of their names and two 15-seed ensembles 92%, while
  the lead over the S&P doesn't move: 45 single seeds average +1.41
  pp/qtr, the 45-seed ensemble +1.43. The headline still moves with the
  few near-tied names at the cut: three disjoint 15-seed ensembles gave
  +2.18, +1.50 and +1.56. XGBoost's sampling draws also differ by platform,
  so seeds 1–15 gave +2.18 on a Mac and +1.50 on the server, with 91% of
  their picks shared. Before this the walk-forward averaged the results of
  seeds 42, 7 and 123, and the production fit was seed 42 alone
- **Rank IC** is per quarter: the Spearman correlation within one
  quarter's cohort, averaged over quarters (`quarter_ic`). The pooled IC
  shown before, one correlation over every stock-quarter, mostly rewards
  scores that run high in quarters that went on to rise: on the run below
  a quarter's mean score correlates +0.54 with its mean return. It's still
  recorded as `rank_ic`, for comparison with earlier runs, and not shown
- **Benchmarks**: the S&P 500 (FRED, cap-weighted, price only) and the
  whole ranked list (equal-weight). The list trailed the S&P by
  0.87 pp/qtr over these quarters, so the lead over the S&P understates
  the lead over the list
- **Beta and alpha**: a least-squares fit of the top 20's quarterly return
  on the S&P's. Beta is how far the picks move per point the index moves;
  alpha is their average lead beyond that. The API fits them from
  `mart.model_track_record`

Latest walk-forward (2026-12-02: the 15-seed ensemble, run on the server
on the prod dataset built 2026-12-01, the same code and data the next
retrain uses; 10,780 test rows):

| Top 20 vs | pp/qtr | t |
|---|---|---|
| S&P 500 | +1.50 | 0.7 |
| Whole list | +2.37 | 1.3 |

- Beta vs the S&P 1.58, alpha −0.66 pp/qtr: the lead is leverage to the
  market, not stock selection. The top 20 led the S&P by 3.1 pp in the
  20 up quarters and trailed it by 3.8 in the 6 down ones; 82% of its
  picks sit in the cohort's most volatile fifth (by `atr_pct`)
- Rank IC per quarter +0.024 (t=0.65); pooled +0.108
- Top 10 / top 25 / top fifth vs the list: +2.44 / +2.29 / +1.16 pp/qtr
  (t 1.14 / 1.28 / 1.22)
- Precision@10: 11.5% (random 2.4%) · Precision@25: 16.3% (random 6.0%)

Live model (2026-12-01 23:59 UTC retrain, the three-seed setup this
replaces), from the API: top-20 vs S&P +0.69 pp/qtr (ahead 42% of
quarters), vs the list +1.56, beta 1.45, alpha −1.00 pp/qtr, rank IC per
quarter +0.021; input weights (share of a typical score): 12-month return
18%, average daily range 16%, free cash flow / assets 14%, distance from
the 52-week high 11%, cash / assets 10%, rest ≤6%. The next retrain
replaces it.

### How the numbers changed

- **Point-in-time S&P 500 filter (2026-11-26).** Before it, the universe
  was the warehouse's tickers, none of them delisted, which flattered the
  volatile names this model favours most. The last run without it
  (2026-11-01, one seed, pooled IC) had top-20 vs S&P +4.77 pp/qtr, vs the
  list +4.47, with the list itself +0.30 ahead of the S&P
- **Query groups (2026-11-01).** `set_group` used to get ticker-ordered
  rows, so each query group was a block of mostly one ticker's history
  instead of a quarter's cohort. Fixing it cost about 1.2 pp/qtr of top-10
  excess over 8 seeds (paired t=−1.4, not significant)
- **Seeds and per-quarter IC (2026-11-30).** Numbers before this are one
  seed (42) with a pooled IC
- **Seed ensemble (2026-12-02).** Numbers before this average the results
  of seeds 42, 7 and 123. The live retrain on that setup gave +0.69 pp/qtr
  vs the S&P, a low draw: 15 single seeds on the server averaged +1.31
  (sd 0.47) on the same data

## Refresh pipeline (quarterly DAG)

`quarterly_model_refresh` in `src/stockidence/definitions.py`, cron
`0 3 1 1,4,7,10 *`:

1. **Refresh universe** — incremental re-ingest of every ticker in the warehouse (watermarks
   intact; failed fetches retried 3× then recorded and skipped)
2. **Rebuild dataset** — restages the filings and the S&P 500 membership
   list, then `build_dataset(freq="quarterly")` →
   `Model/datasets/train_dataset_quarterly.parquet` (quarters whose forward
   quarter has closed) + `score_dataset_quarterly.parquet` (the newest
   quarter, forward return not yet known)
3. **Retrain** — re-executes `Model/notebooks/production_ranking_model.ipynb`,
   which refits on all history (one model per seed), overwrites
   `Model/artifacts/ranking_ndcg.seed{1..15}.json` + `ranking_ndcg.meta.json`,
   scores the newest quarter, and exports that ranked cohort to
   **`mart.model_rankings`** + `latest_rankings.json` (the API serves the
   latest `as_of`)

Re-running only steps 2–3 (data already fresh, e.g. after a notebook failure):
launch the **`model_retrain`** job, which skips the hours-long refresh.

The retrain also exports, for the newest cohort, each stock's model inputs and
per-input SHAP contributions (`mart.model_contributions`, averaged over the
seeds; they sum exactly to the score), cohort-wide input weights
(`mart.model_feature_importance`), the walk-forward track record (`mart.model_track_record`, the seed ensemble's
top 20 each quarter) and its ranking-quality metrics (`mart.model_validation`).
The walk-forward fits 15 models per cutoff, about 8 minutes on the server.

**Dates.** Every published date is a snapshot date: the quarter end whose
data was used. A ranking `as_of` 2026-09-30 is built from data to Sep 30 and
ranks stocks for Q4 2026; the model behind it learned from every earlier
snapshot whose following quarter has finished (the last is 2026-06-30, whose
outcome is the Jul–Sep return, so outcomes run through Sep 30). Only finished
quarters are scored. Internally the dataset still labels rows by quarter
start (2026-07-01 = the 2026-09-30 snapshot); exports convert.

## Serving

- `GET /api/rankings` → `{as_of, universe_size, items: [{rank, ticker,
  sector, score}]}` from `mart.model_rankings`
- `GET /api/rankings/{ticker}` → rank, tier, sector rank, previous-quarter
  rank and the per-input score breakdown (stock page)
- `GET /api/model/overview` → input weights, track record and the latest
  `mart.model_validation` row (Model page). Its `summary` holds the top
  20's average lead over the S&P 500 and over the whole list, the share of
  quarters it led each, and its beta and alpha vs the S&P
- Scores are ordinal within-quarter ranks, not expected returns; the site
  shows rank, percentile and quintile tier instead of raw scores

## Stocks of the Week (weekly model)

The website's **Weekly** page is a second ranker from the same family,
re-run every Friday after the US close. It orders the cohort by how likely
each stock is to beat the rest of the list **next week**: bought at
Monday's open, sold at Friday's close. Code lives in
`src/stockidence/weekly.py` (a module, not a notebook).

### Spec

- **Objective, hyperparameters**: same as the quarterly model
  (`rank:ndcg`, 150 rounds, depth 3, eta 0.05, seed 42); each week's
  cohort is one query group graded into return quintiles
- **Inputs (15)**: the quarterly model's core-13 plus two short-term ones,
  built in `_add_weekly_features`:
  - `rev_1w_sector`: last week's return minus its sector's median that
    week (the whole week's median for a stock without a sector)
  - `mom_12_1`: 12-1 momentum, the 52-week return without the latest four
    weeks, `(1 + return_12m) / (1 + return_4w) − 1`

  Adopted 2026-12-01 on the walk-forward below (411 weeks from 2019, true
  S&P 500 members, yearly flows, the same rows for both, 3 seeds). Top 10
  vs list went from +9.4 to +22.6 bp/week (t 1.2 on its own): +13.3
  paired (t 1.7), higher in every seed (20.7, 28.0, 19.2 vs 11.8, 9.6, 6.6
  for seeds 42, 7, 123). Alpha moved from −16.1 to −4.1 bp/week, beta
  stays near 1.8, and the top 10 turns over 51% of its names a week
  instead of 32%. On the earlier year-to-date filings the same pair added
  only +4.4 (t 0.6), and there, with beta regressed out of the score
  before picking, every variant led by about 0: most of the lead is still
  market exposure. Value, investment and earnings-surprise inputs were
  tested in the same run and each did worse
- **Blank inputs**: as the quarterly model, roe, debt_equity and
  current_ratio may be blank. It took the weekly cohort from 298 to 346
  stocks, and on the same stocks it moved top-10 excess by +5.9, +7.0 and
  +6.6 bp/week (seeds 42, 7, 123; t at most 1.0), so no measurable edge
  either way
- **Grain**: weekly. A row is a Friday-close snapshot (Thursday's close on a
  holiday Friday); the weekly bars are resampled from Twelve Data daily bars
- **Target**: next-week return, Monday open → Friday close
  (`target_return`). Picked over next-quarter return by the comparison
  below
- **Excluded tickers**: the quarterly list plus VOO, which is the S&P 500
  benchmark (bought at the same Monday open, never ranked)
- **Universe (point in time)**: as the quarterly model. A week trains and
  tests only on stocks in the S&P 500 at that snapshot, and the live list
  holds today's members plus stocks never in the index

### Target comparison

The same 398 weekly cohorts (snapshots 2019-01-04 → 2026-08-21), ranked
four ways and graded on both horizons by
`Model/scripts/compare_weekly_targets.py`, which calls the job's own
functions:

| Target | Inputs | Top 10 vs list, next week | t | vs S&P, next week | Top 10 vs list, next 13 weeks | t |
|---|---|---|---|---|---|---|
| **Next week** | core-13 | **+67 bp** | 2.79 | +71 bp | **+9.3 pp** | 3.01 |
| Next quarter | core-13 | +50 bp | 2.44 | +53 bp | +6.8 pp | 2.28 |
| Next week | core-13 + short-term | +67 bp | 3.05 | +71 bp | +8.2 pp | 2.57 |
| Next quarter | core-13 + short-term | +61 bp | 2.85 | +64 bp | +8.7 pp | 2.77 |

Short-term inputs (13): 1- and 4-week return, RSI 14, price vs SMA 20/50,
stochastic %K, CCI 20, ADX 14, MACD histogram / price, Bollinger %b, volume
vs its 13-week average, weekly range, short/long volatility ratio. 13-week
outcomes overlap week to week, so their t-stats use every 13th week.

Shipped: **next week, core-13**. It leads on both horizons (the model
trained on next-week returns even beats the quarter-trained one on 13-week
returns), and the short-term inputs add 13 columns without raising the
average lead.

### Validation

Walk-forward: a refit every quarter on the weeks whose outcome had closed
by that quarter's first Monday, scoring the next 13 weekly cohorts, so no
week is scored by a model that saw it. The live job refits every week.

Development run on a copy of the local warehouse (prices to 2026-08-28;
398 test weeks, 125,791 test rows). Each production run writes its own
numbers to `mart.weekly_validation`, and the Weekly method page shows those:

- Top 10 vs the whole list: **+67 bp/week** (t=+2.79, ahead in 58% of weeks)
- Top 10 vs S&P 500 (VOO): **+71 bp/week**, ahead in 57% of weeks
- Rank IC: +0.026 (the edge sits at the head of the list, not across it)
- Precision@10: 15.4% (random 3.2%)
- By snapshot year, top 10 vs list (bp/week): 2019 +109, 2020 +43,
  2021 +18, 2022 −62, 2023 +206, 2024 +48, 2025 +115, 2026 to Aug 21 +60
- Fit: 223,623 rows × 405 tickers, snapshots 2012-08-10 → 2026-08-21

These predate the point-in-time S&P 500 filter; the first run after the
membership list lands writes new ones to `mart.weekly_validation`.

### Refresh pipeline (Friday DAG)

`weekly_model_refresh` in `src/stockidence/definitions.py`, scheduled
`30 17 * * 5` America/New_York (Friday 5:30 pm ET):

1. **Refresh universe**: every ticker in the warehouse plus VOO, the same
   incremental runner as the quarterly job, except daily prices skip the
   staleness gate (a 1-day TTL would keep a ticker viewed during Friday's
   session from landing Friday's close). About 500 Twelve Data calls of the
   800/day free tier
2. **Rebuild dataset**: restages the filings and the S&P 500 membership
   list, then `build_dataset(freq="weekly")` →
   `Model/datasets/train_dataset_weekly.parquet` (weeks whose next week has
   closed) + `score_dataset_weekly.parquet` (this week's snapshot). The
   clock decides which week has closed (Friday 4 pm ET), so a mid-week
   manual run scores the previous week. Only tickers that landed the
   week's last close are scored; if that's under half the usual cohort the
   step fails and the current list stays up
3. **Train and rank**: walk-forward backtest, refit on every closed week,
   rank this week's snapshot, export, then grade last week's list on the
   week that just closed

`weekly_rank` runs steps 2–3 only (data already fresh).

Tables (all `mart`): `weekly_rankings` (one ranked list per `as_of`, with
each stock's `realized_return` once its week closes), `weekly_track_record`
(per week: top-10, whole-list and VOO returns; `source` = `backtest` or
`live`), `weekly_validation` (one row of walk-forward metrics per run) and
`weekly_feature_importance` (per list and input: mean |SHAP contribution|
across the ranked stocks, measured as in the quarterly model).

**Dates.** `as_of` is the Friday whose close the snapshot uses; the list
is for the following Monday–Friday and is graded by the next Friday's run.
Internally weekly rows are labelled by their Monday.

### Serving

- `GET /api/weekly` → this week's list with each stock's previous rank and
  each input's share of the score, last week's top 10 with realized
  returns, the backtest track and the latest validation row

### Caveats

- **No trading costs.** The backtest buys at Monday's open and sells at
  Friday's close, so it never holds over a weekend. The top 10 replaces
  27% of its names in an average week
- **Survivorship.** The universe is the tickers in the warehouse today, so
  stocks delisted since 2019 are missing. That flatters absolute returns,
  likely most for the volatile names this model favours. Compounding the
  weekly top 10 gives 55%/yr against 17% for VOO over the same weeks:
  treat that as an upper bound, not an expectation
- **Concentration.** Technology fills 38% of top-10 slots against 16% of
  the cohort; one sector holds 5 or more of the 10 in a third of weeks
- `stddev_252` (shared with the quarterly model) is the standard deviation
  of the close in dollars, so it partly measures share-price level

## Parked

- Ridge regression second model — undecided (implement or scrap); the
  ticker page fair-value/stats revamp waits on that call
