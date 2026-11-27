"""Cairn CLI (`cairn`) — doctor, auth, quota, cache, sync, backtest, notify-test, monitor."""

from __future__ import annotations

import asyncio
import shutil
import signal
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import typer
from longbridge.openapi import AsyncQuoteContext, AsyncTradeContext
from rich.console import Console
from rich.table import Table

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.metrics import BacktestResult, render_html_report
from cairn.broker.auth import build_sdk_config_and_http, persist_env_var, register_oauth_client
from cairn.core.config import (
    CairnSettings,
    find_cwd_repo_root,
    find_repo_root,
    init_cairn_home,
    load_settings,
    load_strategies_config,
    load_universe,
)
from cairn.core.models import (
    AdjustMode,
    ExecutionMode,
    Market,
    Period,
    Signal,
    SignalSide,
    TradeSessionFilter,
)
from cairn.data.quota import QuotaBudgetExceededError, StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.syncer import HistorySyncer
from cairn.execution.oms import OrderManager
from cairn.execution.risk import RiskManager
from cairn.live.daemon import DaemonError, DaemonManager, DaemonTarget, format_uptime
from cairn.live.quote_hub import QuoteHub
from cairn.notify.dispatcher import (
    BaseNotifier,
    ConsoleNotifier,
    FeishuWebhookNotifier,
    MacOSNotifier,
    SignalDispatcher,
)
from cairn.notify.cards import QuoteSnapshot
from cairn.notify.lark_bot import LarkAppNotifier, LarkCommandRouter, LarkWsBot
from cairn.strategy import STRATEGY_REGISTRY, create_strategy

app = typer.Typer(
    name="cairn",
    help="Cairn（叠石量化）— 港股 / A 股 / 美股三地分钟线缓存、回测与实时信号监控系统",
    no_args_is_help=True,
)
auth_app = typer.Typer(help="Longbridge OAuth 认证管理")
app.add_typer(auth_app, name="auth")

daemon_app = typer.Typer(help="后台守护进程管理（start / stop / restart / status / logs）", no_args_is_help=True)
app.add_typer(daemon_app, name="daemon")

console = Console()


def _load_runtime() -> tuple[CairnSettings, StateDatabase, MarketDataStore]:
    settings = load_settings()
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    return settings, state_db, store


def _build_lark_app_notifier(settings: CairnSettings) -> LarkAppNotifier | None:
    if settings.cairn_feishu_app_id.strip() and settings.cairn_feishu_app_secret.strip():
        return LarkAppNotifier(
            app_id=settings.cairn_feishu_app_id,
            app_secret=settings.cairn_feishu_app_secret,
            receive_id=settings.cairn_feishu_receive_id,
            receive_id_type=settings.cairn_feishu_receive_id_type,
            domain=settings.cairn_feishu_domain,
        )
    return None


def _build_dispatcher(settings: CairnSettings, state_db: StateDatabase) -> SignalDispatcher:
    notifiers: list[BaseNotifier] = []
    if settings.cairn_notify_console:
        notifiers.append(ConsoleNotifier(console))
    if settings.cairn_notify_macos:
        notifiers.append(MacOSNotifier())
    lark_app = _build_lark_app_notifier(settings)
    if lark_app is not None and settings.cairn_feishu_receive_id.strip():
        notifiers.append(lark_app)
    if settings.cairn_feishu_webhook_url.strip():
        notifiers.append(
            FeishuWebhookNotifier(
                webhook_url=settings.cairn_feishu_webhook_url,
                secret=settings.cairn_feishu_secret,
            )
        )
    return SignalDispatcher(
        notifiers=notifiers,
        state_db=state_db,
        cooldown_seconds=settings.cairn_signal_cooldown_seconds,
    )


def _allowed_open_ids(settings: CairnSettings) -> set[str]:
    return {
        x.strip()
        for x in settings.cairn_feishu_allowed_open_ids.split(",")
        if x.strip()
    }


async def _make_quote_fetcher(settings: CairnSettings):
    """Build an async structured live-quote helper over Longbridge HTTP transport (no extra WS)."""
    cfg, _ = await build_sdk_config_and_http(settings, use_http_pull=True)
    qctx = AsyncQuoteContext.create(cfg)

    async def _fetch(symbol: str) -> QuoteSnapshot | None:
        sym = symbol.upper()
        quotes = await qctx.quote([sym])
        if not quotes:
            return None
        q = quotes[0]
        return QuoteSnapshot(
            symbol=q.symbol.upper(),
            market=Market.from_symbol(q.symbol),
            last_done=float(q.last_done),
            prev_close=float(q.prev_close),
            open=float(q.open),
            high=float(q.high),
            low=float(q.low),
            volume=int(q.volume),
            turnover=float(q.turnover),
            timestamp_str=str(q.timestamp),
        )

    return _fetch


