"""Cairn CLI (`cairn`) — doctor, auth, quota, cache, sync, backtest, notify-test, monitor."""

from __future__ import annotations

import asyncio
import signal
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import typer
from longbridge.openapi import AsyncQuoteContext
from rich.console import Console
from rich.table import Table

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.metrics import BacktestResult, render_html_report
from cairn.broker.auth import build_sdk_config_and_http
from cairn.core.config import CairnSettings, load_universe
from cairn.core.errors import CairnDomainError
from cairn.core.models import (
    AdjustMode,
    ExecutionMode,
    Period,
    TradeSessionFilter,
)
from cairn.data.quota import QuotaBudgetExceededError, StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.syncer import HistorySyncer
from cairn.service.auth_service import AuthService
from cairn.service.runtime_manager import RuntimeManager
from cairn.strategy import STRATEGY_REGISTRY, create_strategy

app = typer.Typer(
    name="cairn",
    help="Cairn（叠石量化）— 港股 / A 股 / 美股三地分钟线缓存、回测与实时信号监控系统",
    no_args_is_help=True,
)
auth_app = typer.Typer(help="Longbridge OAuth 认证管理")
app.add_typer(auth_app, name="auth")

console = Console()


def _load_runtime(
    env_file: Path = Path(".env"),
    universe_file: Path = Path("config/universe.yaml"),
    strategies_file: Path = Path("config/strategies.yaml"),
) -> tuple[CairnSettings, StateDatabase, MarketDataStore, AuthService, RuntimeManager]:
    settings = CairnSettings(_env_file=env_file)  # type: ignore[call-arg]
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    auth_svc = AuthService(settings=settings, state_db=state_db, store=store, env_path=env_file)
    rt_mgr = RuntimeManager(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        universe_path=universe_file,
        strategies_path=strategies_file,
        console=console,
    )
    return settings, state_db, store, auth_svc, rt_mgr


@auth_app.command("register")
def auth_register(
    name: str = typer.Option("Cairn Quant", help="OAuth 客户端显示名称"),
    region: str = typer.Option("global", help="注册入口节点: global | cn"),
    env_file: Path = typer.Option(Path(".env"), help="写入的 .env 文件路径"),
) -> None:
    """一次性向 Longbridge 注册 Cairn 专属 OAuth Client ID 并写入 .env。"""
    _, _, _, auth_svc, _ = _load_runtime(env_file=env_file)
    client_id = asyncio.run(
        auth_svc.register_and_save_oauth_client(client_name=name, region=region)
    )
    console.print(f"[bold green]✓ OAuth Client 注册成功！[/bold green] client_id = [cyan]{client_id}[/cyan]")
    console.print(f"已自动写入 [bold]{env_file}[/bold]。接下来可运行 `uv run cairn doctor` 或在 `cairn web` 页面完成授权。")


@app.command("doctor")
def doctor() -> None:
    """体检：校验认证、账户资产档位、免费行情权限、三地实时连接与本地缓存状态。"""
    _, _, _, auth_svc, _ = _load_runtime()

    try:
        report = asyncio.run(auth_svc.run_doctor(allow_interactive_oauth=True))
    except CairnDomainError as exc:
        console.print(f"[bold red]{exc.message}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(
        f"\n[bold cyan]Cairn 系统体检[/bold cyan] · Member ID: [bold]{report['member_id']}[/bold] · "
        f"Quote Level: {report['quote_level']}"
    )
    console.print(
        f"认证模式: [bold]{report['auth_mode']}[/bold] · 执行模式: [bold]{report['execution_mode']}[/bold]"
    )

    if report["balances"]:
        for b in report["balances"]:
            console.print(
                f"账户净资产 ({b['currency']}): [bold]{b['net_assets']}[/bold] · "
                f"现金: {b['total_cash']} · 购买力: {b['buy_power']}"
            )
    elif report.get("balance_warning"):
        console.print(f"[yellow]{report['balance_warning']}[/yellow]")

    pkg_table = Table(title="当前已激活 OpenAPI 行情权限")
    pkg_table.add_column("Key", style="cyan")
    pkg_table.add_column("名称")
    pkg_table.add_column("说明")
    for p in report["packages"]:
        pkg_table.add_row(p["key"], p["name"], p["description"])
    console.print(pkg_table)

    q_table = Table(title="三地实时行情连通测试（不消耗历史 K 线配额）")
    q_table.add_column("标的", style="bold")
    q_table.add_column("最新价", justify="right")
    q_table.add_column("成交量(原值)", justify="right")
    q_table.add_column("最新时间(UTC)")
    for q in report["probe_quotes"]:
        q_table.add_row(q["symbol"], q["last_done"], f"{q['volume']:,}", q["timestamp"])
    console.print(q_table)

    console.print(
        f"本月配额账本: [bold]{report['quota']['used']}/{report['quota']['budget']}[/bold] 只 · "
        f"本地分钟线缓存体积: [bold]{report['disk_usage_mb']:.2f} MB[/bold]\n"
    )


