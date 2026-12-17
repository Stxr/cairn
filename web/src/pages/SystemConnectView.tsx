import { useEffect, useState } from "react";
import QRCode from "qrcode";
import {
  Activity,
  AlertTriangle,
  Bell,
  CheckCircle2,
  Link2,
  Loader2,
  MessageSquare,
  Monitor,
  PlusCircle,
  QrCode,
  Radio,
  Save,
  Send,
  Settings2,
  ShieldCheck,
  Sparkles,
  Stethoscope,
  Unlink,
} from "lucide-react";
import { Alert } from "../components/ui/Alert";
import { FeishuTargetsPanel } from "../components/FeishuTargetsPanel";
import { KpiCard } from "../components/ui/KpiCard";
import { Select, type SelectOption } from "../components/ui/Select";
import { SymbolInput } from "../components/ui/SymbolInput";
import { toast } from "../components/ui/Toast";
import { api, formatIsoShort } from "../lib/api";
import type {
  AiStatus,
  AuthStatus,
  DoctorReport,
  Jin10StatusResponse,
  Jin10TestResponse,
  NotificationChannelItem,
  NotifyTestResponse,
  WeixinStatus,
} from "../types/api";

interface SystemConnectViewProps {
  authStatus: AuthStatus | null;
  symbolNames?: Record<string, string>;
  aiStatus?: AiStatus | null;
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
  symbolNames,
  aiStatus,
  onOpenAuthModal,
  onResolveSymbolName,
  onDataChanged,
}: SystemConnectViewProps) {
  const [doctorLoading, setDoctorLoading] = useState(false);
  const [doctorReport, setDoctorReport] = useState<DoctorReport | null>(null);

  const [testSymbol, setTestSymbol] = useState("600519.SH");
  const [notifyBusy, setNotifyBusy] = useState(false);
  const [notifyRes, setNotifyRes] = useState<NotifyTestResponse | null>(null);

  const [seedInput, setSeedInput] = useState("");
  const [seedBusy, setSeedBusy] = useState(false);

  const [regionBusy, setRegionBusy] = useState(false);
  const [tushareBusy, setTushareBusy] = useState(false);
  const tushareEnabled = authStatus?.tushare_enabled ?? true;
  const tushareTokenConfigured = authStatus?.tushare_token_configured ?? false;

  const handleToggleTushare = async (nextEnabled: boolean) => {
    setTushareBusy(true);
    try {
      await api.updateTushareConfig(nextEnabled);
      toast.success(
        nextEnabled ? "已启用 Tushare 数据源" : "已关闭 Tushare，全局切换至 Longbridge 备用模式",
        {
          description: nextEnabled
            ? "日线与深度历史将优先走 Tushare · ~/.cairn/.env 已热更新"
            : "不再请求 Tushare，自动走 Longbridge HTTP + 动态前复权反推",
        }
      );
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "切换 Tushare 开关失败");
    } finally {
      setTushareBusy(false);
    }
  };

  const [aiModel, setAiModel] = useState(aiStatus?.model ?? "gemini-4-neon");
  const [aiThinking, setAiThinking] = useState(aiStatus?.thinking_level ?? "medium");
  const [aiBusy, setAiBusy] = useState(false);

  // Unified Notification Channels (Feishu / Weixin / macOS)
  const [channels, setChannels] = useState<NotificationChannelItem[]>([]);
  const [channelBusyKey, setChannelBusyKey] = useState<string | null>(null);

  // Feishu inline credentials form
  const [feishuFormOpen, setFeishuFormOpen] = useState(false);
  const [feishuAppId, setFeishuAppId] = useState("");
  const [feishuAppSecret, setFeishuAppSecret] = useState("");
  const [feishuReceiveId, setFeishuReceiveId] = useState("");
  const [feishuBusy, setFeishuBusy] = useState(false);

  // Native Weixin iLink channel state
  const [wxStatus, setWxStatus] = useState<WeixinStatus | null>(null);
  const [wxQrDataUrl, setWxQrDataUrl] = useState<string | null>(null);
  const [wxBusy, setWxBusy] = useState(false);
  const [wxVerifyCode, setWxVerifyCode] = useState("");

  // Jin10 MCP financial data state
  const [jin10Status, setJin10Status] = useState<Jin10StatusResponse | null>(null);
  const [jin10TokenInput, setJin10TokenInput] = useState("");
  const [jin10UrlInput, setJin10UrlInput] = useState("https://mcp.jin10.com/mcp");
  const [jin10BudgetInput, setJin10BudgetInput] = useState("1450");
  const [jin10Busy, setJin10Busy] = useState(false);
  const [jin10TestBusy, setJin10TestBusy] = useState(false);
  const [jin10TestRes, setJin10TestRes] = useState<Jin10TestResponse | null>(null);

  const loadJin10Status = async () => {
    try {
      const st = await api.getJin10Status();
      setJin10Status(st);
      setJin10UrlInput(st.server_url || "https://mcp.jin10.com/mcp");
      setJin10BudgetInput(String(st.daily_budget_per_tool || 1450));
    } catch {
      // Ignore transient load error
    }
  };

  const handleToggleJin10 = async (nextEnabled: boolean) => {
    setJin10Busy(true);
    try {
      const st = await api.updateJin10Config({ enabled: nextEnabled });
      setJin10Status(st);
      toast.success(nextEnabled ? "已启用金十数据 MCP" : "已停用金十数据 MCP");
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "切换金十 MCP 状态失败");
    } finally {
      setJin10Busy(false);
    }
  };

  const handleSaveJin10Config = async () => {
    setJin10Busy(true);
    try {
      const parsedBudget = Number(jin10BudgetInput);
      const st = await api.updateJin10Config({
        token: jin10TokenInput.trim() || undefined,
        server_url: jin10UrlInput.trim() || undefined,
        daily_budget: Number.isFinite(parsedBudget) ? parsedBudget : undefined,
      });
      setJin10Status(st);
      setJin10TokenInput("");
      toast.success("金十数据 MCP 配置已保存并热生效", {
        description: `协议 ${st.protocol_version} · 单工具安全上限 ${st.daily_budget_per_tool}/日`,
      });
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存金十 MCP 配置失败");
    } finally {
      setJin10Busy(false);
    }
  };

  const handleTestJin10 = async () => {
    setJin10TestBusy(true);
    try {
      const res = await api.testJin10Connection();
      setJin10TestRes(res);
      toast.success("金十数据 MCP 连通正常", {
        description: `协议 ${res.protocol_version} · ${res.tools_count} 工具 · ${res.quote_codes_count} 品种 · ${res.latency_ms}ms`,
      });
      void loadJin10Status();
    } catch (err) {
      setJin10TestRes(null);
      toast.error(err instanceof Error ? err.message : "金十 MCP 连通测试失败");
    } finally {
      setJin10TestBusy(false);
    }
  };

  const loadChannelsAndWeixin = async () => {
    try {
      const [chRes, wx] = await Promise.all([api.getChannels(), api.getWeixinStatus()]);
      setChannels(chRes.channels);
      setWxStatus(wx);
    } catch {
      // Ignore transient poll errors
    }
  };

  useEffect(() => {
    void loadChannelsAndWeixin();
    void loadJin10Status();
  }, []);

  // Generate QR code locally in-browser (never sends QR URL to any third-party server)
  useEffect(() => {
    const qrUrl = wxStatus?.qr_login?.qrcode_url;
    const st = wxStatus?.qr_login?.status;
    if (!qrUrl || (st !== "waiting_scan" && st !== "scanned" && st !== "need_verifycode")) {
      setWxQrDataUrl(null);
      return;
    }
    let cancelled = false;
    QRCode.toDataURL(qrUrl, { width: 200, margin: 2 })
      .then((url) => {
        if (!cancelled) setWxQrDataUrl(url);
      })
      .catch(() => {
        if (!cancelled) setWxQrDataUrl(null);
      });
    return () => {
      cancelled = true;
    };
  }, [wxStatus?.qr_login?.qrcode_url, wxStatus?.qr_login?.status]);

  // Poll Weixin QR login status while waiting for scan/confirmation
  useEffect(() => {
    const st = wxStatus?.qr_login?.status;
    if (st !== "waiting_scan" && st !== "scanned" && st !== "need_verifycode") return;
    const timer = window.setInterval(() => {
      api
        .getWeixinStatus()
        .then((next) => {
          setWxStatus(next);
          if (next.connected && next.qr_login.status === "confirmed") {
            toast.success("微信通道扫码绑定成功！", {
              description: "建议现在在微信里给机器人发一句 /status 激活推送会话",
            });
            void loadChannelsAndWeixin();
            onDataChanged();
          }
        })
        .catch(() => {});
    }, 1500);
    return () => window.clearInterval(timer);
  }, [wxStatus?.qr_login?.status, onDataChanged]);

  const handleToggleChannel = async (key: string, enabled: boolean) => {
    setChannelBusyKey(key);
    try {
      const res = await api.toggleChannel(key, enabled);
      setChannels(res.channels);
      toast.success(`已${enabled ? "启用" : "停用"}通知渠道：${key}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "切换渠道开关失败");
    } finally {
      setChannelBusyKey(null);
    }
  };

  const handleSaveFeishuConfig = async () => {
    setFeishuBusy(true);
    try {
      const res = await api.updateFeishuChannelConfig({
        app_id: feishuAppId.trim() || undefined,
        app_secret: feishuAppSecret.trim() || undefined,
        receive_id: feishuReceiveId.trim() || undefined,
      });
      setChannels(res.channels);
      setFeishuAppSecret("");
      setFeishuFormOpen(false);
      toast.success("飞书渠道凭证已保存并热生效");
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存飞书凭证失败");
    } finally {
      setFeishuBusy(false);
    }
  };

  const handleStartWeixinQr = async (force = false) => {
    setWxBusy(true);
    try {
      const next = await api.startWeixinLogin(force);
      setWxStatus(next);
      setWxVerifyCode("");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "获取微信登录二维码失败");
    } finally {
      setWxBusy(false);
    }
  };

  const handleSubmitWxVerify = async () => {
    if (!wxVerifyCode.trim()) return;
    setWxBusy(true);
    try {
      const next = await api.submitWeixinVerifyCode(wxVerifyCode.trim());
      setWxStatus(next);
      setWxVerifyCode("");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "提交配对码失败");
    } finally {
      setWxBusy(false);
    }
  };

  const handleLogoutWeixin = async () => {
    setWxBusy(true);
    try {
      const next = await api.logoutWeixin();
      setWxStatus(next);
      setWxQrDataUrl(null);
      await loadChannelsAndWeixin();
      toast.info("已解绑微信通道");
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "解绑失败");
    } finally {
      setWxBusy(false);
    }
  };

  const feishuChannel = channels.find((c) => c.key === "feishu");
  const weixinChannel = channels.find((c) => c.key === "weixin");
  const macosChannel = channels.find((c) => c.key === "macos");

  useEffect(() => {
    if (aiStatus?.model) setAiModel(aiStatus.model);
    if (aiStatus?.thinking_level) setAiThinking(aiStatus.thinking_level);
  }, [aiStatus?.model, aiStatus?.thinking_level]);

  const handleSaveAiConfig = async () => {
    if (!aiModel.trim()) return;
    setAiBusy(true);
    try {
      const updated = await api.updateAiConfig({
        model: aiModel.trim(),
        thinking_level: aiThinking,
      });
      toast.success("已保存并热生效三端默认 AI 模型", {
        description: `${updated.model} (${updated.thinking_level}) · 三端共享 ~/.cairn/.env`,
      });
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setAiBusy(false);
    }
  };

  const handleRunDoctor = async () => {
    setDoctorLoading(true);
    try {
      const rep = await api.runDoctor();
      setDoctorReport(rep);
      toast.success("系统全链路体检完成", {
        description: `Member ${rep.member_id} · ${rep.packages.length} 个已激活行情包`,
      });
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setDoctorLoading(false);
    }
  };

  const handleNotifyTest = async () => {
    setNotifyBusy(true);
    setNotifyRes(null);
    try {
      const res = await api.sendTestNotification(testSymbol);
      setNotifyRes(res);
      const summary = Object.entries(res.outcomes)
        .map(([k, ok]) => `${k}:${ok ? "✓" : "✗"}`)
        .join(" · ");
      if (res.feishu_error || res.weixin_error) {
        const errs = [
          res.feishu_error ? `飞书: ${res.feishu_error}` : null,
          res.weixin_error ? `微信: ${res.weixin_error}` : null,
        ]
          .filter(Boolean)
          .join(" | ");
        toast.warning(`测试发送完成 (${summary})`, {
          description: errs,
        });
      } else {
        toast.success(`测试信号已送达 (${summary})`);
      }
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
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
    try {
      const res = await api.seedQuota(syms);
      toast.success(`已补登 ${res.added} 只标的至 ${res.month} 账本`, {
        description: `当前月度配额 ${res.used} / ${res.budget}`,
      });
      setSeedInput("");
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
    } finally {
      setSeedBusy(false);
    }
  };

  const handleChangeRegion = async (nextRegion: string) => {
    setRegionBusy(true);
    try {
      await api.updateConnectionPrefs({ region: nextRegion });
      toast.success(`已切换接入节点为 ${nextRegion}`);
      onDataChanged();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : String(err));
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

            <div className="flex items-center justify-between gap-2 pt-1 border-t border-slate-800/70">
              <div>
                <div className="text-[11px] text-slate-300">启用 Tushare 数据源</div>
                <div className="text-[10px] text-slate-500">
                  {tushareEnabled
                    ? tushareTokenConfigured
                      ? "日线优先 Tushare（关闭则全走 Longbridge + 备用动态前复权）"
                      : "未检测到 TUSHARE_TOKEN，当前自动走 Longbridge"
                    : "已停用 · 全面走 Longbridge HTTP + 备用动态前复权"}
                </div>
              </div>
              <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-200 cursor-pointer select-none shrink-0">
                <input
                  type="checkbox"
                  checked={tushareEnabled}
                  disabled={tushareBusy}
                  onChange={(e) => void handleToggleTushare(e.target.checked)}
                  className="h-4 w-4 rounded border-slate-600 bg-slate-900 accent-cyan-400 cursor-pointer"
                />
                <span>{tushareEnabled ? "启用" : "停用"}</span>
              </label>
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
                <Sparkles className="w-4 h-4 text-indigo-400" />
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
                <label className="block text-[11px] text-slate-400 mb-1">默认模型（支持搜索或自定义输入）</label>
                <Select
                  value={aiModel}
                  options={(aiStatus?.available_models ?? ["gemini-4-neon", "gemini-4-argon", "gemini-3.8-flash"]).map((m) => ({
                    value: m,
                    label: m,
                  }))}
                  onChange={setAiModel}
                  searchable
                  allowCustomValue
                  recentStorageKey="cairn.recent.ai_models.v1"
                  maxRecent={4}
                  recentCompact
                  showRecentHint={false}
                  placeholder="如 gemini-4-neon"
                  searchPlaceholder="搜索或输入自定义模型名..."
                  buttonClassName="px-2.5 py-1.5 font-mono-num"
                  ariaLabel="默认模型"
                />
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">推理思考档位</label>
                <Select
                  value={aiThinking}
                  options={(aiStatus?.available_thinking_levels ?? ["low", "medium", "high", "off"]).map((lv) => ({
                    value: lv,
                    label: lv,
                  }))}
                  onChange={setAiThinking}
                  buttonClassName="px-2.5 py-1.5 font-mono-num"
                  ariaLabel="推理思考档位"
                />
              </div>
            </div>

            <p className="text-[11px] text-slate-500 leading-relaxed">
              写入 <code className="text-slate-300">~/.cairn/.env</code> 并热生效，与终端 <code className="text-slate-300">cairn ai config</code> 及飞书 <code className="text-slate-300">/ai</code> 卡片实时同步。
            </p>
          </div>

          <div className="space-y-2">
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
        </div>
      </div>

      {/* Jin10 Financial Data MCP Configuration & Daily Quota Card */}
      <div className="rounded-xl border border-amber-500/25 bg-[#0d1424] p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800/80 pb-3.5">
          <div className="flex items-center gap-2.5">
            <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-amber-500/15 text-amber-300 border border-amber-500/30">
              <Radio className="w-4 h-4" />
            </span>
            <div>
              <h3 className="text-sm font-semibold text-slate-100">金十数据 MCP（财经快讯 / 深度资讯 / 本周日历 / 宏观行情）</h3>
              <p className="text-[11px] text-slate-400">
                标准 MCP Streamable HTTP（协议 {jin10Status?.protocol_version ?? "2025-11-25"}）· 单工具官方上限 1500 次/日（北京时间 00:00 重置），自动融合 AI 研判与全球行情兜底
              </p>
            </div>
          </div>
          <div className="flex items-center gap-3">
            <span
              className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-semibold border ${
                jin10Status?.ready
                  ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/35"
                  : "bg-amber-500/15 text-amber-300 border-amber-500/35"
              }`}
            >
              {jin10Status?.ready ? <CheckCircle2 className="w-3 h-3" /> : <AlertTriangle className="w-3 h-3" />}
              {jin10Status?.ready ? "已就绪" : jin10Status?.configured ? "已停用" : "未配置 Token"}
            </span>
            <label className="inline-flex items-center gap-1.5 text-xs text-slate-200 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={jin10Status?.enabled ?? true}
                disabled={jin10Busy}
                onChange={(e) => void handleToggleJin10(e.target.checked)}
                className="h-4 w-4 rounded border-slate-600 bg-slate-900 accent-amber-400 cursor-pointer"
              />
              <span>{jin10Status?.enabled ? "启用" : "停用"}</span>
            </label>
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-12 gap-3">
          <div className="md:col-span-5">
            <label className="block text-[11px] text-slate-400 mb-1">
              Bearer Token {jin10Status?.token_hint ? `（当前已保存: ${jin10Status.token_hint}，留空保持不变）` : "（写入 ~/.cairn/.env，绝不回传明文）"}
            </label>
            <input
              type="password"
              value={jin10TokenInput}
              onChange={(e) => setJin10TokenInput(e.target.value)}
              placeholder="输入新的 sk-… Bearer Token（留空不改）"
              className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-1.5 text-xs text-slate-100 font-mono-num focus:border-amber-400 focus:outline-none"
            />
          </div>
          <div className="md:col-span-4">
            <label className="block text-[11px] text-slate-400 mb-1">MCP Server URL</label>
            <input
              value={jin10UrlInput}
              onChange={(e) => setJin10UrlInput(e.target.value)}
              className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-1.5 text-xs text-slate-100 font-mono-num focus:border-amber-400 focus:outline-none"
            />
          </div>
          <div className="md:col-span-3">
            <label className="block text-[11px] text-slate-400 mb-1">单工具安全日限（≤1500）</label>
            <input
              type="number"
              min={10}
              max={1500}
              value={jin10BudgetInput}
              onChange={(e) => setJin10BudgetInput(e.target.value)}
              className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-1.5 text-xs text-slate-100 font-mono-num focus:border-amber-400 focus:outline-none"
            />
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={jin10Busy}
            onClick={() => void handleSaveJin10Config()}
            className="inline-flex items-center gap-1.5 rounded-lg bg-amber-500/20 border border-amber-500/40 px-3.5 py-1.5 text-xs font-semibold text-amber-100 hover:bg-amber-500/30 disabled:opacity-50 transition cursor-pointer"
          >
            {jin10Busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
            保存并热生效
          </button>
          <button
            type="button"
            disabled={jin10TestBusy || !jin10Status?.ready}
            onClick={() => void handleTestJin10()}
            className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500/15 border border-cyan-500/35 px-3.5 py-1.5 text-xs font-semibold text-cyan-200 hover:bg-cyan-500/25 disabled:opacity-50 transition cursor-pointer"
          >
            {jin10TestBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Activity className="w-3.5 h-3.5" />}
            标准 MCP 连通测试（0 配额）
          </button>
          {jin10TestRes && (
            <span className="text-[11px] font-mono-num text-emerald-300">
              ✓ {jin10TestRes.tools_count} 工具 · {jin10TestRes.quote_codes_count} 品种 · {jin10TestRes.latency_ms}ms
            </span>
          )}
        </div>

        {jin10Status && (
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pt-1">
            {jin10Status.tools_quota.map((row) => {
              const pct = Math.min(100, Math.round((row.used / Math.max(1, row.budget)) * 100));
              return (
                <div
                  key={row.tool}
                  className="rounded-lg bg-slate-900/75 border border-slate-800 px-3 py-2 space-y-1"
                >
                  <div className="flex items-center justify-between text-[11px] font-mono-num">
                    <span className="text-slate-300">{row.tool}</span>
                    <span className="text-slate-400">
                      {row.used}/{row.budget}
                    </span>
                  </div>
                  <div className="h-1 rounded-full bg-slate-800 overflow-hidden">
                    <div
                      className={`h-full rounded-full ${
                        pct >= 85 ? "bg-rose-400" : pct >= 50 ? "bg-amber-400" : "bg-cyan-400"
                      }`}
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        )}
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
              <Alert tone="warning" compact>
                {doctorReport.balance_warning}
              </Alert>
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
                            {qName ? (
                              <>
                                <div className="font-semibold text-slate-100 font-sans">{qName}</div>
                                <div className="text-[11px] text-slate-500 font-mono-num">{q.symbol}</div>
                              </>
                            ) : (
                              <span className="font-semibold text-slate-100">{q.symbol}</span>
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

      {/* Unified Notification Channels Center (Feishu / Weixin / macOS) */}
      <div className="rounded-xl border border-slate-800/80 bg-[#0d1424] p-4 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Bell className="w-4 h-4 text-cyan-400" />
            <h3 className="text-sm font-semibold text-slate-100">消息通知渠道中心（独立 Render · 按需勾选）</h3>
          </div>
          <span className="text-[11px] text-slate-400">
            勾选即启用全局默认推送；也可在「实时监控」中为单条策略单独指定渠道
          </span>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
          {/* 1. Feishu Channel Card */}
          <div className="rounded-xl border border-sky-500/25 bg-slate-950/50 p-4 flex flex-col justify-between gap-3">
            <div className="space-y-2.5">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Send className="w-4 h-4 text-sky-400" />
                  <div>
                    <div className="text-sm font-semibold text-slate-100">飞书通道</div>
                    <div className="text-[10px] text-slate-500">{feishuChannel?.render_format ?? "飞书 Card 2.0 交互卡片"}</div>
                  </div>
                </div>
                <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-200 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={feishuChannel?.enabled ?? true}
                    disabled={channelBusyKey === "feishu"}
                    onChange={(e) => void handleToggleChannel("feishu", e.target.checked)}
                    className="h-4 w-4 rounded border-slate-600 bg-slate-900 accent-sky-400 cursor-pointer"
                  />
                  <span>{feishuChannel?.enabled ?? true ? "已启用" : "已停用"}</span>
                </label>
              </div>

              <div className="rounded-lg bg-slate-900/70 border border-slate-800 px-3 py-2 text-[11px] space-y-1">
                <div className="flex items-center justify-between">
                  <span className="text-slate-400">连接状态</span>
                  <span className={feishuChannel?.ready ? "text-emerald-300 font-semibold" : "text-amber-300"}>
                    {feishuChannel?.ready ? "已就绪" : "待配置凭证"}
                  </span>
                </div>
                <div className="text-slate-300 font-mono-num truncate">{feishuChannel?.summary ?? "—"}</div>
                <div className="text-[10px] text-slate-500">
                  飞书开放平台基于企业自建应用凭证接入（支持 Card 2.0 卡片与斜杠指令，不提供免建应用个人扫码）
                </div>
              </div>

              {feishuFormOpen && (
                <div className="space-y-2 rounded-lg border border-sky-500/30 bg-slate-900/70 p-2.5 text-xs">
                  <input
                    type="text"
                    value={feishuAppId}
                    onChange={(e) => setFeishuAppId(e.target.value)}
                    placeholder="App ID (cli_xxx，留空保持不变)"
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-[11px] font-mono-num text-slate-100"
                  />
                  <input
                    type="password"
                    value={feishuAppSecret}
                    onChange={(e) => setFeishuAppSecret(e.target.value)}
                    placeholder="App Secret（留空保持不变）"
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-[11px] font-mono-num text-slate-100"
                  />
                  <input
                    type="text"
                    value={feishuReceiveId}
                    onChange={(e) => setFeishuReceiveId(e.target.value)}
                    placeholder="默认接收人 open_id 或 chat_id（支持逗号分隔多目标）"
                    className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-[11px] font-mono-num text-slate-100"
                  />
                  <div className="flex justify-end gap-2">
                    <button
                      type="button"
                      onClick={() => setFeishuFormOpen(false)}
                      className="rounded border border-slate-700 px-2.5 py-1 text-[11px] text-slate-300 cursor-pointer"
                    >
                      取消
                    </button>
                    <button
                      type="button"
                      disabled={feishuBusy}
                      onClick={() => void handleSaveFeishuConfig()}
                      className="inline-flex items-center gap-1 rounded bg-sky-500 px-2.5 py-1 text-[11px] font-semibold text-slate-950 cursor-pointer"
                    >
                      {feishuBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Save className="w-3 h-3" />}
                      保存热生效
                    </button>
                  </div>
                </div>
              )}
            </div>

            <button
              type="button"
              onClick={() => setFeishuFormOpen((v) => !v)}
              className="w-full inline-flex items-center justify-center gap-1.5 rounded-lg border border-sky-500/40 bg-sky-500/15 px-3 py-2 text-xs font-medium text-sky-200 hover:bg-sky-500/25 transition cursor-pointer"
            >
              <Settings2 className="w-3.5 h-3.5" />
              {feishuFormOpen ? "收起凭证配置" : "配置飞书自建应用凭证"}
            </button>
          </div>

          {/* 2. Weixin Channel Card */}
          <div className="rounded-xl border border-emerald-500/25 bg-slate-950/50 p-4 flex flex-col justify-between gap-3">
            <div className="space-y-2.5">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <MessageSquare className="w-4 h-4 text-emerald-400" />
                  <div>
                    <div className="text-sm font-semibold text-slate-100">微信通道（原生扫码）</div>
                    <div className="text-[10px] text-slate-500">{weixinChannel?.render_format ?? "微信卡片风 Markdown"}</div>
                  </div>
                </div>
                <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-200 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={weixinChannel?.enabled ?? true}
                    disabled={channelBusyKey === "weixin"}
                    onChange={(e) => void handleToggleChannel("weixin", e.target.checked)}
                    className="h-4 w-4 rounded border-slate-600 bg-slate-900 accent-emerald-400 cursor-pointer"
                  />
                  <span>{weixinChannel?.enabled ?? true ? "已启用" : "已停用"}</span>
                </label>
              </div>

              <div className="rounded-lg bg-slate-900/70 border border-slate-800 px-3 py-2 text-[11px] space-y-1">
                <div className="flex items-center justify-between">
                  <span className="text-slate-400">绑定状态</span>
                  <span className={wxStatus?.connected ? "text-emerald-300 font-semibold" : "text-amber-300"}>
                    {wxStatus?.connected ? (wxStatus.polling ? "已绑定 · 在线" : "已绑定") : "未扫码绑定"}
                  </span>
                </div>
                <div className="text-slate-300 font-mono-num truncate">
                  {wxStatus?.connected
                    ? `${wxStatus.user_id_hint || "已连接"} · ${wxStatus.has_context_token ? "会话已激活" : "发 /status 激活"}`
                    : "直连腾讯 iLink 协议，无需 OpenClaw"}
                </div>
              </div>

              {wxQrDataUrl && (
                <div className="rounded-lg border border-emerald-500/30 bg-slate-900/70 p-2.5 flex flex-col items-center gap-2">
                  <img src={wxQrDataUrl} alt="微信扫码绑定二维码" className="w-40 h-40 rounded-lg bg-white p-1.5" />
                  <div className="text-[11px] text-emerald-300 text-center">
                    {wxStatus?.qr_login?.message || "请用手机微信扫一扫"}
                  </div>
                  {wxStatus?.qr_login?.needs_verify_code && (
                    <div className="flex items-center gap-1.5 w-full pt-1">
                      <input
                        type="text"
                        value={wxVerifyCode}
                        onChange={(e) => setWxVerifyCode(e.target.value)}
                        placeholder="输入手机显示的数字配对码"
                        className="flex-1 rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-100"
                      />
                      <button
                        type="button"
                        disabled={wxBusy || !wxVerifyCode.trim()}
                        onClick={() => void handleSubmitWxVerify()}
                        className="rounded bg-emerald-500 px-2.5 py-1 text-xs font-semibold text-slate-950 disabled:opacity-50 cursor-pointer"
                      >
                        提交
                      </button>
                    </div>
                  )}
                </div>
              )}

              {wxStatus?.poll_error && (
                <Alert tone="warning" compact>
                  {wxStatus.poll_error}
                </Alert>
              )}
            </div>

            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={wxBusy}
                onClick={() => void handleStartWeixinQr(true)}
                className="flex-1 inline-flex items-center justify-center gap-1.5 rounded-lg bg-gradient-to-r from-emerald-500 to-teal-500 px-3 py-2 text-xs font-semibold text-slate-950 hover:brightness-110 disabled:opacity-60 transition cursor-pointer"
              >
                {wxBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <QrCode className="w-3.5 h-3.5" />}
                {wxStatus?.connected ? "重新扫码绑定" : "生成微信二维码"}
              </button>
              {wxStatus?.connected && (
                <button
                  type="button"
                  disabled={wxBusy}
                  onClick={() => void handleLogoutWeixin()}
                  className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-2 text-xs text-slate-300 hover:border-rose-500/50 hover:text-rose-300 transition cursor-pointer"
                >
                  <Unlink className="w-3.5 h-3.5" />
                  解绑
                </button>
              )}
            </div>
          </div>

          {/* 3. macOS Desktop Notification Channel Card */}
          <div className="rounded-xl border border-slate-700/70 bg-slate-950/50 p-4 flex flex-col justify-between gap-3">
            <div className="space-y-2.5">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Monitor className="w-4 h-4 text-slate-300" />
                  <div>
                    <div className="text-sm font-semibold text-slate-100">macOS 桌面通知</div>
                    <div className="text-[10px] text-slate-500">{macosChannel?.render_format ?? "系统原生弹窗通知"}</div>
                  </div>
                </div>
                <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-200 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={macosChannel?.enabled ?? true}
                    disabled={channelBusyKey === "macos"}
                    onChange={(e) => void handleToggleChannel("macos", e.target.checked)}
                    className="h-4 w-4 rounded border-slate-600 bg-slate-900 accent-cyan-400 cursor-pointer"
                  />
                  <span>{macosChannel?.enabled ?? true ? "已启用" : "已停用"}</span>
                </label>
              </div>

              <div className="rounded-lg bg-slate-900/70 border border-slate-800 px-3 py-2 text-[11px] space-y-1">
                <div className="flex items-center justify-between">
                  <span className="text-slate-400">运行环境</span>
                  <span className={macosChannel?.ready ? "text-emerald-300 font-semibold" : "text-slate-400"}>
                    {macosChannel?.ready ? "本机可用" : "非 macOS 环境"}
                  </span>
                </div>
                <div className="text-slate-400">
                  支持清晰区分「🧪 测试 / 📋 快照 / 🟢 买入 / 🔴 卖出 / ⚠️ 告警」不同音效与标题前缀。
                </div>
              </div>
            </div>

            <button
              type="button"
              disabled={notifyBusy}
              onClick={() => void handleNotifyTest()}
              className="w-full inline-flex items-center justify-center gap-1.5 rounded-lg border border-cyan-500/40 bg-cyan-500/15 px-3 py-2 text-xs font-medium text-cyan-200 hover:bg-cyan-500/25 disabled:opacity-50 transition cursor-pointer"
            >
              {notifyBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Send className="w-3.5 h-3.5" />}
              向已勾选渠道发一条联调测试
            </button>
          </div>
        </div>

        {/* Feishu Multi-Group / Per-Strategy Routing Panel */}
        <FeishuTargetsPanel
          appConfigured={Boolean(feishuChannel?.detail?.app_configured)}
          testSymbol={testSymbol}
          onChannelsUpdated={(next) => setChannels(next)}
          onDataChanged={onDataChanged}
        />
      </div>
    </div>
  );
}
