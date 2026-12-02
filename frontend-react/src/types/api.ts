/**
 * Mirrors the dicts returned by the FastAPI layer (src/stockidence/api),
 * which in turn mirrors stockidence.service models. Keep in sync when
 * the API contract evolves.
 */

export interface Quote {
  price: number | null;
  high: number | null;
  low: number | null;
  open: number | null;
  prev_close: number | null;
  as_of: string | null;
  fetched_at: string | null;
}

export interface Mover {
  ticker: string;
  price: string;
  change_amount: string;
  change_percentage: string;
  volume: string;
  is_gain?: boolean;
  volume_display?: string | null;
  change_display?: string;
}

export interface Movers {
  metadata: string;
  last_updated: string;
  movers_as_of: string;
  top_gainers: Mover[];
  top_losers: Mover[];
  most_actively_traded: Mover[];
}

export interface NewsItem {
  title: string;
  url: string;
  time_published: string;
  authors: string[];
  summary: string;
  source: string;
  overall_sentiment_score: number | null;
  overall_sentiment_label: string | null;
  sentiment_tickers: string;
}

export interface NewsEnvelope {
  items: NewsItem[];
  total: number;
  page: number;
  page_size: number;
  page_count: number;
}

export interface RankedTicker {
  rank: number;
  ticker: string;
  sector: string | null;
  score: number | null;
}

export interface RankingsEnvelope {
  as_of: string;
  universe_size: number;
  items: RankedTicker[];
}

export interface FeatureContribution {
  feature: string;
  value: number | null;
  median: number | null;
  contribution: number;
}

export interface RankingDetail {
  as_of: string;
  ticker: string;
  company_name: string | null;
  sector: string | null;
  rank: number;
  universe_size: number;
  tier: number;
  percentile_above: number;
  sector_rank: number;
  sector_size: number;
  score: number | null;
  base_score: number | null;
  previous: { as_of: string; rank: number } | null;
  /** Empty until a retrain has exported contributions for this cohort. */
  features: FeatureContribution[];
}

export interface TrackRecordQuarter {
  quarter: string;
  top20_return: number | null;
  universe_return: number | null;
  spx_return: number | null;
  n_stocks: number | null;
  source: "backtest" | "live";
}

/** Walk-forward ranking quality from the latest retrain (mart.model_validation).
 *  Excess returns are vs the whole ranked list; hit rates are the share of
 *  quarters with positive excess. */
export interface ModelValidation {
  run_at: string;
  as_of: string | null;
  quarters: number;
  test_rows: number;
  rank_ic: number;
  top10_excess: number;
  top10_t: number;
  top10_hit: number;
  top25_excess: number;
  top25_t: number;
  top25_hit: number;
  topq_excess: number;
  topq_t: number;
  topq_hit: number;
  precision10: number;
  precision10_random: number;
  precision25: number;
  precision25_random: number;
  train_rows: number;
  train_tickers: number;
  train_first: string;
  train_last: string;
  /** Rank IC within each quarter, averaged; null on runs before it was recorded.
   *  rank_ic is the older pooled correlation, kept for comparison only. */
  quarter_ic: number | null;
  quarter_ic_t: number | null;
  /** Training seeds whose scores are averaged into each quarter's ranking. */
  seeds: number | null;
}

export interface ModelOverview {
  as_of: string | null;
  weights: { feature: string; share: number }[];
  track_record: TrackRecordQuarter[];
  summary: {
    quarters: number;
    avg_excess_vs_spx: number | null;
    hit_rate_vs_spx: number | null;
    /** Lead over the whole equal-weight list. */
    avg_excess_vs_universe: number | null;
    hit_rate_vs_universe: number | null;
    /** Fit of the top 20's quarterly return on the S&P 500's. */
    beta: number | null;
    alpha: number | null;
  };
  /** Null until a retrain records it. */
  validation: ModelValidation | null;
}

/** One stock in this week's list; previous_rank is null when it wasn't in last week's. */
export interface WeeklyItem extends RankedTicker {
  previous_rank: number | null;
}

export interface WeeklySummary {
  weeks: number;
  avg_excess_vs_spx: number | null;
  hit_rate_vs_spx: number | null;
  avg_excess_vs_universe: number | null;
  /** Fit of the top 10's weekly return on the S&P 500's; null under 3 weeks. */
  beta: number | null;
  alpha: number | null;
}

export interface WeeklyTrackWeek {
  /** Friday snapshot; the return is for the week after it. */
  week: string;
  top10_return: number | null;
  universe_return: number | null;
  spx_return: number | null;
}

/** Stocks of the Week (GET /api/weekly). Dates are Friday snapshots;
 *  week_of is the Monday the list is for. Empty before the first Friday run. */
