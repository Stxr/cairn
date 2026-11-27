import { useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Bell,
  BrainCircuit,
  CheckCircle2,
  Link2,
  Loader2,
  PlusCircle,
  Save,
  Send,
  ShieldCheck,
  Stethoscope,
} from "lucide-react";
import { KpiCard } from "../components/ui/KpiCard";
import { Select, type SelectOption } from "../components/ui/Select";
import { SymbolInput } from "../components/ui/SymbolInput";
import { api, formatIsoShort } from "../lib/api";
import type { AiStatus, AuthStatus, DoctorReport, NotifyTestResponse } from "../types/api";

interface SystemConnectViewProps {
  authStatus: AuthStatus | null;
  aiStatus?: AiStatus | null;
  symbolNames?: Record<string, string>;
  onOpenAuthModal: () => void;
  onResolveSymbolName?: (symbol: string, name: string) => void;
  onDataChanged: () => void;
}

interface QuoteLevelEntry {
  code: string;
  level: string;
  raw: string;
}

interface ParsedQuoteLevel {
  summary: string;
  entries: QuoteLevelEntry[];
}

const REGION_OPTIONS: SelectOption<string>[] = [
  { value: "auto", label: "auto (自动)" },
  { value: "cn", label: "cn (大陆直连)" },
  { value: "hk", label: "hk (香港)" },
  { value: "global", label: "global (全球)" },
];

const QUOTE_LEVEL_RANK: Record<string, number> = {
  LV2: 4,
  LV1: 3,
  BMP: 2,
  LV0: 1,
};

function parseQuoteLevel(raw: string): ParsedQuoteLevel {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { summary: "—", entries: [] };
  }
  if (!trimmed.includes(";") && !trimmed.includes("|")) {
    return { summary: trimmed, entries: [] };
  }

  const entries: QuoteLevelEntry[] = trimmed
    .split(";")
    .map((seg) => seg.trim())
    .filter(Boolean)
    .map((seg) => {
      const colonIdx = seg.indexOf(":");
      const code = colonIdx >= 0 ? seg.slice(0, colonIdx).trim() : "";
      const body = colonIdx >= 0 ? seg.slice(colonIdx + 1).trim() : seg;
      const tokens = body
        .split("|")
        .map((t) => t.trim())
        .filter(Boolean);
      const level = tokens[tokens.length - 1] ?? body;
      return {
        code: code || tokens[0] || seg,
        level,
        raw: seg,
      };
    });

  if (entries.length === 0) {
    return { summary: trimmed, entries: [] };
  }

  let bestLevel = entries[0].level;
  let bestRank = QUOTE_LEVEL_RANK[bestLevel.toUpperCase()] ?? 0;
  for (const entry of entries) {
    const rank = QUOTE_LEVEL_RANK[entry.level.toUpperCase()] ?? 0;
    if (rank > bestRank) {
      bestRank = rank;
      bestLevel = entry.level;
    }
  }

  return { summary: bestLevel, entries };
}