@app.command("init")
def init_cmd(
    home: Optional[Path] = typer.Option(None, help="自定义主目录路径（默认 ~/.cairn，或 CAIRN_HOME）"),
    force: bool = typer.Option(False, "--force", help="覆盖已存在的默认配置文件"),
) -> None:
    """初始化 Cairn 配置与数据主目录（默认 ~/.cairn/），支持在任意目录全局调用 cairn。"""
    root, statuses = init_cairn_home(home=home, overwrite=force)
    tbl = Table(title=f"Cairn 主目录初始化完成 · {root}")
    tbl.add_column("文件", style="bold cyan")
    tbl.add_column("状态")
    tbl.add_column("完整路径", style="dim")
    label_map = {
        "created": "[green]已创建[/green]",
        "exists": "[yellow]已存在（保留）[/yellow]",
        "overwritten": "[orange3]已覆盖[/orange3]",
    }
    for rel, st in statuses.items():
        tbl.add_row(rel, label_map.get(st, st), str(root / rel))
    console.print(tbl)
    console.print(
        f"数据目录: [bold]{root / 'data'}[/bold] · 日志目录: [bold]{root / 'logs'}[/bold]\n"
        f"下一步：编辑 [cyan]{root / '.env'}[/cyan] 并运行 `cairn doctor` 验证连通。"
    )


@app.command("upgrade")
def upgrade_cmd(
    source: Optional[Path] = typer.Option(
        None,
        help="显式指定源码目录/worktree（不传时：若当前目录在 Cairn worktree 内则切换到当前 worktree，否则刷新已链接源码）",
    ),
    python: str = typer.Option("3.12", help="uv tool 目标 Python 版本"),
    restart_daemon: bool = typer.Option(True, "--restart/--no-restart", help="若后台 daemon 正在运行，更新后自动重启"),
) -> None:
    """强制刷新或切换全局 cairn 可编辑安装（支持多 git worktree 自动识别），并按需重启后台 daemon。"""
    uv_bin = shutil.which("uv")
    if not uv_bin:
        console.print("[bold red]✗ 未找到 `uv` 命令，请先确认 uv 已安装并在 PATH 中。[/bold red]")
        raise typer.Exit(code=1)

    installed_repo = find_repo_root()
    cwd_repo = find_cwd_repo_root()

    if source is not None:
        repo = source.expanduser().resolve()
        origin = "显式 --source"
    elif cwd_repo is not None:
        repo = cwd_repo
        origin = "当前目录 worktree"
    elif installed_repo is not None:
        repo = installed_repo
        origin = "当前已链接源码"
    else:
        repo = None
        origin = ""

    if repo is None or not (repo / "pyproject.toml").is_file():
        console.print(
            "[bold red]✗ 无法定位 Cairn 源码目录（未找到 pyproject.toml）。[/bold red]\n"
            "请在某个 Cairn worktree 目录内运行 `cairn upgrade`，或显式指定：`cairn upgrade --source /path/to/cairn`"
        )
        raise typer.Exit(code=1)

    if installed_repo is not None and installed_repo != repo:
        console.print(
            f"[bold yellow]切换全局 cairn 源码 ({origin})：[/bold yellow]\n"
            f"  旧路径: [dim]{installed_repo}[/dim]\n"
            f"  新路径: [bold cyan]{repo}[/bold cyan]"
        )
    else:
        console.print(f"[dim]目标源码 ({origin}): {repo}[/dim]")

    _, mgr = _build_daemon_manager()
    st = mgr.status(clean_stale=True)
    prev_state = st.state if (st.running and st.state is not None) else None

    if prev_state is not None and restart_daemon:
        console.print(f"[dim]检测到后台 daemon 运行中 (PID={prev_state.pid}, target={prev_state.target})，先优雅停止...[/dim]")
        try:
            mgr.stop(timeout=10.0)
        except DaemonError as exc:
            console.print(f"[bold red]✗ 停止旧 daemon 失败：{exc}[/bold red]")
            raise typer.Exit(code=1)

    cmd = [uv_bin, "tool", "install", "--editable", str(repo), "--python", python, "--reinstall"]
    console.print(f"[cyan]正在刷新全局 cairn 命令：[/cyan][dim]{' '.join(cmd)}[/dim]")
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        console.print(f"[bold red]✗ `uv tool install` 执行失败（exit_code={res.returncode}）。[/bold red]")
        raise typer.Exit(code=res.returncode)

    console.print(f"[bold green]✓ 全局 cairn 已强制刷新[/bold green]（源码: [dim]{repo}[/dim]）")

    if prev_state is not None and restart_daemon:
        try:
            new_state = mgr.start(
                prev_state.argv,
                target=prev_state.target,
                mode=prev_state.mode,
                startup_wait=1.5,
            )
            console.print(
                f"[bold green]✓ 已自动重启后台 daemon[/bold green] "
                f"(PID=[bold cyan]{new_state.pid}[/bold cyan], target={new_state.target})"
            )
        except DaemonError as exc:
            console.print(f"[bold red]✗ 全局命令已更新，但重启 daemon 失败：{exc}[/bold red]")
            raise typer.Exit(code=1)


