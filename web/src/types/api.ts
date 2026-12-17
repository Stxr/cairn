export type Market = "HK" | "US" | "CN" | "UNKNOWN";
export type Period = "1m" | "5m" | "15m" | "30m" | "1h" | "day" | "week" | "month";
export type AdjustMode = "forward" | "none";
export type TradeSessionFilter = "intraday" | "all";
export type TabId =
  | "global"
  | "research"
  | "intel"
  | "backtest"
  | "portfolio"
  | "compare"
  | "grid"
  | "monitor"
  | "paper"
  | "cache"
  | "ops"
  | "system";

export interface OAuthFlowStatus {
  status: "idle" | "registering" | "waiting_authorization" | "authenticated" | "failed";
  auth_url: string | null;
  error: string | null;
  started_at: string | null;
  completed_at: string | null;
}

export interface AuthStatus {
  auth_mode: string;
  configured: boolean;
  token_cached: boolean;
  ready: boolean;
  client_id_hint: string;
  region: string;
  enable_overnight: boolean;
  execution_mode: string;
  cn_hard_locked: boolean;
  tushare_enabled?: boolean;
  tushare_token_configured?: boolean;
  jin10_enabled?: boolean;
  jin10_token_configured?: boolean;
  oauth_flow: OAuthFlowStatus;
}

export interface DoctorReport {
  checked_at: string;
  member_id: string;
  quote_level: string;
  auth_mode: string;
  execution_mode: string;
  balances: {
    currency: string;
    net_assets: string;
    total_cash: string;
    buy_power: string;
  }[];
  balance_warning: string | null;
  packages: {
    key: string;
    name: string;
    description: string;
  }[];
  probe_quotes: {
    symbol: string;
    last_done: string;
    volume: number;
    timestamp: string;
  }[];
  quota: {
    used: number;
    budget: number;
  };
  disk_usage_mb: number;
}

export interface RuntimeEvent {
  timestamp: string;
  kind: "bar" | "signal" | "warning" | "error" | "system";
  message: string;
  symbol?: string;
  period?: string;
  close?: number;
  volume?: number;
  side?: string;
  strategy?: string;
}

export interface RuntimeStatus {
  monitor_running: boolean;
  source: string | null;
  pid: number | null;
  mode: string;
  started_at: string | null;
  uptime_seconds: number;
  subscribed_count: number;
  bars_received: number;
  feishu_ws_running: boolean;
  external_monitor: {
    pid: number;
    source: string;
    mode: string;
    started_at: string;
  } | null;
  last_error: string | null;
  recent_events: RuntimeEvent[];
}

export interface NotifyTestResponse {
  signal_id: string;
  symbol: string;
  outcomes: Record<string, boolean>;
  feishu_error: string | null;
  feishu_targets?: Record<string, boolean> | null;
  weixin_error?: string | null;
}

export interface WeixinQrLoginState {
  status: string;
  qrcode_url: string | null;
  message: string;
  error: string | null;
  started_at: string | null;
  completed_at: string | null;
  needs_verify_code: boolean;
}

export interface WeixinStatus {
  connected: boolean;
  polling: boolean;
  bot_id_hint: string;
  user_id_hint: string;
  has_context_token: boolean;
  base_url: string;
  connected_at: string | null;
  last_inbound_at: string | null;
  messages_received: number;
  poll_error: string | null;
  qr_login: WeixinQrLoginState;
}

export interface MacroSignalItemResult {
  symbol: string;
  ok: boolean;
  error?: string;
  bars_count?: number;
  latest_date?: string;
  latest_close?: number;
  target_weight_pct?: number;
  triggered_today?: boolean;
  notified?: boolean;
  strategy?: string;
  notify_outcomes?: Record<string, boolean>;
  skipped_reason?: string;
  last_signal?: {
    date: string;
    side: string;
    price: number;
    target_weight_pct: number;
    reason: string;
  } | null;
}

export interface MacroSignalScheduleStatus {
  label: string;
  installed: boolean;
  loaded: boolean;
  hour: number;
  minute: number;
  plist_path: string;
  log_path: string;
}

export interface MacroSignalStatus {
  watch_symbols: string[];
  buy_only: boolean;
  last_run_at: string | null;
  last_results: MacroSignalItemResult[];
  schedule: MacroSignalScheduleStatus;
}

export interface MacroSignalRunResponse {
  ran_at: string;
  watch_symbols: string[];
  buy_only: boolean;
  sent_count: number;
  results: MacroSignalItemResult[];
}

export interface OverviewResponse {
  server_time: string;
  execution_mode: string;
  cn_hard_locked: boolean;
  auth?: AuthStatus;
  runtime?: {
    monitor_running: boolean;
    feishu_ws_running: boolean;
    external_monitor: RuntimeStatus["external_monitor"];
  };
  cached_series_count: number;
  cached_symbols_count: number;
  total_bars: number;
  disk_usage_mb: number;
  quota: {
    month: string;
    used: number;
    budget: number;
  };
  active_strategies: number;
  total_strategies: number;
  signals_total: number;
  orders_total: number;
  latest_signal_at: string | null;
}

