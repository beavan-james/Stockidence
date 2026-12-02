# Stockidence

**Live:** [stockidence.com](https://stockidence.com) · [GitHub](https://github.com/beavan-james/Stockidence)

---
## What this is

**A quarterly stock-ranking model, and a site built around it.** Every quarter
an XGBoost `rank:ndcg` model orders US stocks by how likely each is to beat
the rest of the list over the next three months — every stock in a ~500-name
universe with enough price and fundamentals history (464 in the Q4 2026
ranking). It ranks; it
does not predict prices.

**The question it answers:** *"I'm interested in this stock — where does the
model put it, and why?"* For any ranked stock the site shows its rank, tier
(which fifth of the list it falls in), rank within its sector, how it moved
since last quarter, and **how the model got there**: each of the model's 13
inputs, the stock's value next to the list median, and how much that input
pushed the score up or down (exact SHAP contributions that add up to the
score).

### The site

| Page | What it shows |
| ---- | ------------- |
| **Quarterly** (home) | The quarter's full ranked list, a lookup that searches only ranked stocks, every stock as a tier-coloured distribution strip, the top of the list, sector tilt of the top fifth. Its **method page** (`/model`) has the walk-forward track record vs the S&P 500 by quarter, what the model weighs most, how it works and its limits |
| **Weekly** | Stocks of the Week: a ranking rebuilt every Friday after the close for the coming week. Top 10 with each stock's move since last week, how last week's top 10 did, the walk-forward backtest and the full list. Its **method page** (`/week/method`) has the track record by year, ranking quality, the inputs, how it works and its limits |
| **Stock page** | Quarterly model, labelled as such with a link to the stock's place on this week's list: rank context plus the input-by-input score breakdown and a plain-English verdict ("strong on momentum, held back by risk") |
| **Market** | Context, not the product: daily movers, macro and commodities, news, IPO and earnings calendars |

**Dates.** A ranking is labelled by its *snapshot date* — the quarter end
whose data it uses — and is for the quarter after it: the 2026-09-30 snapshot
is the Q4 2026 ranking. Only finished quarters are ranked.

**Design.** Dark blue-black canvas, one typeface (Inter Tight) throughout, with
Instrument Serif kept for the header wordmark only. Sections are separated by
hairline rules rather than boxed cards. One brand gradient (light blue → cobalt) that doubles as the tier
scale: brighter means more favoured. Things are white at rest and light blue when
active: hovered links, rows and chart bars. Other colour is reserved for meaning
(tiers, gains/losses).

---
## How it's built

- **Orchestration:** Dagster. Scheduled jobs land market-wide data on its own
  cadence (below); the quarterly `quarterly_model_refresh` job (03:00 UTC on
  the first day of each quarter) refreshes **every ticker in the warehouse**,
  rebuilds the training dataset, retrains the model and publishes the new
  ranking. `model_retrain` runs just the dataset rebuild + retrain, for
  re-running once the data is already fresh. The weekly
  `weekly_model_refresh` job (17:30 ET every Friday) does the same on a
  weekly grain: it refreshes every ticker with daily prices forced past the
  gate so each one lands Friday's close, refits, publishes Stocks of the
  Week and grades last week's list. `weekly_rank` skips the refresh.
- **Incremental loads:** per-(endpoint, ticker) watermarks drive a
  staleness gate, so a refresh only calls a provider when that data has gone
  stale (a quote in a minute, prices in a day, fundamentals in months). Bulk
  refreshes resync watermarks from the stored rows first and re-pull any
  ticker whose price history has holes.
- **Guard rails:** the dataset step refuses to publish when most tickers'
  prices are stale (the current ranking stays up), skips quarters too thin
  to train on, and logs failed fetches by endpoint.
- **Warehouse:** DuckDB, three-layer schema `raw → staging → mart`. The
  ranking, per-stock contributions, input weights and track record live in
  `mart.model_*` tables written by the retrain.
- **Serving & UI:** FastAPI (`src/stockidence/api/`) exposes the mart as a
  typed REST API (`/api/rankings`, `/api/rankings/{ticker}`,
  `/api/model/overview`, market endpoints); a React + TypeScript SPA
  (`frontend-react/`) renders it and never calls providers directly.

The older per-ticker rating pipeline (`refresh_tickers` job, `/api/rating`)
is still in the backend but no longer used by the site.

See [`ARCHITECTURE.md`](ARCHITECTURE.md) for the full data flow.

---
## Data Sources

Sources are deliberately limited to free tiers — rate limits are a problem the
caching layer exists to solve, not a problem to buy around.

| Source            | Used for                                                                                                                                                                            | Reference |
| ----------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------- |
| **Finnhub**       | Company profile 2, basic & as-reported financials, EPS surprises, insider sentiment, recommendation trends, peers, IPO & earnings calendars, quote, stock symbol listing, market & company news (market news is the digests' context, never their stories) |    [Finnhub API Documentation](https://finnhub.io/docs/api/introduction)     |
| **Twelve Data**   | Price time series (`interval=1day`, split-adjusted); weekly/monthly are resampled downstream in the warehouse, not fetched                                                          |    [Twelve Data API Documentation ](https://twelvedata.com/docs/introduction/overview)      |
| **Alpha Vantage** | Top gainers/losers, earnings call transcript, macro indicators (inflation, CPI, unemployment, fed funds, natural gas, real GDP), commodities (gold/silver) |     [Alpha Vantage API Documentation](https://www.alphavantage.co/documentation/)      |
| **FRED**         | Market-wide daily index levels — CBOE VIX (`VIXCLS`, since 1990) and S&P 500 price index (`SP500`, ~10y daily history); read as point-in-time market-regime features by the ML model datasets, not the deterministic scorer | [FRED Series Observations API](https://fred.stlouisfed.org/docs/api/fred/series_observations.html) |
| **SEC EDGAR**     | The tracked companies' 8-Ks (the news digests' company stories), SEC's ticker → CIK list, and balance sheets Finnhub serves empty; free, keyless, a named User-Agent (`SEC_USER_AGENT`) | [`API.md`](API.md) |
| **fja05680/sp500 (GitHub)** | S&P 500 membership history since 1996 (`sp500_ticker_start_end.csv`), fetched monthly; training and backtests count a stock only while it was in the index, and the live list keeps today's members | [fja05680/sp500](https://github.com/fja05680/sp500) |
| **Fed · BLS · SEC · FTC feeds** | Government releases for the news digests' macro and policy stories: FOMC statements and minutes, BLS headline numbers, SEC press releases, FTC competition releases (public RSS, robots.txt obeyed) | [`API.md`](API.md) |

The full endpoint list — grouped by the scoring category each feeds — is in
[`API.md`](API.md).

> **Exception:** MACD is Premium-tier on Alpha Vantage, so it is **derived
> manually in the pipeline (mart layer)** from EMA12/EMA26, never pulled from the
> indicator endpoint. Technical indicators and volatility analytics are
> computed in-Dagster from raw price bars as pure derivations, not API calls.

---
## The model

An XGBoost `rank:ndcg` model on the quarterly grain, trained on every
finished quarter since 2012 with 13 raw point-in-time inputs: momentum
(3- and 12-month return, price vs 200-day average, distance from the 52-week
high), risk (1-year price swing, worst drawdown, average daily range) and
fundamentals from the latest filing as of the snapshot (returns on equity and
assets, free cash flow, leverage, liquidity, cash). Spec, feature set, dates
and refresh pipeline: [`Model/README.md`](Model/README.md).

---
## Cadence is heterogeneous by design

- **Near-real-time:** Finnhub quote (cache TTL ~1 min)
- **Daily:** VIX / S&P 500 market indexes (FRED)
- **Twice daily + overnight:** market news (Finnhub; 7am / 7pm ET pulls, plus the 01:00 UTC daily pull; upserts on article_id, served with SQL-side date filter + paging)
- **Weekdays 07:30 ET + Saturdays 07:30 ET:** the tracked companies' new 8-Ks and the agencies' new releases, chained into the daily and weekly digest jobs (8-K cursor and per-release ids, so each is read once; SEC's ticker list refreshed when older than 7 days)
- **Overnight (00:30 ET, Tue–Sat):** movers for the session that just closed; the free tier publishes them late in the evening
- **Weekdays:** IPO/earnings calendars
- **Monthly:** commodities, macro indicators, stock symbol listing
- **Quarterly/irregular:** fundamentals, earnings, transcripts

Cadence is heterogeneous primarily to avoid hitting API rate limits specifically with Alpha Vantage, which has a very limited free tier API limit.

---

## Model Validation

The production model is validated with **walk-forward backtesting**: for
every quarter from 2019 to mid-2025 the ranker trains only on snapshots
before that quarter, then its picks are graded on the returns that
followed — 26 out-of-sample quarters. No lookahead: features are
point-in-time snapshots, targets are forward returns, and a stock counts
only for the quarters it was in the S&P 500.

**Latest walk-forward** (2026-12-02, the 15-seed ensemble, run on the
server on the prod dataset built 2026-12-01; 10,780 test rows, trained on
20,870 rows × 544 stocks, snapshots 2012-09-30 → 2026-06-30):

| Metric | Result |
| ------ | ------ |
| Top-20 vs S&P 500 | **+1.50 pp/qtr** (t=+0.7), ahead in 46% of quarters |
| Top-20 vs the whole ranked list | **+2.37 pp/qtr** (t=+1.3) |
| Beta / alpha vs the S&P 500 | 1.58 / −0.66 pp/qtr |
| Rank IC within each quarter | +0.024 (t=+0.65; random = 0) |
| Top-10 / top-25 / top-fifth excess over the list | +2.44 / +2.29 / +1.16 pp/qtr |
| Precision@10 / @25 | 11.5% / 16.3% (random 2.4% / 6.0%) |

**The weekly model** (Stocks of the Week, 411 walk-forward weeks from
2019, latest Friday run): top 10 vs S&P 500 +0.15 pp/week, vs the list
+0.19 (t=+0.97), beta 1.72, alpha −0.06 pp/week.

The full spec, every measurement choice and how each number changed are in
[`Model/README.md`](Model/README.md).

### How the numbers changed

The first published track record (2026-10-03 retrain) had the top 20
+4.57 pp/qtr ahead of the S&P with a pooled rank IC of +0.142. Its
universe was the warehouse's tickers, none of them delisted, which
flattered the volatile names this model favours most. Rebuilding the
universe point in time from the S&P 500's membership history and
backfilling the former members that still trade brought the lead to about
1.5 pp/qtr. The rank IC is now measured within each quarter (the pooled
figure mostly rewards market timing), results come from a 15-seed
ensemble rather than one seed, and the top 20 is compared with the ranked
list as well as the index, with beta and alpha.

### Honest limits

- **Mostly market exposure.** Beta 1.58 and alpha about zero: the top 20
  led the S&P by 3.1 pp in the 20 up quarters and trailed it by 3.8 in the
  6 down ones, and 82% of its picks sit in the list's most volatile fifth.
  The weekly list is the same story (beta 1.72).
- **Quarterly grain, slow feedback.** Only ~4 fresh observations per year,
  and no t-stat clears 2 over 26 quarters.
- **Seed noise.** One seed's lead ranges from about −0.2 to +2.6 pp/qtr,
  and the same seed gives a different model on macOS and Linux; even two
  15-seed ensembles land up to 0.7 pp apart.
- **Delisted stocks are missing.** Twelve Data's free tier returns nothing
  for tickers that stopped trading, so the warehouse lacks about a quarter
  of the 2012 index and 1% of 2025's. That flatters absolute returns; read
  the lead over the list.
- **Why validation starts in 2019 when data goes back to 2012.** 2019-01-01
  is the first walk-forward *test* cutoff (`CUTOFFS` in the notebook), not a
  data filter. The 2012→2018 years train every cutoff's model and warm up
  the trailing features (SMA200, 252-day vol/drawdown, 12-month returns).
- **Mostly a bull-market sample** (2019→2025 window); 2022 is the only
  sustained bear market in the validation period.

Harness lives in `Model/notebooks/production_ranking_model.ipynb`
(walk-forward cells + S&P benchmark + artifact export); the model spec,
feature set, and refresh pipeline are documented in
[`Model/README.md`](Model/README.md).

---
## Deploy

One always-free Oracle Ampere box (2 OCPU / 12 GB) runs the whole stack via
Docker Compose — FastAPI, Dagster (a long-lived code server, webserver and
daemon; see `workspace.docker.yaml`) and the SPA behind nginx (HTTPS on 443,
port 80 redirects):

Create `.env` next to `docker-compose.yml` first (it's untracked; never
commit it) with:

- **Provider keys (free tiers):** `FINNHUB_API_KEY`, `TWELVE_DATA_API_KEY`,
  `ALPHA_VANTAGE_API_KEY`, `FRED_API_KEY`.
- **`SEC_USER_AGENT`:** EDGAR needs no key, only a name and contact email,
  e.g. `Stockidence you@example.com`.
- **`STOCKIDENCE_ADMIN_TOKEN`:** opens the POST routes that launch pipeline
  runs (`openssl rand -hex 32`); left unset, they stay shut.
- **Backups ([`BACKUPS.md`](BACKUPS.md)):** `STOCKIDENCE_BACKUP_BUCKET`, and
  the backup user's `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and
  `AWS_DEFAULT_REGION` (`us-east-1`) from `scripts/aws/setup_backup_bucket.sh`.
  Left unset, the nightly copy is still taken but not uploaded.

Optional: pacing overrides in seconds between provider calls
(`FINNHUB_MIN_INTERVAL_S`, `TWELVE_DATA_MIN_INTERVAL_S`,
`ALPHA_VANTAGE_MIN_INTERVAL_S`, `FRED_MIN_INTERVAL_S`, `SEC_MIN_INTERVAL_S`).
Paths and service wiring already default correctly in compose.

```bash
docker compose up --build -d
```

- The warehouse (about 12 GB) rides along as a `./data` volume. The
  `warehouse_backup` job copies it to S3 every night at 03:15 New York time,
  and `/api/health` reports how old the latest backup is.
- First boot against an empty `./data`: restore the latest backup (don't
  re-backfill through rate-limited APIs), or run a backfill
  (`Model/scripts/run_backfill.py`), then open `:80`. The Dagster UI is
  bound to localhost only — reach `:3000` over an SSH tunnel.

  ```bash
  docker compose run --rm --no-deps dagster-code python -m stockidence.backup.restore
  ```

  Replacing a live warehouse: stop `api`, `dagster-code`, `dagster-daemon`
  and `dagster-webserver` first, and add `--replace` (the old file is kept
  as `stockidence.duckdb.pre-restore`). `--date YYYY-MM-DD` picks an older
  backup. On a laptop, `uv run python -m stockidence.backup.restore` fills
  `data/` from the same bucket.
- Firewall needs only port 80 (and 443 once HTTPS is on, plus 22 for you).
  HTTPS: certbot on the box against your domain (Route 53 A record →
  reserved public IP).

### Auto-deploy (cron pull)

Push-to-deploy over SSH is intentionally unsupported: port 22 allows one
admin IP only, and Actions runners egress from unallowlistable Azure ranges.
Instead the box polls itself — `scripts/auto-deploy.sh` on a 5-minute cron
fast-forwards to `origin/master` and rebuilds + health-checks only when the
commit moved (lock-guarded, logs to `auto-deploy.log`).

It deploys a commit only once the `CI` workflow's push run for that exact
commit has passed. `scripts/ci_gate.py` asks GitHub's public REST API over
HTTPS, so the box needs outbound access but no token:

| CI for the new commit | What the box does |
| --- | --- |
| passed | deploys |
| queued, running or not started yet | waits quietly and asks again next run |
| failed, cancelled or timed out | doesn't deploy, logs it once |
| GitHub unreachable or answer unreadable | doesn't deploy, logs it every run |

A commit pushed with `[skip ci]` never gets a run, so it waits for the next
commit that does. Install the cron entry with:

```bash
(crontab -l 2>/dev/null; echo "*/5 * * * * $HOME/Stockidence/scripts/auto-deploy.sh >> $HOME/Stockidence/auto-deploy.log 2>&1") | crontab -
```

`./data` and `.env` are untracked so deploys can't clobber the warehouse or
keys. (If push deploys are ever wanted back, the path is a Tailscale tailnet
so runners get a private route to the box — not opening SSH to the world.)

---
## Docs

| Doc              | What it covers                                        |
| ---------------- | ----------------------------------------------------- |
| `ARCHITECTURE.md` | Warehouse layers, watermark/staleness design, data flow diagram |
| `API.md`          | Every endpoint used, grouped by scoring category, with JSON samples |
| `TICKER_STATS.md` | Fair-value methodology of the older per-ticker rating pipeline (no longer shown on the site) |
| `Model/README.md` | Ranking model spec, validation, quarterly refresh pipeline |
| `BACKUPS.md`      | Daily warehouse snapshot, S3 backup and restore, the API's snapshot fallback |

---
## Local development

```bash
uv run uvicorn stockidence.api.app:app --reload   # API on :8000
uv run dagster dev                                # Dagster UI on :3000
cd frontend-react && npm install && npm run dev   # site on :5173 (proxies /api)
```