@auth_app.command("register")
def auth_register(
    name: str = typer.Option("Cairn Quant", help="OAuth 客户端显示名称"),
    region: str = typer.Option("global", help="注册入口节点: global | cn"),
    env_file: Optional[Path] = typer.Option(None, help="写入的 .env 文件路径（默认 ~/.cairn/.env）"),
) -> None:
    """一次性向 Longbridge 注册 Cairn 专属 OAuth Client ID 并写入 ~/.cairn/.env。"""
    settings = load_settings()
    settings.ensure_dirs()
    target_env = env_file.expanduser().resolve() if env_file is not None else settings.env_file_path
    client_id = asyncio.run(register_oauth_client(client_name=name, region=region))
    persist_env_var(target_env, "CAIRN_AUTH_MODE", "oauth")
    persist_env_var(target_env, "CAIRN_OAUTH_CLIENT_ID", client_id)
    console.print(f"[bold green]✓ OAuth Client 注册成功！[/bold green] client_id = [cyan]{client_id}[/cyan]")
    console.print(f"已自动写入 [bold]{target_env}[/bold]。接下来运行 `cairn doctor` 完成首次浏览器授权即可。")


@app.command("doctor")
def doctor() -> None:
    """体检：校验认证、账户资产档位、免费行情权限、三地实时连接与本地缓存状态。"""
    settings, state_db, store = _load_runtime()

    async def _run() -> None:
        cfg, _ = await build_sdk_config_and_http(settings, use_http_pull=True, enable_print_packages=False)
        qctx = AsyncQuoteContext.create(cfg)
        tctx = AsyncTradeContext.create(cfg)

        member_id = await qctx.member_id()
        quote_level = await qctx.quote_level()
        packages = await qctx.quote_package_details()

        console.print(f"\n[bold cyan]Cairn 系统体检[/bold cyan] · Member ID: [bold]{member_id}[/bold] · Quote Level: {quote_level}")
        console.print(
            f"主目录: [bold]{settings.cairn_home}[/bold] · 认证模式: [bold]{settings.cairn_auth_mode}[/bold] · "
            f"执行模式: [bold]{settings.cairn_execution_mode.value}[/bold]"
        )

        # Account assets & tier check
        try:
            balances = await tctx.account_balance()
            for b in balances:
                console.print(
                    f"账户净资产 ({b.currency}): [bold]{b.net_assets}[/bold] · 现金: {b.total_cash} · 购买力: {b.buy_power}"
                )
        except Exception as exc:
            console.print(f"[yellow]账户资产查询跳过（可能未勾选资产权限或为美股区账户）: {exc}[/yellow]")

        # Active quote packages
        pkg_table = Table(title="当前已激活 OpenAPI 行情权限")
        pkg_table.add_column("Key", style="cyan")
        pkg_table.add_column("名称")
        pkg_table.add_column("说明")
        for p in packages:
            pkg_table.add_row(str(p.key), str(p.name), str(p.description))
        console.print(pkg_table)

        # Quick quote probe across HK / US / CN (does NOT consume history K-line quota)
        probe_syms = ["700.HK", "AAPL.US", "600519.SH"]
        quotes = await qctx.quote(probe_syms)
        q_table = Table(title="三地实时行情连通测试（不消耗历史 K 线配额）")
        q_table.add_column("标的", style="bold")
        q_table.add_column("最新价", justify="right")
        q_table.add_column("成交量(原值)", justify="right")
        q_table.add_column("最新时间(UTC)")
        for q in quotes:
            q_table.add_row(q.symbol, str(q.last_done), f"{q.volume:,}", str(q.timestamp))
        console.print(q_table)

        # Quota & cache status
        used = len(state_db.get_month_symbols())
        mb = store.disk_usage_bytes() / (1024 * 1024)
        console.print(
            f"本月配额账本: [bold]{used}/{settings.cairn_monthly_quota_budget}[/bold] 只 · "
            f"本地分钟线缓存体积: [bold]{mb:.2f} MB[/bold]\n"
        )

    asyncio.run(_run())


@app.command("quota")
def quota_cmd(
    seed: Optional[str] = typer.Option(None, help="手动登记本月已在外部查询过的逗号分隔标的，如 700.HK,AAPL.US"),
) -> None:
    """查看当月免费独立标的配额账本。"""
    settings, state_db, _ = _load_runtime()
    if seed:
        syms = [s.strip().upper() for s in seed.split(",") if s.strip()]
        added = state_db.seed_month_symbols(syms)
        console.print(f"[green]已登记 {added} 个外部标的到本月账本。[/green]")

    rows = state_db.get_month_symbols()
    month = state_db.current_month_key()
    tbl = Table(title=f"月度独立标的配额账本 ({month}) — 已用 {len(rows)} / 预算 {settings.cairn_monthly_quota_budget}")
    tbl.add_column("标的", style="bold cyan")
    tbl.add_column("首次查询 (UTC)")
    tbl.add_column("最近查询 (UTC)")
    tbl.add_column("本月调用次数", justify="right")
    for r in rows:
        tbl.add_row(r["symbol"], r["first_seen_at"][:19], r["last_seen_at"][:19], str(r["query_count"]))
    console.print(tbl)