export interface CacheItem {
  symbol: string;
  market: Market;
  name: string;
  currency: string;
  lot_size: number;
  period: Period;
  session: TradeSessionFilter;
  bar_count: number;
  earliest_ts: string | null;
  latest_ts: string | null;
  history_floor_date: string | null;
  updated_at: string;
}

export interface UniverseSymbolItem {
  symbol: string;
  name: string;
  market: Market;
  session: TradeSessionFilter;
}

export interface SymbolCatalogStats {
  total: number;
  by_market: Record<string, number>;
  updated_at: string | null;
  syncing?: boolean;
}

export interface SymbolSearchItem {
  symbol: string;
  code: string;
  market: Market;
  name: string;
  name_zh: string;
  name_en: string;
  asset_type: string;
  cached?: boolean;
  in_universe?: boolean;
  cached_period?: Period | null;
  cached_bars?: number;
}

export interface SymbolSearchResponse {
  query: string;
  items: SymbolSearchItem[];
  offset?: number;
  limit?: number;
  has_more?: boolean;
  next_offset?: number;
  catalog_total: number;
  used_online_fallback?: boolean;
}

export interface CatalogSyncResponse {
  total_upserted: number;
  total_catalog_size: number;
  by_market: Record<string, number>;
  warnings: string[];
  updated_at: string | null;
}

export interface CacheResponse {
  disk_usage_mb: number;
  total_series: number;
  total_bars: number;
  items: CacheItem[];
  universe_symbols?: UniverseSymbolItem[];
  symbol_names?: Record<string, string>;
  catalog?: SymbolCatalogStats;
}

export interface SyncInfo {
  synced: boolean;
  cache_hit_only?: boolean;
  fetched_bars: number;
  total_cached_bars: number;
  api_calls: number;
  new_quota_consumed: boolean;
  note: string;
}

export interface SyncReportItem {
  symbol: string;
  period: Period;
  session: TradeSessionFilter;
  fetched_bars: number;
  total_cached_bars: number;
  api_calls: number;
  cache_hit_only: boolean;
  new_quota_consumed: boolean;
  history_floor_date: string | null;
  note: string;
}

export interface SyncResponse {
  synced_count: number;
  total_fetched_bars: number;
  total_api_calls: number;
  reports: SyncReportItem[];
}

export interface QuotaResponse {
  month: string;
  used: number;
  budget: number;
  official_cap: number;
  symbols: {
    month: string;
    symbol: string;
    first_seen_at: string;
    last_seen_at: string;
    query_count: number;
  }[];
}

export interface BarPoint {
  time: number;
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  turnover: number;
  session: string;
}

export interface BarsResponse {
  symbol: string;
  market: Market;
  timezone: string;
  period: Period;
  session: TradeSessionFilter;
  adjust: AdjustMode;
  count: number;
  truncated: boolean;
  bars: BarPoint[];
  indicators?: Record<string, IndicatorSeriesData>;
  sync_info?: SyncInfo;
}

export interface StrategyParamSpec {
  name: string;
  label: string;
  type: "int" | "float";
  default: number;
  min: number;
  max: number;
  step: number;
  description: string;
}

export type StrategyCategory = "macro" | "volume_price" | "ai" | "classic";

export interface StrategyMeta {
  type: string;
  display_name: string;
  description: string;
  category?: StrategyCategory;
  supports_grid?: boolean;
  params: StrategyParamSpec[];
}

export type AiThinkingLevel = "low" | "medium" | "high" | "off";

export interface AiStatus {
  provider: string;
  provider_label: string;
  configured: boolean;
  model: string;
  thinking_level: AiThinkingLevel | string;
  available_models: string[];
  available_thinking_levels?: string[];
  available_providers?: string[];
}

export interface NotificationChannelItem {
  key: "feishu" | "weixin" | "macos" | "console";
  label: string;
  enabled: boolean;
  ready: boolean;
  render_format: string;
  summary: string;
  detail: Record<string, unknown>;
}

export interface FeishuTargetItem {
  receive_id: string;
  receive_id_hint: string;
  name: string;
  receive_id_type: "auto" | "chat_id" | "open_id" | "union_id" | "user_id" | string;
  enabled: boolean;
  strategies: string[];
  receive_all: boolean;
  receive_ops_alerts: boolean;
  is_default: boolean;
}

export interface FeishuBotChatItem {
  chat_id: string;
  name: string;
  chat_status: string;
  already_configured: boolean;
}

export interface MonitorSyncStatus {
  action: "none" | "unchanged" | "reloaded" | "stopped" | "reload_failed";
  monitor_running: boolean;
  error?: string;
}

export interface ConfiguredStrategy {
  name: string;
  type: string;
  enabled: boolean;
  period: Period;
  symbols: string[];
  params: Record<string, number>;
  channels?: string[];
  buy_only?: boolean;
  updated_at?: string;
}

export interface StrategiesResponse {
  builtins: StrategyMeta[];
  objectives: string[];
  ai_status?: AiStatus;
  configured: ConfiguredStrategy[];
}

export interface NewsContentItem {
  id: string;
  kind: "news" | "topic";
  title: string;
  description: string;
  url: string;
  published_at: string;
  comments_count: number;
  likes_count: number;
  shares_count: number;
}

export interface MarketTemperatureItem {
  market: Market;
  temperature: number;
  valuation: number;
  sentiment: number;
  description: string;
  timestamp: string;
  delta?: number | null;
  prev_temperature?: number | null;
  prev_date?: string | null;
  week_delta?: number | null;
  week_temperature?: number | null;
  week_date?: string | null;
}

