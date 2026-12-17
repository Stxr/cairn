"""Feishu Card 2.0 builders for Cairn trading signals and interactive bot replies.

Follows Feishu Card 2.0 schema (`"schema": "2.0"`):
- Uses `column_set` (`flex_mode="none"`, `width="weighted"`) for KPI metric cards.
- Uses `div.fields` (`is_short=True`) for clean two-column key-value details.
- Places native `table` components strictly at root `body.elements` with `width_mode="fill"`.
- Uses Card 2.0 button `behaviors: [{"type": "callback", "value": {...}}]` instead of 1.0 `action`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from cairn.core.models import Market, Period, Signal, SignalSide
from cairn.notify.channel import (
    NotificationKind,
    NotificationMessage,
    format_weight_bar,
    indicator_display,
    strategy_display_name,
)
from cairn.notify.slash_commands import CAIRN_SLASH_COMMANDS

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class QuoteSnapshot:
    symbol: str
    market: Market
    last_done: float
    prev_close: float
    open: float
    high: float
    low: float
    volume: int
    turnover: float
    timestamp_str: str
    extended_price: float | None = None
    extended_prev_close: float | None = None
    extended_session: str | None = None
    extended_timestamp_str: str | None = None

    @property
    def change_value(self) -> float:
        return self.last_done - self.prev_close

    @property
    def change_pct(self) -> float:
        if self.prev_close <= 0:
            return 0.0
        return (self.last_done - self.prev_close) / self.prev_close * 100.0

    @property
    def extended_change_pct(self) -> float | None:
        if self.extended_price is None or self.extended_price <= 0:
            return None
        base = self.extended_prev_close or self.last_done or self.prev_close
        if not base or base <= 0:
            return None
        return (self.extended_price - base) / base * 100.0


def fmt_compact_amount(value: float) -> str:
    abs_v = abs(value)
    if abs_v >= 1e8:
        return f"{value / 1e8:.2f} 亿"
    if abs_v >= 1e4:
        return f"{value / 1e4:.2f} 万"
    return f"{value:,.2f}"


def fmt_compact_volume(volume: int, market: Market) -> str:
    unit = "手" if market == Market.CN else "股"
    if volume >= 100_000_000:
        return f"{volume / 1e8:.2f} 亿{unit}"
    if volume >= 10_000:
        return f"{volume / 1e4:.2f} 万{unit}"
    return f"{volume:,} {unit}"


def _card_shell(
    *,
    title: str,
    subtitle: str = "",
    template: str = "blue",
    tags: list[tuple[str, str]] | None = None,
    elements: list[dict[str, Any]],
    width_mode: str = "default",
    summary: str = "",
) -> dict[str, Any]:
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": title},
        "template": template,
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}
    if tags:
        header["text_tag_list"] = [
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": label},
                "color": color,
            }
            for label, color in tags[:3]
        ]

    config: dict[str, Any] = {
        "update_multi": True,
        "width_mode": width_mode,
    }
    if summary:
        config["summary"] = {"content": summary}

    return {
        "schema": "2.0",
        "config": config,
        "header": header,
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 16px 12px",
            "vertical_spacing": "12px",
            "elements": elements,
        },
    }


def _kpi_row(items: list[tuple[str, str, str | None]]) -> dict[str, Any]:
    """Render 2–3 KPI metric blocks in a weighted column_set."""
    cols: list[dict[str, Any]] = []
    for label, value, color in items:
        val_md = f"## <font color='{color}'>{value}</font>" if color else f"## {value}"
        cols.append(
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "background_style": "grey-50",
                "padding": "10px 8px 10px 8px",
                "vertical_spacing": "2px",
                "elements": [
                    {"tag": "markdown", "content": val_md, "text_align": "center"},
                    {
                        "tag": "markdown",
                        "content": f"<font color='grey'>{label}</font>",
                        "text_align": "center",
                        "text_size": "notation",
                    },
                ],
            }
        )
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "columns": cols,
    }


def _fields_div(pairs: list[tuple[str, str]], *, short: bool = True) -> dict[str, Any]:
    return {
        "tag": "div",
        "fields": [
            {
                "is_short": short,
                "text": {"tag": "lark_md", "content": f"**{k}**\n{v}"},
            }
            for k, v in pairs
        ],
    }


def _button_row(buttons: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [btn],
            }
            for btn in buttons
        ],
    }


def _cb_button(label: str, value: dict[str, Any], *, btn_type: str = "default") -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": btn_type,
        "width": "fill",
        "behaviors": [{"type": "callback", "value": value}],
    }


def build_notification_card(message: NotificationMessage) -> dict[str, Any]:
    """Render any `NotificationMessage` into a semantic Feishu Card 2.0 payload."""
    sig = message.signal
    if message.kind == NotificationKind.SIGNAL and sig is not None:
        return build_signal_card(
            sig,
            symbol_name=message.symbol_name,
            strategy_name=message.strategy_name,
        )

    local_time = message.timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S CST")

    if message.kind == NotificationKind.TEST:
        template, accent, tag_label = "indigo", "blue", "联调测试 · 非真实信号"
        card_title = f"🧪 {message.title}"
    elif message.kind == NotificationKind.SNAPSHOT:
        template, accent, tag_label = "blue", "blue", "状态快照 · 今日无新信号"
        card_title = f"📋 {message.title}"
    else:
        is_err = message.severity == "error"
        template = "red" if is_err else "orange"
        accent = "red" if is_err else "orange"
        tag_label = "系统告警" if is_err else "运维提醒"
        card_title = f"⚠️ {message.title}"

    strat_cn = (message.strategy_name.strip() or strategy_display_name(sig)) if sig is not None else ""
    elements: list[dict[str, Any]] = []
    if sig is not None:
        kpis: list[tuple[str, str, str | None]] = [
            ("参考价格", f"{sig.price:.4f}", accent),
            ("消息类型", "测试联调" if message.kind == NotificationKind.TEST else "盘后快照", accent),
        ]
        if sig.target_weight is not None:
            w_pct = sig.target_weight * 100.0
            kpis.append(("当前目标仓位", f"{w_pct:.0f}%", "green" if w_pct > 0 else None))
        else:
            kpis.append(("策略", strat_cn, None))
        elements.append(_kpi_row(kpis))

    fields: list[tuple[str, str]] = []
    if sig is not None:
        sym_str = f"`{sig.symbol}` {message.symbol_name}".strip()
        fields.append(("标的", sym_str))
        fields.append(("策略", strat_cn))
        if sig.target_weight is not None:
            w_pct = sig.target_weight * 100.0
            fields.append(("仓位状态", f"{format_weight_bar(w_pct)} **`{w_pct:.0f}%`**"))
    fields.append(("说明", message.summary))
    fields.extend(message.fields)

    ind_parts = [
        f"{indicator_display(k, v)[0]}=`{indicator_display(k, v)[1]}`"
        for k, v in message.indicators.items()
        if k not in ("target_weight", "TARGET_WEIGHT_PCT")
    ]
    if ind_parts:
        fields.append(("指标快照", " · ".join(ind_parts[:6])))
    elements.append(_fields_div(fields))

    tags: list[tuple[str, str]] = [(tag_label, accent)]
    if sig is not None:
        tags.append((f"{sig.market.value} · {sig.period.value}", "neutral"))
    return _card_shell(
        title=card_title,
        subtitle=local_time,
        template=template,
        tags=tags,
        elements=elements,
        summary=f"[Cairn] {card_title}",
    )


def build_signal_card(
    signal: Signal,
    *,
    symbol_name: str = "",
    strategy_name: str = "",
) -> dict[str, Any]:
    """Card 2.0 trading signal alert with KPI strip, indicators, and ack/mute callbacks."""
    local_time = signal.timestamp.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S CST")
    is_buy = signal.side == SignalSide.BUY
    template = "green" if is_buy else "red"
    accent = "green" if is_buy else "red"
    side_text = "买入 / 加仓" if is_buy else "卖出 / 减仓"
    mode_tag = ("A股只读信号", "neutral") if signal.market == Market.CN else ("策略信号", accent)
    strat_cn = strategy_name.strip() or strategy_display_name(signal)
    sym_title = f"{signal.symbol} {symbol_name}".strip()

    ind_items = [
        (k, v)
        for k, v in signal.indicators.items()
        if k not in ("target_weight", "TARGET_WEIGHT_PCT")
    ]
    if signal.target_weight is not None:
        third_kpi = ("目标仓位", f"{signal.target_weight * 100.0:.0f}%", accent)
    elif ind_items:
        lbl, val_str = indicator_display(ind_items[0][0], ind_items[0][1])
        third_kpi = (lbl, val_str, None)
    else:
        third_kpi = ("信号强度", f"{signal.strength:.2f}", None)

    timing_text = (
        "日线 (D1) 收盘触发 → 建议下个交易日开盘操作"
        if signal.period == Period.DAY
        else f"{signal.market.value} · `{signal.period.value}`"
    )
    ind_str = (
        " · ".join(f"{indicator_display(k, v)[0]}=`{indicator_display(k, v)[1]}`" for k, v in ind_items[:6])
        if ind_items
        else "无"
    )
    field_rows: list[tuple[str, str]] = [
        ("标的", f"`{signal.symbol}` {symbol_name}".strip()),
        ("策略名称", strat_cn),
        ("触发时机", timing_text),
    ]
    if signal.target_weight is not None:
        w_pct = signal.target_weight * 100.0
        field_rows.append(("仓位灯条", f"{format_weight_bar(w_pct)} **`{w_pct:.0f}%`**"))
    field_rows.extend([("触发原因", signal.reason), ("指标快照", ind_str)])

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("参考价格", f"{signal.price:.4f}", accent),
                ("信号方向", side_text, accent),
                third_kpi,
            ]
        ),
        _fields_div(field_rows),
        _button_row(
            [
                _cb_button(
                    "已知悉",
                    {"action": "ack", "symbol": signal.symbol, "signal_id": signal.signal_id},
                    btn_type="primary_filled",
                ),
                _cb_button(
                    f"静默 {signal.symbol} 1小时",
                    {"action": "mute_1h", "symbol": signal.symbol, "signal_id": signal.signal_id},
                    btn_type="default",
                ),
            ]
        ),
    ]
    return _card_shell(
        title=f"Cairn 交易信号 · {sym_title}",
        subtitle=f"{local_time} · {strat_cn}",
        template=template,
        tags=[(f"{signal.market.value} · {signal.period.value}", accent), mode_tag],
        elements=elements,
        summary=f"[Cairn] {side_text} {sym_title} @ {signal.price:.4f}",
    )


def build_ping_card(open_id: str, chat_id: str) -> dict[str, Any]:
    elements: list[dict[str, Any]] = [
        _fields_div(
            [
                ("你的 open_id（私聊推送用）", f"`{open_id or '-'}`"),
                ("当前 chat_id（群聊推送用）", f"`{chat_id or '-'}`"),
            ],
            short=False,
        ),
        {
            "tag": "markdown",
            "content": "<font color='grey'>将上述 open_id 或 chat_id 填入 `~/.cairn/.env` 的 `CAIRN_FEISHU_RECEIVE_ID`（支持逗号分隔多目标），或在 Web「系统连接 → 飞书多群定向推送」中为不同群单独订阅策略。发送 `/help` 查看全部指令。</font>",
            "text_size": "notation",
        },
    ]
    return _card_shell(
        title="Cairn · 飞书长连接在线",
        subtitle="WebSocket 双向通信正常（无需公网 IP）",
        template="green",
        tags=[("ONLINE", "green")],
        elements=elements,
        summary="Cairn 飞书 WebSocket 长连接在线",
    )


def build_help_card() -> dict[str, Any]:
    rows = [
        {
            "cmd": f"**/{spec.command}**",
            "desc": spec.description_zh,
            "example": spec.example,
        }
        for spec in CAIRN_SLASH_COMMANDS
    ]
    table_el: dict[str, Any] = {
        "tag": "table",
        "page_size": max(len(rows), 10),
        "row_height": "low",
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "bold": True,
            "lines": 1,
        },
        "columns": [
            {"name": "cmd", "display_name": "指令", "data_type": "lark_md", "width": "130px"},
            {"name": "desc", "display_name": "功能说明", "data_type": "text", "width": "auto"},
            {"name": "example", "display_name": "示例", "data_type": "lark_md", "width": "180px"},
        ],
        "rows": rows,
    }
    return _card_shell(
        title="Cairn（叠石量化）斜杠指令手册",
        subtitle="聊天框敲 / 即可自动补全 · 与 cairn CLI 对齐 · 群聊请 @机器人 后发送",
        template="blue",
        tags=[("HK · US · CN", "blue"), (f"{len(rows)} 条指令", "turquoise")],
        elements=[table_el],
        width_mode="fill",
        summary="Cairn 飞书斜杠指令手册",
    )


def build_status_card(
    *,
    execution_mode: str,
    paused: bool,
    quota_used: int,
    quota_budget: int,
    cache_mb: float,
    subscribed_count: int = 0,
    bars_received: int = 0,
    ai_label: str = "",
) -> dict[str, Any]:
    push_label = "已暂停" if paused else "运行中"
    push_color = "orange" if paused else "green"
    toggle_label = "恢复信号推送" if paused else "暂停信号推送"

    fields: list[tuple[str, str]] = [
        ("执行模式", f"`{execution_mode}`"),
        ("A 股安全边界", "硬锁定 `SIGNAL_ONLY`"),
        ("实时订阅路数", f"{subscribed_count} 路"),
        ("本次已收 Bar", f"{bars_received:,} 根"),
    ]
    if ai_label:
        fields.append(("当前 AI 模型", f"`{ai_label}`"))

    buttons = [
        _cb_button(toggle_label, {"action": "toggle_pause"}, btn_type="primary_filled" if paused else "default"),
        _cb_button("刷新状态", {"action": "refresh_status"}, btn_type="default"),
    ]
    if ai_label:
        buttons.append(_cb_button("AI 模型配置", {"action": "open_ai_config"}, btn_type="default"))

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("本月免费配额", f"{quota_used}/{quota_budget}", "blue"),
                ("本地分钟线缓存", f"{cache_mb:.2f} MB", "turquoise"),
                ("信号推送状态", push_label, push_color),
            ]
        ),
        _fields_div(fields),
        _button_row(buttons),
    ]
    return _card_shell(
        title="Cairn 系统运行状态",
        subtitle="港股 / 美股 / A 股三地量化监控与缓存中心",
        template="orange" if paused else "blue",
        tags=[(push_label, push_color), (execution_mode.upper(), "neutral")],
        elements=elements,
        summary=f"Cairn 状态: {push_label} · 配额 {quota_used}/{quota_budget}",
    )


def build_quote_card(q: QuoteSnapshot) -> dict[str, Any]:
    chg = q.change_value
    pct = q.change_pct
    if chg > 0:
        template, accent, sign = "green", "green", "+"
    elif chg < 0:
        template, accent, sign = "red", "red", ""
    else:
        template, accent, sign = "blue", "blue", ""

    fields_list: list[tuple[str, str]] = [
        ("今开", f"{q.open:.3f}"),
        ("昨收", f"{q.prev_close:.3f}"),
        ("最高", f"{q.high:.3f}"),
        ("最低", f"{q.low:.3f}"),
        ("成交量", fmt_compact_volume(q.volume, q.market)),
        ("成交额", fmt_compact_amount(q.turnover)),
    ]
    tags: list[tuple[str, str]] = [(q.market.value, "blue"), (f"{sign}{pct:.2f}%", accent)]
    if q.extended_price is not None and q.extended_price > 0 and q.extended_session:
        ext_labels = {"Pre": "盘前", "Post": "盘后", "Overnight": "夜盘 23h"}
        ext_label = ext_labels.get(q.extended_session, q.extended_session)
        ext_pct = q.extended_change_pct
        ext_pct_str = f" ({'+' if ext_pct >= 0 else ''}{ext_pct:.2f}%)" if ext_pct is not None else ""
        fields_list.append((f"{ext_label}最新", f"{q.extended_price:.3f}{ext_pct_str}"))
        if q.extended_timestamp_str:
            fields_list.append((f"{ext_label}时间", q.extended_timestamp_str))
        tags.append((ext_label, "purple"))

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("常规盘最新价", f"{q.last_done:.3f}", accent),
                ("涨跌幅", f"{sign}{pct:.2f}%", accent),
                ("涨跌额", f"{sign}{chg:.3f}", accent),
            ]
        ),
        _fields_div(fields_list),
        _button_row(
            [
                _cb_button(
                    f"刷新 {q.symbol} 行情",
                    {"action": "refresh_quote", "symbol": q.symbol},
                    btn_type="primary_filled",
                )
            ]
        ),
    ]
    return _card_shell(
        title=f"{q.symbol} 实时行情快照",
        subtitle=f"行情时间：{q.timestamp_str}",
        template=template,
        tags=tags,
        elements=elements,
        summary=f"{q.symbol} {q.last_done:.3f} ({sign}{pct:.2f}%)",
    )


def build_cache_card(rows: list[dict[str, Any]], cache_mb: float) -> dict[str, Any]:
    total_bars = sum(int(r.get("bar_count", 0)) for r in rows)
    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("缓存标的数", str(len(rows)), "blue"),
                ("总 K 线根数", f"{total_bars:,}", "turquoise"),
                ("Parquet 磁盘占用", f"{cache_mb:.2f} MB", None),
            ]
        )
    ]
    if rows:
        table_rows = [
            {
                "symbol": f"**{r['symbol']}**",
                "period": f"{r['period']} / {r['session']}",
                "bars": int(r["bar_count"]),
                "span": f"{(r.get('earliest_ts') or '-')[:10]} ~ {(r.get('latest_ts') or '-')[:10]}",
            }
            for r in rows[:30]
        ]
        elements.append(
            {
                "tag": "table",
                "page_size": 10,
                "row_height": "low",
                "header_style": {
                    "text_align": "left",
                    "text_size": "normal",
                    "background_style": "grey",
                    "bold": True,
                    "lines": 1,
                },
                "columns": [
                    {"name": "symbol", "display_name": "标的", "data_type": "lark_md", "width": "120px"},
                    {"name": "period", "display_name": "周期/时段", "data_type": "text", "width": "110px"},
                    {
                        "name": "bars",
                        "display_name": "K线数",
                        "data_type": "number",
                        "width": "90px",
                        "horizontal_align": "right",
                        "format": {"precision": 0, "separator": True},
                    },
                    {"name": "span", "display_name": "本地覆盖区间 (UTC)", "data_type": "text", "width": "auto"},
                ],
                "rows": table_rows,
            }
        )
    else:
        elements.append(
            {
                "tag": "markdown",
                "content": "<font color='grey'>本地缓存为空，请先运行 `uv run cairn sync` 增量同步。</font>",
            }
        )

    return _card_shell(
        title="Cairn 本地分钟线缓存库",
        subtitle="Parquet (Zstd) + DuckDB 确定性缓存 · 历史不重复消耗 API",
        template="blue",
        tags=[("CACHE", "blue")],
        elements=elements,
        width_mode="fill",
        summary=f"本地缓存 {len(rows)} 标的 · {total_bars:,} 根 K 线 · {cache_mb:.2f} MB",
    )


def build_quota_card(
    month: str,
    rows: list[dict[str, Any]],
    budget: int,
    *,
    notice: str = "",
) -> dict[str, Any]:
    used = len(rows)
    remaining = max(budget - used, 0)
    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("本月已用标的", str(used), "blue"),
                ("安全预算上限", str(budget), None),
                ("剩余可用额度", str(remaining), "green" if remaining > 50 else "orange"),
            ]
        )
    ]
    if notice:
        elements.append({"tag": "markdown", "content": f"**{notice}**"})
    if rows:
        elements.append(
            {
                "tag": "table",
                "page_size": 10,
                "row_height": "low",
                "header_style": {
                    "text_align": "left",
                    "text_size": "normal",
                    "background_style": "grey",
                    "bold": True,
                    "lines": 1,
                },
                "columns": [
                    {"name": "symbol", "display_name": "标的", "data_type": "lark_md", "width": "120px"},
                    {
                        "name": "calls",
                        "display_name": "本月调用",
                        "data_type": "number",
                        "width": "90px",
                        "horizontal_align": "right",
                        "format": {"precision": 0},
                    },
                    {"name": "first", "display_name": "首次查询 (UTC)", "data_type": "text", "width": "auto"},
                    {"name": "last", "display_name": "最近查询 (UTC)", "data_type": "text", "width": "auto"},
                ],
                "rows": [
                    {
                        "symbol": f"**{r['symbol']}**",
                        "calls": int(r["query_count"]),
                        "first": str(r["first_seen_at"])[:16].replace("T", " "),
                        "last": str(r["last_seen_at"])[:16].replace("T", " "),
                    }
                    for r in rows[:30]
                ],
            }
        )
    return _card_shell(
        title=f"免费历史 K 线配额账本 · {month}",
        subtitle="同月重复查询同一标的只计 1 次额度，自然月自动重置",
        template="blue",
        tags=[(f"{used}/{budget}", "blue")],
        elements=elements,
        width_mode="fill",
        summary=f"本月配额 {used}/{budget}",
    )


def build_ai_config_card(ai_status: dict[str, Any]) -> dict[str, Any]:
    """Card 2.0 interactive panel for inspecting and switching AI model & thinking level."""
    provider_label = str(ai_status.get("provider_label", "AI Engine"))
    provider_id = str(ai_status.get("provider", "gemini"))
    configured = bool(ai_status.get("configured", False))
    cur_model = str(ai_status.get("model", "gemini-4-neon"))
    cur_thinking = str(ai_status.get("thinking_level", "medium")).lower()
    avail_models = list(ai_status.get("available_models") or ["gemini-4-neon", "gemini-4-argon", "gemini-3.8-flash", "gemini-pro-latest"])
    avail_levels = list(ai_status.get("available_thinking_levels") or ["low", "medium", "high", "off"])

    quick_models = avail_models[:4]
    if cur_model not in quick_models:
        quick_models = [cur_model, *quick_models[:3]]

    level_labels = {"low": "Low 快速", "medium": "Medium 均衡", "high": "High 深度", "off": "Off 关闭"}

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("当前 AI 引擎", provider_label, "blue"),
                ("当前默认模型", cur_model, "turquoise"),
                ("推理思考档位", cur_thinking.upper(), "green" if configured else "orange"),
            ]
        ),
        _fields_div(
            [
                ("API 密钥状态", "已就绪" if configured else "未配置（请写入 `~/.cairn/.env`）"),
                ("Provider 标识", f"`{provider_id}`（可插拔抽象）"),
            ]
        ),
        {"tag": "markdown", "content": "**一键切换模型**"},
    ]

    # Render model buttons in clean 2-per-row strips
    for idx in range(0, len(quick_models), 2):
        chunk = quick_models[idx : idx + 2]
        elements.append(
            _button_row(
                [
                    _cb_button(
                        f"✓ {m}" if m == cur_model else m,
                        {"action": "set_ai_config", "model": m},
                        btn_type="primary_filled" if m == cur_model else "default",
                    )
                    for m in chunk
                ]
            )
        )

    elements.append({"tag": "markdown", "content": "**一键切换推理思考档位**"})
    elements.append(
        _button_row(
            [
                _cb_button(
                    f"✓ {level_labels.get(lv, lv)}" if lv == cur_thinking else level_labels.get(lv, lv),
                    {"action": "set_ai_config", "thinking_level": lv},
                    btn_type="primary_filled" if lv == cur_thinking else "default",
                )
                for lv in avail_levels[:4]
            ]
        )
    )
    elements.append(
        {
            "tag": "markdown",
            "content": "<font color='grey'>修改立即写入 `~/.cairn/.env` 并热生效（Web / CLI / 飞书三端同步）。也可直接发送 `/ai <模型名> [low|medium|high|off]` 切换任意模型。</font>",
            "text_size": "notation",
        }
    )

    return _card_shell(
        title="Cairn AI 模型配置",
        subtitle="三端统一配置 · 即时持久化至 ~/.cairn/.env",
        template="blue" if configured else "orange",
        tags=[(cur_model, "turquoise"), (cur_thinking.upper(), "blue")],
        elements=elements,
        summary=f"Cairn AI 模型: {cur_model} ({cur_thinking})",
    )


def build_watchlist_card(
    summary: dict[str, Any],
    *,
    notice: str = "",
) -> dict[str, Any]:
    """Card 2.0 summary of three-market watchlist (`universe.yaml`) with add/remove instructions."""
    by_mkt = summary.get("by_market") or {}
    hk_cnt = int(by_mkt.get("HK", 0))
    us_cnt = int(by_mkt.get("US", 0))
    cn_cnt = int(by_mkt.get("CN", 0))
    total = int(summary.get("total_count", hk_cnt + us_cnt + cn_cnt))
    items = list(summary.get("items") or [])

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("港股 HK", f"{hk_cnt} 只", "blue"),
                ("美股 US", f"{us_cnt} 只", "turquoise"),
                ("A 股 CN (只读)", f"{cn_cnt} 只", "orange"),
            ]
        ),
    ]
    if notice:
        elements.append({"tag": "markdown", "content": f"**{notice}**"})

    preview = items[:12]
    if preview:
        rows = [
            {
                "symbol": f"**{it.get('symbol', '')}**",
                "name": str(it.get("name", "") or "—"),
                "market": str(it.get("market", "")),
                "guard": "只读" if it.get("cn_hard_locked") else str(it.get("session", "intraday")),
            }
            for it in preview
        ]
        elements.append(
            {
                "tag": "table",
                "page_size": 12,
                "row_height": "low",
                "header_style": {
                    "text_align": "left",
                    "text_size": "normal",
                    "background_style": "grey",
                    "bold": True,
                    "lines": 1,
                },
                "columns": [
                    {"name": "symbol", "display_name": "标的", "data_type": "lark_md", "width": "110px"},
                    {"name": "name", "display_name": "名称", "data_type": "text", "width": "auto"},
                    {"name": "market", "display_name": "市场", "data_type": "text", "width": "60px"},
                    {"name": "guard", "display_name": "时段/护栏", "data_type": "text", "width": "85px"},
                ],
                "rows": rows,
            }
        )
    if total > len(preview):
        elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>仅展示前 {len(preview)} 只，当前观察池共 {total} 只标的。可发送 `/watchlist HK` / `/watchlist US` / `/watchlist CN` 按市场查看。</font>",
                "text_size": "notation",
            }
        )

    elements.append(
        {
            "tag": "markdown",
            "content": "<font color='grey'>指令：`/watchlist add NVDA.US [英伟达]` 添加 · `/watchlist rm NVDA.US` 移除（兼容 `/watch` 简写，与 Web/CLI 共享 `universe.yaml`）</font>",
            "text_size": "notation",
        }
    )

    return _card_shell(
        title="Cairn 三地观察池",
        subtitle=f"共 {total} 只标的 · Web / CLI / 飞书三端同步",
        template="blue",
        tags=[(f"总计 {total} 只", "blue")],
        elements=elements,
        width_mode="fill",
        summary=f"Cairn 观察池共 {total} 只 (HK {hk_cnt} / US {us_cnt} / CN {cn_cnt})",
    )


def _fmt_bytes(num_bytes: int | float | None) -> str:
    if num_bytes is None:
        return "—"
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(val) < 1024.0 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.2f} TB"


def build_backup_card(
    status: dict[str, Any],
    *,
    notice: str = "",
) -> dict[str, Any]:
    """Card 2.0 interactive panel for Google Drive incremental backup & launchd scheduler."""
    running = bool(status.get("running", False))
    remote_ok = bool(status.get("remote_configured", False))
    remote = str(status.get("remote", "gdrive:cairn-backup"))
    local_mb = float(status.get("local_data_mb", 0.0) or 0.0)
    last_status = str(status.get("last_status", "never"))
    last_finished = str(status.get("last_finished_at") or status.get("last_run_at") or "尚未同步")
    if len(last_finished) >= 19 and "T" in last_finished:
        last_finished = last_finished[:19].replace("T", " ") + " UTC"
    last_dur = status.get("last_duration_seconds")
    last_source = str(status.get("last_source") or "—")
    last_err = str(status.get("last_error") or "")

    sched = status.get("schedule") or {}
    sched_enabled = bool(sched.get("enabled", False))
    sched_hours = int(sched.get("interval_hours", 6) or 6)

    if running:
        state_label, state_color, template = "同步中...", "blue", "blue"
    elif not remote_ok:
        state_label, state_color, template = "未配置 rclone", "orange", "orange"
    elif last_status == "error":
        state_label, state_color, template = "上次失败", "red", "red"
    elif last_status == "ok":
        state_label, state_color, template = "已同步", "green", "green"
    else:
        state_label, state_color, template = "待首次同步", "turquoise", "blue"

    sched_label = f"每 {sched_hours}h 自动" if sched_enabled else "已关闭"
    sched_color = "green" if sched_enabled else "orange"

    fields: list[tuple[str, str]] = [
        ("目标云端路径", f"`{remote}`"),
        ("上次同步时间", last_finished),
        ("上次耗时 / 来源", f"{last_dur}s · `{last_source}`" if last_dur is not None else f"`{last_source}`"),
        ("定时引擎", "macOS `launchd`（纯脚本 · 0 AI）"),
    ]
    if status.get("quota_free_bytes") is not None:
        fields.append(
            (
                "Drive 剩余 / 总空间",
                f"{_fmt_bytes(status.get('quota_free_bytes'))} / {_fmt_bytes(status.get('quota_total_bytes'))}",
            )
        )
    if status.get("backup_bytes") is not None:
        fc = status.get("backup_file_count")
        fields.append(
            (
                "云端已备份体积",
                f"{_fmt_bytes(status.get('backup_bytes'))}" + (f" ({int(fc):,} 文件)" if fc is not None else ""),
            )
        )

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("备份状态", state_label, state_color),
                ("本地数据库体积", f"{local_mb:.1f} MB", "turquoise"),
                ("定时增量同步", sched_label, sched_color),
            ]
        ),
        _fields_div(fields),
    ]
    if notice:
        elements.append({"tag": "markdown", "content": f"**{notice}**"})
    if last_err:
        elements.append({"tag": "markdown", "content": f"<font color='red'>最近错误：{last_err[:240]}</font>"})

    toggle_label = f"关闭 {sched_hours}h 定时" if sched_enabled else f"开启每 {sched_hours}h 定时"
    elements.append(
        _button_row(
            [
                _cb_button(
                    "同步运行中..." if running else "立即增量同步",
                    {"action": "backup_run"},
                    btn_type="primary_filled" if not running else "default",
                ),
                _cb_button("刷新状态", {"action": "backup_refresh"}, btn_type="default"),
                _cb_button(toggle_label, {"action": "backup_toggle_schedule"}, btn_type="default"),
            ]
        )
    )
    elements.append(
        {
            "tag": "markdown",
            "content": "<font color='grey'>指令：`/backup run` 立即同步 · `/backup schedule on 6` 开启每6小时定时 · `/backup schedule off` 关闭定时（SQLite WAL 热快照 + Parquet 增量，不传 .env 密钥）</font>",
            "text_size": "notation",
        }
    )

    return _card_shell(
        title="Cairn Google Drive 云端增量备份",
        subtitle="SQLite WAL 一致性热快照 + Parquet 不可变分区增量 · 三端统一控制",
        template=template,
        tags=[(state_label, state_color), (sched_label, sched_color)],
        elements=elements,
        summary=f"Cairn 云端备份: {state_label} · {sched_label}",
    )


def build_doctor_card(report: dict[str, Any]) -> dict[str, Any]:
    """Card 2.0 full system diagnostics report (aligned with `cairn doctor`)."""
    member_id = str(report.get("member_id") or "-")
    quote_level = str(report.get("quote_level") or "-")
    auth_mode = str(report.get("auth_mode") or "-")
    exec_mode = str(report.get("execution_mode") or "signal_only")
    quota = report.get("quota") or {}
    q_used = int(quota.get("used", 0))
    q_budget = int(quota.get("budget", 380))
    disk_mb = float(report.get("disk_usage_mb", 0.0) or 0.0)

    fields: list[tuple[str, str]] = [
        ("认证模式", f"`{auth_mode}`"),
        ("执行模式", f"`{exec_mode}`（A 股硬锁定只读）"),
        ("本地分钟线缓存", f"{disk_mb:.2f} MB"),
        ("已激活行情包", f"{len(report.get('packages') or [])} 个"),
    ]
    balances = list(report.get("balances") or [])
    if balances:
        bal_parts = [f"{b.get('currency', '')} 净资产 {b.get('net_assets', '-')}" for b in balances[:3]]
        fields.append(("账户净资产", " · ".join(bal_parts)))
    elif report.get("balance_warning"):
        fields.append(("账户资产", "未勾选资产权限或已跳过"))

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("Member ID", member_id, "blue"),
                ("行情档位", quote_level, "turquoise"),
                ("本月免费配额", f"{q_used}/{q_budget}", "green" if q_used < q_budget else "orange"),
            ]
        ),
        _fields_div(fields),
    ]

    probe_quotes = list(report.get("probe_quotes") or [])
    if probe_quotes:
        elements.append(
            {
                "tag": "table",
                "page_size": 10,
                "row_height": "low",
                "header_style": {
                    "text_align": "left",
                    "text_size": "normal",
                    "background_style": "grey",
                    "bold": True,
                    "lines": 1,
                },
                "columns": [
                    {"name": "symbol", "display_name": "探针标的", "data_type": "lark_md", "width": "110px"},
                    {"name": "last", "display_name": "最新价", "data_type": "text", "width": "95px"},
                    {"name": "vol", "display_name": "成交量(原值)", "data_type": "text", "width": "110px"},
                    {"name": "ts", "display_name": "最新时间", "data_type": "text", "width": "auto"},
                ],
                "rows": [
                    {
                        "symbol": f"**{q.get('symbol', '')}**",
                        "last": str(q.get("last_done", "-")),
                        "vol": f"{int(q.get('volume', 0)):,}",
                        "ts": str(q.get("timestamp", "-"))[:19],
                    }
                    for q in probe_quotes[:10]
                ],
            }
        )

    packages = list(report.get("packages") or [])
    if packages:
        pkg_names = " · ".join(str(p.get("name") or p.get("key") or "") for p in packages[:8])
        elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>已激活行情权限：{pkg_names}</font>",
                "text_size": "notation",
            }
        )

    return _card_shell(
        title="Cairn 系统全链路体检报告",
        subtitle="账户档位 · 免费行情权限 · 港/美/A 三地探针（零历史配额消耗）",
        template="green",
        tags=[("HEALTHY", "green"), (exec_mode.upper(), "neutral")],
        elements=elements,
        width_mode="fill",
        summary=f"Cairn 体检通过 · Quote Level {quote_level} · 配额 {q_used}/{q_budget}",
    )


def build_sync_card(summary: dict[str, Any]) -> dict[str, Any]:
    """Card 2.0 historical K-line sync result (aligned with `cairn sync`)."""
    rows = list(summary.get("results") or [])
    period = str(summary.get("period", "1m"))
    span_label = str(summary.get("span_label", ""))
    total_fetched = sum(int(r.get("fetched_bars", 0)) for r in rows)
    total_calls = sum(int(r.get("api_calls", 0)) for r in rows)
    new_quota = sum(1 for r in rows if r.get("new_quota_consumed"))
    err_count = sum(1 for r in rows if r.get("error"))

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("同步标的数", str(len(rows)), "blue"),
                ("本次拉取 K 线", f"{total_fetched:,}", "turquoise"),
                ("API 次数 / 新配额", f"{total_calls} / +{new_quota}", "orange" if err_count else "green"),
            ]
        )
    ]
    if rows:
        elements.append(
            {
                "tag": "table",
                "page_size": 15,
                "row_height": "low",
                "header_style": {
                    "text_align": "left",
                    "text_size": "normal",
                    "background_style": "grey",
                    "bold": True,
                    "lines": 1,
                },
                "columns": [
                    {"name": "symbol", "display_name": "标的", "data_type": "lark_md", "width": "105px"},
                    {"name": "status", "display_name": "状态", "data_type": "text", "width": "65px"},
                    {"name": "fetched", "display_name": "本次拉取", "data_type": "text", "width": "80px"},
                    {"name": "total", "display_name": "本地总条", "data_type": "text", "width": "85px"},
                    {"name": "note", "display_name": "备注", "data_type": "text", "width": "auto"},
                ],
                "rows": [
                    {
                        "symbol": f"**{r.get('symbol', '')}**",
                        "status": "ERR" if r.get("error") else ("HIT" if r.get("cache_hit_only") else "SYNC"),
                        "fetched": f"+{int(r.get('fetched_bars', 0)):,}",
                        "total": f"{int(r.get('total_cached_bars', 0)):,}",
                        "note": str(r.get("error") or r.get("note") or "-")[:80],
                    }
                    for r in rows[:20]
                ],
            }
        )

    return _card_shell(
        title=f"Cairn 历史行情同步完成 · {period}",
        subtitle=span_label or "HTTP 增量拉取 · 不占用实盘行情 WebSocket",
        template="orange" if err_count else "blue",
        tags=[(period, "blue"), ("HTTP PULL", "turquoise")],
        elements=elements,
        width_mode="fill",
        summary=f"同步 {len(rows)} 标的 ({period}) · +{total_fetched:,} 根 K 线",
    )


def build_backtest_card(summary: dict[str, Any]) -> dict[str, Any]:
    """Card 2.0 local-cache backtest report (aligned with `cairn backtest`)."""
    results = list(summary.get("results") or [])
    missing = list(summary.get("missing_symbols") or [])
    strategy = str(summary.get("strategy", "ema_cross"))
    strat_cn = strategy_display_name(strategy)
    period = str(summary.get("period", "1m"))
    days = int(summary.get("days", 15))

    if results:
        avg_ret = sum(float(r.get("total_return_pct", 0.0)) for r in results) / len(results)
        avg_sharpe = sum(float(r.get("sharpe_ratio", 0.0)) for r in results) / len(results)
        worst_dd = max(float(r.get("max_drawdown_pct", 0.0)) for r in results)
        ret_color = "green" if avg_ret >= 0 else "red"
        elements: list[dict[str, Any]] = [
            _kpi_row(
                [
                    ("平均策略收益" if len(results) > 1 else "策略收益", f"{avg_ret:+.2f}%", ret_color),
                    ("平均夏普" if len(results) > 1 else "夏普比率", f"{avg_sharpe:.2f}", "blue"),
                    ("最大回撤", f"-{worst_dd:.2f}%", "red" if worst_dd > 5 else "orange"),
                ]
            ),
            {
                "tag": "table",
                "page_size": 12,
                "row_height": "low",
                "header_style": {
                    "text_align": "left",
                    "text_size": "normal",
                    "background_style": "grey",
                    "bold": True,
                    "lines": 1,
                },
                "columns": [
                    {"name": "symbol", "display_name": "标的", "data_type": "lark_md", "width": "100px"},
                    {"name": "ret", "display_name": "策略收益", "data_type": "text", "width": "85px"},
                    {"name": "bh", "display_name": "买入持有", "data_type": "text", "width": "85px"},
                    {"name": "sharpe", "display_name": "夏普", "data_type": "text", "width": "60px"},
                    {"name": "dd", "display_name": "最大回撤", "data_type": "text", "width": "80px"},
                    {"name": "win", "display_name": "胜率(笔数)", "data_type": "text", "width": "auto"},
                ],
                "rows": [
                    {
                        "symbol": f"**{r['symbol']}**",
                        "ret": f"{float(r['total_return_pct']):+.2f}%",
                        "bh": f"{float(r['buy_hold_return_pct']):+.2f}%",
                        "sharpe": f"{float(r['sharpe_ratio']):.2f}",
                        "dd": f"-{float(r['max_drawdown_pct']):.2f}%",
                        "win": f"{float(r['win_rate_pct']):.1f}% ({int(r['closed_round_trips'])})",
                    }
                    for r in results[:15]
                ],
            },
        ]
        template = "green" if avg_ret >= 0 else "red"
    else:
        elements = [
            {
                "tag": "markdown",
                "content": "本地缓存中未找到对应 K 线数据，请先发送 `/sync <标的>` 增量拉取历史行情。",
            }
        ]
        template = "orange"

    if missing:
        elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>无本地缓存已跳过：{', '.join(missing)}（可先执行 `/sync {','.join(missing)} {period} {days}`）</font>",
                "text_size": "notation",
            }
        )

    return _card_shell(
        title=f"Cairn 本地缓存回测 · {strat_cn}",
        subtitle=f"周期 {period} · 近 {days} 天 · 零未来函数 · 前复权",
        template=template,
        tags=[(strat_cn, "blue"), (f"{period} · {days}d", "turquoise")],
        elements=elements,
        width_mode="fill",
        summary=f"回测 {strat_cn} ({len(results)} 标的)",
    )


def build_catalog_search_card(query: str, hits: list[dict[str, Any]]) -> dict[str, Any]:
    """Card 2.0 local security catalog search results (aligned with `cairn catalog search`)."""
    elements: list[dict[str, Any]] = []
    if hits:
        elements.append(
            {
                "tag": "table",
                "page_size": 15,
                "row_height": "low",
                "header_style": {
                    "text_align": "left",
                    "text_size": "normal",
                    "background_style": "grey",
                    "bold": True,
                    "lines": 1,
                },
                "columns": [
                    {"name": "symbol", "display_name": "代码", "data_type": "lark_md", "width": "110px"},
                    {"name": "market", "display_name": "市场", "data_type": "text", "width": "60px"},
                    {"name": "name_zh", "display_name": "中文名", "data_type": "text", "width": "130px"},
                    {"name": "name_en", "display_name": "英文名", "data_type": "text", "width": "auto"},
                    {"name": "asset_type", "display_name": "类型", "data_type": "text", "width": "70px"},
                ],
                "rows": [
                    {
                        "symbol": f"**{h.get('symbol', '')}**",
                        "market": str(h.get("market", "")),
                        "name_zh": str(h.get("name_zh", "") or "—"),
                        "name_en": str(h.get("name_en", "") or "—"),
                        "asset_type": str(h.get("asset_type", "") or "-"),
                    }
                    for h in hits[:15]
                ],
            }
        )
        elements.append(
            {
                "tag": "markdown",
                "content": "<font color='grey'>提示：发送 `/quote <代码>` 查实时行情，或 `/watchlist add <代码>` 加入观察池。</font>",
                "text_size": "notation",
            }
        )
    else:
        elements.append(
            {
                "tag": "markdown",
                "content": f"本地证券目录未命中 `{query}`，可先发送 `/catalog sync` 同步港/美/A 全市场目录（零配额）。",
            }
        )

    return _card_shell(
        title=f"Cairn 证券目录检索 · {query}",
        subtitle=f"命中 {len(hits)} 条 · 港股 / 美股 / A 股本地零配额检索",
        template="blue" if hits else "orange",
        tags=[(f"{len(hits)} 条结果", "blue")],
        elements=elements,
        width_mode="fill",
        summary=f"目录检索 '{query}' 命中 {len(hits)} 条",
    )


def build_catalog_sync_card(summary: dict[str, Any]) -> dict[str, Any]:
    """Card 2.0 security catalog sync summary (aligned with `cairn catalog sync`)."""
    by_mkt = summary.get("by_market") or {}
    total = int(summary.get("total_catalog_size", 0))
    warnings = list(summary.get("warnings") or [])

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("A 股 CN", f"{int(by_mkt.get('CN', 0)):,}", "blue"),
                ("港股 HK", f"{int(by_mkt.get('HK', 0)):,}", "turquoise"),
                ("美股 US", f"{int(by_mkt.get('US', 0)):,}", "green"),
            ]
        )
    ]
    if warnings:
        elements.append(
            {
                "tag": "markdown",
                "content": "**警告**\n" + "\n".join(f"- {w}" for w in warnings[:5]),
            }
        )
    elements.append(
        {
            "tag": "markdown",
            "content": "<font color='grey'>本地全市场目录已更新（零 Longbridge 配额消耗），现在可用 `/catalog <名称或代码>` 快速检索。</font>",
            "text_size": "notation",
        }
    )

    return _card_shell(
        title="Cairn 三地证券目录同步完成",
        subtitle=f"本地累计收录 {total:,} 条证券代码与中英文名称",
        template="orange" if warnings else "green",
        tags=[(f"共 {total:,} 条", "green")],
        elements=elements,
        width_mode="default",
        summary=f"证券目录同步完成，共 {total:,} 条",
    )


def build_notice_card(
    title: str,
    message: str,
    *,
    template: str = "blue",
    subtitle: str = "",
) -> dict[str, Any]:
    return _card_shell(
        title=title,
        subtitle=subtitle,
        template=template,
        elements=[{"tag": "markdown", "content": message}],
        width_mode="compact",
        summary=title,
    )


def build_ops_alert_card(
    *,
    title: str,
    job_name: str,
    summary: str,
    failed_items: list[dict[str, Any]] | None = None,
    total_items: int = 0,
    failed_count: int = 0,
    max_retries: int = 15,
    retries_total: int = 0,
    duration_seconds: float = 0.0,
    trigger_source: str = "launchd",
    ops_db_path: str = "~/.cairn/data/cairn_ops.sqlite",
    severity: str = "error",
) -> dict[str, Any]:
    """Card 2.0 operational alert card for sync/backup/daemon retry exhaustion & failures."""
    is_warn = severity == "warning"
    template = "orange" if is_warn else "red"
    accent = "orange" if is_warn else "red"
    tag_label = "运维告警" if not is_warn else "运维提醒"

    eff_failed = failed_count if failed_count > 0 else len(failed_items or [])
    fail_ratio = f"{eff_failed}/{total_items}" if total_items > 0 else str(eff_failed)

    elements: list[dict[str, Any]] = [
        _kpi_row(
            [
                ("任务名称", job_name, accent),
                ("失败项数", fail_ratio, accent),
                ("重试策略", f"最多 {max_retries} 次 (累计 {retries_total})", "orange" if retries_total else None),
            ]
        ),
        _fields_div(
            [
                ("触发来源", f"`{trigger_source}`"),
                ("运行耗时", f"{duration_seconds:.1f}s"),
                ("摘要说明", summary or "任务执行出现失败"),
                ("故障日志库", f"`{ops_db_path}`"),
            ]
        ),
    ]

    items = list(failed_items or [])
    if items:
        lines: list[str] = []
        for it in items[:8]:
            target = str(it.get("target") or it.get("symbol") or it.get("endpoint") or "-")
            attempts = it.get("attempts")
            err = str(it.get("error") or it.get("message") or "未知错误").replace("\n", " ")[:140]
            att_tag = f" (尝试 {attempts} 次)" if attempts else ""
            lines.append(f"- **`{target}`**{att_tag}：{err}")
        if len(items) > 8:
            lines.append(f"- *…其余 {len(items) - 8} 项失败已全部写入 `cairn_ops.sqlite`*")
        elements.append(
            {
                "tag": "markdown",
                "content": "**失败明细（已耗尽重试）**\n" + "\n".join(lines),
            }
        )

    elements.append(
        {
            "tag": "markdown",
            "content": "<font color='grey'>可在终端运行 `cairn ops report` 或查询 `~/.cairn/data/cairn_ops.sqlite` 查看完整失败堆栈与历史趋势。</font>",
            "text_size": "notation",
        }
    )

    return _card_shell(
        title=title,
        subtitle=f"Cairn 运维守护告警 · {job_name}",
        template=template,
        tags=[(tag_label, accent), (f"失败 {fail_ratio}", accent)],
        elements=elements,
        width_mode="fill",
        summary=f"[Cairn 告警] {job_name}: {summary[:80]}",
    )