@app.command("cache")
def cache_cmd() -> None:
    """查看本地分钟线 / 日线 Parquet 确定性缓存数据库摘要。"""
    _, state_db, store = _load_runtime()
    rows = state_db.list_sync_coverage()
    mb = store.disk_usage_bytes() / (1024 * 1024)
    tbl = Table(title=f"Cairn 本地行情缓存库（Parquet + DuckDB · 占用 {mb:.2f} MB）")
    tbl.add_column("标的", style="bold cyan")
    tbl.add_column("周期")
    tbl.add_column("时段")
    tbl.add_column("K线数", justify="right")
    tbl.add_column("最早时间 (UTC)")
    tbl.add_column("最新时间 (UTC)")
    tbl.add_column("账户历史下限")
    for r in rows:
        tbl.add_row(
            r["symbol"],
            r["period"],
            r["session"],
            f"{int(r['bar_count']):,}",
            (r["earliest_ts"] or "-")[:19],
            (r["latest_ts"] or "-")[:19],
            r["history_floor_date"] or "-",
        )
    console.print(tbl)


@app.command("sync")
def sync_cmd(
    symbols: Optional[str] = typer.Option(None, help="逗号分隔标的，如 700.HK,AAPL.US,600519.SH（留空读 universe.yaml）"),
    period: Period = typer.Option(Period.MIN_1, help="K 线周期: 1m, 5m, 15m, 30m, 1h, day, week, month"),
    days: int = typer.Option(15, help="向前回补天数（未传 --start 时生效）"),
    start: Optional[str] = typer.Option(None, help="起始日期 YYYY-MM-DD"),
    end: Optional[str] = typer.Option(None, help="结束日期 YYYY-MM-DD"),
    session: TradeSessionFilter = typer.Option(TradeSessionFilter.INTRADAY, help="交易时段: intraday | all"),
    force_refresh: bool = typer.Option(False, help="忽略缓存命中判断强制重拉"),
    universe_file: Optional[Path] = typer.Option(None, help="观察池配置文件（默认 ~/.cairn/config/universe.yaml）"),
) -> None:
    """缓存优先增量同步历史分钟/日线到本地 Parquet 数据库（使用 HTTP 拉取，不干扰实盘长连接）。"""
    settings, state_db, store = _load_runtime()

    target_list: list[tuple[str, TradeSessionFilter]] = []
    if symbols:
        for s in symbols.split(","):
            if s.strip():
                target_list.append((s.strip().upper(), session))
    else:
        uni = load_universe(universe_file or settings.universe_file)
        for sym, _, sym_sess, _ in uni.all_symbols():
            target_list.append((sym, sym_sess))

    end_dt = (
        datetime.fromisoformat(f"{end}T23:59:59+00:00")
        if end
        else datetime.now(timezone.utc)
    )
    start_dt = (
        datetime.fromisoformat(f"{start}T00:00:00+00:00")
        if start
        else (end_dt - timedelta(days=days))
    )

    async def _run() -> None:
        cfg, http_cli = await build_sdk_config_and_http(settings, use_http_pull=True)
        qctx = AsyncQuoteContext.create(cfg)
        syncer = HistorySyncer(
            quote_ctx=qctx,
            store=store,
            state_db=state_db,
            quota_budget=settings.cairn_monthly_quota_budget,
            http_client=http_cli,
        )

        # Sync static info (for HK lot_size, currency, names) in a single batch
        sym_only = [s for s, _ in target_list]
        try:
            await syncer.sync_static_info(sym_only)
        except Exception as exc:
            console.print(f"[yellow]静态信息同步警告: {exc}[/yellow]")

        tbl = Table(title=f"同步结果 ({period.value} · {start_dt.strftime('%Y-%m-%d')} → {end_dt.strftime('%Y-%m-%d')})")
        tbl.add_column("标的", style="bold cyan")
        tbl.add_column("缓存命中")
        tbl.add_column("本次拉取", justify="right")
        tbl.add_column("本地总条数", justify="right")
        tbl.add_column("API次数", justify="right")
        tbl.add_column("新占配额")
        tbl.add_column("备注")

        for sym, sym_sess in target_list:
            try:
                rep = await syncer.sync_symbol(
                    symbol=sym,
                    period=period,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    session=sym_sess,
                    force_refresh=force_refresh,
                )
                await syncer.sync_corp_actions(sym)
                tbl.add_row(
                    rep.symbol,
                    "[green]HIT[/green]" if rep.cache_hit_only else "[yellow]SYNC[/yellow]",
                    f"{rep.fetched_bars:,}",
                    f"{rep.total_cached_bars:,}",
                    str(rep.api_calls),
                    "是(+1)" if rep.new_quota_consumed else "否(0)",
                    rep.note,
                )
            except QuotaBudgetExceededError as exc:
                console.print(f"[bold red]{exc}[/bold red]")
                break

        console.print(tbl)

    asyncio.run(_run())