export interface SymbolIntelResponse {
  symbol: string;
  market: Market;
  fetched_at: string;
  news_count: number;
  topics_count: number;
  news: NewsContentItem[];
  topics: NewsContentItem[];
  market_temperatures: Record<string, MarketTemperatureItem>;
}

export interface AiBacktestStats {
  calls: number;
  cache_hits: number;
  buy_votes: number;
  sell_votes: number;
  hold_votes: number;
  errors: number;
  provider?: string;
  provider_label?: string;
  model: string;
  thinking_level?: string;
  news_loaded: number;
}

export interface AiBacktestStrategyRow {
  rank: number;
  strategy_type: string;
  display_name: string;
  category?: StrategyCategory | string;
  total_return_pct: number;
  buy_hold_return_pct: number;
  alpha_pct: number;
  sharpe_ratio: number;
  max_drawdown_pct: number;
  win_rate_pct: number;
  profit_factor: number;
  total_trades: number;
  closed_round_trips: number;
  last_signal_side: "BUY" | "SELL" | null;
  last_signal_ts: string | null;
  last_signal_price: number | null;
}

export interface AiBacktestVerification {
  symbol: string;
  period: string;
  bars_count: number;
  start_ts: string | null;
  end_ts: string | null;
  buy_hold_return_pct: number | null;
  best_strategy: string | null;
  skipped_reason: string | null;
  strategies: AiBacktestStrategyRow[];
  recommended_strategy_metrics?: AiBacktestStrategyRow | null;
}

export interface AiAnalysisResponse {
  analysis_id?: string;
  symbol: string;
  period: string;
  provider: string;
  provider_label: string;
  model: string;
  thinking_level?: string;
  generated_at: string;
  verdict: "BULLISH" | "CAUTIOUSLY_BULLISH" | "NEUTRAL" | "CAUTIOUSLY_BEARISH" | "BEARISH" | string;
  verdict_label: string;
  confidence: number;
  sentiment_score: number;
  headline: string;
  volume_price_diagnosis: string;
  news_catalysts: { impact: "POSITIVE" | "NEGATIVE" | "NEUTRAL" | string; point: string }[];
  key_levels: { support: number | null; resistance: number | null };
  risks: string[];
  recommended_strategy: { type: string; reason: string };
  volume_price_snapshot: Record<string, number | string | null>;
  backtest_verification?: AiBacktestVerification | null;
  news_used: number;
  topics_used: number;
  jin10_calendar_used?: number;
  jin10_flashes_used?: number;
  sync_info?: SyncInfo;
}

export interface AiHistoryEvaluation {
  status: "HIT" | "MISS" | "NEUTRAL" | "PENDING";
  hit: boolean | null;
  bars_elapsed: number;
  latest_price: number | null;
  latest_bar_ts: string | null;
  latest_return_pct: number | null;
  directional_return_pct: number | null;
  t1d_return_pct: number | null;
  t5d_return_pct: number | null;
  max_up_pct: number | null;
  max_down_pct: number | null;
  support_touched: boolean | null;
  resistance_touched: boolean | null;
}

export interface AiHistoryItem {
  analysis_id: string;
  symbol: string;
  market: Market;
  period: string;
  provider: string;
  model: string;
  thinking_level: string;
  verdict: string;
  verdict_label: string;
  confidence: number;
  sentiment_score: number;
  headline: string;
  base_price: number | null;
  base_bar_ts: string | null;
  support_level: number | null;
  resistance_level: number | null;
  recommended_strategy: string;
  backtest_top_strategy: string;
  backtest_best_return_pct: number | null;
  created_at: string;
  evaluation: AiHistoryEvaluation;
}

export interface AiHistoryModelStat {
  model: string;
  thinking_level: string;
  total: number;
  directional_evaluated: number;
  hit_count: number;
  hit_rate_pct: number | null;
  avg_directional_return_pct: number | null;
}

export interface AiHistoryResponse {
  summary: {
    total_count: number;
    evaluated_count: number;
    pending_count: number;
    directional_evaluated_count: number;
    neutral_evaluated_count: number;
    hit_count: number;
    miss_count: number;
    hit_rate_pct: number | null;
    high_conf_evaluated_count: number;
    high_conf_hit_count: number;
    high_conf_hit_rate_pct: number | null;
    avg_directional_return_pct: number | null;
    by_model: AiHistoryModelStat[];
  };
  items: AiHistoryItem[];
}

export type CompareMetric =
  | "sharpe_ratio"
  | "total_return_pct"
  | "alpha_pct"
  | "calmar_ratio"
  | "sortino_ratio"
  | "win_rate_pct"
  | "profit_factor"
  | "max_drawdown_pct";

