import { DISPLAY_TIMEZONE, formatInTimeZone } from "./date";
import type {
  AdjustMode,
  AiAnalysisResponse,
  AiHistoryResponse,
  AiStatus,
  AuthStatus,
  BacktestBatchResponse,
  BacktestCompareStrategiesResponse,
  BacktestRunResponse,
  BackupRunResponse,
  BackupScheduleResponse,
  BackupStatusResponse,
  BarsResponse,
  CacheResponse,
  CatalogSyncResponse,
  ConfiguredStrategy,
  Csi300EtfRatioResponse,
  DoctorReport,
  FeishuBotChatItem,
  FeishuTargetItem,
  GlobalKlinePeriod,
  GlobalMarketKlineResponse,
  GlobalMarketMacroResponse,
  GlobalMarketQuotesResponse,
  GlobalMarketSnapshotResponse,
  GlobalMarketTimelineResponse,
  GridSearchResponse,
  Jin10CalendarResponse,
  Jin10CodesResponse,
  Jin10FlashResponse,
  Jin10KlineResponse,
  Jin10NewsDetailResponse,
  Jin10NewsResponse,
  Jin10QuoteItem,
  Jin10QuotesBatchResponse,
  Jin10StatusResponse,
  Jin10TestResponse,
  MacroHistoryResponse,
  MacroSignalRunResponse,
  MacroSignalStatus,
  MonitorSnapshot,
  MonitorSyncStatus,
  NotificationChannelItem,
  NotifyTestResponse,
  OverviewResponse,
  PaperSummaryResponse,
  OpsAlertTestResponse,
  OpsBackgroundTaskResponse,
  OpsErrorLogItem,
  OpsGapsResponse,
  OpsReportResponse,
  OpsScheduleUpdateResponse,
  Period,
  PortfolioBacktestResponse,
  QuotaResponse,
  RuntimeStatus,
  StrategiesResponse,
  SymbolCatalogStats,
  SymbolIntelResponse,
  SymbolSearchResponse,
  SyncResponse,
  TradeSessionFilter,
  WatchlistBatchAddResponse,
  WatchlistBatchRemoveResponse,
  WatchlistMutationResponse,
  WeixinStatus,
} from "../types/api";

export class ApiError extends Error {
  status: number;
  code?: string;
  action?: string;
  details?: Record<string, unknown>;

  constructor(
    message: string,
    status: number,
    code?: string,
    action?: string,
    details?: Record<string, unknown>
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.action = action;
    this.details = details;
  }
}

let authRequiredListener: ((err: ApiError) => void) | null = null;

export function setAuthRequiredHandler(fn: ((err: ApiError) => void) | null): void {
  authRequiredListener = fn;
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    ...init,
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    let code: string | undefined;
    let action: string | undefined;
    let details: Record<string, unknown> | undefined;
    try {
      const data = (await res.json()) as {
        detail?: string;
        message?: string;
        code?: string;
        action?: string;
        details?: Record<string, unknown>;
      };
      if (data?.message) detail = data.message;
      else if (data?.detail) detail = data.detail;
      code = data?.code;
      action = data?.action;
      details = data?.details;
    } catch {
      // ignore non-json error body
    }
    const err = new ApiError(detail, res.status, code, action, details);
    if (code === "AUTH_REQUIRED" && authRequiredListener) {
      authRequiredListener(err);
    }
    throw err;
  }
  return (await res.json()) as T;
}