@app.command("backtest")
def backtest_cmd(
    strategy: str = typer.Option("ema_cross", help=f"策略类型: {', '.join(sorted(STRATEGY_REGISTRY))}"),
    symbols: str = typer.Option("700.HK,AAPL.US,600519.SH", help="逗号分隔回测标的"),
    period: Period = typer.Option(Period.MIN_1, help="K 线周期"),
    days: int = typer.Option(15, help="回测最近 N 天（未传 --start 时生效）"),
    start: Optional[str] = typer.Option(None, help="起始日期 YYYY-MM-DD"),
    end: Optional[str] = typer.Option(None, help="结束日期 YYYY-MM-DD"),
    capital: float = typer.Option(100_000.0, help="初始资金（按各市场本币计）"),
    slippage_bps: float = typer.Option(2.0, help="双边滑点（bps，默认 2 = 0.02%）"),
    adjust: AdjustMode = typer.Option(AdjustMode.FORWARD, help="复权方式: forward | none"),
    session: TradeSessionFilter = typer.Option(TradeSessionFilter.INTRADAY, help="交易时段"),
    html: Optional[Path] = typer.Option(None, help="导出独立 HTML 报告路径"),
) -> None:
    """完全基于本地 Parquet 分钟线缓存运行零未来函数三地回测。"""
    _, state_db, store = _load_runtime()
    end_dt = datetime.fromisoformat(f"{end}T23:59:59+00:00") if end else datetime.now(timezone.utc)
    start_dt = datetime.fromisoformat(f"{start}T00:00:00+00:00") if start else (end_dt - timedelta(days=days))

    results: list[BacktestResult] = []
    tbl = Table(title=f"Cairn 本地缓存回测报告 · 策略={strategy} · 周期={period.value} · 复权={adjust.value}")
    tbl.add_column("标的", style="bold cyan")
    tbl.add_column("市场")
    tbl.add_column("K线数", justify="right")
    tbl.add_column("策略收益", justify="right")
    tbl.add_column("买入持有", justify="right")
    tbl.add_column("夏普", justify="right")
    tbl.add_column("最大回撤", justify="right")
    tbl.add_column("胜率(笔数)", justify="right")
    tbl.add_column("总费用", justify="right")
    tbl.add_column("拒单", justify="right")

    for raw_sym in [s.strip().upper() for s in symbols.split(",") if s.strip()]:
        bars = store.load_bars(raw_sym, period, start=start_dt, end=end_dt, session=session, adjust=adjust)
        if not bars:
            console.print(f"[yellow]⚠ {raw_sym} 本地无 {period.value} 缓存数据，请先运行 `uv run cairn sync --symbols {raw_sym}`[/yellow]")
            continue

        st = state_db.get_static(raw_sym)
        lot_size = st.lot_size if st else None
        strat_obj = create_strategy(strategy, name=strategy)
        engine = BacktestEngine(
            initial_capital=capital,
            slippage_bps=slippage_bps,
            lot_size=lot_size,
        )
        res = engine.run(raw_sym, period, bars, strat_obj)
        results.append(res)
        ret_color = "green" if res.total_return_pct >= 0 else "red"
        tbl.add_row(
            res.symbol,
            res.market.value,
            f"{res.bars_count:,}",
            f"[{ret_color}]{res.total_return_pct:+.2f}%[/{ret_color}]",
            f"{res.buy_hold_return_pct:+.2f}%",
            f"{res.sharpe_ratio:.2f}",
            f"[red]-{res.max_drawdown_pct:.2f}%[/red]",
            f"{res.win_rate_pct:.1f}% ({res.closed_round_trips})",
            f"{res.total_fees:.2f}",
            str(res.rejected_orders),
        )

    console.print(tbl)
    if html and results:
        out = render_html_report(results, html)
        console.print(f"[bold green]✓ HTML 报告已生成：[/bold green]{out.resolve()}")


@app.command("notify-test")
def notify_test(
    symbol: str = typer.Option("600519.SH", help="测试信号标的"),
) -> None:
    """发送一条测试信号，验证终端日志 + macOS 系统通知 + 飞书自建应用机器人卡片。"""
    settings, state_db, _ = _load_runtime()
    dispatcher = _build_dispatcher(settings, state_db)
    sig = Signal(
        signal_id=f"test:{symbol}:{int(datetime.now(timezone.utc).timestamp())}",
        strategy="cairn_self_test",
        symbol=symbol.upper(),
        market=Market.from_symbol(symbol),
        period=Period.MIN_1,
        side=SignalSide.BUY,
        price=1472.36,
        timestamp=datetime.now(timezone.utc),
        reason="Cairn 信号推送通道联调测试（飞书自建应用 + 终端 + macOS 通知）",
        indicators={"ema_9": 1473.1, "ema_21": 1470.5, "vol_ratio": 1.45},
    )
    outcomes = asyncio.run(dispatcher.dispatch(sig, force=True))
    console.print(f"[bold]推送回执：[/bold]{outcomes}")
    for n in dispatcher.notifiers:
        if isinstance(n, LarkAppNotifier) and n.last_error:
            console.print(f"[bold red]飞书自建应用发送失败详情：[/bold red]{n.last_error}")