export interface BacktestSummary {
  rank?: number;
  symbol: string;
  market: Market;
  timezone: string;
  period: Period;
  strategy_name: string;
  params: Record<string, number>;
  initial_capital: number;
  position_pct?: number;
  cash_yield_annual?: number;
  final_equity: number;
  total_return_pct: number;
  buy_hold_return_pct: number;
  alpha_pct: number;
  annualized_return_pct: number;
  sharpe_ratio: number;
  sortino_ratio: number;
  calmar_ratio: number;
  max_drawdown_pct: number;
  total_trades: number;
  closed_round_trips: number;
  win_rate_pct: number;
  profit_factor: number;
  total_fees: number;
  total_commission: number;
  total_stamp_duty: number;
  total_slippage: number;
  bars_count: number;
  rejected_orders: number;
  start_ts: string | null;
  end_ts: string | null;
}

export interface EquityPoint {
  time: number;
  timestamp: string;
  equity: number;
  benchmark_equity: number;
  drawdown_pct: number;
}

export interface DailyReturnPoint {
  date: string;
  equity: number;
  return_pct: number;
}

export interface FillRecord {
  fill_id: string;
  symbol?: string;
  time: number;
  timestamp: string;
  side: "BUY" | "SELL";
  quantity: number;
  price: number;
  commission: number;
  stamp_duty: number;
  slippage_cost: number;
  total_fee: number;
  reason: string;
}

export interface RoundTripRecord {
  entry_time: number;
  exit_time: number;
  entry_ts: string;
  exit_ts: string;
  entry_price: number;
  exit_price: number;
  quantity: number;
  pnl: number;
  return_pct: number;
  holding_minutes: number;
  fees: number;
  entry_reason: string;
  exit_reason: string;
}

export interface IndicatorSeriesData {
  pane: "main" | "sub" | "volume";
  group?: string;
  series_type?: "line" | "histogram";
  color?: string;
  points: { time: number; value: number }[];
}

export interface BacktestRunResponse {
  summary: BacktestSummary;
  equity_curve: EquityPoint[];
  daily_returns: DailyReturnPoint[];
  fills: FillRecord[];
  round_trips: RoundTripRecord[];
  indicators: Record<string, IndicatorSeriesData>;
  bars?: BarPoint[];
  sync_info?: SyncInfo;
  ai_stats?: AiBacktestStats;
}

export interface PortfolioAssetSummary {
  symbol: string;
  market: string;
  allocation_weight: number;
  bars_count: number;
  trades: number;
  total_fees: number;
  buy_hold_return_pct: number;
  avg_exposure_pct: number;
  final_quantity: number;
  final_price: number;
  final_market_value: number;
  final_weight_pct: number;
  latest_signal_weight: number;
  latest_target_portfolio_pct: number;
  latest_reason: string;
}

export interface PortfolioBacktestResponse extends BacktestRunResponse {
  portfolio: {
    strategy_type: string;
    display_name: string;
    rebalance_days: number;
    rebalance_drift_threshold?: number;
    position_pct?: number;
    cash_yield_annual: number;
    avg_total_exposure_pct: number;
    final_cash: number;
    final_cash_pct: number;
    assets: PortfolioAssetSummary[];
    synced_symbols: string[];
    bars_by_symbol?: Record<string, BarPoint[]>;
    indicators_by_symbol?: Record<string, Record<string, IndicatorSeriesData>>;
  };
}

export interface BacktestBatchResponse {
  strategy_type: string;
  params: Record<string, number>;
  metric?: CompareMetric | string;
  best?: BacktestSummary | null;
  results: BacktestSummary[];
  missing_symbols: string[];
  synced_symbols?: string[];
}

export interface StrategyCompareRow extends BacktestSummary {
  strategy_type: string;
  display_name: string;
  category?: StrategyCategory;
  rank: number;
}

export interface BacktestCompareStrategiesResponse {
  symbol: string;
  market: Market;
  period: Period;
  metric: CompareMetric | string;
  bars_count: number;
  best: StrategyCompareRow | null;
  results: StrategyCompareRow[];
  skipped: { strategy_type: string; reason: string }[];
  sync_info?: SyncInfo;
}

export interface GridCell {
  params: Record<string, number>;
  x_value: number | null;
  y_value: number | null;
  final_equity: number;
  total_return_pct: number;
  buy_hold_return_pct: number;
  annualized_return_pct: number;
  sharpe_ratio: number;
  sortino_ratio: number;
  calmar_ratio: number;
  max_drawdown_pct: number;
  win_rate_pct: number;
  profit_factor: number;
  total_trades: number;
  closed_round_trips: number;
  total_fees: number;
  rejected_orders: number;
}

export interface GridSearchResponse {
  symbol: string;
  market: Market;
  period: Period;
  strategy_type: string;
  metric: string;
  x_param: string;
  x_values: number[];
  y_param: string | null;
  y_values: number[];
  bars_count: number;
  total_combinations: number;
  evaluated_combinations: number;
  skipped_combinations: number;
  elapsed_ms: number;
  best: GridCell | null;
  cells: GridCell[];
  sync_info?: SyncInfo;
}

export interface SignalLogRecord {
  signal_id: string;
  strategy: string;
  symbol: string;
  market: Market;
  period: Period;
  side: "BUY" | "SELL";
  price: number;
  reason: string;
  indicators: Record<string, number | string>;
  bar_ts: string;
  created_at: string;
}

export interface OrderLogRecord {
  client_request_id: string;
  order_id: string | null;
  mode: string;
  symbol: string;
  market: Market;
  side: string;
  quantity: number;
  price: number | null;
  order_type: string;
  status: string;
  message: string;
  created_at: string;
}