export interface WeeklyEnvelope {
  as_of: string | null;
  week_of: string | null;
  universe_size: number;
  items: WeeklyItem[];
  /** How much each input counts in this list, largest first. Empty until a run records them. */
  weights: ModelOverview["weights"];
  /** Last week's list: its top 10 and how they did (null returns until that week closes). */
  previous: {
    as_of: string;
    week_of: string;
    top10_return: number | null;
    universe_return: number | null;
    spx_return: number | null;
    items: { rank: number; ticker: string; sector: string | null; realized_return: number | null }[];
  } | null;
  backtest: (WeeklySummary & { track: WeeklyTrackWeek[] }) | null;
  live: WeeklySummary | null;
  validation: WeeklyValidation | null;
}

/** Walk-forward metrics from the latest Friday run (mart.weekly_validation). */
export interface WeeklyValidation {
  run_at: string;
  as_of: string | null;
  weeks: number;
  test_rows: number;
  rank_ic: number;
  top10_excess: number;
  top10_t: number;
  top10_hit: number;
  top10_vs_spx: number | null;
  top10_vs_spx_hit: number | null;
  precision10: number;
  precision10_random: number;
  train_rows: number;
  train_tickers: number;
  train_first: string;
  train_last: string;
}

export interface SeriesPoint {
  date: string;
  value: number | null;
}

export interface MacroMetric {
  label: string;
  value: number | null;
  unit: string;
  detail: string;
  as_of: string;
  series: SeriesPoint[];
  fetched: string;
}

export interface Commodity {
  label: string;
  nominal: string;
  price: number | null;
  unit: string;
  timestamp: string;
}

export interface IpoListing {
  date: string;
  exchange: string | null;
  name: string | null;
  numberOfShares: string | null;
  price: string | null;
  status: string | null;
  symbol: string | null;
  totalSharesValue: string | null;
}

export interface EarningsRelease {
  date: string;
  symbol: string;
  quarter: number | null;
  year: number | null;
  hour: string | null;
  eps_estimate: number | null;
  eps_actual: number | null;
  eps_actual_display: string | null;
  revenue_estimate: number | null;
  revenue_estimate_display: string | null;
  revenue_actual: number | null;
  revenue_actual_display: string | null;
}

export type DigestPeriod = "daily" | "weekly";

export type DigestInput = "event" | "reaction" | "size" | "on_site";

/** Inputs of a digest picked from the news feed, before primary sources. */
export type LegacyDigestInput = "coverage" | "reaction" | "category" | "on_site";

export interface DigestArticle {
  source: string | null;
  headline: string;
  url: string;
  published_at: string;
}

export interface DigestStory {
  rank: number;
  headline: string;
  summary: string | null;
  url: string;
  source: string | null;
  /** UTC, ISO 8601 with Z. */
  published_at: string;
  /** Most relevant first; the first is the stock the story leads with. */
  tickers: string[];
  categories: string[];
  n_articles: number;
  n_outlets: number;
  /** The stock the story leads with, when it has a price move: over the day's session in a daily
   *  digest, over the week's sessions in a weekly one. "S&P 500" for a Fed or BLS release. */
  move_ticker: string | null;
  move_return: number | null;
  score: number;
  /** Each input on a 0-1 scale, before weighting; a story from before primary sources has the legacy inputs. */
  components: Partial<Record<DigestInput | LegacyDigestInput, number>>;
  /** The story's other articles, earliest first. */
  also_covered: DigestArticle[];
}

export interface DigestEnvelope {
  period: DigestPeriod;
  /** A weekly digest is dated by its week's Friday. */
  digest_date: string | null;
  previous_date: string | null;
  next_date: string | null;
  window_start: string | null;
  window_end: string | null;
  built_at: string | null;
  articles: number;
  routine_dropped: number;
  commentary_dropped: number;
  stories: number;
  outlets: number;
  /** Longest stretch of a session with no article; only on digests from the news feed. */
  session_gap_minutes: number | null;
  /** The S&P 500's return over the session or the week, and the VIX's close. */
  sp500_return: number | null;
  vix: number | null;
  weights: Record<DigestInput, number>;
  /** Returns for a stock's and the S&P 500's move, and the market caps size runs between. */
  full_marks: { move: number; market_move: number; size_from: number; size_full_at: number };
  items: DigestStory[];
}

export interface SummarySource {
  /** Null only when the article row is gone; the link still stands. */
  headline: string | null;
  outlet: string | null;
  url: string;
}

export interface SummaryPart {
  /** 0: the daily paragraph or the weekly overview; 1..n: the weekly sections. */
  part: number;
  heading: string | null;
  /** Null when the text failed its checks: the part shows only its sources. */
  body: string | null;
  status: "ok" | "sources_only";
  sources: SummarySource[];
  /** The market headlines the daily paragraph or weekly overview was given; empty elsewhere. */
  market_sources: SummarySource[];
}

export interface SummaryEnvelope {
  period: DigestPeriod;
  /** The latest written digest on or before the asked date; null when there is none. */
  digest_date: string | null;
  /** The written digests either side: stepping skips days whose text failed its checks. */
  previous_date: string | null;
  next_date: string | null;
  session_gap_minutes: number | null;
  model: string | null;
  prompt_version: string | null;
  created_at: string | null;
  parts: SummaryPart[];
}