export const api = {
  getOverview: () => requestJson<OverviewResponse>("/api/overview"),
  getCache: () => requestJson<CacheResponse>("/api/cache"),
  getCatalogStatus: () => requestJson<SymbolCatalogStats>("/api/catalog/status"),
  syncCatalog: (markets?: string[]) =>
    requestJson<CatalogSyncResponse>("/api/catalog/sync", {
      method: "POST",
      body: JSON.stringify({ markets: markets ?? ["CN", "HK", "US"] }),
    }),
  searchSymbols: (params: {
    q: string;
    market?: string;
    limit?: number;
    offset?: number;
    allowOnline?: boolean;
  }) => {
    const q = new URLSearchParams({
      q: params.q,
      limit: String(params.limit ?? 50),
      offset: String(params.offset ?? 0),
      allow_online: String(params.allowOnline ?? true),
    });
    if (params.market) q.set("market", params.market);
    return requestJson<SymbolSearchResponse>(`/api/symbols/search?${q.toString()}`);
  },
  getQuota: () => requestJson<QuotaResponse>("/api/quota"),
  seedQuota: (symbols: string[]) =>
    requestJson<{ added: number; month: string; used: number; budget: number }>("/api/quota/seed", {
      method: "POST",
      body: JSON.stringify({ symbols }),
    }),
  getStrategies: () => requestJson<StrategiesResponse>("/api/strategies"),
  getAuthStatus: () => requestJson<AuthStatus>("/api/auth/status"),
  startOAuth: (body: { region?: string; client_name?: string; force_reauth?: boolean } = {}) =>
    requestJson<AuthStatus>("/api/auth/oauth/start", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  cancelOAuth: () =>
    requestJson<AuthStatus>("/api/auth/oauth/cancel", {
      method: "POST",
    }),
  configureToken: (body: {
    app_key: string;
    app_secret: string;
    access_token: string;
    region?: string;
    enable_overnight?: boolean;
  }) =>
    requestJson<AuthStatus>("/api/auth/token", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateConnectionPrefs: (body: { region?: string; enable_overnight?: boolean }) =>
    requestJson<AuthStatus>("/api/auth/prefs", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateTushareConfig: (enabled: boolean) =>
    requestJson<{
      tushare: { configured: boolean; enabled: boolean; token_configured: boolean };
      auth: AuthStatus;
    }>("/api/sync/tushare-config", {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),
  runDoctor: () =>
    requestJson<DoctorReport>("/api/auth/doctor", {
      method: "POST",
    }),
  getMonitorSnapshot: () => requestJson<MonitorSnapshot>("/api/monitor/snapshot"),
  startMonitor: (startFeishuWs = true) =>
    requestJson<RuntimeStatus>("/api/monitor/start", {
      method: "POST",
      body: JSON.stringify({ start_feishu_ws: startFeishuWs }),
    }),
  stopMonitor: () =>
    requestJson<RuntimeStatus>("/api/monitor/stop", {
      method: "POST",
    }),
  startFeishuBot: () =>
    requestJson<RuntimeStatus>("/api/monitor/bot/start", {
      method: "POST",
    }),
  stopFeishuBot: () =>
    requestJson<RuntimeStatus>("/api/monitor/bot/stop", {
      method: "POST",
    }),
  sendTestNotification: (symbol = "600519.SH", channels?: string[], feishuTarget?: string) =>
    requestJson<NotifyTestResponse>("/api/monitor/notify-test", {
      method: "POST",
      body: JSON.stringify({
        symbol,
        channels,
        feishu_target: feishuTarget,
      }),
    }),
  getChannels: () => requestJson<{ channels: NotificationChannelItem[] }>("/api/channels"),
  toggleChannel: (channelKey: string, enabled: boolean) =>
    requestJson<{ channels: NotificationChannelItem[] }>(
      `/api/channels/${encodeURIComponent(channelKey)}/toggle`,
      {
        method: "POST",
        body: JSON.stringify({ enabled }),
      }
    ),
  updateFeishuChannelConfig: (body: {
    app_id?: string;
    app_secret?: string;
    receive_id?: string;
    domain?: string;
  }) =>
    requestJson<{ channels: NotificationChannelItem[]; targets?: FeishuTargetItem[] }>(
      "/api/channels/feishu/config",
      {
        method: "POST",
        body: JSON.stringify(body),
      }
    ),
  listFeishuTargets: () =>
    requestJson<{ targets: FeishuTargetItem[] }>("/api/channels/feishu/targets"),
  upsertFeishuTarget: (body: {
    receive_id: string;
    name?: string;
    receive_id_type?: string;
    enabled?: boolean;
    strategies?: string[];
    receive_all?: boolean;
    receive_ops_alerts?: boolean;
  }) =>
    requestJson<{ targets: FeishuTargetItem[]; channels: NotificationChannelItem[] }>(
      "/api/channels/feishu/targets",
      {
        method: "POST",
        body: JSON.stringify(body),
      }
    ),
  deleteFeishuTarget: (receiveId: string) =>
    requestJson<{
      deleted: boolean;
      receive_id: string;
      targets: FeishuTargetItem[];
      channels: NotificationChannelItem[];
    }>(`/api/channels/feishu/targets/${encodeURIComponent(receiveId)}`, {
      method: "DELETE",
    }),
  discoverFeishuChats: () =>
    requestJson<{ chats: FeishuBotChatItem[] }>("/api/channels/feishu/chats"),
  listMonitorStrategies: () =>
    requestJson<{ strategies: ConfiguredStrategy[] }>("/api/monitor/strategies"),
  upsertMonitorStrategy: (body: {
    name: string;
    type: string;
    enabled: boolean;
    period: string;
    symbols: string[];
    params: Record<string, number>;
    channels: string[];
    buy_only: boolean;
    feishu_targets?: string[];
  }) =>
    requestJson<{
      strategy: ConfiguredStrategy;
      strategies: ConfiguredStrategy[];
      feishu_targets?: FeishuTargetItem[];
      runtime?: RuntimeStatus;
      monitor_sync?: MonitorSyncStatus;
    }>("/api/monitor/strategies", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  deleteMonitorStrategy: (name: string) =>
    requestJson<{
      deleted: boolean;
      name: string;
      strategies: ConfiguredStrategy[];
      runtime?: RuntimeStatus;
      monitor_sync?: MonitorSyncStatus;
    }>(`/api/monitor/strategies/${encodeURIComponent(name)}`, {
      method: "DELETE",
    }),
  getWeixinStatus: () => requestJson<WeixinStatus>("/api/weixin/status"),
  startWeixinLogin: (force = false) =>
    requestJson<WeixinStatus>("/api/weixin/login/start", {
      method: "POST",
      body: JSON.stringify({ force }),
    }),
  submitWeixinVerifyCode: (code: string) =>
    requestJson<WeixinStatus>("/api/weixin/login/verify", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),
  cancelWeixinLogin: () =>
    requestJson<WeixinStatus>("/api/weixin/login/cancel", {
      method: "POST",
    }),
  logoutWeixin: () =>
    requestJson<WeixinStatus>("/api/weixin/logout", {
      method: "POST",
    }),
  getMacroSignalStatus: () => requestJson<MacroSignalStatus>("/api/ops/macro-signal"),
  runMacroSignalScan: (body: {
    symbols?: string[];
    sync_data?: boolean;
    refresh_macro?: boolean;
    notify?: boolean;
    force_notify?: boolean;
  } = {}) =>
    requestJson<MacroSignalRunResponse>("/api/ops/macro-signal/run", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateMacroSignalConfig: (body: { symbols?: string[]; buy_only?: boolean }) =>
    requestJson<MacroSignalStatus>("/api/ops/macro-signal/config", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateMacroSignalSchedule: (body: { enabled: boolean; hour?: number; minute?: number }) =>
    requestJson<{ schedule: MacroSignalStatus["schedule"]; status: MacroSignalStatus }>(
      "/api/ops/macro-signal/schedule",
      {
        method: "POST",
        body: JSON.stringify(body),
      }
    ),
  addWatchlistSymbol: (body: { symbol: string; name?: string; session?: TradeSessionFilter | null }) =>
    requestJson<WatchlistMutationResponse>("/api/watchlist", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  batchAddWatchlist: (body: {
    items: { symbol: string; name?: string }[];
    session?: TradeSessionFilter | null;
  }) =>
    requestJson<WatchlistBatchAddResponse>("/api/watchlist/batch", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  batchRemoveWatchlist: (symbols: string[]) =>
    requestJson<WatchlistBatchRemoveResponse>("/api/watchlist/batch-remove", {
      method: "POST",
      body: JSON.stringify({ symbols }),
    }),
  removeWatchlistSymbol: (symbol: string) =>
    requestJson<WatchlistMutationResponse>(`/api/watchlist/${encodeURIComponent(symbol)}`, {
      method: "DELETE",
    }),
  getBars: (params: {
    symbol: string;
    period: Period;
    session?: TradeSessionFilter;
    adjust?: AdjustMode;
    start?: string;
    end?: string;
    days?: number;
    limit?: number;
    indicators?: string[];
    autoSync?: boolean;
    refreshLatest?: boolean;
  }) => {
    const q = new URLSearchParams({
      symbol: params.symbol,
      period: params.period,
      session: params.session ?? "intraday",
      adjust: params.adjust ?? "forward",
      limit: String(params.limit ?? 8000),
    });
    if (params.start) q.set("start", params.start);
    if (params.end) q.set("end", params.end);
    if (params.days) q.set("days", String(params.days));
    if (params.indicators && params.indicators.length > 0) {
      q.set("indicators", params.indicators.join(","));
    }
    if (params.autoSync) q.set("auto_sync", "true");
    if (params.refreshLatest) q.set("refresh_latest", "true");
    return requestJson<BarsResponse>(`/api/bars?${q.toString()}`);
  },
  runBacktest: (body: {
    symbol: string;
    period: Period;
    strategy_type: string;
    params: Record<string, number>;
    start?: string | null;
    end?: string | null;
    days?: number | null;
    capital: number;
    position_pct?: number;
    slippage_bps: number;
    cash_yield_annual?: number;
    adjust: AdjustMode;
    session: TradeSessionFilter;
    auto_sync?: boolean;
    refresh_latest?: boolean;
    ai_model?: string | null;
    ai_thinking_level?: string | null;
  }) =>
    requestJson<BacktestRunResponse>("/api/backtest/run", {
      method: "POST",
      body: JSON.stringify({ ...body, include_bars: true, include_indicators: true }),
    }),
  runPortfolioBacktest: (body: {
    allocations: { symbol: string; weight: number }[];
    period: Period;
    strategy_type: string;
    params: Record<string, number>;
    rebalance_days: number;
    rebalance_drift_threshold?: number;
    cash_yield_annual: number;
    start?: string | null;
    end?: string | null;
    days?: number | null;
    capital: number;
    position_pct?: number;
    slippage_bps: number;
    adjust: AdjustMode;
    session: TradeSessionFilter;
    auto_sync?: boolean;
  }) =>
    requestJson<PortfolioBacktestResponse>("/api/backtest/portfolio", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  runBacktestBatch: (body: {
    symbols: string[];
    period: Period;
    strategy_type: string;
    params: Record<string, number>;
    metric?: string;
    start?: string | null;
    end?: string | null;
    days?: number | null;
    capital: number;
    position_pct?: number;
    slippage_bps: number;
    cash_yield_annual?: number;
    adjust: AdjustMode;
    session: TradeSessionFilter;
    auto_sync?: boolean;
  }) =>
    requestJson<BacktestBatchResponse>("/api/backtest/batch", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  compareStrategies: (body: {
    symbol: string;
    period: Period;
    strategy_types?: string[] | null;
    params_by_strategy?: Record<string, Record<string, number>>;
    metric?: string;
    start?: string | null;
    end?: string | null;
    days?: number | null;
    capital: number;
    position_pct?: number;
    slippage_bps: number;
    cash_yield_annual?: number;
    adjust: AdjustMode;
    session: TradeSessionFilter;
    auto_sync?: boolean;
    ai_model?: string | null;
    ai_thinking_level?: string | null;
  }) =>
    requestJson<BacktestCompareStrategiesResponse>("/api/backtest/compare-strategies", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  runGridSearch: (body: {
    symbol: string;
    period: Period;
    strategy_type: string;
    base_params: Record<string, number>;
    x_param: string;
    x_values: number[];
    y_param?: string | null;
    y_values?: number[] | null;
    metric: string;
    start?: string | null;
    end?: string | null;
    days?: number | null;
    capital: number;
    position_pct?: number;
    slippage_bps: number;
    cash_yield_annual?: number;
    adjust: AdjustMode;
    session: TradeSessionFilter;
    auto_sync?: boolean;
  }) =>
    requestJson<GridSearchResponse>("/api/backtest/grid", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  syncData: (body: {
    symbols?: string[] | null;
    period: Period;
    days?: number;
    start?: string | null;
    end?: string | null;
    session?: TradeSessionFilter;
    force_refresh?: boolean;
  }) =>
    requestJson<SyncResponse>("/api/sync", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getNews: (params: {
    symbol: string;
    limit?: number;
    include_topics?: boolean;
    include_temps?: boolean;
    force_refresh?: boolean;
  }) => {
    const q = new URLSearchParams({
      symbol: params.symbol,
      limit: String(params.limit ?? 30),
      include_topics: String(params.include_topics ?? true),
      include_temps: String(params.include_temps ?? true),
      force_refresh: String(params.force_refresh ?? false),
    });
    return requestJson<SymbolIntelResponse>(`/api/news?${q.toString()}`);
  },
  getAiStatus: () => requestJson<AiStatus>("/api/ai/status"),
  updateAiConfig: (body: { provider?: string; model?: string; thinking_level?: string }) =>
    requestJson<AiStatus>("/api/ai/config", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  analyzeWithAi: (body: {
    symbol: string;
    period?: Period;
    days?: number;
    session?: TradeSessionFilter;
    adjust?: AdjustMode;
    auto_sync?: boolean;
    run_backtest?: boolean;
    model?: string | null;
    thinking_level?: string | null;
    force_refresh_news?: boolean;
  }) =>
    requestJson<AiAnalysisResponse>("/api/ai/analyze", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getGlobalMarkets: (params?: { asOf?: string | null; forceRefresh?: boolean }) => {
    const q = new URLSearchParams();
    if (params?.asOf) q.set("as_of", params.asOf);
    if (params?.forceRefresh) q.set("force_refresh", "true");
    const qs = q.toString();
    return requestJson<GlobalMarketSnapshotResponse>(
      qs ? `/api/markets/global?${qs}` : "/api/markets/global"
    );
  },
  getGlobalMarketQuotes: (params?: { forceRefresh?: boolean }) => {
    const q = new URLSearchParams();
    if (params?.forceRefresh) q.set("force_refresh", "true");
    const qs = q.toString();
    return requestJson<GlobalMarketQuotesResponse>(
      qs ? `/api/markets/global/quotes?${qs}` : "/api/markets/global/quotes"
    );
  },
  getGlobalMarketTimeline: (params?: { asOf?: string | null; forceRefresh?: boolean }) => {
    const q = new URLSearchParams();
    if (params?.asOf) q.set("as_of", params.asOf);
    if (params?.forceRefresh) q.set("force_refresh", "true");
    const qs = q.toString();
    return requestJson<GlobalMarketTimelineResponse>(
      qs ? `/api/markets/global/timeline?${qs}` : "/api/markets/global/timeline"
    );
  },
  getGlobalMarketMacro: (params?: { asOf?: string | null; forceRefresh?: boolean }) => {
    const q = new URLSearchParams();
    if (params?.asOf) q.set("as_of", params.asOf);
    if (params?.forceRefresh) q.set("force_refresh", "true");
    const qs = q.toString();
    return requestJson<GlobalMarketMacroResponse>(
      qs ? `/api/markets/global/macro?${qs}` : "/api/markets/global/macro"
    );
  },
  getGlobalMarketKline: (params: {
    assetId: string;
    period: GlobalKlinePeriod;
    asOf?: string | null;
    intradayOnly?: boolean;
    indicators?: string[];
    forceRefresh?: boolean;
  }) => {
    const q = new URLSearchParams({
      asset_id: params.assetId,
      period: params.period,
    });
    if (params.asOf) q.set("as_of", params.asOf);
    if (params.intradayOnly) q.set("intraday_only", "true");
    if (params.indicators && params.indicators.length > 0) {
      q.set("indicators", params.indicators.join(","));
    }
    if (params.forceRefresh) q.set("force_refresh", "true");
    return requestJson<GlobalMarketKlineResponse>(`/api/markets/global/kline?${q.toString()}`);
  },
  getGlobalMarketFavorites: () =>
    requestJson<{ scope: string; items: string[] }>("/api/markets/global/favorites"),
  getGlobalMacroHistory: (params: {
    indicatorId: string;
    asOf?: string | null;
    days?: number;
    forceRefresh?: boolean;
  }) => {
    const q = new URLSearchParams({ indicator_id: params.indicatorId });
    if (params.asOf) q.set("as_of", params.asOf);
    if (params.days) q.set("days", String(params.days));
    if (params.forceRefresh) q.set("force_refresh", "true");
    return requestJson<MacroHistoryResponse>(`/api/markets/global/macro-history?${q.toString()}`);
  },
  saveGlobalMarketFavorites: (items: string[]) =>
    requestJson<{ scope: string; items: string[] }>("/api/markets/global/favorites", {
      method: "PUT",
      body: JSON.stringify({ items }),
    }),
  getAiHistory: (params?: { symbol?: string; period?: string; limit?: number }) => {
    const q = new URLSearchParams();
    if (params?.symbol) q.set("symbol", params.symbol);
    if (params?.period) q.set("period", params.period);
    if (params?.limit) q.set("limit", String(params.limit));
    const qs = q.toString();
    return requestJson<AiHistoryResponse>(`/api/ai/history${qs ? `?${qs}` : ""}`);
  },
  getCsi300EtfRatio: (params?: { start?: string; end?: string; refresh?: boolean }) => {
    const q = new URLSearchParams();
    if (params?.start) q.set("start", params.start);
    if (params?.end) q.set("end", params.end);
    if (params?.refresh) q.set("refresh", "true");
    const qs = q.toString();
    return requestJson<Csi300EtfRatioResponse>(`/api/macro/csi300-etf-ratio${qs ? `?${qs}` : ""}`);
  },
  getBackupStatus: (includeRemote = false) =>
    requestJson<BackupStatusResponse>(`/api/backup/status?include_remote=${includeRemote ? "true" : "false"}`),
  runBackup: (body?: { remote?: string | null; data_only?: boolean; mirror?: boolean; dry_run?: boolean; background?: boolean }) =>
    requestJson<BackupRunResponse>("/api/backup/run", {
      method: "POST",
      body: JSON.stringify({ background: true, ...body }),
    }),
  updateBackupSchedule: (body: { enabled: boolean; interval_hours: number; remote?: string | null; data_only?: boolean }) =>
    requestJson<BackupScheduleResponse>("/api/backup/schedule", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getOpsReport: (hours = 24) =>
    requestJson<OpsReportResponse>(`/api/ops/report?hours=${hours}`),
  getOpsErrors: (params?: { source?: string; limit?: number }) => {
    const q = new URLSearchParams();
    if (params?.source) q.set("source", params.source);
    if (params?.limit) q.set("limit", String(params.limit));
    const qs = q.toString();
    return requestJson<{ summary: OpsReportResponse["summary"]; items: OpsErrorLogItem[] }>(
      `/api/ops/errors${qs ? `?${qs}` : ""}`
    );
  },
  getOpsGaps: (params?: { lookbackDays?: number; market?: string; includeVerified?: boolean }) => {
    const q = new URLSearchParams();
    q.set("lookback_days", String(params?.lookbackDays ?? 14));
    if (params?.market && params.market !== "ALL") q.set("market", params.market);
    if (params?.includeVerified) q.set("include_verified", "true");
    return requestJson<OpsGapsResponse>(`/api/ops/gaps?${q.toString()}`);
  },
  repairOpsGaps: (body?: { lookback_days?: number; market?: string | null; max_retries?: number; background?: boolean }) =>
    requestJson<OpsBackgroundTaskResponse>("/api/ops/repair-gaps", {
      method: "POST",
      body: JSON.stringify({ background: true, ...body }),
    }),
  runOpsDailySync: (body?: { markets?: string[] | null; max_retries?: number; background?: boolean }) =>
    requestJson<OpsBackgroundTaskResponse>("/api/ops/sync-daily", {
      method: "POST",
      body: JSON.stringify({ background: true, ...body }),
    }),
  sendOpsAlertTest: () =>
    requestJson<OpsAlertTestResponse>("/api/ops/alert-test", { method: "POST" }),
  updateOpsSchedule: (body: {
    enabled: boolean;
    apac?: string;
    us?: string;
    gap_check?: string;
    max_retries?: number;
  }) =>
    requestJson<OpsScheduleUpdateResponse>("/api/ops/schedule", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getJin10Status: () => requestJson<Jin10StatusResponse>("/api/jin10/status"),
  updateJin10Config: (body: {
    enabled?: boolean;
    token?: string;
    server_url?: string;
    daily_budget?: number;
  }) =>
    requestJson<Jin10StatusResponse>("/api/jin10/config", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  testJin10Connection: () =>
    requestJson<Jin10TestResponse>("/api/jin10/test", { method: "POST" }),
  getJin10Codes: (forceRefresh = false) =>
    requestJson<Jin10CodesResponse>(`/api/jin10/codes?force_refresh=${forceRefresh ? "true" : "false"}`),
  getJin10Quote: (code: string, forceRefresh = false) =>
    requestJson<Jin10QuoteItem>(
      `/api/jin10/quote?code=${encodeURIComponent(code)}&force_refresh=${forceRefresh ? "true" : "false"}`
    ),
  getJin10Quotes: (codes?: string[], forceRefresh = false) => {
    const q = new URLSearchParams();
    if (codes && codes.length > 0) q.set("codes", codes.join(","));
    if (forceRefresh) q.set("force_refresh", "true");
    const qs = q.toString();
    return requestJson<Jin10QuotesBatchResponse>(`/api/jin10/quotes${qs ? `?${qs}` : ""}`);
  },
  getJin10Kline: (params: { code: string; time?: number; count?: number; forceRefresh?: boolean }) => {
    const q = new URLSearchParams({
      code: params.code,
      count: String(params.count ?? 100),
    });
    if (params.time !== undefined) q.set("time", String(params.time));
    if (params.forceRefresh) q.set("force_refresh", "true");
    return requestJson<Jin10KlineResponse>(`/api/jin10/kline?${q.toString()}`);
  },
  getJin10Flash: (params?: { cursor?: string; keyword?: string; forceRefresh?: boolean }) => {
    const q = new URLSearchParams();
    if (params?.cursor) q.set("cursor", params.cursor);
    if (params?.keyword) q.set("keyword", params.keyword);
    if (params?.forceRefresh) q.set("force_refresh", "true");
    const qs = q.toString();
    return requestJson<Jin10FlashResponse>(`/api/jin10/flash${qs ? `?${qs}` : ""}`);
  },
  getJin10News: (params?: { cursor?: string; keyword?: string; forceRefresh?: boolean }) => {
    const q = new URLSearchParams();
    if (params?.cursor) q.set("cursor", params.cursor);
    if (params?.keyword) q.set("keyword", params.keyword);
    if (params?.forceRefresh) q.set("force_refresh", "true");
    const qs = q.toString();
    return requestJson<Jin10NewsResponse>(`/api/jin10/news${qs ? `?${qs}` : ""}`);
  },
  getJin10NewsDetail: (id: string, forceRefresh = false) =>
    requestJson<Jin10NewsDetailResponse>(
      `/api/jin10/news/${encodeURIComponent(id)}?force_refresh=${forceRefresh ? "true" : "false"}`
    ),
  getJin10Calendar: (params?: {
    minStar?: number;
    date?: string;
    keyword?: string;
    upcomingOnly?: boolean;
    forceRefresh?: boolean;
  }) => {
    const q = new URLSearchParams();
    if (params?.minStar) q.set("min_star", String(params.minStar));
    if (params?.date) q.set("date", params.date);
    if (params?.keyword) q.set("keyword", params.keyword);
    if (params?.upcomingOnly) q.set("upcoming_only", "true");
    if (params?.forceRefresh) q.set("force_refresh", "true");
    const qs = q.toString();
    return requestJson<Jin10CalendarResponse>(`/api/jin10/calendar${qs ? `?${qs}` : ""}`);
  },
  getPaperSummary: (params?: { tradeLimit?: number; includeBroker?: boolean }) => {
    const q = new URLSearchParams();
    if (params?.tradeLimit) q.set("trade_limit", String(params.tradeLimit));
    if (params?.includeBroker) q.set("include_broker", "true");
    const qs = q.toString();
    return requestJson<PaperSummaryResponse>(`/api/paper/summary${qs ? `?${qs}` : ""}`);
  },
};

export function formatIsoShort(iso: string | null | undefined, _tz?: string): string {
  return formatInTimeZone(iso, DISPLAY_TIMEZONE, "YYYY/MM/DD HH:mm");
}

export function formatSignedPct(v: number, digits = 2): string {
  return `${v >= 0 ? "+" : ""}${v.toFixed(digits)}%`;
}

export function formatMoney(v: number, digits = 2): string {
  return v.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function marketBadgeStyle(market: string): string {
  if (market === "HK") return "bg-cyan-500/15 text-cyan-300 border-cyan-500/30";
  if (market === "US") return "bg-indigo-500/15 text-indigo-300 border-indigo-500/30";
  if (market === "CN") return "bg-amber-500/15 text-amber-300 border-amber-500/30";
  return "bg-slate-500/15 text-slate-300 border-slate-500/30";
}

export function safeExternalUrl(url: string | null | undefined): string | null {
  const trimmed = (url ?? "").trim();
  if (!trimmed) return null;
  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  return null;
}

export function cleanLongbridgeText(text: string | null | undefined): string {
  if (!text) return "";
  // Longbridge community posts embed ticker tags like `[st]ST/US/AAPL#苹果.US[/st]`
  return text.replace(/\[st\][^#\]]*#([^\]]+)\[\/st\]/g, "$1").trim();
}