@app.command("bot")
def bot_cmd(
    duration: Optional[float] = typer.Option(None, help="可选运行时长（秒），留空常驻运行"),
) -> None:
    """独立启动飞书 WebSocket 长连接机器人（无须公网IP；支持 /ping /status /quota /cache /quote 等双向指令）。"""
    settings, state_db, store = _load_runtime()
    lark_app = _build_lark_app_notifier(settings)
    if lark_app is None:
        console.print(
            "[bold red]未配置 CAIRN_FEISHU_APP_ID / CAIRN_FEISHU_APP_SECRET。[/bold red]\n"
            "请先在 .env 中填写飞书自建应用的 App ID 与 App Secret，并在飞书开放平台开启「使用长连接接收事件」"
            "（订阅 `im.message.receive_v1` 和 `card.action.trigger`）。"
        )
        raise typer.Exit(code=1)

    dispatcher = _build_dispatcher(settings, state_db)

    async def _run() -> None:
        quote_fetcher = None
        try:
            quote_fetcher = await _make_quote_fetcher(settings)
        except Exception as exc:
            console.print(f"[yellow]Longbridge 行情未就绪（/quote 将暂不可用，其余指令正常）: {exc}[/yellow]")

        router = LarkCommandRouter(
            state_db=state_db,
            store=store,
            quota_budget=settings.cairn_monthly_quota_budget,
            execution_mode=settings.cairn_execution_mode.value,
            dispatcher=dispatcher,
            allowed_open_ids=_allowed_open_ids(settings),
            quote_fetcher=quote_fetcher,
        )
        ws_bot = LarkWsBot(
            app_id=settings.cairn_feishu_app_id,
            app_secret=settings.cairn_feishu_app_secret,
            notifier=lark_app,
            router=router,
            domain=settings.cairn_feishu_domain,
            main_loop=asyncio.get_running_loop(),
            console=console,
        )
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig_num in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig_num, stop_event.set)
            except NotImplementedError:
                pass

        ws_bot.start_in_background()
        console.print("[cyan]请在飞书给机器人发 `/ping` 测试连通并获取你的 open_id / chat_id（Ctrl+C 停止）...[/cyan]")
        try:
            if duration and duration > 0:
                await asyncio.wait_for(stop_event.wait(), timeout=duration)
            else:
                await stop_event.wait()
        except asyncio.TimeoutError:
            pass
        finally:
            ws_bot.stop()
            console.print("[bold]飞书 WebSocket 机器人已停止。[/bold]")

    asyncio.run(_run())


@app.command("monitor")
def monitor_cmd(
    mode: ExecutionMode = typer.Option(ExecutionMode.SIGNAL_ONLY, help="执行模式: signal_only | paper | live"),
    universe_file: Optional[Path] = typer.Option(None, help="观察池配置（默认 ~/.cairn/config/universe.yaml）"),
    strategies_file: Optional[Path] = typer.Option(None, help="策略配置（默认 ~/.cairn/config/strategies.yaml）"),
    duration: Optional[float] = typer.Option(None, help="可选运行时长（秒），用于自动化冒烟测试"),
) -> None:
    """启动唯一 WebSocket QuoteHub 实时监控港/A/美分钟线，自动写本地缓存、推送信号并联动飞书 WebSocket 双向指令。"""
    settings, state_db, store = _load_runtime()
    uni = load_universe(universe_file or settings.universe_file)
    strat_cfg = load_strategies_config(strategies_file or settings.strategies_file)

    symbol_sessions = {sym: sess for sym, _, sess, _ in uni.all_symbols()}
    active_strategies = []
    for item in strat_cfg.strategies:
        if not item.enabled:
            continue
        active_strategies.append(
            (create_strategy(item.type, name=item.name, params=item.params), item.period, item.symbols)
        )

    dispatcher = _build_dispatcher(settings, state_db)
    lark_app = _build_lark_app_notifier(settings)

    async def _run() -> None:
        cfg, _ = await build_sdk_config_and_http(
            settings,
            use_http_pull=False,  # WebSocket required for live candlestick push
            push_confirmed=True,
            execution_mode=mode,
        )

        order_mgr: OrderManager | None = None
        if mode != ExecutionMode.SIGNAL_ONLY:
            qctx_check = AsyncQuoteContext.create(cfg)
            actual_member = str(await qctx_check.member_id())
            if mode == ExecutionMode.LIVE and actual_member != settings.cairn_confirm_member_id.strip():
                raise RuntimeError(
                    f"安全拦截：当前登录 Member ID ({actual_member}) 与 CAIRN_CONFIRM_MEMBER_ID "
                    f"({settings.cairn_confirm_member_id}) 不一致，拒绝进入 LIVE 模式！"
                )
            tctx = AsyncTradeContext.create(cfg, loop_=asyncio.get_running_loop())
            order_mgr = OrderManager(
                mode=mode,
                risk_manager=RiskManager(),
                state_db=state_db,
                trade_ctx=tctx,
            )
            await order_mgr.start_trade_push()
        else:
            order_mgr = OrderManager(
                mode=ExecutionMode.SIGNAL_ONLY,
                risk_manager=RiskManager(),
                state_db=state_db,
            )

        hub = QuoteHub(
            sdk_config=cfg,
            store=store,
            dispatcher=dispatcher,
            strategies=active_strategies,
            symbol_sessions=symbol_sessions,
            order_manager=order_mgr,
            warmup_bars=uni.defaults.warmup_bars,
            console=console,
        )

        # Start Feishu WebSocket long-connection bot alongside QuoteHub when configured
        ws_bot: LarkWsBot | None = None
        if lark_app is not None and settings.cairn_feishu_ws_enabled:
            quote_fetcher = await _make_quote_fetcher(settings)
            router = LarkCommandRouter(
                state_db=state_db,
                store=store,
                quota_budget=settings.cairn_monthly_quota_budget,
                execution_mode=mode.value,
                dispatcher=dispatcher,
                allowed_open_ids=_allowed_open_ids(settings),
                quote_fetcher=quote_fetcher,
                status_provider=lambda: {
                    "subscribed_count": len(hub._collect_subscriptions()),
                    "bars_received": hub.bars_received,
                },
            )
            ws_bot = LarkWsBot(
                app_id=settings.cairn_feishu_app_id,
                app_secret=settings.cairn_feishu_app_secret,
                notifier=lark_app,
                router=router,
                domain=settings.cairn_feishu_domain,
                main_loop=asyncio.get_running_loop(),
                console=console,
            )
            ws_bot.start_in_background()

        loop = asyncio.get_running_loop()
        for sig_num in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig_num, hub.stop)
            except NotImplementedError:
                pass

        try:
            await hub.run(duration_seconds=duration)
        finally:
            if ws_bot is not None:
                ws_bot.stop()

    asyncio.run(_run())


