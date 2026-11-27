import { useState } from "react";
import {
  Activity,
  AlertTriangle,
  Bell,
  CheckCircle2,
  Link2,
  Loader2,
  PlusCircle,
  Send,
  ShieldCheck,
  Stethoscope,
} from "lucide-react";
import { KpiCard } from "../components/ui/KpiCard";
import { api, formatIsoShort } from "../lib/api";
import type { AuthStatus, DoctorReport, NotifyTestResponse } from "../types/api";

interface SystemConnectViewProps {
  authStatus: AuthStatus | null;
  onOpenAuthModal: () => void;
  onDataChanged: () => void;
}

export function SystemConnectView({
  authStatus,
  onOpenAuthModal,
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
      {/* Top 3 Action Cards: Connection, Notify Test, Quota Seed */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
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
              <select
                disabled={regionBusy}
                value={authStatus?.region ?? "auto"}
                onChange={(e) => void handleChangeRegion(e.target.value)}
                className="rounded-md border border-slate-700/80 bg-slate-900 px-2.5 py-1 text-xs text-slate-100 font-mono-num"
              >
                <option value="auto">auto (自动)</option>
                <option value="cn">cn (大陆直连)</option>
                <option value="hk">hk (香港)</option>
                <option value="global">global (全球)</option>
              </select>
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
              <input
                value={testSymbol}
                onChange={(e) => setTestSymbol(e.target.value.toUpperCase())}
                placeholder="测试标的如 600519.SH"
                className="flex-1 rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-1.5 text-xs text-slate-100 font-mono-num"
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
          <div className="space-y-4">
            <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
              <KpiCard label="Member ID" value={doctorReport.member_id} sublabel={`体检于 ${formatIsoShort(doctorReport.checked_at)}`} tone="accent" />
              <KpiCard label="Quote Level" value={doctorReport.quote_level} sublabel={`认证: ${doctorReport.auth_mode}`} tone="positive" />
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
                    {doctorReport.probe_quotes.map((q) => (
                      <tr key={q.symbol}>
                        <td className="px-3 py-2 font-semibold text-slate-100">{q.symbol}</td>
                        <td className="px-3 py-2 text-right text-emerald-400">{q.last_done}</td>
                        <td className="px-3 py-2 text-right text-slate-300">{q.volume.toLocaleString()}</td>
                        <td className="px-3 py-2 text-slate-400 text-[11px]">{q.timestamp}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        ) : (
          <div className="rounded-lg border border-dashed border-slate-800 bg-slate-900/30 py-10 text-center text-xs text-slate-500">
            点击右上角「立即运行系统体检」检查 Longbridge 账户权限与港/美/A 三地行情连通状态
          </div>
        )}
      </div>
    </div>
  );
}