export function SystemConnectView({
  authStatus,
  aiStatus,
  symbolNames,
  onOpenAuthModal,
  onResolveSymbolName,
  onDataChanged,
}: SystemConnectViewProps) {
  const [doctorLoading, setDoctorLoading] = useState(false);
  const [doctorError, setDoctorError] = useState<string | null>(null);
  const [doctorReport, setDoctorReport] = useState<DoctorReport | null>(null);

  const [testSymbol, setTestSymbol] = useState("600519.SH");
  const [notifyBusy, setNotifyBusy] = useState(false);
  const [notifyRes, setNotifyRes] = useState<NotifyTestResponse | null>(null);
  const [notifyError, setNotifyError] = useState<string | null>(null);

  const [seedInput, setSeedInput] = useState("");
  const [seedBusy, setSeedBusy] = useState(false);
  const [seedMsg, setSeedMsg] = useState<string | null>(null);

  const [regionBusy, setRegionBusy] = useState(false);

  const [aiModel, setAiModel] = useState(aiStatus?.model ?? "gemini-4-neon");
  const [aiThinking, setAiThinking] = useState(aiStatus?.thinking_level ?? "medium");
  const [aiBusy, setAiBusy] = useState(false);
  const [aiMsg, setAiMsg] = useState<{ tone: "ok" | "err"; text: string } | null>(null);

  useEffect(() => {
    if (aiStatus?.model) setAiModel(aiStatus.model);
    if (aiStatus?.thinking_level) setAiThinking(aiStatus.thinking_level);
  }, [aiStatus?.model, aiStatus?.thinking_level]);

  const handleSaveAiConfig = async () => {
    if (!aiModel.trim()) return;
    setAiBusy(true);
    setAiMsg(null);
    try {
      const updated = await api.updateAiConfig({
        model: aiModel.trim(),
        thinking_level: aiThinking,
      });
      setAiMsg({
        tone: "ok",
        text: `已保存并热生效：${updated.model} (${updated.thinking_level})，三端共享 ~/.cairn/.env`,
      });
      onDataChanged();
    } catch (err) {
      setAiMsg({ tone: "err", text: err instanceof Error ? err.message : String(err) });
    } finally {
      setAiBusy(false);
    }
  };

  const handleRunDoctor = async () => {
    setDoctorLoading(true);
    setDoctorError(null);
    try {
      const rep = await api.runDoctor();
      setDoctorReport(rep);
      onDataChanged();
    } catch (err) {
      setDoctorError(err instanceof Error ? err.message : String(err));
    } finally {
      setDoctorLoading(false);
    }
  };

  const handleNotifyTest = async () => {
    setNotifyBusy(true);
    setNotifyError(null);
    setNotifyRes(null);
    try {
      const res = await api.sendTestNotification(testSymbol);
      setNotifyRes(res);
      onDataChanged();
    } catch (err) {
      setNotifyError(err instanceof Error ? err.message : String(err));
    } finally {
      setNotifyBusy(false);
    }
  };

  const handleSeedQuota = async () => {
    const syms = seedInput
      .split(/[,\s]+/)
      .map((s) => s.trim().toUpperCase())
      .filter(Boolean);
    if (syms.length === 0) return;
    setSeedBusy(true);
    setSeedMsg(null);
    try {
      const res = await api.seedQuota(syms);
      setSeedMsg(`已补登 ${res.added} 只标的到 ${res.month} 账本（当前 ${res.used}/${res.budget}）`);
      setSeedInput("");
      onDataChanged();
    } catch (err) {
      setSeedMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setSeedBusy(false);
    }
  };

  const handleChangeRegion = async (nextRegion: string) => {
    setRegionBusy(true);
    try {
      await api.updateConnectionPrefs({ region: nextRegion });
      onDataChanged();
    } finally {
      setRegionBusy(false);
    }
  };

  return (
    <div className="space-y-5">
      {/* Top 4 Action Cards: Connection, AI Engine Config, Notify Test, Quota Seed */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* Longbridge Connection Card */}
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 flex flex-col justify-between gap-4">
          <div className="space-y-2.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <Link2 className="w-4 h-4 text-cyan-400" />
                <h3 className="text-sm font-semibold text-slate-100">Longbridge 账户连接</h3>
              </div>
              <span
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold border ${
                  authStatus?.ready
                    ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/35"
                    : "bg-amber-500/15 text-amber-300 border-amber-500/35"
                }`}
              >
                {authStatus?.ready ? <CheckCircle2 className="w-3 h-3" /> : <AlertTriangle className="w-3 h-3" />}
                {authStatus?.ready ? "已就绪" : "待授权连接"}
              </span>
            </div>

            <div className="grid grid-cols-2 gap-2 text-xs font-mono-num">
              <div className="rounded-lg bg-slate-900/70 border border-slate-800 px-3 py-2">
                <div className="text-[10px] text-slate-500 font-sans">认证模式</div>
                <div className="text-slate-100 uppercase mt-0.5">{authStatus?.auth_mode ?? "oauth"}</div>
              </div>
              <div className="rounded-lg bg-slate-900/70 border border-slate-800 px-3 py-2">
                <div className="text-[10px] text-slate-500 font-sans">客户端凭证</div>
                <div className="text-slate-200 mt-0.5">{authStatus?.client_id_hint || "未注册"}</div>
              </div>
            </div>

            <div className="flex items-center justify-between gap-2 pt-1">
              <span className="text-[11px] text-slate-400">接入区域节点</span>
              <Select
                className="w-40"
                align="right"
                disabled={regionBusy}
                value={authStatus?.region ?? "auto"}
                options={REGION_OPTIONS}
                onChange={(val) => void handleChangeRegion(val)}
                buttonClassName="px-2.5 py-1 font-mono-num"
                ariaLabel="接入区域节点"
              />
            </div>
          </div>

          <button
            type="button"
            onClick={onOpenAuthModal}
            className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-gradient-to-r from-cyan-500 to-emerald-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:brightness-110 transition cursor-pointer"
          >
            <ShieldCheck className="w-4 h-4" />
            {authStatus?.ready ? "管理授权 / 切换 Token 模式" : "一键注册并授权连接 Longbridge"}
          </button>
        </div>

        {/* AI Engine & Model Configuration Card */}
        <div className="rounded-xl border border-indigo-500/25 bg-[#0d1424] p-4 flex flex-col justify-between gap-3">
          <div className="space-y-2.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <BrainCircuit className="w-4 h-4 text-indigo-400" />
                <h3 className="text-sm font-semibold text-slate-100">AI 引擎与模型配置</h3>
              </div>
              <span
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold border ${
                  aiStatus?.configured
                    ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/35"
                    : "bg-amber-500/15 text-amber-300 border-amber-500/35"
                }`}
              >
                {aiStatus?.configured ? <CheckCircle2 className="w-3 h-3" /> : <AlertTriangle className="w-3 h-3" />}
                {aiStatus?.provider_label ?? "Gemini"} · {aiStatus?.configured ? "已就绪" : "未配密钥"}
              </span>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <div className="sm:col-span-2">
                <label className="block text-[11px] text-slate-400 mb-1">默认模型（支持下拉或自定义输入）</label>
                <input
                  list="cairn-ai-models"
                  value={aiModel}
                  onChange={(e) => setAiModel(e.target.value)}
                  placeholder="如 gemini-4-neon"
                  className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-1.5 text-xs text-slate-100 font-mono-num focus:border-indigo-400 focus:outline-none"
                />
                <datalist id="cairn-ai-models">
                  {(aiStatus?.available_models ?? ["gemini-4-neon", "gemini-4-argon", "gemini-3.8-flash"]).map((m) => (
                    <option key={m} value={m} />
                  ))}
                </datalist>
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">推理思考档位</label>
                <select
                  value={aiThinking}
                  onChange={(e) => setAiThinking(e.target.value)}
                  className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 font-mono-num focus:border-indigo-400 focus:outline-none"
                >
                  {(aiStatus?.available_thinking_levels ?? ["low", "medium", "high", "off"]).map((lv) => (
                    <option key={lv} value={lv}>
                      {lv}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <p className="text-[11px] text-slate-500 leading-relaxed">
              写入 <code className="text-slate-300">~/.cairn/.env</code> 并热生效，与终端 <code className="text-slate-300">cairn ai config</code> 及飞书 <code className="text-slate-300">/ai</code> 卡片实时同步。
            </p>
          </div>

          <div className="space-y-2">
            {aiMsg && (
              <div
                className={`rounded-lg border px-3 py-1.5 text-[11px] ${
                  aiMsg.tone === "ok"
                    ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-200"
                    : "border-rose-500/35 bg-rose-500/10 text-rose-200"
                }`}
              >
                {aiMsg.text}
              </div>
            )}
            <button
              type="button"
              disabled={aiBusy || !aiModel.trim()}
              onClick={() => void handleSaveAiConfig()}
              className="w-full inline-flex items-center justify-center gap-2 rounded-lg border border-indigo-500/45 bg-indigo-500/20 px-4 py-2 text-xs font-semibold text-indigo-100 hover:bg-indigo-500/30 disabled:opacity-50 transition cursor-pointer"
            >
              {aiBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
              保存为三端默认 AI 模型
            </button>
          </div>
        </div>

        {/* Notify Channel Test Card */}
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 flex flex-col justify-between gap-3">
          <div className="space-y-2.5">
            <div className="flex items-center gap-2">
              <Bell className="w-4 h-4 text-emerald-400" />
              <h3 className="text-sm font-semibold text-slate-100">推送通道联调 (Notify Test)</h3>
            </div>
            <p className="text-[11px] text-slate-400 leading-relaxed">
              发送一条自检信号，同时验证终端日志、macOS 桌面通知与飞书自建应用交互卡片送达情况。
            </p>
            <div className="flex gap-2">
              <SymbolInput
                className="flex-1 min-w-0"
                inputClassName="py-1.5"
                value={testSymbol}
                symbolName={symbolNames?.[testSymbol.trim().toUpperCase()]}
                onChange={setTestSymbol}
                onSelectItem={(item) => {
                  if (item.name) onResolveSymbolName?.(item.symbol, item.name);
                }}
                onCatalogSynced={onDataChanged}
                placeholder="测试标的如 贵州茅台 / 600519.SH"
              />
              <button
                type="button"
                disabled={notifyBusy}
                onClick={() => void handleNotifyTest()}
                className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 text-xs font-medium text-emerald-200 hover:bg-emerald-500/25 disabled:opacity-50 transition cursor-pointer"
              >
                {notifyBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Send className="w-3.5 h-3.5" />}
                发送测试
              </button>
            </div>
          </div>

          {notifyRes && (
            <div className="rounded-lg border border-slate-800 bg-slate-900/70 p-2.5 text-[11px] space-y-1 font-mono-num">
              <div className="flex flex-wrap gap-1.5">
                {Object.entries(notifyRes.outcomes).map(([ch, ok]) => (
                  <span
                    key={ch}
                    className={`px-2 py-0.5 rounded border ${
                      ok
                        ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                        : "bg-rose-500/15 text-rose-300 border-rose-500/30"
                    }`}
                  >
                    {ch}: {ok ? "✓" : "✗"}
                  </span>
                ))}
              </div>
              {notifyRes.feishu_error && (
                <div className="text-rose-300 font-sans">{notifyRes.feishu_error}</div>
              )}
            </div>
          )}
          {notifyError && <div className="text-xs text-rose-300">{notifyError}</div>}
        </div>

        {/* Quota Seed Card */}
        <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 flex flex-col justify-between gap-3">
          <div className="space-y-2.5">
            <div className="flex items-center gap-2">
              <PlusCircle className="w-4 h-4 text-amber-400" />
              <h3 className="text-sm font-semibold text-slate-100">外部已查标的配额补登</h3>
            </div>
            <p className="text-[11px] text-slate-400 leading-relaxed">
              若本月已在 Longbridge App 或外部工具查询过某些标的的历史 K 线，可在此登记入本地月度账本，精准防 301607 超限。
            </p>
            <div className="flex gap-2">
              <input
                value={seedInput}
                onChange={(e) => setSeedInput(e.target.value.toUpperCase())}
                placeholder="如 700.HK, AAPL.US"
                className="flex-1 rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-1.5 text-xs text-slate-100 font-mono-num"
              />
              <button
                type="button"
                disabled={seedBusy || !seedInput.trim()}
                onClick={() => void handleSeedQuota()}
                className="inline-flex items-center gap-1 rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-xs font-medium text-amber-200 hover:bg-amber-500/25 disabled:opacity-50 transition cursor-pointer"
              >
                {seedBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : "登记"}
              </button>
            </div>
          </div>
          {seedMsg && (
            <div className="rounded-lg border border-slate-800 bg-slate-900/70 px-3 py-2 text-[11px] text-cyan-200">
              {seedMsg}
            </div>
          )}
        </div>
      </div>

      {/* Full Doctor Diagnostics Section */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 pb-3.5">
          <div className="flex items-center gap-2.5">
            <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-cyan-500/15 text-cyan-300 border border-cyan-500/30">
              <Stethoscope className="w-4 h-4" />
            </span>
            <div>
              <h3 className="text-sm font-semibold text-slate-100">系统全链路体检 (Doctor)</h3>
              <p className="text-[11px] text-slate-400">
                实时校验账户权限档位、已激活行情包、港/美/A 三地实时行情连通（不消耗历史 K 线配额）
              </p>
            </div>
          </div>
          <button
            type="button"
            disabled={doctorLoading}
            onClick={() => void handleRunDoctor()}
            className="inline-flex items-center gap-2 rounded-lg bg-cyan-500/20 border border-cyan-500/40 px-4 py-2 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/30 disabled:opacity-50 transition cursor-pointer"
          >
            {doctorLoading ? <Loader2 className="w-4 h-4 animate-spin" /> : <Activity className="w-4 h-4" />}
            {doctorLoading ? "体检探测中..." : "立即运行系统体检"}
          </button>
        </div>

        {doctorError && (
          <div className="flex items-start gap-2 rounded-lg border border-rose-500/35 bg-rose-500/10 px-3.5 py-2.5 text-xs text-rose-200">
            <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
            <span>{doctorError}</span>
          </div>
        )}

        {doctorReport ? (
          (() => {
            const parsedQuoteLevel = parseQuoteLevel(doctorReport.quote_level);
            return (
              <div className="space-y-4">
                <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                  <KpiCard
                    label="Member ID"
                    value={doctorReport.member_id}
                    sublabel={`体检于 ${formatIsoShort(doctorReport.checked_at)}`}
                    tone="accent"
                  />
                  <KpiCard
                    label="Quote Level"
                    value={parsedQuoteLevel.summary}
                    valueTitle={doctorReport.quote_level}
                    sublabel={
                      parsedQuoteLevel.entries.length > 0
                        ? `认证: ${doctorReport.auth_mode} · ${parsedQuoteLevel.entries.length} 路档位`
                        : `认证: ${doctorReport.auth_mode}`
                    }
                    tone="positive"
                  />
                  <KpiCard
                    label="月度配额账本"
                    value={`${doctorReport.quota.used} / ${doctorReport.quota.budget}`}
                    sublabel={`本地缓存 ${doctorReport.disk_usage_mb.toFixed(2)} MB`}
                  />
                  <KpiCard
                    label="安全执行模式"
                    value={doctorReport.execution_mode.toUpperCase()}
                    sublabel="A 股硬锁定只读"
                    tone="positive"
                  />
                </div>

                {parsedQuoteLevel.entries.length > 0 && (
                  <div className="rounded-lg border border-slate-800/80 bg-slate-900/45 px-3.5 py-2.5 space-y-2">
                    <div className="text-[11px] font-medium text-slate-400">
                      行情档位明细 ({parsedQuoteLevel.entries.length})
                    </div>
                    <div className="flex flex-wrap gap-1.5 font-mono-num text-[11px]">
                      {parsedQuoteLevel.entries.map((entry) => {
                        const lv = entry.level.toUpperCase();
                        const badgeCls =
                          lv === "LV2" || lv === "LV1"
                            ? "bg-emerald-500/12 text-emerald-300 border-emerald-500/30"
                            : lv === "BMP"
                            ? "bg-amber-500/12 text-amber-300 border-amber-500/30"
                            : "bg-slate-800/80 text-slate-400 border-slate-700/80";
                        return (
                          <span
                            key={`${entry.code}-${entry.raw}`}
                            title={entry.raw}
                            className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 ${badgeCls}`}
                          >
                            <span className="text-slate-300">{entry.code}</span>
                            <span className="font-semibold">{entry.level}</span>
                          </span>
                        );
                      })}
                    </div>
                  </div>
                )}

            {doctorReport.balances.length > 0 && (
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                {doctorReport.balances.map((b) => (
                  <div key={b.currency} className="rounded-lg border border-slate-800 bg-slate-900/60 px-3.5 py-2.5 font-mono-num text-xs">
                    <div className="text-[11px] text-slate-400">账户净资产 ({b.currency})</div>
                    <div className="text-base font-semibold text-slate-100 mt-0.5">{b.net_assets}</div>
                    <div className="text-[11px] text-slate-500 mt-1">
                      现金 {b.total_cash} · 购买力 {b.buy_power}
                    </div>
                  </div>
                ))}
              </div>
            )}
            {doctorReport.balance_warning && (
              <div className="text-xs text-amber-300/90 bg-amber-500/10 border border-amber-500/25 rounded-lg px-3 py-2">
                {doctorReport.balance_warning}
              </div>
            )}

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              {/* Packages Table */}
              <div className="rounded-lg border border-slate-800 overflow-hidden">
                <div className="px-3.5 py-2 bg-slate-900/70 border-b border-slate-800 text-xs font-semibold text-slate-200">
                  已激活 OpenAPI 行情权限 ({doctorReport.packages.length})
                </div>
                <table className="w-full text-left text-xs">
                  <thead className="bg-slate-900/40 text-[11px] text-slate-400 border-b border-slate-800">
                    <tr>
                      <th className="px-3 py-2">Key</th>
                      <th className="px-3 py-2">名称</th>
                      <th className="px-3 py-2">说明</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60">
                    {doctorReport.packages.map((p) => (
                      <tr key={p.key}>
                        <td className="px-3 py-2 font-mono-num text-cyan-300">{p.key}</td>
                        <td className="px-3 py-2 text-slate-200">{p.name}</td>
                        <td className="px-3 py-2 text-slate-400">{p.description}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              {/* Three-market Quote Probe */}
              <div className="rounded-lg border border-slate-800 overflow-hidden">
                <div className="px-3.5 py-2 bg-slate-900/70 border-b border-slate-800 text-xs font-semibold text-slate-200">
                  三地实时行情探针（0 历史配额消耗）
                </div>
                <table className="w-full text-left text-xs">
                  <thead className="bg-slate-900/40 text-[11px] text-slate-400 border-b border-slate-800">
                    <tr>
                      <th className="px-3 py-2">标的</th>
                      <th className="px-3 py-2 text-right">最新价</th>
                      <th className="px-3 py-2 text-right">成交量</th>
                      <th className="px-3 py-2">行情时间</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/60 font-mono-num">
                    {doctorReport.probe_quotes.map((q) => {
                      const qName = symbolNames?.[q.symbol.toUpperCase()];
                      return (
                        <tr key={q.symbol}>
                          <td className="px-3 py-2">
                            <span className="font-semibold text-slate-100">{q.symbol}</span>
                            {qName && (
                              <span className="ml-1.5 text-[11px] text-slate-400 font-sans">{qName}</span>
                            )}
                          </td>
                          <td className="px-3 py-2 text-right text-emerald-400">{q.last_done}</td>
                          <td className="px-3 py-2 text-right text-slate-300">{q.volume.toLocaleString()}</td>
                          <td className="px-3 py-2 text-slate-400 text-[11px]">{q.timestamp}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
            );
          })()
        ) : (
          <div className="rounded-lg border border-dashed border-slate-800 bg-slate-900/30 py-10 text-center text-xs text-slate-500">
            点击右上角「立即运行系统体检」检查 Longbridge 账户权限与港/美/A 三地行情连通状态
          </div>
        )}
      </div>
    </div>
  );
}