export interface WatchlistMutationResponse {
  universe_path: string;
  total_count: number;
  by_market: Record<string, number>;
  action: "add" | "remove";
  symbol: string;
  name: string;
  market: Market;
  added?: boolean;
  already_exists?: boolean;
  removed?: boolean;
}

export interface WatchlistBatchEntry {
  symbol: string;
  name: string;
  market: Market;
}

export interface WatchlistBatchAddResponse {
  universe_path: string;
  total_count: number;
  by_market: Record<string, number>;
  action: "batch_add";
  added_count: number;
  already_exists_count: number;
  invalid_count: number;
  added: WatchlistBatchEntry[];
  already_exists: WatchlistBatchEntry[];
  invalid: { symbol: string; reason: string }[];
}

export interface WatchlistBatchRemoveResponse {
  universe_path: string;
  total_count: number;
  by_market: Record<string, number>;
  action: "batch_remove";
  removed_count: number;
  not_found_count: number;
  removed: WatchlistBatchEntry[];
  not_found: string[];
}

export interface WatchlistItem {
  symbol: string;
  name: string;
  market: Market;
  session: TradeSessionFilter;
  tradeable: boolean;
  execution_guard: string;
  cn_hard_locked: boolean;
  cached_period: Period | null;
  bar_count: number;
  latest_bar_ts: string | null;
  latest_close: number | null;
}

export interface MonitorSnapshot {
  server_time: string;
  execution_mode: string;
  cn_hard_locked: boolean;
  auth_mode: string;
  auth?: AuthStatus;
  runtime?: RuntimeStatus;
  feishu: {
    app_configured: boolean;
    ws_enabled: boolean;
    webhook_configured: boolean;
    cooldown_seconds: number;
  };
  quota: {
    month: string;
    used: number;
    budget: number;
  };
  watchlist: WatchlistItem[];
  channels?: NotificationChannelItem[];
  feishu_targets?: FeishuTargetItem[];
  strategies: ConfiguredStrategy[];
  macro_signal?: MacroSignalStatus;
  summary: {
    total_signals: number;
    total_orders: number;
    by_market: Record<string, number>;
    by_side: Record<string, number>;
    latest_signal_at: string | null;
  };
  signals: SignalLogRecord[];
  orders: OrderLogRecord[];
}

export interface Csi300EtfMeta {
  ts_code: string;
  name: string;
  short_name: string;
  count?: number;
  earliest_date?: string | null;
  latest_date?: string | null;
  latest_share_date?: string | null;
  latest_mv_yi?: number | null;
  latest_share_yi?: number | null;
}

export interface Csi300EtfRatioPoint {
  date: string;
  etf_total_mv_yi: number;
  csi300_float_mv_yi: number;
  csi300_total_mv_yi: number | null;
  ratio_pct: number;
  total_mv_ratio_pct: number | null;
  csi300_close: number | null;
  csi300_pe_ttm: number | null;
  breakdown: Record<string, number>;
}

export interface Csi300EtfRatioResponse {
  ready: boolean;
  message: string | null;
  etfs: Csi300EtfMeta[];
  summary: {
    latest_date: string;
    earliest_date: string;
    points_count: number;
    latest_ratio_pct: number;
    latest_total_mv_ratio_pct: number | null;
    latest_etf_total_mv_yi: number;
    latest_csi300_float_mv_yi: number;
    latest_csi300_close: number | null;
    latest_csi300_pe_ttm: number | null;
    percentile_pct: number;
    max_ratio_pct: number;
    max_ratio_date: string;
    min_ratio_pct: number;
    min_ratio_date: string;
    delta_20d_pct: number | null;
    delta_60d_pct: number | null;
  } | null;
  series: Csi300EtfRatioPoint[];
  sync_state?: {
    current_phase?: string | null;
    updated_at?: string | null;
    stats?: {
      requests?: number;
      rate_limit_hits?: number;
      bars_saved?: number;
    };
  };
  refresh_result?: {
    updated_tables?: number;
    rows_upserted?: number;
    bars_synced?: Record<string, string>;
    errors?: Record<string, string>;
  };
}

export interface BackupScheduleStatus {
  supported: boolean;
  engine: string;
  label: string;
  enabled: boolean;
  plist_exists: boolean;
  loaded: boolean;
  interval_hours: number;
  remote: string;
  data_only: boolean;
  plist_path: string;
  log_path: string;
  valid_intervals: number[];
}

export interface BackupStageItem {
  name: string;
  label: string;
  status: "pending" | "running" | "ok" | "error" | string;
  ok: boolean;
  duration_seconds: number | null;
  detail: string;
}

export interface BackupProgress {
  completed_stages: number;
  total_stages: number;
  percent: number;
  current_stage: string | null;
  current_label: string | null;
  current_detail: string;
  elapsed_seconds: number;
  updated_at: string;
}

export interface BackupStageDiff {
  name: string;
  label: string;
  total_files: number;
  backed_up_files: number;
  pending_files: number;
  total_bytes: number;
  pending_bytes: number;
  synced: boolean;
  last_synced_at: string | null;
  latest_mtime: string | null;
}

