import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  ArrowUpRight,
  Building2,
  CheckCircle2,
  Clock,
  Filter,
  Layers,
  Lock,
  Radio,
  RefreshCw,
  ShieldAlert,
  TrendingDown,
  TrendingUp,
  Wallet,
  X,
} from "lucide-react";
import { Alert } from "../components/ui/Alert";
import { toast } from "../components/ui/Toast";
import {
  api,
  formatIsoShort,
  formatMoney,
  formatSignedPct,
  marketBadgeStyle,
} from "../lib/api";
import { getInitialTabParams, readEnumParam, useTabQuerySync } from "../lib/router";
import type {
  PaperBrokerSnapshot,
  PaperPositionItem,
  PaperStrategyScorecard,
  PaperSummaryResponse,
  Period,
  WorkbenchPreset,
} from "../types/api";

interface PaperTradingViewProps {
  active?: boolean;
  symbolNames?: Record<string, string>;
  onInspectBacktest: (preset: WorkbenchPreset) => void;
}

type DetailTab = "positions" | "trades" | "broker";
type MarketFilter = "ALL" | "US" | "HK" | "CN";
type SideFilter = "ALL" | "BUY" | "SELL";

const CCY_SYMBOLS: Record<string, string> = {
  USD: "$",
  HKD: "HK$",
  CNY: "¥",
};

function fmtCcy(ccy: string, val: number, signed = false): string {
  const sym = CCY_SYMBOLS[ccy.toUpperCase()] ?? `${ccy.toUpperCase()} `;
  const sign = signed ? (val > 0 ? "+" : val < 0 ? "-" : "") : val < 0 ? "-" : "";
  return `${sign}${sym}${formatMoney(Math.abs(val), 2)}`;
}

function pnlColorClass(val: number | null | undefined): string {
  if (val === null || val === undefined || Math.abs(val) < 1e-6) return "text-slate-400";
  return val > 0 ? "text-emerald-400" : "text-rose-400";
}

function brokerStatusBadge(status: string): string {
  const up = status.toUpperCase();
  if (up.includes("FILLED") || up === "SUBMITTED" || up === "NEW") {
    return "bg-emerald-500/15 text-emerald-300 border-emerald-500/30";
  }
  if (up === "SHADOW_ONLY") {
    return "bg-sky-500/15 text-sky-300 border-sky-500/30";
  }
  if (up.includes("REJECT") || up.includes("FAIL") || up.includes("CANCEL")) {
    return "bg-rose-500/15 text-rose-300 border-rose-500/30";
  }
  return "bg-slate-500/15 text-slate-300 border-slate-500/30";
}

function formatCcyMap(map: Record<string, number>, signed = false): string {
  const entries = Object.entries(map).filter(([, v]) => Math.abs(v) > 1e-6);
  if (entries.length === 0) return "—";
  return entries.map(([c, v]) => fmtCcy(c, v, signed)).join(" · ");
}