def _build_daemon_manager(settings: CairnSettings | None = None) -> tuple[CairnSettings, DaemonManager]:
    s = settings or load_settings()
    s.ensure_dirs()
    mgr = DaemonManager(
        state_file=s.cairn_data_dir / "daemon.json",
        log_file=s.cairn_logs_dir / "cairn-daemon.log",
        work_dir=s.cairn_home,
    )
    return s, mgr


@daemon_app.command("start")
def daemon_start(
    target: DaemonTarget = typer.Option(
        DaemonTarget.MONITOR,
        help="后台运行目标: monitor（实时行情+飞书WS，默认）| bot（仅飞书WS机器人）",
    ),
    mode: ExecutionMode = typer.Option(
        ExecutionMode.SIGNAL_ONLY,
        help="monitor 执行模式: signal_only | paper | live",
    ),
    universe_file: Optional[Path] = typer.Option(None, help="观察池配置（默认 ~/.cairn/config/universe.yaml）"),
    strategies_file: Optional[Path] = typer.Option(None, help="策略配置（默认 ~/.cairn/config/strategies.yaml）"),
    startup_wait: float = typer.Option(1.5, help="启动健康检查等待秒数"),
) -> None:
    """在后台启动 Cairn 守护进程（默认同时运行实盘分钟线监控与飞书 WS 机器人）。"""
    settings, mgr = _build_daemon_manager()
    uni_path = (universe_file.expanduser().resolve() if universe_file else settings.universe_file)
    strat_path = (strategies_file.expanduser().resolve() if strategies_file else settings.strategies_file)
    argv = mgr.build_command(
        target=target,
        mode=mode.value,
        universe_file=uni_path,
        strategies_file=strat_path,
    )
    try:
        state = mgr.start(argv, target=target.value, mode=mode.value, startup_wait=startup_wait)
    except DaemonError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1)

    console.print(
        f"[bold green]✓ Cairn daemon 已在后台启动[/bold green]\n"
        f"  PID: [bold cyan]{state.pid}[/bold cyan] · 目标: [bold]{state.target}[/bold]"
        + (f" · 模式: [bold]{state.mode}[/bold]" if state.target == DaemonTarget.MONITOR.value else "")
        + f"\n  主目录: [dim]{settings.cairn_home}[/dim]\n"
        f"  日志: [dim]{state.log_file}[/dim]\n"
        f"  查看状态: `cairn daemon status` · 实时日志: `cairn daemon logs -f`"
    )


@daemon_app.command("stop")
def daemon_stop(
    timeout: float = typer.Option(10.0, help="优雅退出（SIGTERM）等待秒数"),
    force: bool = typer.Option(False, "--force", "-f", help="超时后发送 SIGKILL 强制终止"),
) -> None:
    """优雅停止后台 Cairn 守护进程。"""
    _, mgr = _build_daemon_manager()
    try:
        stopped = mgr.stop(timeout=timeout, force=force)
    except DaemonError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1)

    if stopped is None:
        console.print("[yellow]Cairn daemon 当前未运行。[/yellow]")
        return
    console.print(
        f"[bold green]✓ Cairn daemon 已停止[/bold green] (PID={stopped.pid}, target={stopped.target})"
    )