export interface BackupStatusResponse {
  rclone_installed: boolean;
  rclone_bin: string | null;
  remote: string;
  remote_configured: boolean;
  running: boolean;
  active_lock: { pid: number; source: string; remote: string; started_at: string } | null;
  local_data_bytes: number;
  local_data_mb: number;
  last_run_at: string | null;
  last_finished_at: string | null;
  last_duration_seconds: number | null;
  last_source: string | null;
  last_status: "ok" | "error" | "running" | "never" | string;
  last_error: string | null;
  sqlite_snapshot_bytes: number | null;
  stages?: BackupStageItem[];
  progress?: BackupProgress | null;
  stage_diffs?: BackupStageDiff[];
  total_files?: number;
  backed_up_files?: number;
  pending_files?: number;
  pending_bytes?: number;
  needs_backup?: boolean;
  log_file: string;
  schedule: BackupScheduleStatus;
  quota_total_bytes: number | null;
  quota_used_bytes: number | null;
  quota_free_bytes: number | null;
  backup_bytes: number | null;
  backup_file_count: number | null;
  remote_error: string | null;
}

export interface BackupRunResponse {
  started?: boolean;
  already_running?: boolean;
  message?: string;
  ok?: boolean;
  duration_seconds?: number;
  status?: BackupStatusResponse;
}

export interface BackupScheduleResponse {
  schedule: BackupScheduleStatus;
  status: BackupStatusResponse;
}

export interface WorkbenchPreset {
  symbol: string;
  period: Period;
  strategyType?: string;
  params?: Record<string, number>;
  focusTime?: number;
}


export interface GlobalMarketGroup {
  id: string;
  title: string;
  subtitle: string;
}

export interface GlobalMarketItem {
  id: string;
  name: string;
  code: string;
  group: string;
  unit: string;
  decimals: number;
  research_symbol: string | null;
  price: number | null;
  change: number | null;
  change_pct: number | null;
  high: number | null;
  low: number | null;
  open: number | null;
  prev_close: number | null;
  actual_date: string | null;
  sparkline: number[];
}

export interface SentimentGaugeItem {
  id: string;
  badge: string;
  title: string;
  score: number;
  max_score: number;
  status: string;
  detail: string;
  delta?: number | null;
  delta_label?: string | null;
  prev_score?: number | null;
  week_delta?: number | null;
  week_score?: number | null;
}

export interface MacroRatioItem {
  id: string;
  badge: string;
  title: string;
  value: string;
  status: string;
  detail: string;
  delta?: number | null;
  delta_text?: string | null;
  delta_label?: string | null;
  prev_value?: string | null;
  week_delta?: number | null;
  week_delta_text?: string | null;
}

export interface MacroHistorySeriesMeta {
  key: string;
  name: string;
  color: string;
  style: "solid" | "dashed";
  area: boolean;
}

export interface MacroHistoryThreshold {
  value: number;
  label: string;
  color: string;
}

export interface MacroHistoryResponse {
  id: string;
  badge: string;
  title: string;
  unit: string;
  y_min: number | null;
  y_max: number | null;
  as_of: string | null;
  series: MacroHistorySeriesMeta[];
  thresholds: MacroHistoryThreshold[];
  points: Record<string, string | number | null>[];
  summary: {
    latest: number | null;
    min: number | null;
    max: number | null;
    avg: number | null;
    count: number;
  };
}

export interface GlobalMarketSnapshotResponse {
  as_of: string | null;
  is_historical: boolean;
  fetched_at: string;
  quote_source?: string | null;
  warning?: string | null;
  groups: GlobalMarketGroup[];
  items: GlobalMarketItem[];
  available_dates: string[];
  market_temperatures: Record<string, MarketTemperatureItem>;
  sentiment_gauges?: SentimentGaugeItem[];
  macro_ratios?: MacroRatioItem[];
  macro_economy?: MacroRatioItem[];
}

export interface GlobalMarketQuotesResponse {
  as_of: null;
  is_historical: false;
  fetched_at: string;
  quote_source?: string | null;
  warning?: string | null;
  stale?: boolean;
  has_sparklines?: boolean;
  groups: GlobalMarketGroup[];
  items: GlobalMarketItem[];
  macro_ratios: MacroRatioItem[];
}

export interface GlobalMarketTimelineFallbackQuote {
  price: number | null;
  change: number | null;
  change_pct: number | null;
  high: number | null;
  low: number | null;
  open: number | null;
  prev_close: number | null;
  actual_date: string | null;
}

export interface GlobalMarketTimelineResponse {
  as_of: string | null;
  is_historical: boolean;
  fetched_at: string;
  stale?: boolean;
  groups: GlobalMarketGroup[];
  available_dates: string[];
  sparklines: Record<string, number[]>;
  latest_dates: Record<string, string | null>;
  fallback_quotes?: Record<string, GlobalMarketTimelineFallbackQuote>;
  items?: GlobalMarketItem[];
  macro_ratios?: MacroRatioItem[];
}

export interface GlobalMarketMacroResponse {
  as_of: string | null;
  is_historical: boolean;
  fetched_at: string;
  stale?: boolean;
  market_temperatures: Record<string, MarketTemperatureItem>;
  sentiment_gauges: SentimentGaugeItem[];
  macro_economy: MacroRatioItem[];
}

export type GlobalKlinePeriod = "day" | "1h" | "5m" | "1m";

