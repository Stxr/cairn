import { useEffect, useMemo, useState } from "react";
import { AlertTriangle, ArrowUpRight, CloudDownload, Database, Gauge, HardDrive, Layers, Loader2, Search } from "lucide-react";
import { KlineChart } from "../components/charts/KlineChart";
import { KpiCard } from "../components/ui/KpiCard";
import { api, formatIsoShort, marketBadgeStyle } from "../lib/api";
import type {
  AdjustMode,
  BarsResponse,
  CacheItem,
  CacheResponse,
  Period,
  QuotaResponse,
  SyncResponse,
  WorkbenchPreset,
} from "../types/api";

interface CacheQuotaViewProps {
  cacheData: CacheResponse | null;
  quotaData: QuotaResponse | null;
  onJumpBacktest: (preset: WorkbenchPreset) => void;
  onDataChanged?: () => void;
}

export function CacheQuotaView({ cacheData, quotaData, onJumpBacktest, onDataChanged }: CacheQuotaViewProps) {
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<CacheItem | null>(null);
  const [adjust, setAdjust] = useState<AdjustMode>("forward");
  const [barsResp, setBarsResp] = useState<BarsResponse | null>(null);
  const [loadingBars, setLoadingBars] = useState(false);

  // Online sync toolbar state
  const [syncSymbolsInput, setSyncSymbolsInput] = useState("");
  const [syncPeriod, setSyncPeriod] = useState<Period>("1m");
  const [syncDays, setSyncDays] = useState<number>(15);
  const [syncing, setSyncing] = useState(false);
  const [syncResult, setSyncResult] = useState<SyncResponse | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);

  const handleSyncNow = async () => {
    setSyncing(true);
    setSyncError(null);
    setSyncResult(null);
    try {
      const syms = syncSymbolsInput
        .split(/[,\s]+/)
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean);
      const res = await api.syncData({
        symbols: syms.length > 0 ? syms : null,
        period: syncPeriod,
        days: syncDays,
      });
      setSyncResult(res);
      onDataChanged?.();
    } catch (err) {
      setSyncError(err instanceof Error ? err.message : String(err));
    } finally {
      setSyncing(false);
    }
  };

  const items = cacheData?.items ?? [];

  const filteredItems = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return items;
    return items.filter(
      (x) =>
        x.symbol.toLowerCase().includes(q) ||
        x.name.toLowerCase().includes(q) ||
        x.market.toLowerCase().includes(q) ||
        x.period.toLowerCase().includes(q)
    );
  }, [items, search]);

  useEffect(() => {
    if (!selected && items.length > 0) {
      setSelected(items[0]);
    }
  }, [items, selected]);

  useEffect(() => {
    if (!selected) return;
    let cancelled = false;
    setLoadingBars(true);
    api
      .getBars({
        symbol: selected.symbol,
        period: selected.period,
        session: selected.session,
        adjust,
        limit: 5000,
      })
      .then((res) => {
        if (!cancelled) setBarsResp(res);
      })
      .catch(() => {
        if (!cancelled) setBarsResp(null);
      })
      .finally(() => {
        if (!cancelled) setLoadingBars(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selected, adjust]);

  const quotaPct = quotaData
    ? Math.min(100, Math.round((quotaData.used / Math.max(quotaData.budget, 1)) * 100))
    : 0;

  return (
    <div className="space-y-5">
      {/* KPI Summary Row */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3.5">
        <KpiCard
          label="已缓存序列"
          value={String(cacheData?.total_series ?? 0)}
          sublabel="Parquet 不可变原始不复权分区"
          tone="accent"
          icon={<Layers className="w-4 h-4" />}
        />
        <KpiCard
          label="总本地 K 线数"
          value={(cacheData?.total_bars ?? 0).toLocaleString()}
          sublabel="DuckDB 零拷贝并发查询"
          tone="positive"
          icon={<Database className="w-4 h-4" />}
        />
        <KpiCard
          label="磁盘占用"
          value={`${(cacheData?.disk_usage_mb ?? 0).toFixed(2)} MB`}
          sublabel="Zstd 列式压缩"
          tone="neutral"
          icon={<HardDrive className="w-4 h-4" />}
        />
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/90 px-4 py-3.5">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
              本月免费标的配额 ({quotaData?.month ?? "--"})
            </span>
            <Gauge className="w-4 h-4 text-slate-500" />
          </div>
          <div className="mt-1.5 flex items-baseline gap-2 font-mono-num">
            <span className={`text-xl font-semibold ${quotaPct > 85 ? "text-rose-400" : "text-emerald-400"}`}>
              {quotaData?.used ?? 0}
            </span>
            <span className="text-xs text-slate-400">
              / {quotaData?.budget ?? 380} 预算（官方上限 {quotaData?.official_cap ?? 400}）
            </span>
          </div>
          <div className="mt-2 h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
            <div
              className={`h-full rounded-full transition-all ${
                quotaPct > 85 ? "bg-rose-500" : quotaPct > 60 ? "bg-amber-400" : "bg-emerald-400"
              }`}
              style={{ width: `${quotaPct}%` }}
            />
          </div>
        </div>
      </div>

      {/* One-Click Online Incremental Sync Toolbar */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424]/95 p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <CloudDownload className="w-4 h-4 text-cyan-400" />
            <h3 className="text-sm font-semibold text-slate-100">在线增量同步（HTTP 缓存优先）</h3>
          </div>
          <span className="text-[11px] text-slate-500">
            留空标的即同步 config/universe.yaml 全部观察池；已命中区间零 API 消耗
          </span>
        </div>
        <div className="grid grid-cols-1 md:grid-cols-12 gap-2.5 items-center">
          <input
            value={syncSymbolsInput}
            onChange={(e) => setSyncSymbolsInput(e.target.value.toUpperCase())}
            placeholder="输入标的如 700.HK, AAPL.US, 600519.SH（留空同步观察池）"
            className="md:col-span-6 rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-2 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
          />
          <select
            value={syncPeriod}
            onChange={(e) => setSyncPeriod(e.target.value as Period)}
            className="md:col-span-2 rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-2 text-xs text-slate-100 font-mono-num"
          >
            {(["1m", "5m", "15m", "30m", "1h", "day"] as Period[]).map((p) => (
              <option key={p} value={p}>
                周期: {p}
              </option>
            ))}
          </select>
          <select
            value={syncDays}
            onChange={(e) => setSyncDays(Number(e.target.value))}
            className="md:col-span-2 rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-2 text-xs text-slate-100 font-mono-num"
          >
            <option value={7}>回补 7 天</option>
            <option value={15}>回补 15 天</option>
            <option value={30}>回补 30 天</option>
            <option value={90}>回补 90 天</option>
            <option value={365}>回补 365 天</option>
          </select>
          <button
            type="button"
            disabled={syncing}
            onClick={() => void handleSyncNow()}
            className="md:col-span-2 inline-flex items-center justify-center gap-1.5 rounded-lg bg-gradient-to-r from-cyan-500 to-emerald-500 px-3.5 py-2 text-xs font-semibold text-slate-950 hover:brightness-110 disabled:opacity-60 transition cursor-pointer"
          >
            {syncing ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <CloudDownload className="w-3.5 h-3.5" />}
            {syncing ? "同步中..." : "一键同步"}
          </button>
        </div>

        {syncError && (
          <div className="flex items-start gap-2 rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
            <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
            <span>{syncError}</span>
          </div>
        )}
        {syncResult && (
          <div className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-200 font-mono-num">
            ✓ 同步完成：{syncResult.synced_count} 只标的 · 新拉取 {syncResult.total_fetched_bars.toLocaleString()} 条 K 线 · 共{" "}
            {syncResult.total_api_calls} 次 API 调用
          </div>
        )}
      </div>

      {/* Interactive K-line Explorer for Selected Cached Series */}
      {selected && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <span className="text-sm font-semibold text-slate-100">本地历史 K 线快速浏览</span>
              <span className={`px-2 py-0.5 rounded border text-[11px] font-mono-num ${marketBadgeStyle(selected.market)}`}>
                {selected.symbol} · {selected.name || selected.market}
              </span>
              {loadingBars && <Loader2 className="w-3.5 h-3.5 animate-spin text-cyan-400" />}
            </div>
            <div className="flex items-center gap-2">
              <div className="inline-flex rounded-lg bg-slate-900 p-0.5 border border-slate-800 text-xs">
                <button
                  type="button"
                  onClick={() => setAdjust("forward")}
                  className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition ${
                    adjust === "forward" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  动态前复权
                </button>
                <button
                  type="button"
                  onClick={() => setAdjust("none")}
                  className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition ${
                    adjust === "none" ? "bg-slate-800 text-cyan-300" : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  原始不复权
                </button>
              </div>
              <button
                type="button"
                onClick={() =>
                  onJumpBacktest({ symbol: selected.symbol, period: selected.period })
                }
                className="inline-flex items-center gap-1 rounded-lg bg-cyan-500/15 border border-cyan-500/35 px-3 py-1.5 text-xs font-medium text-cyan-300 hover:bg-cyan-500/25 transition cursor-pointer"
              >
                用该标的回测
                <ArrowUpRight className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          <KlineChart
            symbol={selected.symbol}
            period={selected.period}
            timezone={barsResp?.timezone}
            bars={barsResp?.bars ?? []}
            height={400}
          />
        </div>
      )}

      {/* Cached Series Table + Monthly Quota Ledger */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-5">
        <div className="xl:col-span-8 rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
            <h3 className="text-sm font-semibold text-slate-100">Parquet 水位线索引 (`sync_coverage`)</h3>
            <div className="relative">
              <Search className="w-3.5 h-3.5 text-slate-500 absolute left-2.5 top-1/2 -translate-y-1/2" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="筛选标的 / 名称 / 市场..."
                className="rounded-lg border border-slate-700/80 bg-slate-950/70 pl-8 pr-3 py-1.5 text-xs text-slate-100 focus:border-cyan-500 focus:outline-none w-56"
              />
            </div>
          </div>
          <div className="overflow-x-auto max-h-[380px]">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="px-4 py-2.5">标的</th>
                  <th className="px-4 py-2.5">周期 / 时段</th>
                  <th className="px-4 py-2.5 text-right">K 线数</th>
                  <th className="px-4 py-2.5">覆盖区间 (UTC)</th>
                  <th className="px-4 py-2.5">历史下限</th>
                  <th className="px-4 py-2.5 text-right">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono-num">
                {filteredItems.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="px-4 py-8 text-center text-slate-500 font-sans">
                      暂无本地缓存，请直接点击上方「一键同步」拉取观察池历史 K 线
                    </td>
                  </tr>
                ) : (
                  filteredItems.map((item) => {
                    const isSel =
                      selected?.symbol === item.symbol &&
                      selected?.period === item.period &&
                      selected?.session === item.session;
                    return (
                      <tr
                        key={`${item.symbol}-${item.period}-${item.session}`}
                        onClick={() => setSelected(item)}
                        className={`cursor-pointer transition ${
                          isSel ? "bg-cyan-500/12" : "hover:bg-slate-800/45"
                        }`}
                      >
                        <td className="px-4 py-2.5">
                          <div className="flex items-center gap-2">
                            <span className={`px-1.5 py-0.5 rounded border text-[10px] ${marketBadgeStyle(item.market)}`}>
                              {item.market}
                            </span>
                            <div>
                              <div className="font-semibold text-slate-100">{item.symbol}</div>
                              {item.name && <div className="text-[11px] text-slate-500 font-sans">{item.name}</div>}
                            </div>
                          </div>
                        </td>
                        <td className="px-4 py-2.5 text-slate-300">
                          {item.period} · <span className="text-slate-500">{item.session}</span>
                        </td>
                        <td className="px-4 py-2.5 text-right text-slate-100 font-medium">
                          {item.bar_count.toLocaleString()}
                        </td>
                        <td className="px-4 py-2.5 text-[11px] text-slate-400">
                          {formatIsoShort(item.earliest_ts)} → {formatIsoShort(item.latest_ts)}
                        </td>
                        <td className="px-4 py-2.5 text-slate-400">{item.history_floor_date ?? "—"}</td>
                        <td className="px-4 py-2.5 text-right font-sans">
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              onJumpBacktest({ symbol: item.symbol, period: item.period });
                            }}
                            className="text-cyan-400 hover:text-cyan-300 font-medium cursor-pointer"
                          >
                            回测 →
                          </button>
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Monthly Quota Ledger */}
        <div className="xl:col-span-4 rounded-xl border border-slate-800/80 bg-[#0d1424] overflow-hidden">
          <div className="px-4 py-3 border-b border-slate-800/80 bg-slate-900/40">
            <h3 className="text-sm font-semibold text-slate-100">月度配额账本 (`monthly_symbol_quota`)</h3>
            <p className="text-[11px] text-slate-500 mt-0.5">
              已登记标的当月重复拉取零额外配额消耗
            </p>
          </div>
          <div className="overflow-x-auto max-h-[380px]">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-slate-900/95 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="px-4 py-2.5">标的</th>
                  <th className="px-4 py-2.5">最近查询</th>
                  <th className="px-4 py-2.5 text-right">次数</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono-num">
                {(quotaData?.symbols ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={3} className="px-4 py-8 text-center text-slate-500 font-sans">
                      本月尚未产生外部历史 K 线查询记录
                    </td>
                  </tr>
                ) : (
                  quotaData!.symbols.map((row) => (
                    <tr key={row.symbol} className="hover:bg-slate-800/40">
                      <td className="px-4 py-2 text-cyan-300 font-medium">{row.symbol}</td>
                      <td className="px-4 py-2 text-slate-400 text-[11px]">
                        {formatIsoShort(row.last_seen_at)}
                      </td>
                      <td className="px-4 py-2 text-right text-slate-200">{row.query_count}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  );
}