export function PaperTradingView({
  active = true,
  symbolNames = {},
  onInspectBacktest,
}: PaperTradingViewProps) {
  const initialQuery = useMemo(() => getInitialTabParams("paper"), []);
  const [detailTab, setDetailTab] = useState<DetailTab>(() =>
    readEnumParam(initialQuery, "tab", ["positions", "trades", "broker"] as const, "positions")
  );
  const [marketFilter, setMarketFilter] = useState<MarketFilter>(() =>
    readEnumParam(initialQuery, "market", ["ALL", "US", "HK", "CN"] as const, "ALL")
  );
  const [sideFilter, setSideFilter] = useState<SideFilter>(() =>
    readEnumParam(initialQuery, "side", ["ALL", "BUY", "SELL"] as const, "ALL")
  );
  const [selectedStrategy, setSelectedStrategy] = useState<string>(
    () => initialQuery.get("strategy") || ""
  );
  const [showClosedPositions, setShowClosedPositions] = useState<boolean>(false);
  const [autoRefresh, setAutoRefresh] = useState<boolean>(true);

  const [data, setData] = useState<PaperSummaryResponse | null>(null);
  const [brokerSnap, setBrokerSnap] = useState<PaperBrokerSnapshot | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [brokerLoading, setBrokerLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);

  useTabQuerySync(
    "paper",
    active,
    {
      tab: detailTab !== "positions" ? detailTab : undefined,
      market: marketFilter !== "ALL" ? marketFilter : undefined,
      side: sideFilter !== "ALL" ? sideFilter : undefined,
      strategy: selectedStrategy || undefined,
    },
    (params) => {
      setDetailTab(
        readEnumParam(params, "tab", ["positions", "trades", "broker"] as const, "positions")
      );
      setMarketFilter(
        readEnumParam(params, "market", ["ALL", "US", "HK", "CN"] as const, "ALL")
      );
      setSideFilter(readEnumParam(params, "side", ["ALL", "BUY", "SELL"] as const, "ALL"));
      setSelectedStrategy(params.get("strategy") || "");
    }
  );

  const fetchSummary = useCallback(
    async (opts?: { includeBroker?: boolean; silent?: boolean }) => {
      const includeBroker = Boolean(opts?.includeBroker);
      if (includeBroker) {
        setBrokerLoading(true);
      } else if (!opts?.silent) {
        setLoading(true);
      }
      setError(null);
      try {
        const res = await api.getPaperSummary({ tradeLimit: 200, includeBroker });
        setData(res);
        if (includeBroker) {
          setBrokerSnap(res.broker);
          if (res.broker.status === "ok") {
            toast.success(res.broker.message);
          } else if (res.broker.status === "error" || res.broker.status === "blocked") {
            toast.error(res.broker.message);
          } else {
            toast.info(res.broker.message);
          }
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        setError(msg);
      } finally {
        setLoading(false);
        setBrokerLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    if (!active) return;
    void fetchSummary({ includeBroker: false });
  }, [active, fetchSummary]);

  useEffect(() => {
    if (!active || !autoRefresh) return;
    const timer = window.setInterval(() => {
      void fetchSummary({ includeBroker: false, silent: true });
    }, 15_000);
    return () => window.clearInterval(timer);
  }, [active, autoRefresh, fetchSummary]);

  const mergedNames = useMemo(
    () => ({ ...symbolNames, ...(data?.symbol_names ?? {}) }),
    [symbolNames, data]
  );

  const strategyMetaByName = useMemo(() => {
    const map = new Map<string, PaperStrategyScorecard>();
    for (const s of data?.strategies ?? []) {
      map.set(s.name, s);
    }
    return map;
  }, [data]);

  const filteredPositions = useMemo(() => {
    const raw = data?.positions ?? [];
    return raw.filter((p) => {
      if (!showClosedPositions && p.quantity <= 0) return false;
      if (selectedStrategy && p.strategy !== selectedStrategy) return false;
      if (marketFilter !== "ALL" && p.market !== marketFilter) return false;
      return true;
    });
  }, [data, showClosedPositions, selectedStrategy, marketFilter]);

  const filteredTrades = useMemo(() => {
    const raw = data?.trades ?? [];
    return raw.filter((t) => {
      if (selectedStrategy && t.strategy !== selectedStrategy) return false;
      if (marketFilter !== "ALL" && t.market !== marketFilter) return false;
      if (sideFilter !== "ALL" && t.side !== sideFilter) return false;
      return true;
    });
  }, [data, selectedStrategy, marketFilter, sideFilter]);

  // Aggregate shadow quantity by symbol for side-by-side broker reconciliation
  const shadowQtyBySymbol = useMemo(() => {
    const out: Record<string, number> = {};
    for (const p of data?.positions ?? []) {
      if (p.quantity > 0) {
        out[p.symbol] = (out[p.symbol] ?? 0) + p.quantity;
      }
    }
    return out;
  }, [data]);

  const activeBroker = brokerSnap ?? data?.broker ?? null;
  const isPaperMode = (data?.execution_mode ?? "").toLowerCase() === "paper";
  const totals = data?.totals;

  const openBacktestFor = (symbol: string, strategyName?: string, periodHint?: Period) => {
    const meta = strategyName ? strategyMetaByName.get(strategyName) : undefined;
    const period: Period = periodHint ?? meta?.period ?? "day";
    onInspectBacktest({
      symbol,
      period,
      strategyType: meta?.strategy_type || undefined,
      params: meta?.params && Object.keys(meta.params).length > 0 ? meta.params : undefined,
    });
  };

  const handleDetailTabKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, idx: number) => {
    const order: DetailTab[] = ["positions", "trades", "broker"];
    let nextIdx = idx;
    if (e.key === "ArrowRight") nextIdx = (idx + 1) % order.length;
    else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + order.length) % order.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = order.length - 1;
    else return;
    e.preventDefault();
    setDetailTab(order[nextIdx]);
    tabRefs.current[nextIdx]?.focus();
  };

  return (
    <div className="space-y-5">
      {/* Top Status & Controls Bar */}
      <section className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 shadow-lg shadow-black/20">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium ${
                isPaperMode
                  ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                  : "border-amber-500/40 bg-amber-500/15 text-amber-300"
              }`}
            >
              <Wallet className="h-3.5 w-3.5" />
              {isPaperMode ? "PAPER 双写模拟盘运行中" : `当前模式: ${(data?.execution_mode ?? "signal_only").toUpperCase()}`}
            </span>
            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs ${
                data?.runtime.monitor_running
                  ? "border-sky-500/35 bg-sky-500/10 text-sky-300"
                  : "border-slate-700 bg-slate-800/70 text-slate-400"
              }`}
            >
              <Radio className="h-3 w-3" />
              QuoteHub {data?.runtime.monitor_running ? "实时流在线" : "未运行"}
            </span>
            <span className="inline-flex items-center gap-1 rounded-full border border-slate-700/80 bg-slate-900/70 px-2.5 py-1 text-[11px] text-slate-400">
              <Lock className="h-3 w-3 text-slate-500" />
              只读模拟账本 · Web 端禁止直连下单
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {data?.server_time && (
              <span className="inline-flex items-center gap-1 text-xs text-slate-500 font-mono-num">
                <Clock className="h-3.5 w-3.5" />
                {formatIsoShort(data.server_time)}
              </span>
            )}
            <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900/60 px-2.5 py-1.5 text-xs text-slate-300 hover:border-slate-700">
              <input
                type="checkbox"
                checked={autoRefresh}
                onChange={(e) => setAutoRefresh(e.target.checked)}
                className="h-3.5 w-3.5 rounded border-slate-600 bg-slate-900 text-sky-500 focus:ring-sky-500/40"
              />
              15s 自动盯市
            </label>
            <button
              type="button"
              onClick={() => void fetchSummary({ includeBroker: false })}
              disabled={loading}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700/80 bg-slate-900/80 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:border-sky-500/50 hover:text-sky-300 disabled:opacity-50"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              刷新账本
            </button>
            <button
              type="button"
              onClick={() => {
                setDetailTab("broker");
                void fetchSummary({ includeBroker: true });
              }}
              disabled={brokerLoading}
              className="inline-flex items-center gap-1.5 rounded-lg border border-sky-500/40 bg-sky-500/15 px-3 py-1.5 text-xs font-medium text-sky-200 transition hover:bg-sky-500/25 disabled:opacity-50"
            >
              <Building2 className={`h-3.5 w-3.5 ${brokerLoading ? "animate-pulse" : ""}`} />
              {brokerLoading ? "同步长桥模拟盘..." : "同步券商模拟盘对账"}
            </button>
          </div>
        </div>

        {error && (
          <div className="mt-3">
            <Alert tone="error" title="模拟盘数据加载失败">
              {error}
            </Alert>
          </div>
        )}
      </section>

      {/* KPI Cards */}
      <section className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>监控策略 / 持仓中</span>
            <Layers className="h-4 w-4 text-sky-400" />
          </div>
          <div className="mt-2 flex items-baseline gap-2 font-mono-num">
            <span className="text-2xl font-semibold text-slate-100">
              {totals?.holding_strategies_count ?? 0}
            </span>
            <span className="text-xs text-slate-400">
              / {totals?.active_strategies_count ?? 0} 启用
            </span>
          </div>
          <div className="mt-1 text-[11px] text-slate-500">
            在持模拟仓位 {totals?.open_positions_count ?? 0} 笔
          </div>
        </div>

        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>实时盯市浮盈亏</span>
            <TrendingUp className="h-4 w-4 text-emerald-400" />
          </div>
          <div className="mt-2 space-y-0.5 font-mono-num">
            {(totals?.by_currency ?? []).length === 0 ? (
              <div className="text-2xl font-semibold text-slate-400">—</div>
            ) : (
              (totals?.by_currency ?? []).map((b) => (
                <div key={b.currency} className="flex items-baseline justify-between gap-2">
                  <span className={`text-lg font-semibold ${pnlColorClass(b.unrealized_pnl)}`}>
                    {fmtCcy(b.currency, b.unrealized_pnl, true)}
                  </span>
                  <span className={`text-xs ${pnlColorClass(b.unrealized_pnl_pct)}`}>
                    {b.cost_value > 0 ? formatSignedPct(b.unrealized_pnl_pct) : "空仓"}
                  </span>
                </div>
              ))
            )}
          </div>
          <div className="mt-1 text-[11px] text-slate-500">
            按本地最新 1m / D1 K 线实时估算
          </div>
        </div>

        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>已实现盈亏 / 累计费用</span>
            <Activity className="h-4 w-4 text-indigo-400" />
          </div>
          <div className="mt-2 space-y-0.5 font-mono-num">
            {(totals?.by_currency ?? []).length === 0 ? (
              <div className="text-2xl font-semibold text-slate-400">—</div>
            ) : (
              (totals?.by_currency ?? []).map((b) => (
                <div key={b.currency} className="flex items-baseline justify-between gap-2">
                  <span className={`text-lg font-semibold ${pnlColorClass(b.realized_pnl)}`}>
                    {fmtCcy(b.currency, b.realized_pnl, true)}
                  </span>
                  <span className="text-xs text-slate-500">
                    费 {fmtCcy(b.currency, b.total_fees)}
                  </span>
                </div>
              ))
            )}
          </div>
          <div className="mt-1 text-[11px] text-slate-500">
            持仓市值 {(totals?.by_currency ?? []).map((b) => fmtCcy(b.currency, b.market_value)).join(" · ") || "—"}
          </div>
        </div>

        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4">
          <div className="flex items-center justify-between text-xs text-slate-400">
            <span>累计模拟成交 / 闭环胜率</span>
            <CheckCircle2 className="h-4 w-4 text-cyan-400" />
          </div>
          <div className="mt-2 flex items-baseline gap-2 font-mono-num">
            <span className="text-2xl font-semibold text-slate-100">
              {totals?.trades_count ?? 0}
            </span>
            <span className="text-xs text-slate-400">笔成交</span>
            {totals?.win_rate_pct !== null && totals?.win_rate_pct !== undefined && (
              <span className="ml-auto rounded bg-emerald-500/15 px-1.5 py-0.5 text-xs text-emerald-300">
                胜率 {totals.win_rate_pct.toFixed(1)}%
              </span>
            )}
          </div>
          <div className="mt-1 text-[11px] text-slate-500 font-mono-num">
            已平仓 胜 {totals?.wins ?? 0} / 负 {totals?.losses ?? 0}
          </div>
        </div>
      </section>

      {/* Section 1: Per-Strategy Scorecard */}
      <section className="rounded-xl border border-slate-800/80 bg-[#0d1424] shadow-lg shadow-black/20">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800/80 px-4 py-3">
          <div>
            <h2 id="paper-strategies-heading" className="text-sm font-semibold text-slate-100">
              监控策略模拟成绩单（全部策略）
            </h2>
            <p className="text-xs text-slate-500">
              展示所有已配置监控策略的持仓状态、盯市浮盈亏与最近信号；点击某一行可按策略筛选下方持仓与成交流水。
            </p>
          </div>
          {selectedStrategy && (
            <button
              type="button"
              onClick={() => setSelectedStrategy("")}
              className="inline-flex items-center gap-1 rounded-full border border-sky-500/40 bg-sky-500/15 px-2.5 py-1 text-xs text-sky-200 hover:bg-sky-500/25"
            >
              <Filter className="h-3 w-3" />
              当前筛选: {selectedStrategy}
              <X className="h-3 w-3" />
            </button>
          )}
        </div>

        <div
          tabIndex={0}
          role="region"
          aria-labelledby="paper-strategies-heading"
          className="cairn-table-region"
        >
          <table className="min-w-[880px] text-left text-xs">
            <thead className="bg-[#0a1020] text-[11px] uppercase tracking-wider text-slate-400">
              <tr>
                <th scope="col" className="border-b border-slate-800 px-4 py-2.5">
                  策略名称
                </th>
                <th scope="col" className="border-b border-slate-800 px-3 py-2.5">
                  状态 / 周期
                </th>
                <th scope="col" className="border-b border-slate-800 px-3 py-2.5">
                  监控标的（点击复盘）
                </th>
                <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                  在持市值
                </th>
                <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                  实时浮盈亏
                </th>
                <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                  已实现盈亏
                </th>
                <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                  成交 / 胜率
                </th>
                <th scope="col" className="border-b border-slate-800 px-4 py-2.5">
                  最近信号
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/60">
              {(data?.strategies ?? []).length === 0 ? (
                <tr>
                  <td colSpan={8} className="px-4 py-8 text-center text-slate-500">
                    暂未配置监控策略，可前往「实时监控看板」添加监控策略。
                  </td>
                </tr>
              ) : (
                (data?.strategies ?? []).map((st) => {
                  const isSel = selectedStrategy === st.name;
                  const firstUpnl = Object.values(st.unrealized_pnl_by_ccy)[0] ?? 0;
                  const firstRpnl = Object.values(st.realized_pnl_by_ccy)[0] ?? 0;
                  return (
                    <tr
                      key={st.name}
                      onClick={() => setSelectedStrategy(isSel ? "" : st.name)}
                      className={`cursor-pointer transition ${
                        isSel
                          ? "bg-sky-500/12"
                          : "hover:bg-slate-800/40"
                      }`}
                    >
                      <th
                        scope="row"
                        className={`px-4 py-3 font-medium text-slate-100 ${
                          isSel ? "bg-[#0f1d35]" : "bg-[#0d1424]"
                        }`}
                      >
                        <div className="flex flex-col">
                          <span className="text-slate-100">{st.display_name}</span>
                          <span className="font-mono-num text-[11px] font-normal text-slate-500">
                            {st.name}
                          </span>
                        </div>
                      </th>
                      <td className="px-3 py-3 whitespace-nowrap">
                        <div className="flex items-center gap-1.5">
                          <span
                            className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                              st.status === "holding"
                                ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                                : st.status === "flat"
                                ? "border-slate-700 bg-slate-800/80 text-slate-300"
                                : "border-slate-800 bg-slate-900/80 text-slate-500"
                            }`}
                          >
                            {st.status === "holding"
                              ? `持仓中 (${st.open_positions_count})`
                              : st.status === "flat"
                              ? "空仓等待"
                              : "已停用"}
                          </span>
                          <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono-num text-[11px] text-slate-400">
                            {st.period}
                          </span>
                        </div>
                      </td>
                      <td className="px-3 py-3">
                        <div className="flex flex-wrap gap-1">
                          {st.symbols.map((sym) => {
                            const isHeld = st.open_symbols.includes(sym);
                            return (
                              <button
                                key={sym}
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  openBacktestFor(sym, st.name, st.period);
                                }}
                                title={`点击进入单标的回测：${sym} ${mergedNames[sym] || ""}`}
                                className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono-num text-[11px] transition hover:border-sky-400 hover:text-sky-200 ${
                                  isHeld
                                    ? "border-emerald-500/45 bg-emerald-500/15 text-emerald-200"
                                    : "border-slate-700/80 bg-slate-900/70 text-slate-300"
                                }`}
                              >
                                {sym}
                                <ArrowUpRight className="h-2.5 w-2.5 opacity-70" />
                              </button>
                            );
                          })}
                        </div>
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num text-slate-200 whitespace-nowrap">
                        {formatCcyMap(st.market_value_by_ccy)}
                      </td>
                      <td
                        className={`px-3 py-3 text-right font-mono-num font-medium whitespace-nowrap ${pnlColorClass(
                          firstUpnl
                        )}`}
                      >
                        {formatCcyMap(st.unrealized_pnl_by_ccy, true)}
                      </td>
                      <td
                        className={`px-3 py-3 text-right font-mono-num whitespace-nowrap ${pnlColorClass(
                          firstRpnl
                        )}`}
                      >
                        {formatCcyMap(st.realized_pnl_by_ccy, true)}
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num whitespace-nowrap text-slate-300">
                        {st.trades_count} 笔
                        {st.win_rate_pct !== null && (
                          <span className="ml-1 text-emerald-300">
                            ({st.win_rate_pct.toFixed(0)}%)
                          </span>
                        )}
                      </td>
                      <td className="px-4 py-3 whitespace-nowrap text-slate-400">
                        {st.last_signal_at ? (
                          <div className="flex items-center gap-1.5 font-mono-num text-[11px]">
                            <span
                              className={`rounded px-1.5 py-0.5 font-semibold ${
                                st.last_signal_side === "BUY"
                                  ? "bg-emerald-500/15 text-emerald-300"
                                  : "bg-rose-500/15 text-rose-300"
                              }`}
                            >
                              {st.last_signal_side}
                            </span>
                            <span className="text-slate-200">{st.last_signal_symbol}</span>
                            {st.last_signal_price != null && (
                              <span>@{st.last_signal_price.toFixed(2)}</span>
                            )}
                            <span className="text-slate-500">
                              {formatIsoShort(st.last_signal_at)}
                            </span>
                          </div>
                        ) : (
                          <span className="text-slate-600">暂无触发</span>
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>

      {/* Section 2: Tabbed Detail Views (Positions / Trades / Broker Reconciliation) */}
      <section className="rounded-xl border border-slate-800/80 bg-[#0d1424] shadow-lg shadow-black/20">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 px-4">
          <div
            role="tablist"
            aria-label="模拟交易明细视图"
            className="cairn-tablist gap-1"
          >
            {(
              [
                {
                  id: "positions" as const,
                  label: `当前持仓 (${filteredPositions.length})`,
                },
                {
                  id: "trades" as const,
                  label: `成交流水 (${filteredTrades.length})`,
                },
                {
                  id: "broker" as const,
                  label: `长桥模拟盘对账${
                    activeBroker?.status === "ok"
                      ? ` (${activeBroker.positions.length}仓 / ${activeBroker.today_orders.length}单)`
                      : ""
                  }`,
                },
              ] as const
            ).map((t, idx) => {
              const selected = detailTab === t.id;
              return (
                <button
                  key={t.id}
                  ref={(el) => {
                    tabRefs.current[idx] = el;
                  }}
                  id={`paper-tab-${t.id}`}
                  type="button"
                  role="tab"
                  aria-selected={selected}
                  tabIndex={selected ? 0 : -1}
                  onClick={() => setDetailTab(t.id)}
                  onKeyDown={(e) => handleDetailTabKeyDown(e, idx)}
                  className={`px-3.5 py-3 text-xs font-medium transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-400/70 ${
                    selected ? "text-sky-300" : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  {t.label}
                </button>
              );
            })}
          </div>

          {/* Filters */}
          <div className="flex flex-wrap items-center gap-2 py-2">
            {detailTab === "positions" && (
              <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-slate-400">
                <input
                  type="checkbox"
                  checked={showClosedPositions}
                  onChange={(e) => setShowClosedPositions(e.target.checked)}
                  className="h-3.5 w-3.5 rounded border-slate-600 bg-slate-900 text-sky-500"
                />
                含已清仓记录
              </label>
            )}
            {detailTab !== "broker" && (
              <div className="inline-flex rounded-lg border border-slate-800 bg-slate-900/70 p-0.5 text-[11px]">
                {(["ALL", "US", "HK", "CN"] as const).map((m) => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => setMarketFilter(m)}
                    className={`rounded px-2 py-0.5 font-medium transition ${
                      marketFilter === m
                        ? "bg-sky-500/20 text-sky-300"
                        : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    {m === "ALL" ? "全市场" : m}
                  </button>
                ))}
              </div>
            )}
            {detailTab === "trades" && (
              <div className="inline-flex rounded-lg border border-slate-800 bg-slate-900/70 p-0.5 text-[11px]">
                {(["ALL", "BUY", "SELL"] as const).map((s) => (
                  <button
                    key={s}
                    type="button"
                    onClick={() => setSideFilter(s)}
                    className={`rounded px-2 py-0.5 font-medium transition ${
                      sideFilter === s
                        ? "bg-sky-500/20 text-sky-300"
                        : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    {s === "ALL" ? "全部方向" : s}
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>

        {/* Panel 1: Shadow Positions */}
        <div
          role="tabpanel"
          aria-labelledby="paper-tab-positions"
          hidden={detailTab !== "positions"}
        >
          <div
            tabIndex={0}
            role="region"
            aria-label="本地策略影子持仓表"
            className="cairn-table-region"
          >
            <table className="min-w-[920px] text-left text-xs">
              <thead className="bg-[#0a1020] text-[11px] uppercase tracking-wider text-slate-400">
                <tr>
                  <th scope="col" className="border-b border-slate-800 px-4 py-2.5">
                    标的
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5">
                    归属策略
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                    持仓股数
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                    均价 / 现价
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                    市值
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                    浮盈亏
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                    已实现 / 费用
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5">
                    建仓 / 盯市时间
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-4 py-2.5 text-right">
                    操作
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60">
                {filteredPositions.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="px-4 py-10 text-center text-slate-500">
                      当前筛选条件下暂无模拟持仓，等待监控策略触发合规买入信号。
                    </td>
                  </tr>
                ) : (
                  filteredPositions.map((p: PaperPositionItem) => (
                    <tr
                      key={`${p.strategy}:${p.symbol}`}
                      className="hover:bg-slate-800/40 transition"
                    >
                      <th
                        scope="row"
                        className="bg-[#0d1424] px-4 py-3 font-medium text-slate-100 whitespace-nowrap"
                      >
                        <div className="flex items-center gap-2">
                          <span
                            className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold ${marketBadgeStyle(
                              p.market
                            )}`}
                          >
                            {p.market}
                          </span>
                          <div>
                            {p.symbol_name || mergedNames[p.symbol] ? (
                              <>
                                <div className="text-slate-100">
                                  {p.symbol_name || mergedNames[p.symbol]}
                                </div>
                                <div className="font-mono-num text-[11px] font-normal text-slate-500">
                                  {p.symbol}
                                </div>
                              </>
                            ) : (
                              <div className="font-mono-num text-slate-100">{p.symbol}</div>
                            )}
                          </div>
                        </div>
                      </th>
                      <td className="px-3 py-3 whitespace-nowrap">
                        <div className="text-slate-200">
                          {strategyMetaByName.get(p.strategy)?.display_name ?? p.strategy}
                        </div>
                        <div className="font-mono-num text-[11px] text-slate-500">{p.strategy}</div>
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num text-slate-100">
                        {p.quantity.toLocaleString("en-US")}
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num whitespace-nowrap">
                        <div className="text-slate-200">{p.last_price.toFixed(4)}</div>
                        <div className="text-[11px] text-slate-500">
                          均 {p.avg_cost.toFixed(4)}
                        </div>
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num text-slate-200 whitespace-nowrap">
                        {p.quantity > 0 ? fmtCcy(p.currency, p.market_value) : "—"}
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num whitespace-nowrap">
                        {p.quantity > 0 ? (
                          <div className={pnlColorClass(p.unrealized_pnl)}>
                            <div className="font-semibold">
                              {fmtCcy(p.currency, p.unrealized_pnl, true)}
                            </div>
                            <div className="text-[11px]">
                              {formatSignedPct(p.unrealized_pnl_pct)}
                            </div>
                          </div>
                        ) : (
                          <span className="text-slate-600">—</span>
                        )}
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num whitespace-nowrap">
                        <div className={pnlColorClass(p.realized_pnl)}>
                          {fmtCcy(p.currency, p.realized_pnl, true)}
                        </div>
                        <div className="text-[11px] text-slate-500">
                          费 {fmtCcy(p.currency, p.total_fees)}
                        </div>
                      </td>
                      <td className="px-3 py-3 font-mono-num text-[11px] text-slate-400 whitespace-nowrap">
                        <div>入 {formatIsoShort(p.entry_ts)}</div>
                        <div className="text-slate-500">价 {formatIsoShort(p.last_price_ts)}</div>
                      </td>
                      <td className="px-4 py-3 text-right whitespace-nowrap">
                        <button
                          type="button"
                          onClick={() => openBacktestFor(p.symbol, p.strategy)}
                          className="inline-flex items-center gap-1 rounded-md border border-slate-700/80 bg-slate-900/70 px-2 py-1 text-[11px] text-slate-300 hover:border-sky-500/50 hover:text-sky-300"
                        >
                          回测复盘
                          <ArrowUpRight className="h-3 w-3" />
                        </button>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Panel 2: Paper Trades Ledger */}
        <div
          role="tabpanel"
          aria-labelledby="paper-tab-trades"
          hidden={detailTab !== "trades"}
        >
          <div
            tabIndex={0}
            role="region"
            aria-label="模拟成交流水表"
            className="cairn-table-region"
          >
            <table className="min-w-[1040px] text-left text-xs">
              <thead className="bg-[#0a1020] text-[11px] uppercase tracking-wider text-slate-400">
                <tr>
                  <th scope="col" className="border-b border-slate-800 px-4 py-2.5">
                    时间
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5">
                    策略
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5">
                    标的
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5">
                    方向
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                    数量 × 价格
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                    成交额 / 费
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5 text-right">
                    平仓盈亏
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-3 py-2.5">
                    券商状态 / 委托号
                  </th>
                  <th scope="col" className="border-b border-slate-800 px-4 py-2.5">
                    信号理由
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60">
                {filteredTrades.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="px-4 py-10 text-center text-slate-500">
                      暂无模拟成交流水记录。
                    </td>
                  </tr>
                ) : (
                  filteredTrades.map((t) => (
                    <tr key={t.trade_id} className="hover:bg-slate-800/40 transition">
                      <th
                        scope="row"
                        className="bg-[#0d1424] px-4 py-3 font-mono-num text-[11px] font-normal text-slate-300 whitespace-nowrap"
                      >
                        {formatIsoShort(t.executed_at)}
                      </th>
                      <td className="px-3 py-3 whitespace-nowrap">
                        <div className="text-slate-200">
                          {strategyMetaByName.get(t.strategy)?.display_name ?? t.strategy}
                        </div>
                        <div className="font-mono-num text-[11px] text-slate-500">{t.strategy}</div>
                      </td>
                      <td className="px-3 py-3 whitespace-nowrap">
                        {t.symbol_name || mergedNames[t.symbol] ? (
                          <>
                            <button
                              type="button"
                              onClick={() => openBacktestFor(t.symbol, t.strategy)}
                              className="inline-flex items-center gap-1 font-medium text-slate-100 hover:text-sky-300"
                            >
                              {t.symbol_name || mergedNames[t.symbol]}
                              <ArrowUpRight className="h-3 w-3 opacity-60" />
                            </button>
                            <div className="font-mono-num text-[11px] text-slate-500">{t.symbol}</div>
                          </>
                        ) : (
                          <button
                            type="button"
                            onClick={() => openBacktestFor(t.symbol, t.strategy)}
                            className="inline-flex items-center gap-1 font-mono-num text-slate-100 hover:text-sky-300"
                          >
                            {t.symbol}
                            <ArrowUpRight className="h-3 w-3 opacity-60" />
                          </button>
                        )}
                      </td>
                      <td className="px-3 py-3 whitespace-nowrap">
                        <span
                          className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 font-mono-num text-[11px] font-semibold ${
                            t.side === "BUY"
                              ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                              : "border-rose-500/40 bg-rose-500/15 text-rose-300"
                          }`}
                        >
                          {t.side === "BUY" ? (
                            <TrendingUp className="h-3 w-3" />
                          ) : (
                            <TrendingDown className="h-3 w-3" />
                          )}
                          {t.side}
                        </span>
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num whitespace-nowrap text-slate-200">
                        {t.quantity.toLocaleString("en-US")} × {t.fill_price.toFixed(4)}
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num whitespace-nowrap">
                        <div className="text-slate-200">{fmtCcy(t.currency, t.notional)}</div>
                        <div className="text-[11px] text-slate-500">
                          费 {fmtCcy(t.currency, t.fees)}
                        </div>
                      </td>
                      <td className="px-3 py-3 text-right font-mono-num whitespace-nowrap">
                        {t.realized_pnl !== null ? (
                          <div className={pnlColorClass(t.realized_pnl)}>
                            <div className="font-semibold">
                              {fmtCcy(t.currency, t.realized_pnl, true)}
                            </div>
                            {t.return_pct !== null && (
                              <div className="text-[11px]">{formatSignedPct(t.return_pct)}</div>
                            )}
                          </div>
                        ) : (
                          <span className="text-slate-600">开仓</span>
                        )}
                      </td>
                      <td className="px-3 py-3 whitespace-nowrap">
                        <span
                          className={`inline-flex rounded border px-1.5 py-0.5 font-mono-num text-[10px] font-medium ${brokerStatusBadge(
                            t.broker_status
                          )}`}
                        >
                          {t.broker_status}
                        </span>
                        {t.broker_order_id && (
                          <div className="mt-0.5 font-mono-num text-[10px] text-slate-500">
                            #{t.broker_order_id}
                          </div>
                        )}
                      </td>
                      <td className="max-w-[320px] px-4 py-3 text-[11px] text-slate-400">
                        <span className="line-clamp-2" title={t.reason}>
                          {t.reason || "—"}
                        </span>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Panel 3: Read-only Longbridge Demo Broker Reconciliation */}
        <div
          role="tabpanel"
          aria-labelledby="paper-tab-broker"
          hidden={detailTab !== "broker"}
        >
          <div className="space-y-4 p-4">
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-900/60 px-3.5 py-2.5 text-xs">
              <div className="flex items-center gap-2 text-slate-300">
                {activeBroker?.status === "ok" ? (
                  <CheckCircle2 className="h-4 w-4 text-emerald-400" />
                ) : (
                  <ShieldAlert className="h-4 w-4 text-amber-400" />
                )}
                <span>
                  {activeBroker?.message ||
                    "点击右上角「同步券商模拟盘对账」只读拉取长桥模拟盘（lb_papertrading）账户数据。"}
                </span>
              </div>
              <button
                type="button"
                onClick={() => void fetchSummary({ includeBroker: true })}
                disabled={brokerLoading}
                className="inline-flex items-center gap-1.5 rounded-md border border-sky-500/40 bg-sky-500/15 px-2.5 py-1 text-xs text-sky-200 hover:bg-sky-500/25 disabled:opacity-50"
              >
                <RefreshCw className={`h-3 w-3 ${brokerLoading ? "animate-spin" : ""}`} />
                立即同步对账
              </button>
            </div>

            {activeBroker?.status === "ok" && (
              <>
                {/* Broker Cash Balances */}
                {activeBroker.balances.length > 0 && (
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                    {activeBroker.balances.map((b) => (
                      <div
                        key={b.currency}
                        className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 font-mono-num"
                      >
                        <div className="text-[11px] text-slate-500">
                          长桥模拟盘 · {b.currency}
                        </div>
                        <div className="mt-1 text-lg font-semibold text-slate-100">
                          净资产 {fmtCcy(b.currency, b.net_assets)}
                        </div>
                        <div className="mt-1 flex items-center justify-between text-[11px] text-slate-400">
                          <span>现金 {fmtCcy(b.currency, b.total_cash)}</span>
                          <span>购买力 {fmtCcy(b.currency, b.buy_power)}</span>
                        </div>
                      </div>
                    ))}
                  </div>
                )}

                {/* Broker Positions vs Local Shadow Reconciliation */}
                <div>
                  <h3 className="mb-2 text-xs font-semibold text-slate-300">
                    长桥模拟盘持仓（vs 本地影子账本核对）
                  </h3>
                  <div
                    tabIndex={0}
                    role="region"
                    aria-label="长桥模拟盘持仓核对表"
                    className="cairn-table-region rounded-lg border border-slate-800/80"
                  >
                    <table className="min-w-[760px] text-left text-xs">
                      <thead className="bg-[#0a1020] text-[11px] uppercase text-slate-400">
                        <tr>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2">
                            标的
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2 text-right">
                            券商持仓 / 可卖
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2 text-right">
                            本地影子账本
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2 text-right">
                            成本 / 现价
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2 text-right">
                            估算浮盈亏
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2">
                            双写一致性
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-800/60">
                        {activeBroker.positions.length === 0 ? (
                          <tr>
                            <td colSpan={6} className="px-3 py-6 text-center text-slate-500">
                              长桥模拟盘当前无持仓。
                            </td>
                          </tr>
                        ) : (
                          activeBroker.positions.map((bp) => {
                            const localQty = shadowQtyBySymbol[bp.symbol] ?? 0;
                            const matched = localQty === bp.quantity;
                            return (
                              <tr key={bp.symbol} className="hover:bg-slate-800/30">
                                <th
                                  scope="row"
                                  className="bg-[#0d1424] px-3 py-2.5 font-medium text-slate-100"
                                >
                                  {bp.symbol_name || mergedNames[bp.symbol] ? (
                                    <div>
                                      <div className="text-slate-100">
                                        {bp.symbol_name || mergedNames[bp.symbol]}
                                      </div>
                                      <div className="font-mono-num text-[11px] font-normal text-slate-500">
                                        {bp.symbol}
                                      </div>
                                    </div>
                                  ) : (
                                    <span className="font-mono-num">{bp.symbol}</span>
                                  )}
                                </th>
                                <td className="px-3 py-2.5 text-right font-mono-num text-slate-200">
                                  {bp.quantity} / {bp.available_quantity}
                                </td>
                                <td className="px-3 py-2.5 text-right font-mono-num text-slate-300">
                                  {localQty}
                                </td>
                                <td className="px-3 py-2.5 text-right font-mono-num text-slate-300">
                                  {bp.cost_price.toFixed(4)} / {bp.last_price.toFixed(4)}
                                </td>
                                <td
                                  className={`px-3 py-2.5 text-right font-mono-num ${pnlColorClass(
                                    bp.unrealized_pnl
                                  )}`}
                                >
                                  {fmtCcy(bp.currency, bp.unrealized_pnl, true)} (
                                  {formatSignedPct(bp.unrealized_pnl_pct)})
                                </td>
                                <td className="px-3 py-2.5">
                                  <span
                                    className={`inline-flex rounded border px-1.5 py-0.5 text-[10px] font-medium ${
                                      matched
                                        ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                                        : "border-amber-500/40 bg-amber-500/15 text-amber-300"
                                    }`}
                                  >
                                    {matched ? "双写一致" : `差异 ${bp.quantity - localQty}`}
                                  </span>
                                </td>
                              </tr>
                            );
                          })
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>

                {/* Broker Today Orders */}
                <div>
                  <h3 className="mb-2 text-xs font-semibold text-slate-300">
                    长桥模拟盘当日委托（{activeBroker.today_orders.length} 笔）
                  </h3>
                  <div
                    tabIndex={0}
                    role="region"
                    aria-label="长桥模拟盘当日委托表"
                    className="cairn-table-region rounded-lg border border-slate-800/80"
                  >
                    <table className="min-w-[760px] text-left text-xs">
                      <thead className="bg-[#0a1020] text-[11px] uppercase text-slate-400">
                        <tr>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2">
                            委托号
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2">
                            标的 / 方向
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2 text-right">
                            已成 / 委托
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2 text-right">
                            成交价 / 委托价
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2">
                            状态
                          </th>
                          <th scope="col" className="border-b border-slate-800 px-3 py-2">
                            提交时间
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-800/60">
                        {activeBroker.today_orders.length === 0 ? (
                          <tr>
                            <td colSpan={6} className="px-3 py-6 text-center text-slate-500">
                              今日暂无模拟委托单。
                            </td>
                          </tr>
                        ) : (
                          activeBroker.today_orders.map((o) => (
                            <tr key={o.order_id} className="hover:bg-slate-800/30">
                              <th
                                scope="row"
                                className="bg-[#0d1424] px-3 py-2 font-mono-num text-[11px] font-normal text-slate-400"
                              >
                                #{o.order_id}
                              </th>
                              <td className="px-3 py-2 whitespace-nowrap">
                                <div className="inline-flex items-center gap-2">
                                  <div>
                                    {mergedNames[o.symbol] ? (
                                      <>
                                        <div className="text-slate-100">{mergedNames[o.symbol]}</div>
                                        <div className="font-mono-num text-[11px] text-slate-500">{o.symbol}</div>
                                      </>
                                    ) : (
                                      <span className="font-mono-num text-slate-100">{o.symbol}</span>
                                    )}
                                  </div>
                                  <span
                                    className={`rounded px-1.5 py-0.5 font-mono-num text-[10px] font-semibold ${
                                      o.side === "BUY"
                                        ? "bg-emerald-500/15 text-emerald-300"
                                        : "bg-rose-500/15 text-rose-300"
                                    }`}
                                  >
                                    {o.side}
                                  </span>
                                </div>
                              </td>
                              <td className="px-3 py-2 text-right font-mono-num text-slate-200">
                                {o.executed_quantity} / {o.quantity}
                              </td>
                              <td className="px-3 py-2 text-right font-mono-num text-slate-300">
                                {o.executed_price > 0 ? o.executed_price.toFixed(4) : "—"} /{" "}
                                {o.price.toFixed(4)}
                              </td>
                              <td className="px-3 py-2">
                                <span
                                  className={`inline-flex rounded border px-1.5 py-0.5 font-mono-num text-[10px] ${brokerStatusBadge(
                                    o.status
                                  )}`}
                                >
                                  {o.status}
                                </span>
                              </td>
                              <td className="px-3 py-2 font-mono-num text-[11px] text-slate-400">
                                {formatIsoShort(o.submitted_at)}
                              </td>
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              </>
            )}
          </div>
        </div>
      </section>
    </div>
  );
}