export interface GlobalMarketKlineResponse {
  asset: {
    id: string;
    name: string;
    code: string;
    group: string;
    unit: string;
    decimals: number;
    research_symbol: string | null;
  };
  period: GlobalKlinePeriod;
  timezone: string;
  as_of: string | null;
  count: number;
  bars: BarPoint[];
  indicators: Record<string, IndicatorSeriesData>;
}

export interface OpsErrorHotspot {
  source: string;
  endpoint: string;
  error_type: string;
  count: number;
  first_at: string | null;
  last_at: string | null;
  sample_message: string;
}

export interface OpsErrorLogItem {
  id: number;
  source: string;
  endpoint: string;
  method: string;
  status_code: number | null;
  error_type: string;
  message: string;
  context: Record<string, unknown>;
  duration_ms: number | null;
  created_at: string;
}

export interface OpsJobRunItem {
  id: number;
  job_name: string;
  trigger_source: string;
  status: string;
  started_at: string;
  finished_at: string | null;
  duration_seconds: number | null;
  total_items: number;
  succeeded_items: number;
  failed_items: number;
  retries_total: number;
  alert_sent: boolean;
  summary: string;
  error_message: string;
  meta: Record<string, unknown>;
}

export interface OpsScheduleItem {
  name: string;
  label: string;
  installed: boolean;
  loaded: boolean;
  schedule: string;
  plist_path: string;
  log_path: string;
}

export interface OpsDaemonLaunchdInfo {
  supported: boolean;
  label: string;
  installed: boolean;
  loaded: boolean;
  pid: number | null;
  plist_path: string;
  log_path: string;
}

export interface OpsSyncCorpusSummary {
  total_symbols: number;
  by_market: Record<string, number>;
  watchlist_count: number;
  strategy_count: number;
  cached_1m_count: number;
  day_only_tushare_count: number;
  day_only_tushare_symbols: string[];
  monthly_quota_budget: number;
  decoupled_from_watchlist: boolean;
}

export interface OpsReportResponse {
  generated_at: string;
  window_hours: number;
  db_path: string;
  summary: {
    db_path: string;
    retention_days: number;
    total: number;
    by_source: { source: string; count: number; last_at: string | null }[];
  };
  window_error_count: number;
  window_by_source: { source: string; count: number; last_at: string | null }[];
  hotspots: OpsErrorHotspot[];
  recent_errors: OpsErrorLogItem[];
  recent_job_runs: OpsJobRunItem[];
  latest_by_job: OpsJobRunItem[];
  verified_gaps_count: number;
  daemon: {
    running: boolean;
    launchd: OpsDaemonLaunchdInfo;
    web: { pid: number; url: string; api_docs_url: string; started_at?: string } | null;
  };
  schedules: OpsScheduleItem[];
  backup: BackupStatusResponse;
  sync_corpus?: OpsSyncCorpusSummary;
  active_tasks: Record<string, boolean>;
}

export interface OpsGapItem {
  symbol: string;
  name?: string;
  market: Market;
  period: Period;
  session: TradeSessionFilter;
  trade_date: string;
  kind: "intraday_gap" | "missing_day" | string;
  start_ts: string;
  end_ts: string;
  missing_minutes: number;
  start_local: string;
  end_local: string;
  gap_key: string;
}

export interface OpsGapsResponse {
  scanned_symbols: number;
  cached_symbols: number;
  affected_symbols_count: number;
  affected_symbols: string[];
  total_gaps: number;
  total_missing_minutes: number;
  intraday_gap_count: number;
  missing_day_count: number;
  lookback_days: number;
  gaps: OpsGapItem[];
}

export interface OpsBackgroundTaskResponse {
  started?: boolean;
  already_running?: boolean;
  message?: string;
  ok?: boolean;
  summary?: string;
}

export interface OpsAlertTestResponse {
  ok: boolean;
  outcomes: Record<string, boolean>;
}

export interface OpsScheduleUpdateResponse {
  ok: boolean;
  enabled: boolean;
  schedules: OpsScheduleItem[];
  installed_count?: number;
  removed?: string[];
}

export interface Jin10ToolQuotaItem {
  tool: string;
  used: number;
  budget: number;
  official_limit: number;
  remaining: number;
  last_called_at: string | null;
}

export interface Jin10StatusResponse {
  enabled: boolean;
  configured: boolean;
  ready: boolean;
  server_url: string;
  protocol_version: string;
  token_hint: string;
  day_cst: string;
  daily_budget_per_tool: number;
  official_limit_per_tool: number;
  total_calls_today: number;
  tools_quota: Jin10ToolQuotaItem[];
}

export interface Jin10TestResponse {
  ok: boolean;
  server_url: string;
  protocol_version: string;
  server_info: Record<string, unknown>;
  tools_count: number;
  tool_names: string[];
  quote_codes_count: number;
  latency_ms: number;
  checked_at: string;
}

export interface Jin10CodeItem {
  code: string;
  name: string;
  group: "commodities" | "fx" | "indices" | "bank_metals" | string;
}

export interface Jin10CodesResponse {
  total: number;
  groups: { id: string; label: string; count: number }[];
  codes: Jin10CodeItem[];
}

export interface Jin10QuoteItem {
  code: string;
  name: string;
  time: string;
  open: number | null;
  high: number | null;
  low: number | null;
  close: number | null;
  volume: number;
  ups_price: number | null;
  ups_percent: number | null;
}