@daemon_app.command("restart")
def daemon_restart(
    target: Optional[DaemonTarget] = typer.Option(
        None,
        help="可选切换运行目标: monitor | bot（留空沿用上次配置，默认 monitor）",
    ),
    mode: Optional[ExecutionMode] = typer.Option(
        None,
        help="可选切换执行模式: signal_only | paper | live（留空沿用上次配置）",
    ),
    universe_file: Optional[Path] = typer.Option(None, help="可选覆盖观察池配置"),
    strategies_file: Optional[Path] = typer.Option(None, help="可选覆盖策略配置"),
    timeout: float = typer.Option(10.0, help="停止旧进程等待秒数"),
    force: bool = typer.Option(False, "--force", "-f", help="停止超时时强制终止"),
    startup_wait: float = typer.Option(1.5, help="启动健康检查等待秒数"),
) -> None:
    """重启后台 Cairn 守护进程（默认沿用上次目标与参数，支持按需覆盖）。"""
    settings, mgr = _build_daemon_manager()
    prev = mgr.read_state()

    explicit_override = any(x is not None for x in (target, mode, universe_file, strategies_file))
    argv: list[str] | None = None
    eff_target_str: str | None = None
    eff_mode_str: str | None = None

    if explicit_override:
        eff_target = target or (
            DaemonTarget(prev.target)
            if prev and prev.target in (DaemonTarget.MONITOR.value, DaemonTarget.BOT.value)
            else DaemonTarget.MONITOR
        )
        eff_mode = mode.value if mode else (prev.mode if prev else ExecutionMode.SIGNAL_ONLY.value)
        uni_path = universe_file.expanduser().resolve() if universe_file else settings.universe_file
        strat_path = strategies_file.expanduser().resolve() if strategies_file else settings.strategies_file
        argv = mgr.build_command(
            target=eff_target,
            mode=eff_mode,
            universe_file=uni_path,
            strategies_file=strat_path,
        )
        eff_target_str = eff_target.value
        eff_mode_str = eff_mode

    try:
        stopped, started = mgr.restart(
            argv,
            target=eff_target_str,
            mode=eff_mode_str,
            timeout=timeout,
            force=force,
            startup_wait=startup_wait,
        )
    except DaemonError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1)

    if stopped is not None:
        console.print(f"[dim]已停止旧进程 PID={stopped.pid} (target={stopped.target})[/dim]")
    console.print(
        f"[bold green]✓ Cairn daemon 已重启[/bold green]\n"
        f"  PID: [bold cyan]{started.pid}[/bold cyan] · 目标: [bold]{started.target}[/bold]"
        + (f" · 模式: [bold]{started.mode}[/bold]" if started.target == DaemonTarget.MONITOR.value else "")
        + f"\n  日志: [dim]{started.log_file}[/dim]"
    )


@daemon_app.command("status")
def daemon_status() -> None:
    """查看后台 Cairn 守护进程运行状态。"""
    settings, mgr = _build_daemon_manager()
    st = mgr.status(clean_stale=True)

    tbl = Table(title="Cairn 后台守护进程状态")
    tbl.add_column("项目", style="bold cyan")
    tbl.add_column("值")

    if not st.running or st.state is None:
        tbl.add_row("状态", "[yellow]未运行 (STOPPED)[/yellow]")
        if st.stale_cleaned:
            tbl.add_row("清理记录", "已自动清理残留的过期 PID 文件")
        tbl.add_row("主目录", str(settings.cairn_home))
        if (src_root := find_repo_root()) is not None:
            tbl.add_row("当前链接源码", str(src_root))
        tbl.add_row("日志路径", str(mgr.log_file))
        console.print(tbl)
        return

    s = st.state
    tbl.add_row("状态", "[bold green]运行中 (RUNNING)[/bold green]")
    tbl.add_row("PID", str(s.pid))
    tbl.add_row("运行目标", s.target)
    if s.target == DaemonTarget.MONITOR.value:
        tbl.add_row("执行模式", s.mode)
    tbl.add_row("启动时间", s.started_at)
    tbl.add_row("运行时长", format_uptime(st.uptime_seconds))
    tbl.add_row("主目录", s.cwd)
    if (src_root := find_repo_root()) is not None:
        tbl.add_row("当前链接源码", str(src_root))
    tbl.add_row("日志文件", s.log_file)
    console.print(tbl)


@daemon_app.command("logs")
def daemon_logs(
    lines: int = typer.Option(50, "--lines", "-n", help="显示末尾行数"),
    follow: bool = typer.Option(False, "--follow", "-f", help="持续追踪最新日志（Ctrl+C 退出）"),
) -> None:
    """查看后台 Cairn 守护进程日志。"""
    _, mgr = _build_daemon_manager()
    if not mgr.log_file.exists():
        console.print(f"[yellow]日志文件尚不存在：{mgr.log_file}[/yellow]")
        return

    for line in mgr.read_logs(lines=lines):
        console.print(line, markup=False, highlight=False)

    if not follow:
        return

    console.print(f"[dim]--- 正在追踪 {mgr.log_file}（Ctrl+C 退出）---[/dim]")
    try:
        with mgr.log_file.open("r", encoding="utf-8", errors="replace") as fp:
            fp.seek(0, 2)
            while True:
                line = fp.readline()
                if line:
                    console.print(line.rstrip("\r\n"), markup=False, highlight=False)
                else:
                    time.sleep(0.25)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    app()