@app.command("quota")
def quota_cmd(
    seed: Optional[str] = typer.Option(None, help="手动登记本月已在外部查询过的逗号分隔标的，如 700.HK,AAPL.US"),
) -> None:
    """查看当月免费独立标的配额账本。"""
    settings, state_db, _, _, _ = _load_runtime()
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
    _, state_db, store, _, _ = _load_runtime()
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
    universe_file: Path = typer.Option(Path("config/universe.yaml"), help="观察池配置文件"),
) -> None:
    """缓存优先增量同步历史分钟/日线到本地 Parquet 数据库（使用 HTTP 拉取，不干扰实盘长连接）。"""
    settings, state_db, store, _, _ = _load_runtime()

    target_list: list[tuple[str, TradeSessionFilter]] = []
    if symbols:
        for s in symbols.split(","):
            if s.strip():
                target_list.append((s.strip().upper(), session))
    else:
        uni = load_universe(universe_file)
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
    _, state_db, store, _, _ = _load_runtime()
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
    _, _, _, _, rt_mgr = _load_runtime()
    res = asyncio.run(rt_mgr.send_test_signal(symbol=symbol))
    console.print(f"[bold]推送回执：[/bold]{res['outcomes']}")
    if res.get("feishu_error"):
        console.print(f"[bold red]飞书自建应用发送失败详情：[/bold red]{res['feishu_error']}")


@app.command("bot")
def bot_cmd(
    duration: Optional[float] = typer.Option(None, help="可选运行时长（秒），留空常驻运行"),
) -> None:
    """独立启动飞书 WebSocket 长连接机器人（无须公网IP；支持 /ping /status /quota /cache /quote 等双向指令）。"""
    _, _, _, _, rt_mgr = _load_runtime()

    async def _run() -> None:
        try:
            await rt_mgr.start_feishu_bot(allow_interactive_oauth=True)
        except ValueError as exc:
            console.print(f"[bold red]{exc}[/bold red]")
            raise typer.Exit(code=1) from exc

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig_num in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig_num, stop_event.set)
            except NotImplementedError:
                pass

        console.print("[cyan]请在飞书给机器人发 `/ping` 测试连通并获取你的 open_id / chat_id（Ctrl+C 停止）...[/cyan]")
        try:
            if duration and duration > 0:
                await asyncio.wait_for(stop_event.wait(), timeout=duration)
            else:
                await stop_event.wait()
        except asyncio.TimeoutError:
            pass
        finally:
            await rt_mgr.stop_feishu_bot()
            console.print("[bold]飞书 WebSocket 机器人已停止。[/bold]")

    asyncio.run(_run())


@app.command("monitor")
def monitor_cmd(
    mode: ExecutionMode = typer.Option(ExecutionMode.SIGNAL_ONLY, help="执行模式: signal_only | paper | live"),
    universe_file: Path = typer.Option(Path("config/universe.yaml"), help="观察池配置"),
    strategies_file: Path = typer.Option(Path("config/strategies.yaml"), help="策略配置"),
    duration: Optional[float] = typer.Option(None, help="可选运行时长（秒），用于自动化冒烟测试"),
) -> None:
    """启动唯一 WebSocket QuoteHub 实时监控港/A/美分钟线，自动写本地缓存、推送信号并联动飞书 WebSocket 双向指令。"""
    _, _, _, _, rt_mgr = _load_runtime(
        universe_file=universe_file,
        strategies_file=strategies_file,
    )

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        try:
            await rt_mgr.start_monitor(
                mode=mode,
                start_feishu_ws=True,
                source="cli",
                allow_interactive_oauth=True,
                duration_seconds=duration,
            )
        except CairnDomainError as exc:
            console.print(f"[bold red]{exc.message}[/bold red]")
            raise typer.Exit(code=1) from exc

        def _on_sig() -> None:
            if rt_mgr._hub is not None:
                rt_mgr._hub.stop()

        for sig_num in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig_num, _on_sig)
            except NotImplementedError:
                pass

        try:
            await rt_mgr.wait_monitor()
        finally:
            await rt_mgr.stop_monitor(stop_feishu_ws=True)

    asyncio.run(_run())


@app.command("web")
def web_cmd(
    host: str = typer.Option("127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）"),
    port: int = typer.Option(8787, help="监听端口"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="启动后自动打开浏览器"),
    universe_file: Path = typer.Option(Path("config/universe.yaml"), help="观察池配置文件"),
    strategies_file: Path = typer.Option(Path("config/strategies.yaml"), help="策略配置文件"),
) -> None:
    """启动 Cairn 量化可视化工作台（回测、参数网格寻优、缓存配额、认证体检与实时监控看板）。"""
    import threading
    import webbrowser

    import uvicorn

    from cairn.web.app import create_app

    settings, state_db, store, auth_svc, rt_mgr = _load_runtime(
        universe_file=universe_file,
        strategies_file=strategies_file,
    )
    web_app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        universe_path=universe_file,
        strategies_path=strategies_file,
        auth_service=auth_svc,
        runtime_manager=rt_mgr,
    )
    url = f"http://{host}:{port}"
    console.print(f"[bold cyan]Cairn Web 工作台已启动：[/bold cyan]{url}")
    console.print("[dim]API 文档: {0}/api/docs · 按 Ctrl+C 停止[/dim]".format(url))

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    uvicorn.run(web_app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    app()