export interface Jin10QuotesBatchResponse {
  fetched_at: string;
  count: number;
  items: Jin10QuoteItem[];
}

export interface Jin10KlineBar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface Jin10KlineResponse {
  code: string;
  name: string;
  period: string;
  klines: Jin10KlineBar[];
}

export interface Jin10FlashItem {
  time: string;
  title?: string;
  content: string;
  url: string;
}

export interface Jin10FlashResponse {
  mode: "list" | "search";
  keyword?: string;
  items: Jin10FlashItem[];
  next_cursor: string;
  has_more: boolean;
}

export interface Jin10NewsItem {
  id: string;
  title: string;
  introduction: string;
  time: string;
  url: string;
}

export interface Jin10NewsResponse {
  mode: "list" | "search";
  keyword?: string;
  items: Jin10NewsItem[];
  next_cursor: string;
  has_more: boolean;
}

export interface Jin10NewsDetailResponse {
  id: string;
  title: string;
  introduction: string;
  time: string;
  url: string;
  content: string;
}

export interface Jin10CalendarItem {
  pub_time: string;
  star: number;
  title: string;
  previous: string | null;
  consensus: string | null;
  actual: string | null;
  revised: string | null;
  affect_txt: string;
  is_upcoming?: boolean;
}

export interface Jin10CalendarResponse {
  fetched_at: string;
  today_cst: string;
  total_week_count: number;
  filtered_count: number;
  high_impact_count: number;
  upcoming_high_impact_count: number;
  dates: string[];
  items: Jin10CalendarItem[];
}

export interface PaperCurrencySummary {
  currency: string;
  open_positions: number;
  market_value: number;
  cost_value: number;
  unrealized_pnl: number;
  unrealized_pnl_pct: number;
  realized_pnl: number;
  total_fees: number;
}

export interface PaperStrategyScorecard {
  name: string;
  strategy_type: string;
  display_name: string;
  period: Period;
  enabled: boolean;
  configured: boolean;
  symbols: string[];
  params?: Record<string, number>;
  status: "holding" | "flat" | "disabled";
  open_positions_count: number;
  open_symbols: string[];
  trades_count: number;
  wins: number;
  losses: number;
  win_rate_pct: number | null;
  market_value_by_ccy: Record<string, number>;
  unrealized_pnl_by_ccy: Record<string, number>;
  realized_pnl_by_ccy: Record<string, number>;
  fees_by_ccy: Record<string, number>;
  last_trade_at: string | null;
  last_signal_at: string | null;
  last_signal_side: string | null;
  last_signal_symbol: string | null;
  last_signal_price: number | null;
}

export interface PaperPositionItem {
  strategy: string;
  symbol: string;
  symbol_name: string;
  market: Market;
  currency: string;
  quantity: number;
  avg_cost: number;
  last_price: number;
  last_price_ts: string | null;
  cost_value: number;
  market_value: number;
  unrealized_pnl: number;
  unrealized_pnl_pct: number;
  realized_pnl: number;
  total_fees: number;
  wins: number;
  losses: number;
  win_rate_pct: number | null;
  entry_ts: string | null;
  updated_at: string | null;
}

export interface PaperTradeItem {
  trade_id: string;
  strategy: string;
  symbol: string;
  symbol_name: string;
  market: Market;
  currency: string;
  side: "BUY" | "SELL";
  quantity: number;
  fill_price: number;
  notional: number;
  fees: number;
  realized_pnl: number | null;
  return_pct: number | null;
  broker_order_id: string | null;
  broker_status: string;
  reason: string;
  executed_at: string;
}

export interface PaperBrokerBalance {
  currency: string;
  total_cash: number;
  net_assets: number;
  buy_power: number;
}

export interface PaperBrokerPosition {
  symbol: string;
  symbol_name: string;
  market: Market;
  currency: string;
  quantity: number;
  available_quantity: number;
  cost_price: number;
  last_price: number;
  market_value: number;
  unrealized_pnl: number;
  unrealized_pnl_pct: number;
}

export interface PaperBrokerOrder {
  order_id: string;
  symbol: string;
  symbol_name: string;
  side: string;
  quantity: number;
  executed_quantity: number;
  price: number;
  executed_price: number;
  status: string;
  submitted_at: string;
}

export interface PaperBrokerSnapshot {
  status: "ok" | "skipped" | "not_paper_mode" | "blocked" | "error";
  message: string;
  channel: string | null;
  balances: PaperBrokerBalance[];
  positions: PaperBrokerPosition[];
  today_orders: PaperBrokerOrder[];
}

export interface PaperSummaryResponse {
  server_time: string;
  execution_mode: string;
  auth_mode: string;
  runtime: RuntimeStatus;
  totals: {
    open_positions_count: number;
    active_strategies_count: number;
    holding_strategies_count: number;
    trades_count: number;
    wins: number;
    losses: number;
    win_rate_pct: number | null;
    by_currency: PaperCurrencySummary[];
  };
  strategies: PaperStrategyScorecard[];
  positions: PaperPositionItem[];
  trades: PaperTradeItem[];
  symbol_names: Record<string, string>;
  broker: PaperBrokerSnapshot;
}
