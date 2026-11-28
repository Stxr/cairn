import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Copy,
  ExternalLink,
  KeyRound,
  Link2,
  Loader2,
  ShieldCheck,
  X,
} from "lucide-react";
import { api } from "../lib/api";
import { Select, type SelectOption } from "./ui/Select";
import type { AuthStatus } from "../types/api";

const MODAL_REGION_OPTIONS: SelectOption<string>[] = [
  { value: "auto", label: "自动探测" },
  { value: "cn", label: "CN 中国大陆" },
  { value: "hk", label: "HK 香港" },
  { value: "global", label: "Global 全球" },
];

interface AuthConnectModalProps {
  open: boolean;
  reasonMessage?: string | null;
  initialStatus?: AuthStatus | null;
  onClose: () => void;
  onAuthenticated: (status: AuthStatus) => void;
}

export function AuthConnectModal({
  open,
  reasonMessage,
  initialStatus,
  onClose,
  onAuthenticated,
}: AuthConnectModalProps) {
  const [modeTab, setModeTab] = useState<"oauth" | "token">("oauth");
  const [region, setRegion] = useState<string>(
    initialStatus?.region && initialStatus.region !== "auto" ? initialStatus.region : "global"
  );
  const [status, setStatus] = useState<AuthStatus | null>(initialStatus ?? null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  // Token form state
  const [appKey, setAppKey] = useState("");
  const [appSecret, setAppSecret] = useState("");
  const [accessToken, setAccessToken] = useState("");
  const [enableOvernight, setEnableOvernight] = useState(true);

  const openedUrlRef = useRef<string | null>(null);
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const pressedOutsideRef = useRef(false);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open) {
      if (!dlg.open) {
        dlg.showModal();
      }
    } else if (dlg.open) {
      dlg.close();
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    setError(null);
    api
      .getAuthStatus()
      .then((st) => {
        setStatus(st);
        if (st.region && st.region !== "auto") setRegion(st.region);
      })
      .catch(() => {});
  }, [open]);

  // Poll OAuth completion while waiting_authorization
  const waiting = status?.oauth_flow.status === "waiting_authorization";
  useEffect(() => {
    if (!open || !waiting) return;
    const timer = window.setInterval(async () => {
      try {
        const next = await api.getAuthStatus();
        setStatus(next);
        if (next.ready || next.oauth_flow.status === "authenticated") {
          window.clearInterval(timer);
          onAuthenticated(next);
        } else if (next.oauth_flow.status === "failed") {
          window.clearInterval(timer);
          setError(next.oauth_flow.error || "授权失败，请重试");
        }
      } catch {
        // ignore transient polling errors
      }
    }, 1500);
    return () => window.clearInterval(timer);
  }, [open, waiting, onAuthenticated]);

  const handleStartOAuth = async (forceReauth = false) => {
    setBusy(true);
    setError(null);
    try {
      const next = await api.startOAuth({
        region,
        client_name: "Cairn Quant",
        force_reauth: forceReauth,
      });
      setStatus(next);
      const url = next.oauth_flow.auth_url;
      if (next.ready || next.oauth_flow.status === "authenticated") {
        onAuthenticated(next);
      } else if (next.oauth_flow.status === "failed") {
        setError(next.oauth_flow.error || "OAuth 授权启动失败");
      } else if (url && openedUrlRef.current !== url) {
        openedUrlRef.current = url;
        window.open(url, "_blank", "noopener,noreferrer");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCancelOAuth = async () => {
    try {
      const next = await api.cancelOAuth();
      setStatus(next);
      openedUrlRef.current = null;
    } catch {
      // ignore
    }
  };

  const handleSaveToken = async () => {
    setBusy(true);
    setError(null);
    try {
      const next = await api.configureToken({
        app_key: appKey,
        app_secret: appSecret,
        access_token: accessToken,
        region: region === "auto" ? "" : region,
        enable_overnight: enableOvernight,
      });
      setStatus(next);
      onAuthenticated(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const authUrl = status?.oauth_flow.auth_url;

  const isPointerOutside = (e: React.PointerEvent<HTMLDialogElement>) => {
    const dlg = dialogRef.current;
    if (!dlg) return false;
    const r = dlg.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby="auth-connect-modal-title"
      {...({ closedby: "any" } as Record<string, string>)}
      onClose={() => {
        if (open) onClose();
      }}
      onPointerDown={(e) => {
        if (!("closedBy" in HTMLDialogElement.prototype)) {
          pressedOutsideRef.current = isPointerOutside(e);
        }
      }}
      onPointerUp={(e) => {
        if (!("closedBy" in HTMLDialogElement.prototype) && pressedOutsideRef.current && isPointerOutside(e)) {
          dialogRef.current?.close();
        }
        pressedOutsideRef.current = false;
      }}
      className="cairn-modal"
    >
      <div className="w-[min(32rem,calc(100vw-2rem))] rounded-2xl border border-slate-700/80 bg-[#0d1424] shadow-2xl shadow-black/60 overflow-hidden">
        {/* Modal Header */}
        <div className="flex items-center justify-between px-5 py-4 border-b border-slate-800/80 bg-slate-900/60">
          <div className="flex items-center gap-2.5">
            <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-cyan-500/15 text-cyan-300 border border-cyan-500/30">
              <Link2 className="w-4 h-4" />
            </span>
            <div>
              <h1 id="auth-connect-modal-title" className="text-sm font-semibold text-slate-100">
                连接 Longbridge OpenAPI
              </h1>
              <p className="text-[11px] text-slate-400">无需终端命令，直接在浏览器内完成注册与授权</p>
            </div>
          </div>
          <button
            type="button"
            aria-label="关闭连接弹窗"
            onClick={onClose}
            className="p-1.5 rounded-lg text-slate-400 hover:text-slate-100 hover:bg-slate-800 transition cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-5 space-y-4">
          {reasonMessage && (
            <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-200">
              {reasonMessage}
            </div>
          )}

          {/* Mode Tabs */}
          <div className="grid grid-cols-2 gap-1.5 rounded-xl bg-slate-900/90 p-1 border border-slate-800">
            <button
              type="button"
              onClick={() => setModeTab("oauth")}
              className={`inline-flex items-center justify-center gap-1.5 py-2 rounded-lg text-xs font-medium transition cursor-pointer ${
                modeTab === "oauth"
                  ? "bg-slate-800 text-cyan-300 shadow-sm"
                  : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <ShieldCheck className="w-3.5 h-3.5" />
              OAuth 2.0 一键授权（推荐）
            </button>
            <button
              type="button"
              onClick={() => setModeTab("token")}
              className={`inline-flex items-center justify-center gap-1.5 py-2 rounded-lg text-xs font-medium transition cursor-pointer ${
                modeTab === "token"
                  ? "bg-slate-800 text-cyan-300 shadow-sm"
                  : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <KeyRound className="w-3.5 h-3.5" />
              API Token 凭证模式
            </button>
          </div>

          {modeTab === "oauth" ? (
            <div className="space-y-4">
              <div>
                <label className="block text-[11px] font-medium text-slate-400 mb-1.5">
                  接入区域节点（国内网络拉取 A 股实时行情建议选 cn）
                </label>
                <div className="grid grid-cols-3 gap-2">
                  {[
                    { id: "global", label: "Global 全球" },
                    { id: "cn", label: "CN 中国大陆" },
                    { id: "hk", label: "HK 香港" },
                  ].map((item) => (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => setRegion(item.id)}
                      className={`py-2 px-3 rounded-lg border text-xs font-medium transition cursor-pointer ${
                        region === item.id
                          ? "bg-cyan-500/15 border-cyan-500/45 text-cyan-200"
                          : "bg-slate-900/80 border-slate-800 text-slate-400 hover:text-slate-200"
                      }`}
                    >
                      {item.label}
                    </button>
                  ))}
                </div>
              </div>

              {status?.oauth_flow.status === "waiting_authorization" && authUrl ? (
                <div className="rounded-xl border border-cyan-500/35 bg-cyan-500/10 p-4 space-y-3">
                  <div className="flex items-center gap-2 text-xs font-semibold text-cyan-200">
                    <Loader2 className="w-4 h-4 animate-spin text-cyan-400" />
                    正在等待你在 Longbridge 页面点击「同意授权」...
                  </div>
                  <p className="text-[11px] text-slate-300 leading-relaxed">
                    授权页已尝试在新标签页打开。若被浏览器拦截，请点击下方按钮手动打开；授权完成后本弹窗将自动关闭并继续执行。
                  </p>
                  <div className="flex flex-wrap items-center gap-2">
                    <a
                      href={authUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-500 px-3.5 py-2 text-xs font-semibold text-slate-950 hover:brightness-110 transition"
                    >
                      打开 Longbridge 授权页面
                      <ExternalLink className="w-3.5 h-3.5" />
                    </a>
                    <button
                      type="button"
                      onClick={() => {
                        void navigator.clipboard.writeText(authUrl);
                        setCopied(true);
                        window.setTimeout(() => setCopied(false), 1800);
                      }}
                      className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs text-slate-200 hover:bg-slate-800 transition cursor-pointer"
                    >
                      <Copy className="w-3.5 h-3.5" />
                      {copied ? "已复制链接" : "复制链接"}
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleCancelOAuth()}
                      className="ml-auto text-xs text-slate-400 hover:text-slate-200 cursor-pointer"
                    >
                      取消
                    </button>
                  </div>
                </div>
              ) : status?.ready ? (
                <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-4 flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2.5 text-xs text-emerald-200">
                    <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" />
                    <span>
                      已连接 Longbridge（{status.auth_mode.toUpperCase()} · {status.client_id_hint}）
                    </span>
                  </div>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleStartOAuth(true)}
                    className="text-xs text-cyan-300 hover:text-cyan-200 font-medium cursor-pointer"
                  >
                    重新授权
                  </button>
                </div>
              ) : (
                <div className="rounded-xl border border-slate-800 bg-slate-900/50 p-3.5 text-[11px] text-slate-400 leading-relaxed">
                  点击下方按钮后，Cairn 将自动完成：① 向 Longbridge 注册专属 OAuth 客户端并写入本地 <code className="text-slate-200">.env</code>（如尚未注册）；② 拉起安全浏览器授权并热生效，全程无需重启或操作终端。
                </div>
              )}

              {status?.oauth_flow.status !== "waiting_authorization" && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleStartOAuth(false)}
                  className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-gradient-to-r from-cyan-500 to-emerald-500 px-4 py-2.5 text-xs font-semibold text-slate-950 shadow-lg shadow-cyan-500/20 hover:brightness-110 disabled:opacity-60 transition cursor-pointer"
                >
                  {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Link2 className="w-4 h-4" />}
                  {busy ? "正在注册并生成授权链接..." : "一键注册并前往 Longbridge 授权"}
                </button>
              )}
            </div>
          ) : (
            <div className="space-y-3">
              <div className="rounded-lg border border-slate-800 bg-slate-900/50 px-3 py-2 text-[11px] text-slate-400">
                凭证将原子写入本地 <code className="text-slate-200">.env</code> 并立刻热生效，接口绝不回传明文密钥。
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">LONGBRIDGE_APP_KEY</label>
                <input
                  value={appKey}
                  onChange={(e) => setAppKey(e.target.value)}
                  placeholder="粘贴 App Key"
                  className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-2 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
                />
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">LONGBRIDGE_APP_SECRET</label>
                <input
                  type="password"
                  value={appSecret}
                  onChange={(e) => setAppSecret(e.target.value)}
                  placeholder="粘贴 App Secret"
                  className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-2 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
                />
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">LONGBRIDGE_ACCESS_TOKEN</label>
                <input
                  type="password"
                  value={accessToken}
                  onChange={(e) => setAccessToken(e.target.value)}
                  placeholder="粘贴 Access Token"
                  className="w-full rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-2 text-xs text-slate-100 font-mono-num focus:border-cyan-500 focus:outline-none"
                />
              </div>
              <div className="grid grid-cols-2 gap-2.5">
                <div>
                  <label className="block text-[11px] text-slate-400 mb-1">接入节点</label>
                  <Select
                    value={region}
                    options={MODAL_REGION_OPTIONS}
                    onChange={setRegion}
                    ariaLabel="接入节点"
                  />
                </div>
                <label className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-900/50 px-3 py-2 mt-4 cursor-pointer">
                  <span className="text-[11px] text-slate-300">美股夜盘行情</span>
                  <input
                    type="checkbox"
                    checked={enableOvernight}
                    onChange={(e) => setEnableOvernight(e.target.checked)}
                    className="accent-cyan-400"
                  />
                </label>
              </div>
              <button
                type="button"
                disabled={busy || !appKey.trim() || !appSecret.trim() || !accessToken.trim()}
                onClick={() => void handleSaveToken()}
                className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-gradient-to-r from-cyan-500 to-emerald-500 px-4 py-2.5 text-xs font-semibold text-slate-950 hover:brightness-110 disabled:opacity-50 transition cursor-pointer"
              >
                {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <KeyRound className="w-4 h-4" />}
                保存并热生效
              </button>
            </div>
          )}

          {error && (
            <div className="flex items-start gap-2 rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2.5 text-xs text-rose-200">
              <AlertTriangle className="w-4 h-4 text-rose-400 shrink-0 mt-0.5" />
              <span>{error}</span>
            </div>
          )}
        </div>
      </div>
    </dialog>
  );
}
