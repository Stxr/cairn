import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Bell,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  Send,
  Trash2,
  Users,
} from "lucide-react";
import { toast } from "./ui/Toast";
import { api } from "../lib/api";
import type {
  ConfiguredStrategy,
  FeishuBotChatItem,
  FeishuTargetItem,
  NotificationChannelItem,
} from "../types/api";

interface FeishuTargetsPanelProps {
  appConfigured: boolean;
  testSymbol?: string;
  onChannelsUpdated?: (channels: NotificationChannelItem[]) => void;
  onDataChanged?: () => void;
}

interface TargetDraft {
  name: string;
  enabled: boolean;
  receive_all: boolean;
  receive_ops_alerts: boolean;
  strategies: string[];
}

function draftFromItem(item: FeishuTargetItem): TargetDraft {
  return {
    name: item.name,
    enabled: item.enabled,
    receive_all: item.receive_all,
    receive_ops_alerts: item.receive_ops_alerts,
    strategies: [...item.strategies],
  };
}

function isDraftDirty(item: FeishuTargetItem, draft: TargetDraft | undefined): boolean {
  if (!draft) return false;
  if (draft.name.trim() !== item.name.trim()) return true;
  if (draft.enabled !== item.enabled) return true;
  if (draft.receive_all !== item.receive_all) return true;
  if (draft.receive_ops_alerts !== item.receive_ops_alerts) return true;
  if (draft.strategies.length !== item.strategies.length) return true;
  const a = [...draft.strategies].sort();
  const b = [...item.strategies].sort();
  return a.some((v, idx) => v !== b[idx]);
}

export function FeishuTargetsPanel({
  appConfigured,
  testSymbol = "600519.SH",
  onChannelsUpdated,
  onDataChanged,
}: FeishuTargetsPanelProps) {
  const [targets, setTargets] = useState<FeishuTargetItem[]>([]);
  const [drafts, setDrafts] = useState<Record<string, TargetDraft>>({});
  const [strategies, setStrategies] = useState<ConfiguredStrategy[]>([]);
  const [strategyLabels, setStrategyLabels] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(false);

  const [discoverBusy, setDiscoverBusy] = useState(false);
  const [discoveredChats, setDiscoveredChats] = useState<FeishuBotChatItem[] | null>(null);

  const [addFormOpen, setAddFormOpen] = useState(false);
  const [newReceiveId, setNewReceiveId] = useState("");
  const [newName, setNewName] = useState("");
  const [newStrategies, setNewStrategies] = useState<string[]>([]);
  const [newReceiveAll, setNewReceiveAll] = useState(false);
  const [addBusy, setAddBusy] = useState(false);

  const [savingId, setSavingId] = useState<string | null>(null);
  const [testingId, setTestingId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);

  const syncTargetsState = useCallback((nextTargets: FeishuTargetItem[]) => {
    setTargets(nextTargets);
    const nextDrafts: Record<string, TargetDraft> = {};
    for (const item of nextTargets) {
      nextDrafts[item.receive_id] = draftFromItem(item);
    }
    setDrafts(nextDrafts);
  }, []);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [tRes, sRes, metaRes] = await Promise.all([
        api.listFeishuTargets(),
        api.listMonitorStrategies(),
        api.getStrategies().catch(() => ({ builtins: [], objectives: [] })),
      ]);
      syncTargetsState(tRes.targets);
      setStrategies(sRes.strategies);
      const map: Record<string, string> = {};
      for (const m of metaRes.builtins ?? []) {
        map[m.type] = m.display_name || m.type;
      }
      setStrategyLabels(map);
    } catch {
      // Ignore transient initial load errors
    } finally {
      setLoading(false);
    }
  }, [syncTargetsState]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const configuredIds = useMemo(
    () => new Set(targets.map((t) => t.receive_id)),
    [targets]
  );

  const updateDraft = (receiveId: string, patch: Partial<TargetDraft>) => {
    setDrafts((prev) => {
      const base = prev[receiveId];
      if (!base) return prev;
      return { ...prev, [receiveId]: { ...base, ...patch } };
    });
  };

  const toggleDraftStrategy = (receiveId: string, strategyName: string) => {
    setDrafts((prev) => {
      const base = prev[receiveId];
      if (!base) return prev;
      const exists = base.strategies.includes(strategyName);
      const nextStrats = exists
        ? base.strategies.filter((s) => s !== strategyName)
        : [...base.strategies, strategyName];
      return { ...prev, [receiveId]: { ...base, strategies: nextStrats } };
    });
  };

  const handleDiscoverChats = async () => {
    setDiscoverBusy(true);
    try {
      const res = await api.discoverFeishuChats();
      setDiscoveredChats(res.chats);
      if (res.chats.length === 0) {
        toast.info("暂未发现机器人加入的飞书群聊", {
          description: "请先在飞书中将 Cairn 机器人拉进目标群后再点击拉取",
        });
      } else {
        toast.success(`已拉取 ${res.chats.length} 个机器人所在群聊`);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "拉取飞书群列表失败");
    } finally {
      setDiscoverBusy(false);
    }
  };

  const handleQuickAddChat = async (chat: FeishuBotChatItem) => {
    setSavingId(chat.chat_id);
    try {
      const res = await api.upsertFeishuTarget({
        receive_id: chat.chat_id,
        name: chat.name || chat.chat_id,
        receive_id_type: "chat_id",
        enabled: true,
        strategies: [],
        receive_all: false,
        receive_ops_alerts: false,
      });
      syncTargetsState(res.targets);
      onChannelsUpdated?.(res.channels);
      setDiscoveredChats((prev) =>
        prev ? prev.map((c) => (c.chat_id === chat.chat_id ? { ...c, already_configured: true } : c)) : prev
      );
      toast.success(`已添加群聊「${chat.name || chat.chat_id}」`, {
        description: "请勾选该群要接收的策略并点击「保存路由」",
      });
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "添加飞书群失败");
    } finally {
      setSavingId(null);
    }
  };

  const handleManualAdd = async () => {
    const rid = newReceiveId.trim();
    if (!rid) {
      toast.warning("请填写飞书 chat_id (oc_xxx) 或 open_id (ou_xxx)");
      return;
    }
    setAddBusy(true);
    try {
      const res = await api.upsertFeishuTarget({
        receive_id: rid,
        name: newName.trim(),
        enabled: true,
        strategies: newReceiveAll ? [] : newStrategies,
        receive_all: newReceiveAll,
        receive_ops_alerts: false,
      });
      syncTargetsState(res.targets);
      onChannelsUpdated?.(res.channels);
      setNewReceiveId("");
      setNewName("");
      setNewStrategies([]);
      setNewReceiveAll(false);
      setAddFormOpen(false);
      toast.success("已添加飞书定向推送目标并热生效");
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "添加飞书推送目标失败");
    } finally {
      setAddBusy(false);
    }
  };

  const handleSaveTarget = async (item: FeishuTargetItem) => {
    const draft = drafts[item.receive_id];
    if (!draft) return;
    setSavingId(item.receive_id);
    try {
      const res = await api.upsertFeishuTarget({
        receive_id: item.receive_id,
        name: draft.name.trim(),
        receive_id_type: item.receive_id_type,
        enabled: draft.enabled,
        strategies: draft.strategies,
        receive_all: draft.receive_all,
        receive_ops_alerts: draft.receive_ops_alerts,
      });
      syncTargetsState(res.targets);
      onChannelsUpdated?.(res.channels);
      toast.success(`已保存「${draft.name.trim() || item.receive_id_hint}」推送路由并热生效`);
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存飞书推送路由失败");
    } finally {
      setSavingId(null);
    }
  };

  const handleDeleteTarget = async (item: FeishuTargetItem) => {
    setDeletingId(item.receive_id);
    try {
      const res = await api.deleteFeishuTarget(item.receive_id);
      syncTargetsState(res.targets);
      onChannelsUpdated?.(res.channels);
      setDiscoveredChats((prev) =>
        prev ? prev.map((c) => (c.chat_id === item.receive_id ? { ...c, already_configured: false } : c)) : prev
      );
      toast.success(`已移除推送目标「${item.name || item.receive_id_hint}」`);
      onDataChanged?.();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "移除飞书推送目标失败");
    } finally {
      setDeletingId(null);
    }
  };

  const handleTestTarget = async (item: FeishuTargetItem) => {
    setTestingId(item.receive_id);
    try {
      const res = await api.sendTestNotification(testSymbol, ["feishu"], item.receive_id);
      if (res.feishu_error || !res.outcomes.feishu_app) {
        toast.warning(`目标「${item.name || item.receive_id_hint}」测试发送失败`, {
          description: res.feishu_error || "请检查机器人是否已加入该群且具备发送权限",
        });
      } else {
        toast.success(`已向「${item.name || item.receive_id_hint}」发送测试卡片`);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "发送定向测试失败");
    } finally {
      setTestingId(null);
    }
  };

  return (
    <div className="rounded-xl border border-sky-500/20 bg-slate-950/45 p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Users className="w-4 h-4 text-sky-400" />
          <div>
            <h4 className="text-xs font-semibold text-slate-100">
              飞书多群 / 定向策略推送路由
            </h4>
            <p className="text-[11px] text-slate-400">
              不同群聊可单独订阅指定策略（互不干扰），默认私聊仍可接收全部策略与运维告警
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={!appConfigured || discoverBusy}
            onClick={() => void handleDiscoverChats()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-sky-500/40 bg-sky-500/15 px-2.5 py-1.5 text-[11px] font-medium text-sky-200 hover:bg-sky-500/25 disabled:opacity-50 transition cursor-pointer"
          >
            {discoverBusy ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <RefreshCw className="w-3.5 h-3.5" />
            )}
            拉取机器人已加入群聊
          </button>
          <button
            type="button"
            onClick={() => setAddFormOpen((v) => !v)}
            className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-[11px] font-medium text-slate-200 hover:border-sky-500/40 transition cursor-pointer"
          >
            <Plus className="w-3.5 h-3.5" />
            {addFormOpen ? "收起" : "手动添加目标"}
          </button>
        </div>
      </div>

      {/* Discovered Feishu Group Chats */}
      {discoveredChats && discoveredChats.length > 0 && (
        <div className="rounded-lg border border-sky-500/30 bg-sky-950/20 p-3 space-y-2">
          <div className="flex items-center justify-between text-[11px]">
            <span className="text-sky-200 font-medium">
              发现机器人已加入的群聊（{discoveredChats.length} 个）
            </span>
            <button
              type="button"
              onClick={() => setDiscoveredChats(null)}
              className="text-slate-400 hover:text-slate-200 cursor-pointer"
            >
              关闭
            </button>
          </div>
          <div className="flex flex-wrap gap-2">
            {discoveredChats.map((chat) => {
              const added = chat.already_configured || configuredIds.has(chat.chat_id);
              return (
                <div
                  key={chat.chat_id}
                  className="inline-flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-950/80 px-2.5 py-1.5 text-[11px]"
                >
                  <div>
                    <div className="text-slate-100 font-medium">{chat.name || "未命名群聊"}</div>
                    <div className="text-[10px] font-mono-num text-slate-500">{chat.chat_id}</div>
                  </div>
                  {added ? (
                    <span className="rounded bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-[10px] text-emerald-300">
                      已在列表
                    </span>
                  ) : (
                    <button
                      type="button"
                      disabled={savingId === chat.chat_id}
                      onClick={() => void handleQuickAddChat(chat)}
                      className="inline-flex items-center gap-1 rounded bg-sky-500 px-2 py-1 text-[10px] font-semibold text-slate-950 hover:brightness-110 disabled:opacity-50 cursor-pointer"
                    >
                      {savingId === chat.chat_id ? (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      ) : (
                        <Plus className="w-3 h-3" />
                      )}
                      添加
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Manual Add Target Form */}
      {addFormOpen && (
        <div className="rounded-lg border border-slate-800 bg-slate-900/75 p-3 space-y-2.5 text-xs">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            <input
              type="text"
              value={newReceiveId}
              onChange={(e) => setNewReceiveId(e.target.value)}
              placeholder="飞书群 chat_id (oc_xxx) 或私聊 open_id (ou_xxx)"
              className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-[11px] font-mono-num text-slate-100"
            />
            <input
              type="text"
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder="备注名称（如：宏观交流群）"
              className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-[11px] text-slate-100"
            />
          </div>
          <div className="flex flex-wrap items-center gap-3 text-[11px] text-slate-300">
            <label className="inline-flex items-center gap-1.5 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={newReceiveAll}
                onChange={(e) => setNewReceiveAll(e.target.checked)}
                className="h-3.5 w-3.5 rounded border-slate-600 bg-slate-950 accent-sky-400 cursor-pointer"
              />
              <span>接收全部策略</span>
            </label>
            {!newReceiveAll && strategies.length > 0 && (
              <span className="text-slate-400">勾选该目标要接收的策略：</span>
            )}
          </div>
          {!newReceiveAll && strategies.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {strategies.map((st) => {
                const checked = newStrategies.includes(st.name);
                const label = strategyLabels[st.type] || st.type;
                return (
                  <label
                    key={st.name}
                    title={`${st.name} · ${st.symbols.join(", ")}`}
                    className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-[11px] cursor-pointer select-none transition ${
                      checked
                        ? "border-sky-500/60 bg-sky-500/15 text-sky-200"
                        : "border-slate-800 bg-slate-950/70 text-slate-400 hover:border-slate-700"
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() =>
                        setNewStrategies((prev) =>
                          prev.includes(st.name)
                            ? prev.filter((x) => x !== st.name)
                            : [...prev, st.name]
                        )
                      }
                      className="h-3 w-3 rounded accent-sky-400 cursor-pointer"
                    />
                    <span>{label}</span>
                    <span className="text-[10px] font-mono-num text-slate-500">
                      {st.symbols.slice(0, 2).join(",")}
                    </span>
                  </label>
                );
              })}
            </div>
          )}
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setAddFormOpen(false)}
              className="rounded border border-slate-700 px-2.5 py-1 text-[11px] text-slate-300 cursor-pointer"
            >
              取消
            </button>
            <button
              type="button"
              disabled={addBusy}
              onClick={() => void handleManualAdd()}
              className="inline-flex items-center gap-1 rounded bg-sky-500 px-3 py-1 text-[11px] font-semibold text-slate-950 disabled:opacity-50 cursor-pointer"
            >
              {addBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Save className="w-3 h-3" />}
              添加并热生效
            </button>
          </div>
        </div>
      )}

      {/* Target Cards */}
      {loading && targets.length === 0 ? (
        <div className="flex items-center gap-2 py-4 text-xs text-slate-400">
          <Loader2 className="w-3.5 h-3.5 animate-spin" />
          加载飞书推送目标中...
        </div>
      ) : targets.length === 0 ? (
        <div className="rounded-lg border border-dashed border-slate-800 px-3 py-4 text-center text-[11px] text-slate-500">
          尚未配置飞书推送目标。可先配置默认接收人，或点击右上角「拉取机器人已加入群聊」添加群组。
        </div>
      ) : (
        <div className="space-y-2.5">
          {targets.map((item) => {
            const draft = drafts[item.receive_id] ?? draftFromItem(item);
            const dirty = isDraftDirty(item, draft);
            const isChat = item.receive_id_type === "chat_id" || item.receive_id.startsWith("oc_");
            return (
              <div
                key={item.receive_id}
                className={`rounded-lg border p-3 space-y-2.5 transition ${
                  dirty
                    ? "border-amber-500/45 bg-slate-900/85"
                    : draft.enabled
                    ? "border-slate-800 bg-slate-900/60"
                    : "border-slate-800/60 bg-slate-950/40 opacity-65"
                }`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2 min-w-0">
                    <span
                      className={`px-1.5 py-0.5 rounded text-[10px] font-medium border ${
                        isChat
                          ? "border-sky-500/40 bg-sky-500/15 text-sky-300"
                          : "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                      }`}
                    >
                      {isChat ? "群聊" : "私聊"}
                    </span>
                    {item.is_default && (
                      <span className="px-1.5 py-0.5 rounded text-[10px] font-medium border border-indigo-500/40 bg-indigo-500/15 text-indigo-200">
                        默认 (.env)
                      </span>
                    )}
                    <input
                      type="text"
                      value={draft.name}
                      onChange={(e) => updateDraft(item.receive_id, { name: e.target.value })}
                      placeholder="目标名称"
                      className="rounded border border-transparent hover:border-slate-700 focus:border-sky-500/60 bg-transparent focus:bg-slate-950 px-1.5 py-0.5 text-xs font-semibold text-slate-100 focus:outline-none min-w-[120px]"
                    />
                    <span className="text-[10px] font-mono-num text-slate-500 select-all">
                      {item.receive_id}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <label className="inline-flex items-center gap-1 text-[11px] text-slate-300 cursor-pointer select-none">
                      <input
                        type="checkbox"
                        checked={draft.enabled}
                        onChange={(e) => updateDraft(item.receive_id, { enabled: e.target.checked })}
                        className="h-3.5 w-3.5 rounded accent-sky-400 cursor-pointer"
                      />
                      <span>{draft.enabled ? "启用" : "停用"}</span>
                    </label>
                    <button
                      type="button"
                      disabled={testingId === item.receive_id || !appConfigured}
                      onClick={() => void handleTestTarget(item)}
                      className="inline-flex items-center gap-1 rounded border border-slate-700 bg-slate-950 px-2 py-1 text-[10px] text-slate-300 hover:border-sky-500/50 hover:text-sky-200 disabled:opacity-50 cursor-pointer"
                      title="仅向该目标发送一条测试卡片（不打扰其他群）"
                    >
                      {testingId === item.receive_id ? (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      ) : (
                        <Send className="w-3 h-3" />
                      )}
                      测试
                    </button>
                    <button
                      type="button"
                      disabled={savingId === item.receive_id || !dirty}
                      onClick={() => void handleSaveTarget(item)}
                      className={`inline-flex items-center gap-1 rounded px-2.5 py-1 text-[10px] font-semibold transition cursor-pointer ${
                        dirty
                          ? "bg-sky-500 text-slate-950 hover:brightness-110"
                          : "border border-slate-800 bg-slate-950 text-slate-500 disabled:cursor-default"
                      }`}
                    >
                      {savingId === item.receive_id ? (
                        <Loader2 className="w-3 h-3 animate-spin" />
                      ) : (
                        <Save className="w-3 h-3" />
                      )}
                      {dirty ? "保存路由" : "已保存"}
                    </button>
                    {!item.is_default && (
                      <button
                        type="button"
                        disabled={deletingId === item.receive_id}
                        onClick={() => void handleDeleteTarget(item)}
                        className="inline-flex items-center gap-1 rounded border border-slate-800 bg-slate-950 px-2 py-1 text-[10px] text-slate-400 hover:border-rose-500/50 hover:text-rose-300 disabled:opacity-50 cursor-pointer"
                        title="移除该飞书推送目标"
                      >
                        {deletingId === item.receive_id ? (
                          <Loader2 className="w-3 h-3 animate-spin" />
                        ) : (
                          <Trash2 className="w-3 h-3" />
                        )}
                      </button>
                    )}
                  </div>
                </div>

                {/* Scope & Strategy Picker */}
                <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] pt-1 border-t border-slate-800/70">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-slate-400">推送范围:</span>
                    <div className="inline-flex rounded-md border border-slate-800 bg-slate-950 p-0.5 text-[10px]">
                      <button
                        type="button"
                        onClick={() => updateDraft(item.receive_id, { receive_all: true })}
                        className={`rounded px-2 py-0.5 transition cursor-pointer ${
                          draft.receive_all
                            ? "bg-sky-500/25 text-sky-200 font-semibold"
                            : "text-slate-400 hover:text-slate-200"
                        }`}
                      >
                        全部策略
                      </button>
                      <button
                        type="button"
                        onClick={() => updateDraft(item.receive_id, { receive_all: false })}
                        className={`rounded px-2 py-0.5 transition cursor-pointer ${
                          !draft.receive_all
                            ? "bg-sky-500/25 text-sky-200 font-semibold"
                            : "text-slate-400 hover:text-slate-200"
                        }`}
                      >
                        仅指定策略 ({draft.strategies.length})
                      </button>
                    </div>
                  </div>
                  <label className="inline-flex items-center gap-1 text-[11px] text-slate-400 cursor-pointer select-none">
                    <input
                      type="checkbox"
                      checked={draft.receive_ops_alerts}
                      onChange={(e) =>
                        updateDraft(item.receive_id, { receive_ops_alerts: e.target.checked })
                      }
                      className="h-3.5 w-3.5 rounded accent-amber-400 cursor-pointer"
                    />
                    <Bell className="w-3 h-3 text-amber-400/80" />
                    <span>接收运维告警与备份通知</span>
                  </label>
                </div>

                {!draft.receive_all && (
                  <div className="flex flex-wrap gap-1.5 pt-0.5">
                    {strategies.length === 0 ? (
                      <span className="text-[11px] text-slate-500">暂无已配置监控策略</span>
                    ) : (
                      strategies.map((st) => {
                        const checked = draft.strategies.includes(st.name);
                        const label = strategyLabels[st.type] || st.type;
                        return (
                          <label
                            key={st.name}
                            title={`实例: ${st.name} · 标的: ${st.symbols.join(", ")}`}
                            className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-[11px] cursor-pointer select-none transition ${
                              checked
                                ? "border-sky-500/60 bg-sky-500/15 text-sky-100"
                                : "border-slate-800 bg-slate-950/70 text-slate-400 hover:border-slate-700 hover:text-slate-200"
                            }`}
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={() => toggleDraftStrategy(item.receive_id, st.name)}
                              className="h-3 w-3 rounded accent-sky-400 cursor-pointer"
                            />
                            <span className="font-medium">{label}</span>
                            <span className="text-[10px] font-mono-num text-slate-400">
                              {st.symbols.slice(0, 2).join(",")}
                              {st.symbols.length > 2 ? `+${st.symbols.length - 2}` : ""}
                            </span>
                          </label>
                        );
                      })
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
