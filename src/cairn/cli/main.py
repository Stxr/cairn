"""Cairn CLI (`cairn`) — doctor, auth, quota, cache, sync, backtest, notify-test, monitor."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import FrameType
from typing import Optional

import typer
from longbridge.openapi import AsyncQuoteContext
from rich.console import Console
from rich.table import Table

from cairn.backtest.engine import BacktestEngine
from cairn.backtest.metrics import BacktestResult, render_html_report
from cairn.broker.auth import build_sdk_config_and_http
from cairn.core.config import (
    CairnSettings,
    find_cwd_repo_root,
    find_repo_root,
    init_cairn_home,
    load_settings,
    load_universe,
)
from cairn.core.errors import CairnDomainError
from cairn.core.models import (
    AdjustMode,
    ExecutionMode,
    Market,
    Period,
    TradeSessionFilter,
)
from cairn.data.catalog import sync_symbol_catalog
from cairn.data.ops_log import OpsLogDatabase
from cairn.data.quota import QuotaBudgetExceededError, StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.data.syncer import HistorySyncer
from cairn.live.daemon import (
    DEFAULT_WEB_HOST,
    DEFAULT_WEB_PORT,
    DaemonError,
    DaemonManager,
    DaemonTarget,
    extract_web_bind_from_argv,
    format_lan_web_urls,
    format_uptime,
    format_web_url,
    is_loopback_host,
    is_port_in_use,
    is_wildcard_host,
    probe_local_cairn_web,
    read_web_runtime,
    remove_web_runtime,
    write_web_runtime,
)
from cairn.notify.slash_commands import CAIRN_SLASH_COMMANDS
from cairn.service.ai_service import AiService
from cairn.service.auth_service import AuthService
from cairn.service.backup_service import BackupService
from cairn.service.data_sync_service import DataSource, DataSyncService
from cairn.service.jin10_service import Jin10Service
from cairn.service.ops_service import OpsService
from cairn.service.runtime_manager import RuntimeManager
from cairn.service.watchlist_service import WatchlistService
from cairn.strategy import STRATEGY_REGISTRY, create_strategy

app = typer.Typer(
    name="cairn",
    help="Cairn（叠石量化）— 港股 / A 股 / 美股三地分钟线缓存、回测与实时信号监控系统",
    no_args_is_help=True,
)
auth_app = typer.Typer(help="Longbridge OAuth 认证管理")
app.add_typer(auth_app, name="auth")

ai_app = typer.Typer(help="AI 引擎与模型配置（status / config）", no_args_is_help=True)
app.add_typer(ai_app, name="ai")

daemon_app = typer.Typer(help="后台守护进程管理（start / stop / restart / status / logs）", no_args_is_help=True)
app.add_typer(daemon_app, name="daemon")

catalog_app = typer.Typer(help="三地（A 股 / 港股 / 美股）证券名称与代码目录缓存管理", no_args_is_help=True)
app.add_typer(catalog_app, name="catalog")

watchlist_app = typer.Typer(help="管理三地观察池 (universe.yaml)，与 Web 和飞书三端共享", no_args_is_help=True)
app.add_typer(watchlist_app, name="watchlist")

bot_app = typer.Typer(help="飞书自建应用 WebSocket 机器人与斜杠命令（/）补全同步")
app.add_typer(bot_app, name="bot")

weixin_app = typer.Typer(help="原生微信通道管理（腾讯 iLink 协议扫码绑定 / 状态 / 测试，无需 OpenClaw）", no_args_is_help=True)
app.add_typer(weixin_app, name="weixin")

backup_app = typer.Typer(help="Google Drive 云端增量备份与定时同步（rclone + launchd · 0 AI）", no_args_is_help=True)
app.add_typer(backup_app, name="backup")

ops_app = typer.Typer(
    help="常态化运维：Longbridge 每日增量同步（15次重试+飞书告警）、launchd 定时管理与 cairn_ops.sqlite 诊断",
    no_args_is_help=True,
)
app.add_typer(ops_app, name="ops")

factor_app = typer.Typer(
    help="量化因子打分面板：申万 31 行业月频景气-拥挤度排雷与跨资产 ETF 抗溢价轮动（离线零网络）",
    no_args_is_help=True,
)
app.add_typer(factor_app, name="factor")

campaign_app = typer.Typer(
    help="模拟盘多因子自动调仓与滚动因子挖掘战役（严格仅限 PAPER 模拟盘）",
    no_args_is_help=True,
)
app.add_typer(campaign_app, name="campaign")

jin10_app = typer.Typer(
    help="金十数据 MCP 财经数据服务（7x24 快讯 / 深度资讯 / 本周财经日历 / 宏观行情 / 配额管理）",
    no_args_is_help=True,
)
app.add_typer(jin10_app, name="jin10")

console = Console()


def _load_runtime(
    env_file: Path | None = None,
    universe_file: Path | None = None,
    strategies_file: Path | None = None,
) -> tuple[CairnSettings, StateDatabase, MarketDataStore, AuthService, RuntimeManager]:
    settings = load_settings()
    settings.ensure_dirs()
    eff_env = env_file.expanduser().resolve() if env_file is not None else settings.env_file_path
    eff_uni = universe_file.expanduser().resolve() if universe_file is not None else settings.universe_file
    eff_strat = strategies_file.expanduser().resolve() if strategies_file is not None else settings.strategies_file
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    auth_svc = AuthService(settings=settings, state_db=state_db, store=store, env_path=eff_env)
    rt_mgr = RuntimeManager(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        universe_path=eff_uni,
        strategies_path=eff_strat,
        console=console,
    )
    return settings, state_db, store, auth_svc, rt_mgr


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
        f"下一步：运行 `cairn catalog sync` 同步港/美/A 三地证券名称目录（零配额），"
        f"编辑 [cyan]{root / '.env'}[/cyan] 并运行 `cairn doctor` 验证连通。"
    )


def _resolve_installed_cairn_python() -> str:
    """Return the Python interpreter backing the global `cairn` executable after upgrade."""
    cairn_bin = shutil.which("cairn")
    if cairn_bin:
        try:
            lines = Path(cairn_bin).read_text(encoding="utf-8", errors="ignore").splitlines()
            if lines and lines[0].startswith("#!"):
                shebang = lines[0][2:].strip()
                if shebang and not shebang.startswith("/usr/bin/env "):
                    interp = shebang.split()[0]
                    if Path(interp).is_file():
                        return interp
        except Exception:
            pass
    return sys.executable


def _rewrite_daemon_argv_python(argv: list[str], python_exe: str) -> list[str]:
    """Ensure restarted daemon uses the refreshed global interpreter instead of an old worktree .venv."""
    if argv and "-m" in argv and "cairn.cli.main" in argv:
        return [python_exe, *argv[1:]]
    return list(argv)


def _sync_home_scripts_link(repo: Path, cairn_home: Path) -> Path | None:
    """Keep `~/.cairn/scripts` symlinked to the active repo's `scripts/` directory."""
    src_scripts = (repo / "scripts").resolve()
    if not src_scripts.is_dir():
        return None
    link_path = cairn_home / "scripts"
    try:
        if link_path.is_symlink():
            if link_path.resolve() == src_scripts:
                return link_path
            link_path.unlink()
        elif link_path.exists():
            # Respect a user-managed physical directory
            return None
        link_path.parent.mkdir(parents=True, exist_ok=True)
        link_path.symlink_to(src_scripts)
        return link_path
    except OSError:
        return None


@app.command("upgrade")
def upgrade_cmd(
    source: Optional[Path] = typer.Option(
        None,
        help="显式指定源码目录/worktree（不传时：若当前目录在 Cairn worktree 内则切换到当前 worktree，否则刷新已链接源码）",
    ),
    python: str = typer.Option("3.12", help="uv tool 目标 Python 版本"),
    build_web: bool = typer.Option(
        True,
        "--web/--no-web",
        help="源码目录包含前端依赖时自动执行 web npm run build",
    ),
    restart_daemon: bool = typer.Option(True, "--restart/--no-restart", help="若后台 daemon 正在运行，更新后自动重启"),
) -> None:
    """一键编译前端（web/dist）、刷新全局 cairn 可编辑安装，并按需平滑重启后台 daemon。"""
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

    web_dir = repo / "web"
    if build_web and (web_dir / "package.json").is_file():
        npm_bin = shutil.which("npm")
        if not npm_bin:
            console.print("[yellow]⚠ 未找到 `npm` 命令，跳过前端构建。[/yellow]")
        elif not (web_dir / "node_modules").exists():
            console.print(
                f"[yellow]⚠ 未检测到 {web_dir / 'node_modules'}，跳过前端构建（如需编译请先在 web/ 安装依赖）。[/yellow]"
            )
        else:
            console.print(f"[cyan]正在编译前端资源：[/cyan][dim]{npm_bin} run build ({web_dir})[/dim]")
            web_res = subprocess.run([npm_bin, "run", "build"], cwd=str(web_dir), check=False)
            if web_res.returncode != 0:
                console.print(f"[bold red]✗ 前端构建失败（exit_code={web_res.returncode}），已中止升级。[/bold red]")
                raise typer.Exit(code=web_res.returncode)
            console.print(f"[bold green]✓ 前端构建完成[/bold green]（输出: [dim]{web_dir / 'dist'}[/dim]）")

    _, mgr = _build_daemon_manager()
    launchd_st = (
        mgr.get_launchd_status()
        if (restart_daemon and hasattr(mgr, "get_launchd_status"))
        else {"loaded": False}
    )
    st = mgr.status(clean_stale=True)
    prev_state = st.state if (st.running and st.state is not None) else None

    if prev_state is not None and restart_daemon and not launchd_st["loaded"]:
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
    scripts_link = _sync_home_scripts_link(repo, load_settings().cairn_home)
    if scripts_link is not None:
        console.print(f"[dim]运维脚本入口已链接: {scripts_link} -> {repo / 'scripts'}[/dim]")

    if launchd_st["loaded"] and restart_daemon:
        try:
            new_ld = mgr.restart_launchd_agent()
            console.print(
                f"[bold green]✓ 已通过 launchd 平滑重启常驻 daemon[/bold green] "
                f"(label=[bold cyan]{new_ld['label']}[/bold cyan], PID={new_ld.get('pid') or '-'})"
            )
            if new_ld.get("web_host") is not None and new_ld.get("web_port") is not None:
                console.print("\n".join(_format_web_access_lines(str(new_ld["web_host"]), int(new_ld["web_port"]))))
        except DaemonError as exc:
            console.print(f"[bold red]✗ 全局命令已更新，但重启 launchd daemon 失败：{exc}[/bold red]")
            raise typer.Exit(code=1)
    elif prev_state is not None and restart_daemon:
        try:
            restart_argv = _rewrite_daemon_argv_python(
                prev_state.argv,
                _resolve_installed_cairn_python(),
            )
            new_state = mgr.start(
                restart_argv,
                target=prev_state.target,
                mode=prev_state.mode,
                web_url=prev_state.web_url,
                startup_wait=1.5,
            )
            console.print(
                f"[bold green]✓ 已自动重启后台 daemon[/bold green] "
                f"(PID=[bold cyan]{new_state.pid}[/bold cyan], target={new_state.target})"
            )
            bind = extract_web_bind_from_argv(new_state.argv)
            if bind is not None:
                console.print("\n".join(_format_web_access_lines(bind[0], bind[1])))
            elif new_state.web_url:
                console.print(f"  本机访问:   [bold cyan]{new_state.web_url}[/bold cyan]")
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
    _, _, _, auth_svc, _ = _load_runtime(env_file=env_file)
    client_id = asyncio.run(
        auth_svc.register_and_save_oauth_client(client_name=name, region=region)
    )
    console.print(f"[bold green]✓ OAuth Client 注册成功！[/bold green] client_id = [cyan]{client_id}[/cyan]")
    console.print(f"已自动写入 [bold]{auth_svc.env_path}[/bold]。接下来可运行 `cairn doctor` 或在 `cairn web` 页面完成授权。")


@app.command("doctor")
def doctor() -> None:
    """体检：校验认证、账户资产档位、免费行情权限、三地实时连接与本地缓存状态。"""
    settings, _, _, auth_svc, _ = _load_runtime()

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
        f"主目录: [bold]{settings.cairn_home}[/bold] · 认证模式: [bold]{report['auth_mode']}[/bold] · "
        f"执行模式: [bold]{report['execution_mode']}[/bold]"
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
    source: DataSource = typer.Option(
        DataSource.AUTO,
        "--source",
        help="数据源: auto（默认智能路由）| longbridge | tushare",
    ),
    phases: str = typer.Option(
        "1,2,3,4,5,6",
        "--phases",
        help="仅 `--source tushare` 且未指定 `--symbols` 时生效：多阶段归档 (1..6)",
    ),
    years: int = typer.Option(8, "--years", help="Tushare 归档日线回溯年数"),
    min_years: int = typer.Option(8, "--min-years", help="Tushare Phase 6 1m 回溯年数"),
    interval: float = typer.Option(1.65, "--interval", help="Tushare 请求最小间隔（秒）"),
    backoff: float = typer.Option(65.0, "--backoff", help="Tushare 429 限频退避（秒）"),
    universe_file: Optional[Path] = typer.Option(None, help="观察池配置文件（默认 ~/.cairn/config/universe.yaml）"),
) -> None:
    """统一数据入库入口：缓存优先增量同步历史行情（自动或显式路由 Longbridge / Tushare，不干扰实盘长连接）。"""
    settings, state_db, store, auth_svc, _ = _load_runtime(universe_file=universe_file)
    eff_uni_path = universe_file.expanduser().resolve() if universe_file is not None else settings.universe_file
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        universe_path=eff_uni_path,
    )

    # Full resumable multi-phase Tushare archive mode (`cairn sync --source tushare`)
    if source == DataSource.TUSHARE and not symbols and start is None and end is None:
        phase_set = {p.strip() for p in phases.split(",") if p.strip()}
        try:
            sync_svc.run_tushare_archive(
                phases=phase_set,
                years=years,
                min_years=min_years,
                interval=interval,
                backoff=backoff,
                universe_path=eff_uni_path,
            )
        except Exception as exc:
            console.print(f"[bold red]✗ Tushare 归档同步失败：{exc}[/bold red]")
            raise typer.Exit(code=1) from exc
        return

    target_list: list[tuple[str, TradeSessionFilter]] = []
    if symbols:
        for s in symbols.split(","):
            if s.strip():
                target_list.append((s.strip().upper(), session))
    else:
        uni = load_universe(eff_uni_path)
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
        # Pre-batch static info via Longbridge only when at least one symbol uses Longbridge
        if source != DataSource.TUSHARE:
            try:
                lb_syncer = await sync_svc.get_longbridge_syncer(allow_interactive_oauth=True)
                await lb_syncer.sync_static_info([s for s, _ in target_list])
            except Exception as exc:
                console.print(f"[yellow]静态信息同步警告: {exc}[/yellow]")

        tbl = Table(
            title=f"同步结果 ({period.value} · source={source.value} · "
            f"{start_dt.strftime('%Y-%m-%d')} → {end_dt.strftime('%Y-%m-%d')})"
        )
        tbl.add_column("标的", style="bold cyan")
        tbl.add_column("数据源")
        tbl.add_column("缓存命中")
        tbl.add_column("本次拉取", justify="right")
        tbl.add_column("本地总条数", justify="right")
        tbl.add_column("API次数", justify="right")
        tbl.add_column("新占配额")
        tbl.add_column("备注")

        total_targets = len(target_list)
        for idx, (sym, sym_sess) in enumerate(target_list, 1):
            t0 = time.monotonic()
            try:
                rep = await sync_svc.sync_symbol(
                    symbol=sym,
                    period=period,
                    session=sym_sess,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    force_refresh=force_refresh,
                    source=source,
                    allow_interactive_oauth=True,
                    sync_metadata=True,
                )
                tbl.add_row(
                    rep.symbol,
                    rep.source,
                    "[green]HIT[/green]" if rep.cache_hit_only else "[yellow]SYNC[/yellow]",
                    f"{rep.fetched_bars:,}",
                    f"{rep.total_cached_bars:,}",
                    str(rep.api_calls),
                    "是(+1)" if rep.new_quota_consumed else "否(0)",
                    rep.note,
                )
                if total_targets > 1:
                    elapsed = time.monotonic() - t0
                    status_tag = "HIT" if rep.cache_hit_only else "SYNC"
                    console.print(
                        f"[dim][{idx}/{total_targets}][/dim] [cyan]{rep.symbol}[/cyan] "
                        f"[{rep.source}] {status_tag} · +{rep.fetched_bars:,} (总 {rep.total_cached_bars:,}) · "
                        f"API {rep.api_calls} · {elapsed:.1f}s · {rep.note}"
                    )
            except QuotaBudgetExceededError as exc:
                console.print(f"[bold red][{idx}/{total_targets}] {sym} 配额中止: {exc}[/bold red]")
                break
            except Exception as exc:
                err_msg = str(exc).replace("\n", " ")[:120]
                tbl.add_row(sym, source.value, "[red]ERR[/red]", "0", "-", "-", "-", err_msg)
                console.print(f"[bold red][{idx}/{total_targets}] {sym} 同步失败（已跳过继续）: {err_msg}[/bold red]")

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
    position_pct: float = typer.Option(0.995, min=0.1, max=1.0, help="可用资金仓位上限（0.1~1.0，默认 0.995）"),
    slippage_bps: float = typer.Option(2.0, help="单边滑点（bps，默认 2 = 0.02%）"),
    cash_yield: float = typer.Option(0.0, min=0.0, max=0.2, help="空仓闲置资金年化收益率（如 0.02 表示 2% 货基）"),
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
            position_pct=position_pct,
            slippage_bps=slippage_bps,
            lot_size=lot_size,
            cash_yield_annual=cash_yield,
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
    feishu_target: Optional[str] = typer.Option(
        None,
        "--feishu-target",
        "-t",
        help="可选限定单个飞书接收目标（如 oc_xxx / ou_xxx），仅向该目标发测试卡",
    ),
) -> None:
    """发送一条测试信号，验证终端日志 + macOS 系统通知 + 飞书自建应用机器人卡片。"""
    _, _, _, _, rt_mgr = _load_runtime()
    res = asyncio.run(rt_mgr.send_test_signal(symbol=symbol, feishu_target=feishu_target))
    console.print(f"[bold]推送回执：[/bold]{res['outcomes']}")
    if res.get("feishu_targets"):
        console.print(f"[bold]飞书目标明细：[/bold]{res['feishu_targets']}")
    if res.get("feishu_error"):
        console.print(f"[bold red]飞书自建应用发送失败详情：[/bold red]{res['feishu_error']}")


@bot_app.callback(invoke_without_command=True)
def bot_cmd(
    ctx: typer.Context,
    duration: Optional[float] = typer.Option(None, help="可选运行时长（秒），留空常驻运行"),
    sync_commands: Optional[bool] = typer.Option(
        None,
        "--sync-commands/--no-sync-commands",
        help="启动时自动同步斜杠命令（/）到飞书开放平台（默认跟随 CAIRN_FEISHU_AUTO_SYNC_COMMANDS）",
    ),
) -> None:
    """独立启动飞书 WebSocket 长连接机器人（无须公网IP；支持全部与 CLI 对齐的 / 斜杠指令）。"""
    if ctx.invoked_subcommand is not None:
        return

    _, _, _, _, rt_mgr = _load_runtime()

    async def _run() -> None:
        try:
            await rt_mgr.start_feishu_bot(
                allow_interactive_oauth=True,
                sync_slash_commands=sync_commands,
            )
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

        console.print("[cyan]请在飞书给机器人发 `/ping` 测试连通，或在聊天框输入 `/` 唤起命令补全（Ctrl+C 停止）...[/cyan]")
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


@bot_app.command("list-commands")
def bot_list_commands_cmd() -> None:
    """查看飞书开放平台已注册的斜杠命令（/）并与本地 CLI 对齐清单对比。"""
    _, _, _, _, rt_mgr = _load_runtime()
    try:
        remote = asyncio.run(rt_mgr.list_feishu_slash_commands())
    except Exception as exc:
        console.print(f"[bold red]✗ 获取飞书斜杠命令列表失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    remote_by_name = {r.command: r for r in remote}
    local_names = {s.command for s in CAIRN_SLASH_COMMANDS}

    tbl = Table(title=f"飞书机器人斜杠命令（/）对齐状态 · 远端 {len(remote)} / 本地 {len(CAIRN_SLASH_COMMANDS)}")
    tbl.add_column("命令", style="bold cyan")
    tbl.add_column("对应 CLI", style="dim")
    tbl.add_column("同步状态")
    tbl.add_column("command_id", style="dim")
    tbl.add_column("中文说明")

    for spec in CAIRN_SLASH_COMMANDS:
        rem = remote_by_name.get(spec.command)
        if rem is None:
            st = "[yellow]未注册[/yellow]"
            cid = "-"
        elif rem.matches_spec(spec):
            st = "[green]已同步[/green]"
            cid = rem.command_id
        else:
            st = "[orange3]需更新[/orange3]"
            cid = rem.command_id
        tbl.add_row(f"/{spec.command}", spec.cli_equivalent or "-", st, cid, spec.description_zh)

    for rem in remote:
        if rem.command not in local_names:
            tbl.add_row(
                f"/{rem.command}",
                "-",
                "[magenta]远端多余[/magenta]",
                rem.command_id,
                rem.default_value or "-",
            )

    console.print(tbl)
    console.print("[dim]提示：执行 `cairn bot sync-commands` 一键注册/更新全部斜杠命令（加 `--prune` 可清理远端多余命令）。[/dim]")


@bot_app.command("sync-commands")
def bot_sync_commands_cmd(
    prune: bool = typer.Option(False, "--prune", help="删除飞书远端不在 Cairn 清单中的多余斜杠命令"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅预览变更，不实际写入飞书"),
) -> None:
    """将全部与 CLI 对齐的斜杠命令（/）幂等同步到飞书开放平台，开启聊天框 / 自动补全。"""
    _, _, _, _, rt_mgr = _load_runtime()
    try:
        rep = asyncio.run(rt_mgr.sync_feishu_slash_commands(prune=prune, dry_run=dry_run))
    except Exception as exc:
        console.print(f"[bold red]✗ 同步飞书斜杠命令失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    prefix = "[DRY-RUN 预览] " if rep.dry_run else ""
    tbl = Table(title=f"{prefix}飞书斜杠命令（/）同步结果")
    tbl.add_column("变更项", style="bold cyan")
    tbl.add_column("数量", justify="right")
    tbl.add_column("命令列表")
    tbl.add_row("新增创建", str(len(rep.created)), ", ".join(f"/{c}" for c in rep.created) or "-")
    tbl.add_row("原地更新", str(len(rep.updated)), ", ".join(f"/{c}" for c in rep.updated) or "-")
    tbl.add_row("已是最新", str(len(rep.unchanged)), ", ".join(f"/{c}" for c in rep.unchanged) or "-")
    tbl.add_row("清理删除", str(len(rep.deleted)), ", ".join(f"/{c}" for c in rep.deleted) or "-")
    console.print(tbl)


@bot_app.command("chats")
def bot_chats_cmd() -> None:
    """拉取飞书机器人已加入的群聊列表（用于获取 chat_id 配置定向推送）。"""
    _, _, _, _, rt_mgr = _load_runtime()
    try:
        chats = asyncio.run(rt_mgr.discover_feishu_chats())
    except Exception as exc:
        console.print(f"[bold red]✗ 拉取飞书群聊失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    tbl = Table(title=f"飞书机器人已加入群聊 · 共 {len(chats)} 个")
    tbl.add_column("chat_id", style="bold cyan")
    tbl.add_column("群名称")
    tbl.add_column("状态")
    tbl.add_column("推送配置")
    for c in chats:
        tbl.add_row(
            c["chat_id"],
            c["name"] or "-",
            c["chat_status"] or "-",
            "[green]已配置[/green]" if c["already_configured"] else "[dim]未添加[/dim]",
        )
    console.print(tbl)


@bot_app.command("targets")
def bot_targets_cmd() -> None:
    """查看全部飞书推送目标（默认私聊与多群定向策略订阅规则）。"""
    _, _, _, _, rt_mgr = _load_runtime()
    targets = rt_mgr.list_feishu_targets()
    tbl = Table(title=f"飞书多目标定向推送清单 · 共 {len(targets)} 个")
    tbl.add_column("目标 ID", style="bold cyan")
    tbl.add_column("名称")
    tbl.add_column("类型")
    tbl.add_column("状态")
    tbl.add_column("推送策略范围")
    tbl.add_column("运维告警")
    for t in targets:
        scope = "[green]全部策略[/green]" if t["receive_all"] else (", ".join(t["strategies"]) or "[dim]未订阅任何策略[/dim]")
        label = f"{t['name'] or '-'} [dim](默认)[/dim]" if t["is_default"] else (t["name"] or "-")
        tbl.add_row(
            t["receive_id"],
            label,
            t["receive_id_type"],
            "[green]启用[/green]" if t["enabled"] else "[yellow]停用[/yellow]",
            scope,
            "✓" if t["receive_ops_alerts"] else "-",
        )
    console.print(tbl)


@bot_app.command("set-target")
def bot_set_target_cmd(
    receive_id: str = typer.Argument(..., help="飞书目标 chat_id (oc_xxx) 或 open_id (ou_xxx)"),
    name: str = typer.Option("", "--name", "-n", help="显示名称（如群名）"),
    strategies: str = typer.Option(
        "",
        "--strategies",
        "-s",
        help="逗号分隔的监控策略实例名（如 macro_all_weather_custom,gold_macro_gld_d1）",
    ),
    receive_all: bool = typer.Option(False, "--all/--no-all", help="是否接收全部策略信号"),
    ops_alerts: bool = typer.Option(False, "--ops-alerts/--no-ops-alerts", help="是否接收运维告警与备份通知"),
    enabled: bool = typer.Option(True, "--enabled/--disabled", help="是否启用向该目标推送"),
) -> None:
    """新增或更新飞书群/私聊的定向推送规则（立即生效）。"""
    _, _, _, _, rt_mgr = _load_runtime()
    strat_list = [x.strip() for x in strategies.replace("，", ",").split(",") if x.strip()]
    try:
        rt_mgr.upsert_feishu_target(
            receive_id=receive_id,
            name=name,
            enabled=enabled,
            strategies=strat_list,
            receive_all=receive_all,
            receive_ops_alerts=ops_alerts,
        )
    except ValueError as exc:
        console.print(f"[bold red]✗ 保存飞书推送目标失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc
    scope_txt = "全部策略" if receive_all else (", ".join(strat_list) or "无")
    console.print(f"[bold green]✓ 已保存飞书推送目标[/bold green] `{receive_id}` ({name or '-'}) · 策略: {scope_txt}")


@bot_app.command("rm-target")
def bot_rm_target_cmd(
    receive_id: str = typer.Argument(..., help="要移除的飞书目标 chat_id / open_id"),
) -> None:
    """移除一个自定义飞书推送目标。"""
    _, _, _, _, rt_mgr = _load_runtime()
    deleted, _ = rt_mgr.delete_feishu_target(receive_id)
    if not deleted:
        console.print(f"[yellow]未找到飞书推送目标 `{receive_id}`。[/yellow]")
        raise typer.Exit(code=1)
    console.print(f"[bold green]✓ 已移除飞书推送目标[/bold green] `{receive_id}`")

    if rep.errors:
        for cmd_name, err in rep.errors.items():
            console.print(f"[bold red]✗ /{cmd_name}: {err}[/bold red]")
        raise typer.Exit(code=1)

    if not rep.dry_run:
        console.print(
            "[bold green]✓ 飞书斜杠命令已同步完成！[/bold green]"
            "（飞书客户端存在约 3~5 分钟本地缓存，等待刷新或重启飞书客户端后，在聊天框敲 `/` 即可补全全部命令。）"
        )


@app.command("monitor")
def monitor_cmd(
    mode: ExecutionMode = typer.Option(ExecutionMode.SIGNAL_ONLY, help="执行模式: signal_only | paper | live"),
    universe_file: Optional[Path] = typer.Option(None, help="观察池配置（默认 ~/.cairn/config/universe.yaml）"),
    strategies_file: Optional[Path] = typer.Option(None, help="策略配置（默认 ~/.cairn/config/strategies.yaml）"),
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


def _format_web_access_lines(
    host: str,
    port: int,
    *,
    indent: str = "  ",
    include_api_docs: bool = True,
    lan_ips: list[str] | None = None,
) -> list[str]:
    """Render local and LAN access URL lines for CLI startup banners."""
    local_url = format_web_url(host, port)
    lan_urls = format_lan_web_urls(host, port, lan_ips=lan_ips)
    docs_suffix = f"  [dim](API 文档: {local_url}/api/docs )[/dim]" if include_api_docs else ""
    if is_wildcard_host(host):
        lines = [f"{indent}本机访问:   [bold cyan]{local_url}[/bold cyan]{docs_suffix}"]
        if lan_urls:
            lan_display = "  /  ".join(f"[bold cyan]{u}[/bold cyan]" for u in lan_urls)
            lines.append(f"{indent}局域网访问: {lan_display}")
        else:
            lines.append(f"{indent}局域网访问: [yellow]暂未检测到可用局域网 IP（已监听 {host}:{port}）[/yellow]")
        return lines
    if is_loopback_host(host):
        return [
            f"{indent}本机访问:   [bold cyan]{local_url}[/bold cyan]{docs_suffix}",
            f"{indent}局域网访问: [dim]未开启（仅本机监听；如需局域网访问请传 --host 0.0.0.0）[/dim]",
        ]
    return [f"{indent}服务访问:   [bold cyan]{local_url}[/bold cyan]{docs_suffix}"]


def _format_lan_status_cell(host: str, port: int) -> str:
    if is_loopback_host(host):
        return "[dim]未开启（仅本机 127.0.0.1 监听）[/dim]"
    lan_urls = format_lan_web_urls(host, port)
    if lan_urls:
        return "  /  ".join(f"[bold cyan]{u}[/bold cyan]" for u in lan_urls)
    return f"[yellow]暂未检测到可用局域网 IP（监听 {host}:{port}）[/yellow]"


@app.command("web")
def web_cmd(
    host: str = typer.Option(DEFAULT_WEB_HOST, help="监听地址（默认 0.0.0.0，支持本机与局域网访问；仅本机可传 127.0.0.1）"),
    port: int = typer.Option(DEFAULT_WEB_PORT, help="监听端口"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="启动后自动打开浏览器"),
    auto_monitor: bool = typer.Option(False, "--auto-monitor/--no-auto-monitor", help="启动时自动开启实时监控与飞书 WS 机器人"),
    mode: ExecutionMode = typer.Option(ExecutionMode.SIGNAL_ONLY, help="auto-monitor 执行模式: signal_only | paper | live"),
    universe_file: Optional[Path] = typer.Option(None, help="观察池配置文件（默认 ~/.cairn/config/universe.yaml）"),
    strategies_file: Optional[Path] = typer.Option(None, help="策略配置文件（默认 ~/.cairn/config/strategies.yaml）"),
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
        universe_path=rt_mgr.universe_path,
        strategies_path=rt_mgr.strategies_path,
        env_path=auth_svc.env_path,
        auth_service=auth_svc,
        runtime_manager=rt_mgr,
        auto_start_monitor=auto_monitor,
        auto_monitor_mode=mode,
    )
    url = format_web_url(host, port)
    banner_lines = [
        "[bold cyan]Cairn Web 工作台已启动：[/bold cyan]",
        *_format_web_access_lines(host, port),
        f"  [dim]主目录: {settings.cairn_home} · 按 Ctrl+C 停止[/dim]",
    ]
    console.print("\n".join(banner_lines))

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    class _GracefulUvicornServer(uvicorn.Server):
        def handle_exit(self, sig: int, frame: FrameType | None) -> None:
            signal_shutdown = getattr(web_app.state, "signal_shutdown", None)
            if callable(signal_shutdown):
                signal_shutdown()
            super().handle_exit(sig, frame)

    my_pid = os.getpid()
    write_web_runtime(settings.cairn_data_dir, pid=my_pid, host=host, port=port)
    try:
        uv_config = uvicorn.Config(
            web_app,
            host=host,
            port=port,
            log_level="warning",
            timeout_graceful_shutdown=3,
        )
        _GracefulUvicornServer(uv_config).run()
    finally:
        remove_web_runtime(settings.cairn_data_dir, pid=my_pid)


def _build_daemon_manager(settings: CairnSettings | None = None) -> tuple[CairnSettings, DaemonManager]:
    s = settings or load_settings()
    s.ensure_dirs()
    mgr = DaemonManager(
        state_file=s.cairn_data_dir / "daemon.json",
        log_file=s.cairn_logs_dir / "cairn-daemon.log",
        work_dir=s.cairn_home,
    )
    return s, mgr


def _daemon_web_url(target: DaemonTarget, host: str, port: int) -> str:
    return format_web_url(host, port) if target in (DaemonTarget.ALL, DaemonTarget.WEB) else ""


def _ensure_web_port_free(host: str, port: int) -> None:
    if not is_port_in_use(host, port):
        return
    existing = probe_local_cairn_web(host, port)
    hint = (
        f"检测到本机已有 Cairn Web 服务正在监听 {existing['url']}。"
        if existing is not None
        else f"本地端口 {host}:{port} 已被其他进程占用。"
    )
    console.print(
        f"[bold red]✗ 启动失败：{hint}[/bold red]\n"
        f"  可选方案：\n"
        f"  1) 换端口启动：`cairn daemon start --port {port + 1}`\n"
        f"  2) 以无头监控模式启动（复用现有 Web）：`cairn daemon start --target monitor`\n"
        f"  3) 或先停掉占用 {port} 端口的旧进程（可用 `lsof -iTCP:{port} -sTCP:LISTEN` 查看）后再启动。"
    )
    raise typer.Exit(code=1)


def _format_external_web_row(live_web: dict) -> str:
    pid = int(live_web.get("pid", 0))
    suffix = f"(独立进程 PID={pid})" if pid > 0 else "(本机已有 cairn-web 实例)"
    return f"[bold cyan]{live_web['url']}[/bold cyan]  [dim]{suffix}[/dim]"


@daemon_app.command("start")
def daemon_start(
    target: DaemonTarget = typer.Option(
        DaemonTarget.ALL,
        help="后台运行目标: all（Web工作台+实时监控+飞书WS，默认）| web（仅Web工作台）| monitor（无头监控+飞书WS）| bot（仅飞书WS）",
    ),
    mode: ExecutionMode = typer.Option(
        ExecutionMode.SIGNAL_ONLY,
        help="实时监控执行模式: signal_only | paper | live（all / monitor 生效）",
    ),
    host: str = typer.Option(DEFAULT_WEB_HOST, help="Web 服务监听地址（默认 0.0.0.0 支持局域网访问，all / web 生效）"),
    port: int = typer.Option(DEFAULT_WEB_PORT, help="Web 服务监听端口（all / web 生效）"),
    universe_file: Optional[Path] = typer.Option(None, help="观察池配置（默认 ~/.cairn/config/universe.yaml）"),
    strategies_file: Optional[Path] = typer.Option(None, help="策略配置（默认 ~/.cairn/config/strategies.yaml）"),
    startup_wait: float = typer.Option(1.5, help="启动健康检查等待秒数"),
) -> None:
    """在后台启动 Cairn 守护进程（默认三合一：Web 工作台 + 实时分钟线监控 + 飞书 WS 机器人）。"""
    settings, mgr = _build_daemon_manager()
    uni_path = universe_file.expanduser().resolve() if universe_file else settings.universe_file
    strat_path = strategies_file.expanduser().resolve() if strategies_file else settings.strategies_file
    argv = mgr.build_command(
        target=target,
        mode=mode.value,
        universe_file=uni_path,
        strategies_file=strat_path,
        host=host,
        port=port,
    )
    web_url = _daemon_web_url(target, host, port)
    if web_url:
        _ensure_web_port_free(host, port)
    try:
        state = mgr.start(
            argv,
            target=target.value,
            mode=mode.value,
            web_url=web_url,
            startup_wait=startup_wait,
        )
    except DaemonError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1)

    lines = [
        "[bold green]✓ Cairn daemon 已在后台启动[/bold green]",
        f"  PID: [bold cyan]{state.pid}[/bold cyan] · 目标: [bold]{state.target}[/bold]"
        + (f" · 模式: [bold]{state.mode}[/bold]" if state.target in (DaemonTarget.ALL.value, DaemonTarget.MONITOR.value) else ""),
    ]
    if state.web_url:
        lines.extend(_format_web_access_lines(host, port))
    lines.append(f"  主目录: [dim]{settings.cairn_home}[/dim]")
    lines.append(f"  日志: [dim]{state.log_file}[/dim]")
    lines.append("  查看状态: `cairn daemon status` · 实时日志: `cairn daemon logs -f`")
    console.print("\n".join(lines))


@daemon_app.command("stop")
def daemon_stop(
    timeout: float = typer.Option(10.0, help="优雅退出（SIGTERM）等待秒数"),
    force: bool = typer.Option(False, "--force", "-f", help="超时后发送 SIGKILL 强制终止"),
) -> None:
    """优雅停止后台 Cairn 守护进程（若已由 launchd KeepAlive 托管会自动卸载避免被拉起）。"""
    _, mgr = _build_daemon_manager()
    ld = mgr.get_launchd_status()
    if ld["loaded"]:
        mgr.uninstall_launchd_agent()
        console.print(
            f"[bold green]✓ 已停止并卸载 launchd 常驻守护[/bold green] ({ld['label']})"
        )
        return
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
        help="可选切换运行目标: all | web | monitor | bot（留空沿用上次配置，默认 all）",
    ),
    mode: Optional[ExecutionMode] = typer.Option(
        None,
        help="可选切换执行模式: signal_only | paper | live（留空沿用上次配置）",
    ),
    host: Optional[str] = typer.Option(None, help="可选覆盖 Web 监听地址（默认 0.0.0.0）"),
    port: Optional[int] = typer.Option(None, help="可选覆盖 Web 监听端口（默认 8787）"),
    universe_file: Optional[Path] = typer.Option(None, help="可选覆盖观察池配置"),
    strategies_file: Optional[Path] = typer.Option(None, help="可选覆盖策略配置"),
    timeout: float = typer.Option(10.0, help="停止旧进程等待秒数"),
    force: bool = typer.Option(False, "--force", "-f", help="停止超时时强制终止"),
    startup_wait: float = typer.Option(1.5, help="启动健康检查等待秒数"),
) -> None:
    """重启后台 Cairn 守护进程（默认沿用上次目标与参数，支持按需覆盖）。"""
    settings, mgr = _build_daemon_manager()
    ld = mgr.get_launchd_status()
    prev = mgr.read_state()

    explicit_override = any(
        x is not None for x in (target, mode, host, port, universe_file, strategies_file)
    )
    if ld["loaded"] and not explicit_override:
        try:
            new_ld = mgr.restart_launchd_agent()
        except DaemonError as exc:
            console.print(f"[bold red]✗ {exc}[/bold red]")
            raise typer.Exit(code=1)
        lines = [
            f"[bold green]✓ 已通过 launchd 平滑重启常驻 daemon[/bold green] "
            f"(label=[bold cyan]{new_ld['label']}[/bold cyan], PID={new_ld.get('pid') or '重启中'})",
        ]
        if new_ld.get("web_host") is not None and new_ld.get("web_port") is not None:
            lines.extend(_format_web_access_lines(str(new_ld["web_host"]), int(new_ld["web_port"])))
        console.print("\n".join(lines))
        return
    if ld["loaded"] and explicit_override:
        eff_target = target or DaemonTarget.ALL
        eff_mode = mode.value if mode else ExecutionMode.SIGNAL_ONLY.value
        eff_host = host or (str(ld["web_host"]) if ld.get("web_host") else DEFAULT_WEB_HOST)
        eff_port = port or (int(ld["web_port"]) if ld.get("web_port") else DEFAULT_WEB_PORT)
        uni_path = universe_file.expanduser().resolve() if universe_file else settings.universe_file
        strat_path = strategies_file.expanduser().resolve() if strategies_file else settings.strategies_file
        try:
            new_ld = mgr.install_launchd_agent(
                target=eff_target,
                mode=eff_mode,
                universe_file=uni_path,
                strategies_file=strat_path,
                host=eff_host,
                port=eff_port,
                cairn_home=settings.cairn_home,
            )
        except DaemonError as exc:
            console.print(f"[bold red]✗ {exc}[/bold red]")
            raise typer.Exit(code=1)
        lines = [
            f"[bold green]✓ 已更新并重启 launchd 常驻 daemon[/bold green] "
            f"(label=[bold cyan]{new_ld['label']}[/bold cyan], target={eff_target.value}, PID={new_ld.get('pid') or '启动中'})",
        ]
        if eff_target in (DaemonTarget.ALL, DaemonTarget.WEB):
            lines.extend(_format_web_access_lines(eff_host, eff_port))
        console.print("\n".join(lines))
        return
    argv: list[str] | None = None
    eff_target_str: str | None = None
    eff_mode_str: str | None = None
    eff_web_url: str | None = None

    prev_bind = extract_web_bind_from_argv(prev.argv) if prev and prev.argv else None
    eff_host = host or (prev_bind[0] if prev_bind else DEFAULT_WEB_HOST)
    eff_port = port or (prev_bind[1] if prev_bind else DEFAULT_WEB_PORT)
    if explicit_override:
        valid_targets = {t.value for t in DaemonTarget}
        eff_target = target or (
            DaemonTarget(prev.target) if prev and prev.target in valid_targets else DaemonTarget.ALL
        )
        eff_mode = mode.value if mode else (prev.mode if prev else ExecutionMode.SIGNAL_ONLY.value)
        uni_path = universe_file.expanduser().resolve() if universe_file else settings.universe_file
        strat_path = strategies_file.expanduser().resolve() if strategies_file else settings.strategies_file
        argv = mgr.build_command(
            target=eff_target,
            mode=eff_mode,
            universe_file=uni_path,
            strategies_file=strat_path,
            host=eff_host,
            port=eff_port,
        )
        eff_target_str = eff_target.value
        eff_mode_str = eff_mode
        eff_web_url = _daemon_web_url(eff_target, eff_host, eff_port)

    try:
        stopped = mgr.stop(timeout=timeout, force=force)
    except DaemonError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1)

    if stopped is not None:
        console.print(f"[dim]已停止旧进程 PID={stopped.pid} (target={stopped.target})[/dim]")

    check_web_url = eff_web_url if eff_web_url is not None else (prev.web_url if prev else format_web_url(eff_host, eff_port))
    if check_web_url:
        _ensure_web_port_free(eff_host, eff_port)

    try:
        _, started = mgr.restart(
            argv,
            target=eff_target_str,
            mode=eff_mode_str,
            web_url=eff_web_url,
            timeout=timeout,
            force=force,
            startup_wait=startup_wait,
        )
    except DaemonError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1)
    lines = [
        "[bold green]✓ Cairn daemon 已重启[/bold green]",
        f"  PID: [bold cyan]{started.pid}[/bold cyan] · 目标: [bold]{started.target}[/bold]"
        + (f" · 模式: [bold]{started.mode}[/bold]" if started.target in (DaemonTarget.ALL.value, DaemonTarget.MONITOR.value) else ""),
    ]
    started_bind = extract_web_bind_from_argv(started.argv)
    if started_bind is not None:
        lines.extend(_format_web_access_lines(started_bind[0], started_bind[1]))
    elif started.web_url:
        lines.append(f"  本机访问:   [bold cyan]{started.web_url}[/bold cyan]  [dim](API 文档: {started.web_url}/api/docs )[/dim]")
    lines.append(f"  日志: [dim]{started.log_file}[/dim]")
    console.print("\n".join(lines))


@daemon_app.command("status")
def daemon_status() -> None:
    """查看后台 Cairn 守护进程运行状态与本地 Web 服务链接。"""
    settings, mgr = _build_daemon_manager()
    st = mgr.status(clean_stale=True)
    ld = mgr.get_launchd_status()
    live_web = read_web_runtime(settings.cairn_data_dir, clean_stale=True, probe_default_port=True)

    tbl = Table(title="Cairn 后台守护进程状态")
    tbl.add_column("项目", style="bold cyan")
    tbl.add_column("值")

    ld_str = (
        f"[bold green]已开启 (KeepAlive · {ld['label']})[/bold green]"
        + (f" · PID={ld['pid']}" if ld.get("pid") else "")
        if ld["loaded"]
        else "[yellow]未开启[/yellow]（运行 `cairn daemon install-launchd` 开启开机自启与崩溃保活）"
    )

    if not st.running or st.state is None:
        if ld["loaded"]:
            tbl.add_row("状态", "[bold green]运行中 (launchd KeepAlive)[/bold green]")
            if ld.get("pid"):
                tbl.add_row("PID", str(ld["pid"]))
        else:
            tbl.add_row("状态", "[yellow]未运行 (STOPPED)[/yellow]")
            if st.stale_cleaned:
                tbl.add_row("清理记录", "已自动清理残留的过期 PID 文件")
        tbl.add_row("开机自启/保活", ld_str)
        if live_web is not None:
            tbl.add_row("Web 工作台 (本机)", _format_external_web_row(live_web))
            tbl.add_row(
                "局域网访问",
                _format_lan_status_cell(
                    str(live_web.get("host", DEFAULT_WEB_HOST)),
                    int(live_web.get("port", DEFAULT_WEB_PORT)),
                ),
            )
            tbl.add_row("API 文档", f"[dim]{live_web['api_docs_url']}[/dim]")
        else:
            tbl.add_row("Web 工作台", "[dim]未运行（执行 `cairn daemon start` 启动）[/dim]")
        tbl.add_row("主目录", str(settings.cairn_home))
        if (src_root := find_repo_root()) is not None:
            tbl.add_row("当前链接源码", str(src_root))
        tbl.add_row("日志路径", str(mgr.log_file))
        console.print(tbl)
        return

    s = st.state
    tbl.add_row("状态", "[bold green]运行中 (RUNNING)[/bold green]")
    tbl.add_row("开机自启/保活", ld_str)
    tbl.add_row("PID", str(s.pid))
    tbl.add_row("运行目标", s.target)
    if s.target in (DaemonTarget.ALL.value, DaemonTarget.MONITOR.value):
        tbl.add_row("执行模式", s.mode)

    # Resolve local & LAN Web URLs from daemon state or live `.web.json` / health probe
    daemon_web_url = s.web_url or (
        str(live_web["url"]) if live_web is not None and int(live_web.get("pid", 0)) == s.pid else ""
    )
    daemon_bind = extract_web_bind_from_argv(s.argv)
    if daemon_web_url:
        tbl.add_row("Web 工作台 (本机)", f"[bold cyan]{daemon_web_url}[/bold cyan]")
        if daemon_bind is not None:
            tbl.add_row("局域网访问", _format_lan_status_cell(daemon_bind[0], daemon_bind[1]))
        elif live_web is not None and int(live_web.get("pid", 0)) == s.pid:
            tbl.add_row(
                "局域网访问",
                _format_lan_status_cell(
                    str(live_web.get("host", DEFAULT_WEB_HOST)),
                    int(live_web.get("port", DEFAULT_WEB_PORT)),
                ),
            )
        tbl.add_row("API 文档", f"[dim]{daemon_web_url}/api/docs[/dim]")
    elif live_web is not None:
        tbl.add_row("Web 工作台 (本机)", _format_external_web_row(live_web))
        tbl.add_row(
            "局域网访问",
            _format_lan_status_cell(
                str(live_web.get("host", DEFAULT_WEB_HOST)),
                int(live_web.get("port", DEFAULT_WEB_PORT)),
            ),
        )
        tbl.add_row("API 文档", f"[dim]{live_web['api_docs_url']}[/dim]")
    else:
        tbl.add_row(
            "Web 工作台",
            "[dim]未启动（当前为无头模式，执行 `cairn daemon restart --target all` 开启 Web）[/dim]",
        )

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


@daemon_app.command("install-launchd")
def daemon_install_launchd(
    target: DaemonTarget = typer.Option(DaemonTarget.ALL, help="常驻运行目标: all | web | monitor | bot"),
    mode: ExecutionMode = typer.Option(ExecutionMode.SIGNAL_ONLY, help="执行模式: signal_only | paper | live"),
    host: str = typer.Option(DEFAULT_WEB_HOST, help="Web 监听地址（默认 0.0.0.0，支持本机与局域网访问）"),
    port: int = typer.Option(DEFAULT_WEB_PORT, help="Web 监听端口"),
    prevent_sleep: bool = typer.Option(True, "--prevent-sleep/--allow-sleep", help="启用 caffeinate -i 防止空闲休眠断开行情长连接"),
) -> None:
    """安装 macOS LaunchAgent（RunAtLoad + KeepAlive），实现开机自启与崩溃自动拉起。"""
    settings, mgr = _build_daemon_manager()
    try:
        res = mgr.install_launchd_agent(
            target=target,
            mode=mode.value,
            universe_file=settings.universe_file,
            strategies_file=settings.strategies_file,
            host=host,
            port=port,
            prevent_idle_sleep=prevent_sleep,
            cairn_home=settings.cairn_home,
        )
    except DaemonError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    lines = [
        f"[bold green]✓ 已启用 macOS launchd 常驻保活[/bold green] ({res['label']})",
        f"  PID: [bold cyan]{res.get('pid') or '启动中'}[/bold cyan] · 目标: [bold]{target.value}[/bold] · 防空闲休眠: [bold]{prevent_sleep}[/bold]",
    ]
    if target in (DaemonTarget.ALL, DaemonTarget.WEB):
        lines.extend(_format_web_access_lines(host, port))
    lines.append(f"  Plist: [dim]{res['plist_path']}[/dim]")
    lines.append(f"  日志: [dim]{res['log_path']}[/dim]")
    console.print("\n".join(lines))


@daemon_app.command("uninstall-launchd")
def daemon_uninstall_launchd() -> None:
    """卸载 macOS LaunchAgent（关闭开机自启与 KeepAlive 保活）。"""
    _, mgr = _build_daemon_manager()
    res = mgr.uninstall_launchd_agent()
    console.print(f"[yellow]✓ 已卸载 launchd 常驻守护 ({res['label']})。[/yellow]")


def _render_ai_status_table(st: dict, env_path: Path, title: str = "Cairn AI 引擎配置") -> None:
    tbl = Table(title=title)
    tbl.add_column("项目", style="bold cyan")
    tbl.add_column("值")
    tbl.add_row("Provider", f"{st['provider_label']} ([bold]{st['provider']}[/bold])")
    tbl.add_row(
        "API Key 状态",
        "[bold green]已配置[/bold green]" if st["configured"] else "[bold yellow]未配置（请写入 ~/.cairn/.env）[/bold yellow]",
    )
    tbl.add_row("默认模型", f"[bold cyan]{st['model']}[/bold cyan]")
    tbl.add_row("推理思考档位", f"[bold]{st['thinking_level']}[/bold]  [dim](可选: {' | '.join(st['available_thinking_levels'])})[/dim]")
    tbl.add_row("推荐模型", ", ".join(st["available_models"]))
    tbl.add_row("配置文件", str(env_path))
    console.print(tbl)


@ai_app.command("status")
def ai_status_cmd() -> None:
    """查看当前 AI Provider、默认模型与推理思考档位配置。"""
    _, _, _, auth_svc, _ = _load_runtime()
    ai_svc = AiService.from_auth_service(auth_svc)
    _render_ai_status_table(ai_svc.get_status(), auth_svc.env_path)


@ai_app.command("config")
def ai_config_cmd(
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help="切换 AI Provider（当前支持: gemini）"),
    model: Optional[str] = typer.Option(None, "--model", "-m", help="设置默认模型（如 gemini-4-neon / gemini-4-argon / gemini-3.8-flash）"),
    thinking: Optional[str] = typer.Option(None, "--thinking", "-t", help="设置推理思考档位: low | medium | high | off"),
) -> None:
    """配置默认 AI 模型与推理思考档位（写入 ~/.cairn/.env，与 Web 和飞书三端共享）。"""
    _, _, _, auth_svc, _ = _load_runtime()
    ai_svc = AiService.from_auth_service(auth_svc)
    if provider is None and model is None and thinking is None:
        _render_ai_status_table(ai_svc.get_status(), auth_svc.env_path)
        console.print("[dim]提示：例如 `cairn ai config --model gemini-4-neon --thinking medium`[/dim]")
        return
    try:
        updated = ai_svc.update_config(provider=provider, model=model, thinking_level=thinking)
    except ValueError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1) from exc
    _render_ai_status_table(updated, auth_svc.env_path, title="✓ AI 模型配置已保存并生效")


@catalog_app.command("sync")
def catalog_sync_cmd(
    markets: str = typer.Option("CN,HK,US", "--markets", "-m", help="逗号分隔市场列表，如 CN,HK,US"),
) -> None:
    """拉取全市场（A 股 / 港股 / 美股）股票与 ETF 名称目录到本地 SQLite（零 Longbridge 配额消耗）。"""
    settings, state_db, store, auth_svc, _ = _load_runtime()
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        universe_path=settings.universe_file,
    )
    mkt_tuple = tuple(m.strip().upper() for m in markets.split(",") if m.strip())
    console.print(f"[cyan]正在同步三地证券目录 ({', '.join(mkt_tuple or ('CN', 'HK', 'US'))})...[/cyan]")
    res = asyncio.run(
        sync_svc.sync_catalog(
            markets=mkt_tuple or ("CN", "HK", "US"),
            universe_path=settings.universe_file,
        )
    )
    tbl = Table(title=f"本地证券目录同步完成（共 {res.total_catalog_size:,} 条）")
    tbl.add_column("市场", style="bold cyan")
    tbl.add_column("数量", justify="right")
    for mkt, cnt in sorted(res.by_market.items()):
        tbl.add_row(mkt, f"{cnt:,}")
    console.print(tbl)
    for w in res.warnings:
        console.print(f"[yellow]⚠ {w}[/yellow]")


@catalog_app.command("search")
def catalog_search_cmd(
    query: str = typer.Argument(..., help="代码、中文简称、英文名或拼音首字母（如 工业富联 / 中际旭创 / AMD）"),
    market: Optional[str] = typer.Option(None, "--market", "-m", help="按市场过滤: CN | HK | US"),
    limit: int = typer.Option(15, "--limit", "-n", help="最多返回条数"),
) -> None:
    """在本地证券目录中按代码或名称快速检索标的。"""
    _, state_db, _, _, _ = _load_runtime()
    hits = state_db.search_symbol_catalog(query, market=market, limit=limit)
    if not hits:
        console.print(f"[yellow]本地目录未命中 '{query}'，可先运行 `cairn catalog sync` 同步全市场目录。[/yellow]")
        return
    tbl = Table(title=f"证券检索结果 · '{query}' ({len(hits)})")
    tbl.add_column("代码", style="bold cyan")
    tbl.add_column("市场")
    tbl.add_column("中文名")
    tbl.add_column("英文名", style="dim")
    tbl.add_column("类型")
    for h in hits:
        tbl.add_row(h["symbol"], h["market"], h["name_zh"], h["name_en"], h["asset_type"])
    console.print(tbl)


@watchlist_app.command("list")
def watchlist_list_cmd(
    market: Optional[str] = typer.Option(None, "--market", "-m", help="按市场过滤: HK | US | CN"),
    universe_file: Optional[Path] = typer.Option(None, "--universe-file", help="可选覆盖观察池文件"),
) -> None:
    """查看当前三地观察池 (`universe.yaml`)，与 Web 和飞书三端共享。"""
    settings, state_db, _, _, _ = _load_runtime(universe_file=universe_file)
    eff_uni = universe_file.expanduser().resolve() if universe_file is not None else settings.universe_file
    svc = WatchlistService(universe_path=eff_uni, state_db=state_db)
    mkt_enum = None
    if market and market.strip():
        try:
            from cairn.core.models import Market as _Market

            mkt_enum = _Market(market.strip().upper())
        except ValueError as exc:
            console.print(f"[bold red]✗ 无效市场 '{market}'（仅支持 HK / US / CN）[/bold red]")
            raise typer.Exit(code=1) from exc
    data = svc.list_watchlist(market=mkt_enum)
    by_mkt = data["by_market"]
    tbl = Table(
        title=f"Cairn 观察池（共 {data['total_count']} 只 · HK {by_mkt['HK']} / US {by_mkt['US']} / CN {by_mkt['CN']}）"
    )
    tbl.add_column("标的", style="bold cyan")
    tbl.add_column("名称")
    tbl.add_column("市场")
    tbl.add_column("时段")
    tbl.add_column("状态")
    for it in data["items"]:
        guard = "[yellow]A 股只读[/yellow]" if it["cn_hard_locked"] else ("可交易" if it["tradeable"] else "只读")
        tbl.add_row(it["symbol"], it["name"] or "—", it["market"], it["session"], guard)
    console.print(tbl)
    console.print(f"[dim]配置文件: {data['universe_path']}[/dim]")


def _flatten_symbol_args(raw_args: list[str]) -> list[str]:
    """Split space/comma-separated CLI symbol arguments into clean uppercase tickers."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_args:
        for part in raw.replace("，", ",").split(","):
            sym = part.strip().upper()
            if sym and sym not in seen:
                seen.add(sym)
                out.append(sym)
    return out


@watchlist_app.command("add")
def watchlist_add_cmd(
    symbols: list[str] = typer.Argument(..., help="一个或多个标的代码（空格或逗号分隔），如 700.HK NVDA.US 600519.SH"),
    name: str = typer.Option("", "--name", "-n", help="仅单标的添加时生效的可选名称（留空自动从本地目录补全）"),
    session: Optional[TradeSessionFilter] = typer.Option(None, "--session", "-s", help="交易时段: intraday | all"),
    universe_file: Optional[Path] = typer.Option(None, "--universe-file", help="可选覆盖观察池文件"),
) -> None:
    """向三地观察池添加单个或多个标的（原子写入 universe.yaml，与 Web 和飞书三端同步）。"""
    settings, state_db, _, _, _ = _load_runtime(universe_file=universe_file)
    eff_uni = universe_file.expanduser().resolve() if universe_file is not None else settings.universe_file
    svc = WatchlistService(universe_path=eff_uni, state_db=state_db)
    parsed = _flatten_symbol_args(symbols)
    if not parsed:
        console.print("[bold red]✗ 请至少提供一个标的代码[/bold red]")
        raise typer.Exit(code=1)

    if len(parsed) == 1:
        try:
            res = svc.add_symbol(parsed[0], name=name, session=session)
        except ValueError as exc:
            console.print(f"[bold red]✗ {exc}[/bold red]")
            raise typer.Exit(code=1) from exc
        label = f"{res['symbol']} {res['name']}".strip()
        if res["added"]:
            console.print(f"[bold green]✓ 已添加到 {res['market']} 观察池：{label}[/bold green]（共 {res['total_count']} 只）")
        else:
            console.print(f"[yellow]ℹ {label} 已在 {res['market']} 观察池中[/yellow]（共 {res['total_count']} 只）")
        return

    try:
        res = svc.add_symbols(parsed, session=session)
    except ValueError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    if res["added_count"] > 0:
        added_labels = "、".join(f"{x['symbol']}({x['market']})" for x in res["added"])
        console.print(
            f"[bold green]✓ 已批量添加 {res['added_count']} 只标的[/bold green]：{added_labels}（共 {res['total_count']} 只）"
        )
    if res["already_exists_count"] > 0:
        dup_labels = "、".join(x["symbol"] for x in res["already_exists"])
        console.print(f"[yellow]ℹ 已跳过 {res['already_exists_count']} 只已存在标的[/yellow]：{dup_labels}")
    if res["invalid_count"] > 0:
        for inv in res["invalid"]:
            console.print(f"[bold red]✗ {inv['symbol']}：{inv['reason']}[/bold red]")
        if res["added_count"] == 0 and res["already_exists_count"] == 0:
            raise typer.Exit(code=1)


@watchlist_app.command("remove")
@watchlist_app.command("rm", hidden=True)
def watchlist_remove_cmd(
    symbols: Optional[list[str]] = typer.Argument(None, help="一个或多个待移除的标的代码（空格或逗号分隔）"),
    market: Optional[str] = typer.Option(None, "--market", "-m", help="搭配 --all 清空指定市场: HK | US | CN"),
    all_items: bool = typer.Option(False, "--all", help="清空指定市场（或全部三地）观察池"),
    yes: bool = typer.Option(False, "--yes", "-y", help="跳过清空确认提示"),
    universe_file: Optional[Path] = typer.Option(None, "--universe-file", help="可选覆盖观察池文件"),
) -> None:
    """从三地观察池移除单个/多个标的，或清空指定市场（原子写入 universe.yaml，与 Web 和飞书三端同步）。"""
    settings, state_db, _, _, _ = _load_runtime(universe_file=universe_file)
    eff_uni = universe_file.expanduser().resolve() if universe_file is not None else settings.universe_file
    svc = WatchlistService(universe_path=eff_uni, state_db=state_db)

    if all_items:
        mkt_enum = None
        if market and market.strip():
            try:
                from cairn.core.models import Market as _Market

                mkt_enum = _Market(market.strip().upper())
            except ValueError as exc:
                console.print(f"[bold red]✗ 无效市场 '{market}'（仅支持 HK / US / CN）[/bold red]")
                raise typer.Exit(code=1) from exc
        scope = mkt_enum.value if mkt_enum is not None else "全部三地"
        if not yes and not typer.confirm(f"确认清空 {scope} 观察池？", default=False):
            console.print("[dim]已取消操作[/dim]")
            return
        res = svc.clear_market(mkt_enum)
        if res["removed_count"] > 0:
            console.print(
                f"[bold green]✓ 已清空 {scope} 观察池，共移除 {res['removed_count']} 只标的[/bold green]（剩余 {res['total_count']} 只）"
            )
        else:
            console.print(f"[yellow]ℹ {scope} 观察池当前为空[/yellow]")
        return

    parsed = _flatten_symbol_args(symbols or [])
    if not parsed:
        console.print("[bold red]✗ 请提供待移除的标的代码，或使用 --all [--market HK|US|CN] 清空观察池[/bold red]")
        raise typer.Exit(code=1)

    if len(parsed) == 1:
        try:
            res = svc.remove_symbol(parsed[0])
        except ValueError as exc:
            console.print(f"[bold red]✗ {exc}[/bold red]")
            raise typer.Exit(code=1) from exc
        if res["removed"]:
            console.print(
                f"[bold green]✓ 已从 {res['market']} 观察池移除：{res['symbol']}[/bold green]（剩余 {res['total_count']} 只）"
            )
        else:
            console.print(f"[yellow]⚠ 观察池中未找到 {res['symbol']}[/yellow]")
            raise typer.Exit(code=1)
        return

    try:
        res = svc.remove_symbols(parsed)
    except ValueError as exc:
        console.print(f"[bold red]✗ {exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    if res["removed_count"] > 0:
        rm_labels = "、".join(x["symbol"] for x in res["removed"])
        console.print(
            f"[bold green]✓ 已批量移除 {res['removed_count']} 只标的[/bold green]：{rm_labels}（剩余 {res['total_count']} 只）"
        )
    if res["not_found_count"] > 0:
        console.print(f"[yellow]⚠ 未找到 {res['not_found_count']} 只标的[/yellow]：{'、'.join(res['not_found'])}")
    if res["removed_count"] == 0:
        raise typer.Exit(code=1)


def _fmt_backup_bytes(num_bytes: int | float | None) -> str:
    if num_bytes is None:
        return "—"
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(val) < 1024.0 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.2f} TB"


@backup_app.command("status")
def backup_status_cmd(
    remote: Optional[str] = typer.Option(None, "--remote", help="覆盖 rclone 目标路径（默认 gdrive:cairn-backup）"),
    remote_info: bool = typer.Option(False, "--remote-info", "-r", help="同时向 Google Drive 查询云端配额与已备份体积"),
) -> None:
    """查看 Google Drive 云端增量备份与定时任务状态。"""
    settings = load_settings()
    settings.ensure_dirs()
    svc = BackupService(settings, remote=remote)
    st = svc.get_status(include_remote=remote_info)
    sched = st["schedule"]

    tbl = Table(title="Cairn Google Drive 云端增量备份状态")
    tbl.add_column("项目", style="bold cyan")
    tbl.add_column("状态 / 值")
    tbl.add_row("rclone 工具", st["rclone_bin"] or "[red]未安装[/red]")
    tbl.add_row(
        "目标云端路径",
        f"{st['remote']} ({'[green]已就绪[/green]' if st['remote_configured'] else '[red]未配置[/red]'})",
    )
    tbl.add_row("当前状态", "[bold cyan]同步中...[/bold cyan]" if st["running"] else str(st["last_status"]))
    tbl.add_row("本地数据库体积", f"{st['local_data_mb']:.2f} MB")
    tbl.add_row("上次同步完成", str(st["last_finished_at"] or st["last_run_at"] or "尚未同步"))
    if st["last_duration_seconds"] is not None:
        tbl.add_row("上次耗时 / 来源", f"{st['last_duration_seconds']}s · {st['last_source'] or '-'}")
    if st["last_error"]:
        tbl.add_row("最近错误", f"[red]{st['last_error']}[/red]")
    if st["quota_total_bytes"] is not None:
        tbl.add_row(
            "Drive 剩余 / 总空间",
            f"{_fmt_backup_bytes(st['quota_free_bytes'])} / {_fmt_backup_bytes(st['quota_total_bytes'])}",
        )
    if st["backup_bytes"] is not None:
        fc = st["backup_file_count"]
        tbl.add_row(
            "云端已备份体积",
            f"{_fmt_backup_bytes(st['backup_bytes'])}" + (f" ({int(fc):,} 文件)" if fc is not None else ""),
        )
    sched_str = (
        f"[green]已开启[/green] · 每 {sched['interval_hours']} 小时自动增量同步（macOS launchd 纯脚本 · 0 AI）"
        if sched["enabled"]
        else f"[yellow]未开启[/yellow]（默认 {sched['interval_hours']} 小时 · 运行 `cairn backup schedule --enable --hours 6` 开启）"
    )
    tbl.add_row("定时增量同步", sched_str)
    tbl.add_row("备份日志", st["log_file"])
    console.print(tbl)


@backup_app.command("run")
def backup_run_cmd(
    remote: Optional[str] = typer.Option(None, "--remote", help="覆盖 rclone 目标路径（默认 gdrive:cairn-backup）"),
    data_only: bool = typer.Option(False, "--data-only", help="仅备份 ~/.cairn/data（跳过 config 和 reports）"),
    mirror: bool = typer.Option(False, "--mirror", help="使用 rclone sync 镜像删除远端多余文件（默认安全 copy）"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅预演变更，不上传文件"),
    source: str = typer.Option("cli", "--source", hidden=True, help="触发来源标识 (cli|launchd|web|feishu)"),
    alert_on_failure: Optional[bool] = typer.Option(
        None,
        "--alert/--no-alert",
        help="失败时是否推送飞书运维告警（默认 launchd 自动触发开启，手动 CLI 关闭）",
    ),
) -> None:
    """执行一次 SQLite WAL 热快照 + Parquet 增量备份到 Google Drive（纯本地脚本 · 0 AI）。"""
    settings, state_db, store, auth_svc, _ = _load_runtime()
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    svc = BackupService(settings, remote=remote)
    mode_tag = "DRY-RUN" if dry_run else ("mirror/sync" if mirror else "incremental copy")
    console.print(f"[cyan]开始备份至 {svc.remote}[/cyan]（模式={mode_tag} · SQLite WAL 热快照 + Parquet 增量）...")

    run_id = ops_db.start_job_run(
        job_name="gdrive_backup",
        trigger_source=source,
        total_items=1,
        meta={"remote": svc.remote, "mode": mode_tag, "dry_run": dry_run},
    )
    t0 = time.monotonic()
    should_alert = (source == "launchd") if alert_on_failure is None else alert_on_failure

    try:
        res = svc.run_backup(
            source=source,
            remote=remote,
            data_only=data_only,
            mirror=mirror,
            dry_run=dry_run,
        )
    except Exception as exc:
        dur = round(time.monotonic() - t0, 2)
        err_msg = str(exc)
        ops_db.safe_record_api_error(
            source="ops_backup",
            endpoint=f"gdrive:{svc.remote}",
            error_type=type(exc).__name__,
            message=err_msg,
            duration_ms=dur * 1000.0,
            context={"job_name": "gdrive_backup", "run_id": run_id, "trigger": source},
        )
        alert_sent = False
        if should_alert:
            ops_svc = OpsService(
                settings=settings,
                auth_service=auth_svc,
                state_db=state_db,
                store=store,
                ops_db=ops_db,
                console=console,
            )
            outcomes = asyncio.run(
                ops_svc.send_ops_alert(
                    title="Cairn 云端备份告警",
                    job_name="gdrive_backup",
                    summary=f"Google Drive 增量备份失败：{err_msg[:140]}",
                    failed_items=[{"target": svc.remote, "attempts": 1, "error": err_msg}],
                    total_items=1,
                    failed_count=1,
                    max_retries=1,
                    duration_seconds=dur,
                    trigger_source=source,
                )
            )
            alert_sent = any(outcomes.values())
        ops_db.finish_job_run(
            run_id,
            status="failed",
            total_items=1,
            succeeded_items=0,
            failed_items=1,
            alert_sent=alert_sent,
            summary="Google Drive 备份失败",
            error_message=err_msg,
            duration_seconds=dur,
        )
        console.print(f"[bold red]✗ 备份失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    stage_names = ", ".join(s["name"] for s in res["stages"])
    ops_db.finish_job_run(
        run_id,
        status="ok",
        total_items=len(res["stages"]),
        succeeded_items=len(res["stages"]),
        failed_items=0,
        summary=f"云端备份完成 ({stage_names})",
        duration_seconds=float(res["duration_seconds"]),
    )
    console.print(
        f"[bold green]✓ 云端增量备份完成[/bold green] · 耗时 [bold]{res['duration_seconds']}s[/bold] · "
        f"SQLite 快照 {_fmt_backup_bytes(res['sqlite_snapshot_bytes'])} · 本地数据 {res['local_data_mb']:.2f} MB\n"
        f"[dim]已完成阶段：{stage_names} · 目标：{res['remote']}[/dim]"
    )


@backup_app.command("schedule")
def backup_schedule_cmd(
    enable: Optional[bool] = typer.Option(None, "--enable/--disable", help="开启或关闭 macOS launchd 定时增量备份"),
    hours: int = typer.Option(6, "--hours", "-H", help="自动同步间隔（小时，支持 1 / 2 / 4 / 6 / 12 / 24）"),
    remote: Optional[str] = typer.Option(None, "--remote", help="覆盖目标路径（默认 gdrive:cairn-backup）"),
    data_only: bool = typer.Option(False, "--data-only", help="定时任务仅同步 ~/.cairn/data"),
) -> None:
    """配置或查看 macOS launchd 定时增量同步（纯脚本守护 · 0 AI、0 Token 消耗）。"""
    settings = load_settings()
    settings.ensure_dirs()
    svc = BackupService(settings, remote=remote)

    if enable is None:
        sched = svc.get_schedule_status()
        state = "[green]已开启[/green]" if sched["enabled"] else "[yellow]未开启[/yellow]"
        console.print(
            f"定时同步状态: {state} · 间隔: [bold]{sched['interval_hours']} 小时[/bold] · "
            f"目标: [cyan]{sched['remote']}[/cyan]\n"
            f"Plist: [dim]{sched['plist_path']}[/dim]"
        )
        return

    try:
        sched = svc.configure_schedule(
            enabled=enable,
            interval_hours=hours,
            remote=remote,
            data_only=data_only,
        )
    except (RuntimeError, ValueError) as exc:
        console.print(f"[bold red]✗ 配置定时任务失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    if sched["enabled"]:
        console.print(
            f"[bold green]✓ 已开启 macOS launchd 定时增量同步[/bold green]：每 [bold]{sched['interval_hours']} 小时[/bold] 自动备份至 [cyan]{sched['remote']}[/cyan]\n"
            f"[dim]Plist: {sched['plist_path']} · 日志: {sched['log_path']}[/dim]"
        )
    else:
        console.print("[yellow]✓ 已关闭并卸载 macOS launchd 定时增量同步任务。[/yellow]")


# --- Unified Ops: Daily Resilient Sync (15x Retry + Feishu Alert + cairn_ops.sqlite) ---


def _parse_hhmm(raw: str) -> tuple[int, int]:
    parts = raw.strip().split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"时间格式必须为 HH:MM，收到: {raw}")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"时间超出范围: {raw}")
    return h, m


@ops_app.command("sync-daily")
def ops_sync_daily_cmd(
    markets: Optional[str] = typer.Option(None, "--markets", "-m", help="逗号分隔市场，如 CN,HK 或 US（留空同步全部三地）"),
    periods: str = typer.Option("1m,day", "--periods", "-p", help="逗号分隔周期，默认 1m,day"),
    days_intraday: int = typer.Option(5, "--days-intraday", help="分钟线增量回看天数（缓存优先，仅补最新缺口）"),
    days_daily: int = typer.Option(15, "--days-daily", help="日线增量回看天数（缓存优先，仅补最新缺口）"),
    source: DataSource = typer.Option(
        DataSource.LONGBRIDGE,
        "--source",
        help="数据源（默认 longbridge，不依赖可能到期的 Tushare）",
    ),
    max_retries: int = typer.Option(15, "--max-retries", "-r", help="单个标的失败后最大重试次数（默认 15）"),
    symbols: Optional[str] = typer.Option(None, "--symbols", help="可选：仅同步指定逗号分隔标的"),
    trigger: str = typer.Option("cli", "--trigger", help="触发来源标识 (cli|launchd|orca)"),
    alert: bool = typer.Option(True, "--alert/--no-alert", help="重试耗尽仍有失败时发送飞书+macOS告警"),
    sync_macro: bool = typer.Option(True, "--sync-macro/--no-sync-macro", help="同步完 K 线后顺带增量刷新 CN/US 宏观与 ETF/因子表"),
    universe_file: Optional[Path] = typer.Option(None, "--universe-file", help="观察池配置文件"),
) -> None:
    """Longbridge 优先的每日盘后增量同步（1m + 日线 + 静态信息 + 除权），失败最多重试 15 次并落库 cairn_ops.sqlite + 飞书告警。"""
    settings, state_db, store, auth_svc, _ = _load_runtime(universe_file=universe_file)
    eff_uni = universe_file.expanduser().resolve() if universe_file is not None else settings.universe_file
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        console=console,
    )

    mkt_set: set[Market] | None = None
    if markets and markets.strip():
        try:
            mkt_set = {Market(m.strip().upper()) for m in markets.split(",") if m.strip()}
        except ValueError as exc:
            console.print(f"[bold red]✗ 无效市场参数 '{markets}'（仅支持 CN / HK / US）[/bold red]")
            raise typer.Exit(code=1) from exc

    try:
        period_tuple = tuple(Period(p.strip().lower()) for p in periods.split(",") if p.strip())
    except ValueError as exc:
        console.print(f"[bold red]✗ 无效周期参数 '{periods}'：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None

    res = asyncio.run(
        ops_svc.run_daily_sync(
            markets=mkt_set,
            periods=period_tuple or (Period.MIN_1, Period.DAY),
            days_intraday=days_intraday,
            days_daily=days_daily,
            source=source,
            max_retries=max_retries,
            trigger_source=trigger,
            alert_on_failure=alert,
            symbols=sym_list,
            universe_path=eff_uni,
            sync_macro=sync_macro,
        )
    )

    if res["ok"]:
        console.print(f"[bold green]✓ {res['job_name']} 完成[/bold green] · {res['summary']} · 耗时 {res['duration_seconds']}s")
    else:
        console.print(
            f"[bold red]✗ {res['job_name']} 结束 ({res['status']})[/bold red] · {res['summary']} · "
            f"飞书/系统告警={'已发送' if res['alert_sent'] else '未发送'} · 故障已写入 {ops_db.db_path}"
        )
        raise typer.Exit(code=1)


@ops_app.command("sync-macro")
def ops_sync_macro_cmd(
    scopes: str = typer.Option("cn,us", "--scopes", "-s", help="逗号分隔宏观范围：csi300 | cn | us（默认 cn,us）"),
    lookback_days: int = typer.Option(20, "--lookback-days", help="增量回看天数（默认 20 天，自动覆盖残缺行）"),
    include_daily_basic: bool = typer.Option(True, "--daily-basic/--no-daily-basic", help="是否按交易日批量更新已缓存 A 股 daily_basic"),
    sync_csi300_bars: bool = typer.Option(False, "--sync-csi300-bars", help="同时增量刷新沪深300及四大300ETF日线"),
    trigger: str = typer.Option("cli", "--trigger", help="触发来源标识 (cli|launchd|web)"),
    alert: bool = typer.Option(True, "--alert/--no-alert", help="失败时是否推送飞书告警"),
) -> None:
    """增量刷新 MacroDataStore 宏观/ETF份额净值/指数市值/申万行业/美股ETF 表，解决数据停更问题。"""
    settings, state_db, store, auth_svc, _ = _load_runtime()
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        console=console,
    )
    scope_set = {x.strip().lower() for x in scopes.split(",") if x.strip()} or {"cn", "us"}
    res = asyncio.run(
        ops_svc.run_macro_sync(
            scopes=scope_set,
            lookback_days=lookback_days,
            include_daily_basic=include_daily_basic,
            sync_csi300_bars=sync_csi300_bars,
            trigger_source=trigger,
            alert_on_failure=alert,
        )
    )
    if res["ok"]:
        console.print(f"[bold green]✓ {res['summary']}[/bold green] · 耗时 {res['duration_seconds']}s")
    else:
        console.print(f"[bold yellow]⚠ {res['summary']}[/bold yellow] · 耗时 {res['duration_seconds']}s")
        for k, v in list((res.get("errors") or {}).items())[:8]:
            console.print(f"  [red]- {k}: {v}[/red]")
        if res.get("status") == "failed":
            raise typer.Exit(code=1)


@ops_app.command("sync-catalog")
def ops_sync_catalog_cmd(
    markets: str = typer.Option("CN,HK,US", "--markets", "-m", help="逗号分隔市场列表"),
    max_retries: int = typer.Option(15, "--max-retries", "-r", help="失败最大重试次数"),
    trigger: str = typer.Option("cli", "--trigger", help="触发来源标识"),
    alert: bool = typer.Option(True, "--alert/--no-alert", help="失败时是否推送飞书告警"),
) -> None:
    """带重试、cairn_ops.sqlite 记录与飞书告警的全市场证券名称目录同步（零 Longbridge 配额）。"""
    settings, state_db, store, auth_svc, _ = _load_runtime()
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        console=console,
    )
    mkt_tuple = tuple(m.strip().upper() for m in markets.split(",") if m.strip()) or ("CN", "HK", "US")
    res = asyncio.run(
        ops_svc.run_catalog_sync(
            markets=mkt_tuple,
            max_retries=max_retries,
            trigger_source=trigger,
            alert_on_failure=alert,
        )
    )
    if res["ok"]:
        console.print(f"[bold green]✓ {res['summary']}[/bold green] · 耗时 {res['duration_seconds']}s")
    else:
        console.print(f"[bold red]✗ 证券目录同步失败：{res.get('error')}[/bold red]")
        raise typer.Exit(code=1)


@ops_app.command("schedule")
def ops_schedule_cmd(
    install: bool = typer.Option(False, "--install", help="安装/更新每日盘后 Longbridge 增量同步、每日缺口补全与每周目录刷新 launchd 定时任务"),
    uninstall: bool = typer.Option(False, "--uninstall", help="卸载上述 launchd 定时任务"),
    apac: str = typer.Option("16:45", "--apac", help="每天 A股+港股 盘后增量同步时间 (HH:MM)"),
    us: str = typer.Option("06:45", "--us", help="每天 美股 盘后增量同步时间 (HH:MM)"),
    gap_check: str = typer.Option("07:30", "--gap-check", help="每天三地 1m 缺口巡检与精确补洞时间 (HH:MM)"),
    max_retries: int = typer.Option(15, "--max-retries", help="定时任务单标的失败最大重试次数"),
) -> None:
    """管理 Cairn 每日盘后增量同步、每日缺口补全与每周目录刷新的 macOS launchd 定时任务（不干扰正在跑的历史补录）。"""
    settings, state_db, store, auth_svc, _ = _load_runtime()
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        console=console,
    )

    if install and uninstall:
        console.print("[bold red]✗ 不能同时指定 --install 和 --uninstall。[/bold red]")
        raise typer.Exit(code=1)

    if install:
        try:
            apac_hm = _parse_hhmm(apac)
            us_hm = _parse_hhmm(us)
            gap_hm = _parse_hhmm(gap_check)
            installed = ops_svc.install_schedules(
                apac_hm=apac_hm,
                us_hm=us_hm,
                gap_check_hm=gap_hm,
                max_retries=max_retries,
            )
        except (RuntimeError, ValueError) as exc:
            console.print(f"[bold red]✗ 安装定时任务失败：{exc}[/bold red]")
            raise typer.Exit(code=1) from exc
        tbl = Table(title="✓ 已启用 macOS launchd 常态化数据同步定时任务")
        tbl.add_column("任务", style="bold cyan")
        tbl.add_column("Label")
        tbl.add_column("计划")
        tbl.add_column("日志路径", style="dim")
        for it in installed:
            tbl.add_row(it["name"], it["label"], it["description"], it["log_path"])
        console.print(tbl)
        return

    if uninstall:
        removed = ops_svc.uninstall_schedules()
        console.print(f"[yellow]✓ 已卸载 {len(removed)} 个定时任务：{', '.join(removed) or '无'}[/yellow]")
        return

    statuses = ops_svc.get_schedules_status()
    tbl = Table(title="Cairn macOS launchd 常态化数据同步定时任务状态")
    tbl.add_column("任务", style="bold cyan")
    tbl.add_column("Label")
    tbl.add_column("状态")
    tbl.add_column("定时计划")
    tbl.add_column("日志路径", style="dim")
    for st in statuses:
        badge = "[green]已加载 (LOADED)[/green]" if st["loaded"] else "[yellow]未启用[/yellow]"
        tbl.add_row(st["name"], st["label"], badge, st["schedule"], st["log_path"])
    console.print(tbl)


@ops_app.command("report")
def ops_report_cmd(
    hours: int = typer.Option(24, "--hours", "-H", help="统计最近 N 小时的运维情况（默认 24）"),
    as_json: bool = typer.Option(False, "--json", help="输出结构化 JSON（便于 Orca 每日巡检自动解析）"),
) -> None:
    """汇总 cairn_ops.sqlite 错误热点、近期定时任务执行状态、守护进程与备份健康度。"""
    settings, state_db, store, auth_svc, _ = _load_runtime()
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        console=console,
    )
    _, mgr = _build_daemon_manager(settings)
    backup_svc = BackupService(settings)

    report = ops_db.get_ops_report(hours=hours)
    launchd_st = mgr.get_launchd_status()
    payload = {
        **report,
        "daemon": {
            "running": mgr.status(clean_stale=False).running or bool(launchd_st.get("loaded")),
            "launchd": launchd_st,
            "web": read_web_runtime(settings.cairn_data_dir, clean_stale=False, probe_default_port=True),
        },
        "schedules": ops_svc.get_schedules_status(),
        "backup": backup_svc.get_status(include_remote=False),
    }

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return

    console.print(
        f"\n[bold cyan]Cairn 运维健康报告[/bold cyan] · 窗口: 最近 [bold]{hours}h[/bold] · "
        f"库: [dim]{ops_db.db_path}[/dim]"
    )
    console.print(
        f"窗口内错误总数: [bold]{report['window_error_count']}[/bold] · "
        f"历史累计错误: [bold]{report['summary']['total']}[/bold] · "
        f"Daemon launchd: {'[green]已加载[/green]' if payload['daemon']['launchd']['loaded'] else '[yellow]未启用[/yellow]'}"
    )

    if report["hotspots"]:
        ht = Table(title=f"错误热点 Top（最近 {hours}h，按频次降序）")
        ht.add_column("次数", justify="right", style="bold red")
        ht.add_column("来源", style="cyan")
        ht.add_column("端点/标的")
        ht.add_column("错误类型")
        ht.add_column("最近时间 (UTC)")
        ht.add_column("示例消息")
        for h in report["hotspots"]:
            ht.add_row(
                str(h["count"]),
                h["source"],
                h["endpoint"],
                h["error_type"],
                str(h["last_at"] or "")[:19],
                h["sample_message"][:80],
            )
        console.print(ht)
    else:
        console.print(f"[green]✓ 最近 {hours}h 内 cairn_ops.sqlite 无错误记录。[/green]")

    if report["latest_by_job"]:
        jt = Table(title="各运维任务最近一次执行记录")
        jt.add_column("任务", style="bold cyan")
        jt.add_column("状态")
        jt.add_column("来源")
        jt.add_column("成功/总数", justify="right")
        jt.add_column("重试", justify="right")
        jt.add_column("耗时", justify="right")
        jt.add_column("开始时间 (UTC)")
        jt.add_column("摘要")
        for r in report["latest_by_job"]:
            st_c = "green" if r["status"] == "ok" else ("yellow" if r["status"] == "running" else "red")
            jt.add_row(
                r["job_name"],
                f"[{st_c}]{r['status']}[/{st_c}]",
                r["trigger_source"],
                f"{r['succeeded_items']}/{r['total_items']}",
                str(r["retries_total"]),
                f"{r['duration_seconds']}s" if r["duration_seconds"] is not None else "-",
                str(r["started_at"] or "")[:19],
                str(r["summary"] or "")[:60],
            )
        console.print(jt)


@ops_app.command("precheck")
def ops_precheck_cmd(
    hours: int = typer.Option(24, "--hours", "-H", help="检查最近 N 小时的运维状态（默认 24）"),
    min_repeat: int = typer.Option(3, "--min-repeat", help="同类瞬时错误达到该次数才视为高频异常（默认 3）"),
) -> None:
    """Orca 自动化预检钩子：发现高频错误或明显故障返回退出码 0（触发 Agent 排查），一切正常或仅偶发超时返回退出码 1（跳过执行，0 Token）。"""
    settings, _, _, _, _ = _load_runtime()
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    _, mgr = _build_daemon_manager(settings)
    backup_svc = BackupService(settings)

    report = ops_db.get_ops_report(hours=hours)
    ld = mgr.get_launchd_status()
    daemon_running = mgr.status(clean_stale=False).running or bool(ld.get("loaded"))
    backup_st = backup_svc.get_status(include_remote=False)

    anomalies: list[str] = []

    if not daemon_running:
        anomalies.append("常驻守护进程 com.cairn.daemon 未运行")
    if probe_local_cairn_web("127.0.0.1", 8787) is None:
        anomalies.append("本地 Web 健康检查 http://127.0.0.1:8787/api/health 不可达")

    for run in report.get("recent_job_runs", []):
        st = str(run.get("status") or "")
        if st in ("failed", "partial_failed"):
            anomalies.append(
                f"定时任务 {run.get('job_name')} 状态={st}（失败 {run.get('failed_items', 0)} 项）："
                f"{str(run.get('error_message') or run.get('summary') or '')[:100]}"
            )

    if backup_st.get("last_status") == "error":
        anomalies.append(f"云端备份上次失败：{str(backup_st.get('last_error') or '')[:100]}")

    transient_keywords = (
        "timeout",
        "timed out",
        "readtimeout",
        "connecttimeout",
        "429",
        "rate limit",
        "connection reset",
        "temporarily unavailable",
        "client error (connect)",
        "connecterror",
        "connection refused",
        "connection aborted",
        "server disconnected",
    )
    for h in report.get("hotspots", []):
        cnt = int(h.get("count", 0))
        et = str(h.get("error_type") or "").lower()
        msg = str(h.get("sample_message") or "").lower()
        is_transient = any(kw in et or kw in msg for kw in transient_keywords)
        if cnt >= min_repeat or not is_transient:
            anomalies.append(
                f"错误热点 [{h.get('source')}] {h.get('endpoint')} ×{cnt} ({h.get('error_type')}): "
                f"{str(h.get('sample_message') or '')[:100]}"
            )

    if anomalies:
        print(f"ANOMALY_DETECTED ({len(anomalies)}):")
        for item in anomalies[:10]:
            print(f"  - {item}")
        raise typer.Exit(code=0)

    print(f"OK: 最近 {hours}h 运维正常（无高频错误或明显故障，跳过 Agent 唤醒）")
    raise typer.Exit(code=1)


@ops_app.command("errors")
def ops_errors_cmd(
    source: Optional[str] = typer.Option(None, "--source", "-s", help="按来源过滤，如 ops_sync / ops_backup / web_api"),
    limit: int = typer.Option(30, "--limit", "-n", help="显示最近 N 条失败日志"),
) -> None:
    """查看 ~/.cairn/data/cairn_ops.sqlite 中记录的近期失败明细。"""
    settings = load_settings()
    settings.ensure_dirs()
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    rows = ops_db.list_api_errors(source=source, limit=limit)
    if not rows:
        console.print(f"[green]cairn_ops.sqlite 中暂无匹配的失败记录（{ops_db.db_path}）。[/green]")
        return
    tbl = Table(title=f"cairn_ops.sqlite 失败明细（最近 {len(rows)} 条）")
    tbl.add_column("ID", justify="right", style="dim")
    tbl.add_column("时间 (UTC)")
    tbl.add_column("来源", style="cyan")
    tbl.add_column("端点/标的")
    tbl.add_column("类型", style="yellow")
    tbl.add_column("错误消息")
    for r in rows:
        tbl.add_row(
            str(r["id"]),
            str(r["created_at"])[:19],
            str(r["source"]),
            str(r["endpoint"]),
            str(r["error_type"]),
            str(r["message"])[:100],
        )
    console.print(tbl)


@ops_app.command("check-gaps")
def ops_check_gaps_cmd(
    markets: Optional[str] = typer.Option(None, "--markets", "-m", help="逗号分隔市场，如 CN,HK 或 US（留空全三地）"),
    symbols: Optional[str] = typer.Option(None, "--symbols", help="可选：仅检查指定逗号分隔标的"),
    lookback_days: int = typer.Option(14, "--lookback-days", "-d", help="回看最近 N 天内的 1m 分钟线缺口（默认 14）"),
    include_verified: bool = typer.Option(False, "--include-verified", help="包含已核实源头无成交的缺口"),
    as_json: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """只读巡检本地 1m 分钟线是否存在盘中少根、断电空洞或整交易日缺失（零 API 请求）。"""
    settings, state_db, store, auth_svc, _ = _load_runtime()
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        universe_path=settings.universe_file,
    )
    mkt_set: set[Market] | None = None
    if markets and markets.strip():
        try:
            mkt_set = {Market(m.strip().upper()) for m in markets.split(",") if m.strip()}
        except ValueError as exc:
            console.print(f"[bold red]✗ 无效市场参数 '{markets}'（仅支持 CN / HK / US）[/bold red]")
            raise typer.Exit(code=1) from exc
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None

    audit = sync_svc.audit_gaps(
        markets=mkt_set,
        symbols=sym_list,
        lookback_days=lookback_days,
        include_verified=include_verified,
    )
    gaps = audit["gaps"]
    uni_names: dict[str, str] = {}
    if settings.universe_file.exists():
        try:
            for _, grp in load_universe(settings.universe_file).markets.items():
                for entry in grp.symbols:
                    if entry.name:
                        uni_names[entry.symbol.upper()] = entry.name
        except Exception:
            pass
    statics_map = {s.symbol.upper(): s for s in state_db.list_all_statics()}
    catalog_names = state_db.lookup_catalog_names([g.symbol.upper() for g in gaps])

    def _gap_name(sym: str) -> str:
        u = sym.upper()
        st = statics_map.get(u)
        return (
            (st.name_zh or uni_names.get(u, "") or catalog_names.get(u, "") or st.name_en)
            if st
            else (uni_names.get(u, "") or catalog_names.get(u, ""))
        )

    if as_json:
        payload = {
            **{k: v for k, v in audit.items() if k != "gaps"},
            "gaps": [{**g.to_dict(), "name": _gap_name(g.symbol)} for g in gaps],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    console.print(
        f"\n[bold cyan]Cairn 1m 分钟线完整性巡检[/bold cyan] · 近 [bold]{lookback_days}[/bold] 天 · "
        f"扫描 {audit['cached_symbols']}/{audit['scanned_symbols']} 只已缓存标的"
    )
    console.print(
        f"检出缺口: [bold]{audit['total_gaps']}[/bold] 处（影响 {audit['affected_symbols_count']} 只标的，"
        f"盘中少根 {audit['intraday_gap_count']} 处 / 整日缺失 {audit['missing_day_count']} 处，"
        f"共缺 {audit['total_missing_minutes']:,} 分钟）"
    )
    if not gaps:
        console.print("[bold green]✓ 未发现任何未核实的 1m 分钟线缺口。[/bold green]")
        return

    tbl = Table(title=f"检出缺口明细（展示前 {min(len(gaps), 40)} / {len(gaps)} 处）")
    tbl.add_column("标的", style="bold cyan")
    tbl.add_column("名称")
    tbl.add_column("市场")
    tbl.add_column("交易日")
    tbl.add_column("类型")
    tbl.add_column("缺失时段(本地)")
    tbl.add_column("缺口分钟数", justify="right", style="yellow")
    for g in gaps[:40]:
        tbl.add_row(
            g.symbol,
            _gap_name(g.symbol) or "-",
            g.market.value,
            g.trade_date,
            g.kind,
            f"{g.start_local} ~ {g.end_local}",
            str(g.missing_minutes),
        )
    console.print(tbl)
    console.print("[dim]提示：运行 `cairn ops repair-gaps` 即可针对上述缺口向 Longbridge 精确区间补洞。[/dim]")


@ops_app.command("repair-gaps")
def ops_repair_gaps_cmd(
    markets: Optional[str] = typer.Option(None, "--markets", "-m", help="逗号分隔市场，如 CN,HK 或 US（留空全三地）"),
    symbols: Optional[str] = typer.Option(None, "--symbols", help="可选：仅检查并补全指定逗号分隔标的"),
    lookback_days: int = typer.Option(14, "--lookback-days", "-d", help="回看最近 N 天内的 1m 缺口（默认 14）"),
    max_retries: int = typer.Option(15, "--max-retries", "-r", help="单日缺口补洞最大重试次数（默认 15）"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅检查不拉取"),
    trigger: str = typer.Option("cli", "--trigger", help="触发来源标识 (cli|launchd|orca)"),
    alert: bool = typer.Option(True, "--alert/--no-alert", help="重试耗尽仍有失败时发送飞书+macOS告警"),
) -> None:
    """自动巡检并向 Longbridge 精确区间补齐 1m 缺失分钟线（源头无成交自动记入 verified_gaps 防重复白拉）。"""
    settings, state_db, store, auth_svc, _ = _load_runtime()
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        ops_db=ops_db,
        console=console,
    )
    mkt_set: set[Market] | None = None
    if markets and markets.strip():
        try:
            mkt_set = {Market(m.strip().upper()) for m in markets.split(",") if m.strip()}
        except ValueError as exc:
            console.print(f"[bold red]✗ 无效市场参数 '{markets}'（仅支持 CN / HK / US）[/bold red]")
            raise typer.Exit(code=1) from exc
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None

    res = asyncio.run(
        ops_svc.run_gap_repair(
            markets=mkt_set,
            symbols=sym_list,
            lookback_days=lookback_days,
            max_retries=max_retries,
            trigger_source=trigger,
            alert_on_failure=alert,
            dry_run=dry_run,
        )
    )
    if dry_run:
        console.print(
            f"[cyan]DRY-RUN 巡检完成[/cyan]：扫描 {res['cached_symbols']} 只标的，检出 {res['total_gaps']} 处缺口"
            f"（共 {res['total_missing_minutes']:,} 分钟）"
        )
        return
    if res["ok"]:
        console.print(f"[bold green]✓ 缺口巡检与补全完成[/bold green] · {res['summary']} · 耗时 {res['duration_seconds']}s")
    else:
        console.print(
            f"[bold red]✗ 缺口补全结束 ({res['status']})[/bold red] · {res['summary']} · "
            f"告警={'已发送' if res['alert_sent'] else '未发送'}"
        )
        raise typer.Exit(code=1)


@ops_app.command("repair-splits")
def ops_repair_splits_cmd(
    markets: str = typer.Option("US,HK", "--markets", "-m", help="逗号分隔市场（默认 US,HK）"),
    symbols: Optional[str] = typer.Option(None, "--symbols", help="可选：仅修复指定逗号分隔标的"),
    include_dividends: bool = typer.Option(False, "--dividends", help="同时从 us_daily_adj 提取美股现金分红写入 corp_actions"),
    interval: float = typer.Option(2.0, "--interval", help="Tushare 请求最小间隔秒数（默认 2.0）"),
) -> None:
    """扫描本地 US/HK 日线缓存中的拆股/拼接断层，自动对照 Tushare 校准 NoAdjust 缓存并补齐 corp_actions。"""
    from cairn.data.tushare import MacroDataStore

    settings, state_db, store, auth_svc, _ = _load_runtime()
    macro = MacroDataStore(settings.cairn_data_dir)
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        macro_store=macro,
        universe_path=settings.universe_file,
    )
    if not sync_svc.is_tushare_configured:
        console.print("[bold red]✗ 未配置 TUSHARE_TOKEN，无法对照 Tushare 修复拆股断层。[/bold red]")
        raise typer.Exit(code=1)

    mkt_tuple = tuple(Market(m.strip().upper()) for m in markets.split(",") if m.strip())
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
    rep = sync_svc.repair_split_cliffs(
        symbols=sym_list,
        markets=mkt_tuple,
        include_dividends=include_dividends,
        interval=interval,
    )
    console.print(
        f"[bold green]✓ 拆股/拼接断层校准完成[/bold green] · 核验 {rep['checked']} 只，"
        f"修复 {rep['repaired_count']} 只，错误 {len(rep['errors'])}，请求 {rep['requests']} 次"
    )
    for item in rep["repaired"]:
        console.print(f"  • {item['symbol']}: 拼接校准={item['splice_fixes']} | 拆股={item['splits']} | 分红={item['dividends']}")
    for sym, err in rep["errors"].items():
        console.print(f"  [red]✗ {sym}: {err}[/red]")


@ops_app.command("audit")
def ops_audit_cmd(
    market: Optional[str] = typer.Option(None, "--market", "-m", help="可选市场过滤: CN | HK | US"),
    period: str = typer.Option("day", "--period", "-p", help="扫描周期: day | 1m | 1h | all（默认 day）"),
    symbols: Optional[str] = typer.Option(None, "--symbols", help="可选逗号分隔标的列表"),
    cliff_drop: float = typer.Option(0.35, "--cliff-drop", help="未复权/断层跌幅告警阈值（默认 0.35 即 -35%）"),
    stale_days: int = typer.Option(14, "--stale-days", help="日线停更提示天数阈值，0 表示关闭（默认 14）"),
    probe_feeds: bool = typer.Option(False, "--probe-feeds", help="附加联网探测全球行情上游通道与降级/WAF 健康状态"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 格式输出完整审计报告"),
    fail_on_error: bool = typer.Option(False, "--fail-on-error", help="存在 error 级数据异常时返回退出码 1（适合 CI/定时任务）"),
) -> None:
    """扫描本地 Parquet 缓存与 SQLite 状态，自动发现复权悬崖、OHLCV 异常、单真理源违规与元数据漂移。"""
    import json as _json
    from cairn.data.quality_audit import audit_market_data_store

    settings, state_db, store, _, _ = _load_runtime()
    eff_market: Market | None = None
    if market and market.strip():
        try:
            eff_market = Market(market.strip().upper())
        except ValueError:
            console.print(f"[bold red]✗ 无效市场: {market}（可选 CN / HK / US）[/bold red]")
            raise typer.Exit(code=1)

    eff_period: Period | None = None
    if period and period.strip().lower() != "all":
        try:
            eff_period = Period(period.strip().lower())
        except ValueError:
            console.print(f"[bold red]✗ 无效周期: {period}（可选 day / 1m / 1h / all）[/bold red]")
            raise typer.Exit(code=1)

    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
    report = audit_market_data_store(
        store,
        state_db,
        market=eff_market,
        period=eff_period,
        symbols=sym_list,
        cliff_drop_pct=cliff_drop,
        stale_days=stale_days,
    )

    if probe_feeds:
        from cairn.service.global_market_service import GlobalMarketService

        async def _probe() -> dict[str, Any]:
            svc = GlobalMarketService()
            t0 = time.monotonic()
            try:
                snap = await svc.get_snapshot(force_refresh=True)
                elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
                groups = snap.get("groups") or []
                total_assets = sum(len(g.get("items") or []) for g in groups)
                live_assets = sum(
                    1
                    for g in groups
                    for item in (g.get("items") or [])
                    if item.get("price") is not None
                )
                return {
                    "ok": live_assets > 0,
                    "elapsed_ms": elapsed_ms,
                    "live_assets": live_assets,
                    "total_assets": total_assets,
                    "degraded": bool(snap.get("degraded")),
                    "source_health": snap.get("source_health") or {},
                    "warnings": snap.get("warnings") or [],
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    "error": str(exc),
                }
            finally:
                await svc.aclose()

        report.feed_probe = asyncio.run(_probe())

    if json_output:
        typer.echo(_json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        if fail_on_error and not report.ok:
            raise typer.Exit(code=1)
        return

    status_badge = "[bold green]PASS[/bold green]" if report.ok else "[bold red]FAIL[/bold red]"
    console.print(
        f"数据质量哨兵巡检 {status_badge} · 扫描序列 {report.scanned_series} 个 / "
        f"K 线 {report.scanned_bars:,} 根 · "
        f"[red]error={report.error_count}[/red] "
        f"[yellow]warning={report.warning_count}[/yellow] "
        f"[cyan]info={report.info_count}[/cyan]"
    )
    if report.by_category:
        summary_parts = [f"{k}={v}" for k, v in sorted(report.by_category.items())]
        console.print(f"  分类汇总：{', '.join(summary_parts)}")

    if report.issues:
        tbl = Table(title=f"数据质量异常明细（显示前 {min(len(report.issues), 40)} / 共 {len(report.issues)} 条）")
        tbl.add_column("级别", style="bold")
        tbl.add_column("分类")
        tbl.add_column("标的")
        tbl.add_column("周期")
        tbl.add_column("日期")
        tbl.add_column("说明")
        sev_style = {"error": "[red]ERROR[/red]", "warning": "[yellow]WARN[/yellow]", "info": "[cyan]INFO[/cyan]"}
        for item in report.issues[:40]:
            tbl.add_row(
                sev_style.get(item.severity, item.severity),
                item.category,
                item.symbol,
                item.period,
                item.trade_date or "-",
                item.message,
            )
        console.print(tbl)

    if report.feed_probe is not None:
        fp = report.feed_probe
        fp_ok = "[green]OK[/green]" if fp.get("ok") else "[red]FAIL[/red]"
        console.print(
            f"  外源行情探针 {fp_ok} · 耗时 {fp.get('elapsed_ms')}ms · "
            f"可用标的 {fp.get('live_assets', 0)}/{fp.get('total_assets', 0)} · "
            f"degraded={fp.get('degraded', False)}"
        )
        if fp.get("error"):
            console.print(f"  [red]探针异常: {fp['error']}[/red]")

    if fail_on_error and not report.ok:
        raise typer.Exit(code=1)


@ops_app.command("alert-test")
def ops_alert_test_cmd() -> None:
    """发送一条测试运维告警卡片到飞书与 macOS 通知，验证失败告警通道。"""
    settings, state_db, store, auth_svc, _ = _load_runtime()
    ops_svc = OpsService(
        settings=settings,
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        console=console,
    )
    outcomes = asyncio.run(
        ops_svc.send_ops_alert(
            title="Cairn 运维告警通道联调测试",
            job_name="ops_alert_self_test",
            summary="这是一条运维失败告警通道测试消息（当每日拉取重试 15 次仍失败时将自动推送此卡片）。",
            failed_items=[
                {"target": "700.HK (1m)", "attempts": 16, "error": "模拟测试：超时重试 15 次耗尽"}
            ],
            total_items=1,
            failed_count=1,
            max_retries=15,
            retries_total=15,
            duration_seconds=0.1,
            trigger_source="cli",
            severity="warning",
        )
    )
    console.print(f"[bold]运维告警通道回执：[/bold]{outcomes}")


@ops_app.command("macro-signal")
def ops_macro_signal_cmd(
    symbols: str | None = typer.Option(None, "--symbols", "-s", help="覆盖监听标的（逗号分隔，如 159915.SZ,GLD.US）"),
    strategy: str | None = typer.Option(None, "--strategy", help="限定策略类型（如 macro_all_weather / gold_macro_all_weather / us_macro_all_weather）"),
    markets: str | None = typer.Option(None, "--markets", "-m", help="仅扫描指定市场（逗号分隔，如 CN 或 US）"),
    no_sync: bool = typer.Option(False, "--no-sync", help="跳过日线增量同步，仅用本地缓存"),
    no_refresh_macro: bool = typer.Option(False, "--no-macro-refresh", help="跳过免费公开源刷新宏观指标"),
    no_notify: bool = typer.Option(False, "--no-notify", help="仅打印巡检结果，不发飞书/微信通知"),
    force_notify: bool = typer.Option(False, "--force-notify", help="即使今日无仓位变动也发送状态快照到飞书+微信"),
    install_schedule: bool = typer.Option(False, "--install-schedule", help="安装工作日 15:35 统一盘后宏观信号巡检定时任务"),
    uninstall_schedule: bool = typer.Option(False, "--uninstall-schedule", help="卸载盘后宏观信号定时任务"),
    hour: int = typer.Option(15, "--hour", min=0, max=23, help="定时任务小时（默认 15）"),
    minute: int = typer.Option(35, "--minute", min=0, max=59, help="定时任务分钟（默认 35）"),
) -> None:
    """运行盘后 D1 宏观全天候信号扫描（统一覆盖 CN / US / Gold），触发买卖时双推送飞书 + 微信。"""
    from cairn.service.data_sync_service import DataSyncService
    from cairn.service.macro_signal_service import MacroSignalService

    settings, state_db, store, auth_svc, runtime_mgr = _load_runtime()
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        universe_path=settings.universe_file,
    )
    svc = MacroSignalService(
        runtime_manager=runtime_mgr,
        data_sync_service=sync_svc,
        state_db=state_db,
        store=store,
    )

    if install_schedule:
        sched = svc.install_schedule(hour=hour, minute=minute)
        console.print(
            f"[bold green]✓ 已安装工作日统一盘后宏观信号定时任务[/bold green] "
            f"({sched['label']} · 周一至周五 {sched['hour']:02d}:{sched['minute']:02d})"
        )
        return
    if uninstall_schedule:
        svc.uninstall_schedule()
        console.print("[yellow]已卸载盘后宏观信号定时任务。[/yellow]")
        return

    sym_list = [x.strip().upper() for x in symbols.split(",") if x.strip()] if symbols else None
    mkt_list = [x.strip().upper() for x in markets.split(",") if x.strip()] if markets else None
    rep = asyncio.run(
        svc.run_scan(
            symbols=sym_list,
            strategy_type=strategy,
            markets=mkt_list,
            sync_data=not no_sync,
            refresh_macro=not no_refresh_macro,
            notify=not no_notify,
            force_notify=force_notify,
        )
    )
    console.print(f"[bold cyan]宏观全天候 D1 盘后巡检完成[/bold cyan] · 监听标的: {', '.join(rep['watch_symbols']) or '无'}")
    if rep.get("macro_refresh") and not rep["macro_refresh"].get("skipped"):
        console.print(f"  免费宏观刷新: {rep['macro_refresh']}")
    for r in rep["results"]:
        if not r.get("ok"):
            console.print(f"  [red]✗ {r['symbol']}[/red]: {r.get('error')}")
            continue
        ls = r.get("last_signal") or {}
        tag = "[bold green]★ 今日触发新信号[/bold green]" if r.get("triggered_today") else "[dim]今日仓位无变动[/dim]"
        console.print(
            f"  [bold]{r['symbol']}[/bold] [{r.get('strategy', 'macro_all_weather')}] ({r['latest_date']} 收 {r['latest_close']:.4f}) | "
            f"目标仓位 [bold]{r['target_weight_pct']:.0f}%[/bold] | {tag}"
        )
        if ls:
            console.print(f"    最近信号: {ls.get('date')} {ls.get('side')} @{ls.get('price')} · {ls.get('reason')}")
        if r.get("notify_outcomes"):
            console.print(f"    推送回执: {r['notify_outcomes']}")
        if r.get("notify_errors"):
            console.print(f"    [yellow]推送失败详情: {r['notify_errors']}[/yellow]")


@ops_app.command("gold-radar")
def ops_gold_radar_cmd(
    symbol: str = typer.Option("GLD.US", "--symbol", "-s", help="目标黄金标的（默认 GLD.US，也可传 518880.SH）"),
    refresh: bool = typer.Option(False, "--refresh", help="先刷新 FRED 免费美债/利率、FOMC 官方声明与 Gemini Decision 1 增量打分"),
    no_archive: bool = typer.Option(False, "--no-archive", help="不将本次金十雷达 Decision 打分落盘归档"),
) -> None:
    """运行黄金宏观全天候 + 金十 MCP 跨资产/日历 + Gemini Decision 1 实时雷达。"""
    from cairn.data.tushare import MacroDataStore
    from cairn.service.ai_service import AiService
    from cairn.service.gold_radar_service import GoldRadarService

    settings, state_db, store, auth_svc, _ = _load_runtime()
    macro_store = MacroDataStore(settings.cairn_data_dir, market_store=store)
    ai_svc = AiService.from_auth_service(auth_svc)
    jin10_svc = Jin10Service(auth_service=auth_svc, state_db=state_db)
    svc = GoldRadarService(
        store=store,
        macro_store=macro_store,
        ai_service=ai_svc,
        jin10_service=jin10_svc,
    )

    async def _run() -> tuple[dict[str, Any] | None, dict[str, Any]]:
        ref = await svc.refresh_gold_archive() if refresh else None
        rad = await svc.scan_live_radar(symbol=symbol, archive_jin10_decision=not no_archive)
        return ref, rad

    ref_res, rad = asyncio.run(_run())
    if ref_res:
        console.print(
            f"[bold cyan]FRED / FOMC 增量归档完成[/bold cyan] | "
            f"FRED更新: {ref_res['fred'].get('updated')} | "
            f"FOMC新增: {ref_res['fomc_statements'].get('added')} (累计 {ref_res['fomc_statements'].get('total')}) | "
            f"Decision新打分: {ref_res['fomc_decisions'].get('scored')}"
        )

    snap = rad.get("strategy_snapshot") or {}
    if snap.get("ok"):
        console.print(
            f"[bold gold1]{snap['symbol']}[/bold gold1] ({snap['latest_date']} 收 {snap['latest_close']:.2f}) | "
            f"黄金宏观全天候目标仓位: [bold]{snap['target_weight_pct']:.1f}%[/bold]"
        )
        ls = snap.get("last_signal")
        if ls:
            console.print(f"  最近调仓: {ls['date']} {ls['side']} @{ls['price']} · {ls['reason']}")
    else:
        console.print(f"[red]策略评估跳过[/red]: {snap.get('error')}")

    j10 = rad.get("jin10") or {}
    if j10.get("ready"):
        ca = j10.get("cross_asset") or {}
        console.print(
            f"[bold cyan]金十 24h 跨资产雷达[/bold cyan]: "
            f"XAUUSD={ca.get('xauusd')} ({ca.get('xauusd_pct')}%) | "
            f"XAGUSD={ca.get('xagusd')} ({ca.get('xagusd_pct')}%) | "
            f"金银比={ca.get('gold_silver_ratio')} | "
            f"合成DXY日变动={ca.get('synth_dxy_change_pct')}% | "
            f"WTI={ca.get('usoil')} | "
            f"本周待发高星事件={len(j10.get('upcoming_high_impact') or [])}条"
        )
    dec = rad.get("live_decision")
    if dec:
        console.print(
            f"[bold magenta]Gemini Decision 1 实时消息面打分[/bold magenta] ({dec['date']}): "
            f"鹰鸽分={dec['hawk_dove_score']:.2f}/4 | 利多黄金={dec['is_dovish_for_gold']:.2f} | "
            f"加息风险={dec['rate_hike_risk']:.2f} | 宽松信号={dec['easing_signal']:.2f} | "
            f"边际转鸽={dec['turned_more_dovish']:.2f} | 边际转鹰={dec['turned_more_hawkish']:.2f} | "
            f"地缘避险={dec['geopolitical_tail_risk']:.2f} (in={dec['input_tokens']} tok, out=0)"
        )


@weixin_app.command("status")
def weixin_status_cmd() -> None:
    """查看原生微信 iLink 通道绑定与轮询状态。"""
    _, _, _, _, runtime_mgr = _load_runtime()
    st = runtime_mgr.weixin_bot.get_status()
    console.print(
        f"[bold]微信通道状态[/bold]: {'[green]已绑定[/green]' if st['connected'] else '[yellow]未绑定[/yellow]'}\n"
        f"  Bot ID: {st['bot_id_hint'] or '-'} | User ID: {st['user_id_hint'] or '-'}\n"
        f"  会话上下文 (context_token): {'已就绪' if st['has_context_token'] else '待微信发消息激活'}\n"
        f"  接入网关: {st['base_url']}"
    )


@weixin_app.command("login")
def weixin_login_cmd(
    timeout: int = typer.Option(300, "--timeout", min=30, max=600, help="扫码等待超时时间（秒）"),
) -> None:
    """扫码绑定原生微信通道（无需 OpenClaw；凭据加密权限 0600 存于 ~/.cairn/data/weixin_account.json）。"""
    _, _, _, _, runtime_mgr = _load_runtime()
    bot = runtime_mgr.weixin_bot

    async def _run_login() -> None:
        st = await bot.start_qr_login(force=True, timeout_seconds=float(timeout))
        qr_url = (st.get("qr_login") or {}).get("qrcode_url") or ""
        console.print("[bold cyan]请使用手机微信扫描/打开以下二维码链接完成绑定：[/bold cyan]")
        console.print(f"  {qr_url}")
        last_status = ""
        while True:
            cur = bot.get_status().get("qr_login") or {}
            qst = cur.get("status", "")
            if qst != last_status:
                console.print(f"  状态: [bold]{qst}[/bold] — {cur.get('message') or cur.get('error') or ''}")
                last_status = qst
            if qst == "need_verifycode":
                code = typer.prompt("请输入手机微信上显示的数字配对码")
                bot.submit_verify_code(code)
            elif qst in ("confirmed", "expired", "failed", "idle"):
                break
            await asyncio.sleep(1.0)
        await bot.stop_polling()

    asyncio.run(_run_login())


@weixin_app.command("test")
def weixin_test_cmd(
    symbol: str = typer.Option("159915.SZ", "--symbol", "-s", help="测试标的"),
) -> None:
    """发送一条联调测试消息到飞书 + 微信 + macOS 通知。"""
    _, _, _, _, runtime_mgr = _load_runtime()
    res = asyncio.run(runtime_mgr.send_test_signal(symbol=symbol))
    console.print(f"[bold]多通道测试回执：[/bold]{res['outcomes']}")
    if res.get("feishu_error"):
        console.print(f"  [yellow]飞书错误:[/yellow] {res['feishu_error']}")
    if res.get("weixin_error"):
        console.print(f"  [yellow]微信错误:[/yellow] {res['weixin_error']}")


@weixin_app.command("logout")
def weixin_logout_cmd() -> None:
    """清除本地保存的微信通道凭证。"""
    _, _, _, _, runtime_mgr = _load_runtime()
    asyncio.run(runtime_mgr.weixin_bot.logout())
    console.print("[yellow]已解绑并清除本地微信通道凭证。[/yellow]")


@factor_app.command("sectors")
def factor_sectors_cmd(
    top: int = typer.Option(5, "--top", "-n", min=1, max=15, help="展示前 N 个景气未拥挤行业与后 N 个过热避雷行业"),
    show_all: bool = typer.Option(False, "--all", help="展示全部 31 个申万一级行业完整排名"),
    as_of: str | None = typer.Option(None, "--date", help="指定截止交易日（YYYYMMDD 或 YYYY-MM-DD），默认最新交易日"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出（便于脚本或 AI 消费）"),
) -> None:
    """输出申万 31 个一级行业三因子正交打分（景气未拥挤 Top-N / 过热避雷 Bottom-N）。"""
    from cairn.data.tushare import MacroDataStore
    from cairn.research.rotation_scores import score_shenwan_l1_sectors

    settings = load_settings()
    macro = MacroDataStore(settings.cairn_data_dir)
    try:
        snap = score_shenwan_l1_sectors(macro, as_of_date=as_of, top_n=top)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return

    def _render_table(title: str, rows: list[Any]) -> Table:
        t = Table(title=title, show_lines=False)
        t.add_column("#", justify="right", style="bold")
        t.add_column("代码", style="cyan")
        t.add_column("申万一级行业", style="bold")
        t.add_column("综合得分", justify="right")
        t.add_column("60日涨幅", justify="right")
        t.add_column("隐含EPS增速", justify="right")
        t.add_column("拥挤度Z240", justify="right")
        t.add_column("PE / PB", justify="right")
        t.add_column("趋势(MA60)", justify="center")
        t.add_column("信号标签", justify="center")
        for r in rows:
            score_style = "green" if r.score > 0.3 else ("red" if r.score < -0.3 else "white")
            tag_style = "bold green" if r.signal_tag == "景气未拥挤" else ("bold red" if r.signal_tag == "过热避雷" else "dim")
            eps_s = f"{r.implied_eps_g60_pct:+.1f}%" if r.implied_eps_g60_pct is not None else "N/A"
            pe_s = f"{r.pe:.1f}" if r.pe is not None else "-"
            pb_s = f"{r.pb:.2f}" if r.pb is not None else "-"
            t.add_row(
                str(r.rank),
                r.symbol,
                r.name,
                f"[{score_style}]{r.score:+.3f}[/{score_style}]",
                f"{r.mom60_pct:+.1f}%",
                eps_s,
                f"{r.crowd_z240:+.2f}",
                f"{pe_s} / {pb_s}",
                "[green]↑ 站上[/green]" if r.above_ma60 else "[yellow]↓ 跌破[/yellow]",
                f"[{tag_style}]{r.signal_tag}[/{tag_style}]",
            )
        return t

    console.print(
        f"\n[bold cyan]申万一级行业三因子正交打分面板 (sw31_comp3)[/bold cyan] · 截止 [bold]{snap.as_of_date}[/bold] · 共 {snap.total_sectors} 个行业"
    )
    if show_all:
        console.print(_render_table("全部申万一级行业排名", snap.all_sectors))
    else:
        console.print(_render_table(f"景气未拥挤 Top-{snap.top_n}（优先关注 / 行业 ETF 备选）", snap.top_sectors))
        console.print(_render_table(f"过热 / 景气走弱 Bottom-{snap.top_n}（拥挤度避雷区）", snap.bottom_sectors))


@factor_app.command("etf")
def factor_etf_cmd(
    top_k: int = typer.Option(2, "--top", "-k", min=1, max=5, help="轮动精选持仓 ETF 数量（默认 2）"),
    as_of: str | None = typer.Option(None, "--date", help="指定截止交易日（YYYYMMDD 或 YYYY-MM-DD）"),
    prem_penalty: float = typer.Option(0.30, "--prem-penalty", help="正向溢价 Z60 惩罚系数（默认 0.30）"),
    ma_period: int = typer.Option(60, "--ma", min=0, max=250, help="绝对趋势均线避险门槛（默认 60；0 仅看 R²>0）"),
    equal_weight: bool = typer.Option(False, "--equal-weight", help="使用等权分配（默认 20 日逆波动率加权）"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """输出跨资产主力 ETF（宽基/红利/黄金/国债/纳指/中概）抗溢价动量轮动最新排名与目标仓位。"""
    from cairn.data.tushare import MacroDataStore
    from cairn.research.rotation_scores import score_cross_asset_etfs

    settings = load_settings()
    macro = MacroDataStore(settings.cairn_data_dir)
    try:
        snap = score_cross_asset_etfs(
            macro,
            as_of_date=as_of,
            top_k=top_k,
            trend_ma_period=ma_period,
            prem_penalty=prem_penalty,
            inv_vol_weight=not equal_weight,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return

    t = Table(
        title=f"跨资产主力 ETF 抗溢价轮动排名 ({snap.as_of_date} · Top-{snap.top_k} · MA{ma_period}→{snap.safe_haven_symbol})",
        show_lines=False,
    )
    t.add_column("#", justify="right", style="bold")
    t.add_column("代码", style="cyan")
    t.add_column("资产名称", style="bold")
    t.add_column("综合得分", justify="right")
    t.add_column("建议仓位", justify="right")
    t.add_column("R²斜率(25d)", justify="right")
    t.add_column("溢价Z60", justify="right")
    t.add_column("20日日波", justify="right")
    t.add_column("MA60状态", justify="center")
    t.add_column("说明")

    for r in snap.rows:
        w_style = "bold green" if r.target_weight_pct > 0 else "dim"
        pz_s = f"{r.prem_z60:+.2f}" if r.prem_z60 is not None else "N/A"
        vol_s = f"{r.vol_20d_pct:.2f}%" if r.vol_20d_pct is not None else "N/A"
        t.add_row(
            str(r.rank),
            r.symbol,
            r.name,
            f"{r.score:+.3f}",
            f"[{w_style}]{r.target_weight_pct:5.1f}%[/{w_style}]",
            f"{r.r2_slope_25d:+.3f}",
            pz_s,
            vol_s,
            "[green]↑ 站上[/green]" if r.above_ma60 else "[yellow]↓ 跌破[/yellow]",
            r.status_note,
        )
    console.print(t)
    alloc_txt = ", ".join(f"{k}: {v:.1f}%" for k, v in snap.target_allocations.items()) or "100% 现金"
    console.print(f"[bold]最新目标配置：[/bold]{alloc_txt}")


@factor_app.command("us-macro")
def factor_us_macro_cmd(
    symbol: str = typer.Option("SPY.US", "--symbol", "-s", help="参考趋势均线的美股标的（默认 SPY.US，可切 QQQ.US）"),
    as_of: str | None = typer.Option(None, "--date", help="指定截止日期（YYYYMMDD 或 YYYY-MM-DD）"),
    ma_period: int = typer.Option(60, "--ma", min=0, max=250, help="右侧均线周期（默认 60；0 表示纯美债四维模型）"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """输出美股五维利率全天候打分卡实时状态（52W-4W 国库券斜率 / 2Y冲击 / TIPS实际利率 / 10Y-2Y利差 / MA趋势）。"""
    from cairn.data.tushare import MacroDataStore
    from cairn.research.rotation_scores import score_us_macro_regime

    settings = load_settings()
    macro = MacroDataStore(settings.cairn_data_dir)
    try:
        snap = score_us_macro_regime(macro, as_of_date=as_of, target_symbol=symbol, trend_ma_period=ma_period)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return

    t = Table(
        title=f"美股五维利率全天候打分卡 ({snap.as_of_date} · {snap.target_symbol})",
        show_lines=False,
    )
    t.add_column("宏观支柱", style="bold")
    t.add_column("当前值", justify="right")
    t.add_column("亮灯门槛", justify="center")
    t.add_column("状态", justify="center")
    t.add_column("解读")
    for p in snap.pillars:
        val_s = f"{p.value:+.3f}%" if ("MA" not in p.name and p.value is not None) else (f"{p.value:.2f}" if p.value is not None else "N/A")
        st_s = "[bold green]● 亮灯[/bold green]" if p.lit else "[bold red]○ 熄灯[/bold red]"
        t.add_row(p.name, val_s, p.threshold, st_s, p.note)
    console.print(t)
    extras = []
    if snap.breakeven10_pct is not None:
        extras.append(f"10Y盈亏平衡通胀 {snap.breakeven10_pct:.2f}%")
    if snap.credit_mom60_pct is not None:
        extras.append(f"HYG/IEF 60日信用动量 {snap.credit_mom60_pct:+.2f}%")
    extra_s = f" · {' | '.join(extras)}" if extras else ""
    console.print(
        f"[bold]综合信号：[/bold]{snap.votes}/{snap.total_pillars} 亮灯 · "
        f"[bold cyan]{snap.regime_tag}[/bold cyan] · 建议美股目标仓位 [bold green]{snap.target_weight_pct:.1f}%[/bold green]{extra_s}"
    )


@factor_app.command("us-etf")
def factor_us_etf_cmd(
    top_k: int = typer.Option(2, "--top", "-k", min=1, max=5, help="精选持仓 ETF 数量（默认 2）"),
    as_of: str | None = typer.Option(None, "--date", help="指定截止交易日（YYYYMMDD 或 YYYY-MM-DD）"),
    ma_period: int = typer.Option(60, "--ma", min=0, max=250, help="绝对趋势均线避险门槛（默认 60）"),
    safe_haven: str = typer.Option("SHY.US", "--safe-haven", help="跌破均线切入的避险短债 ETF（默认 SHY.US）"),
    equal_weight: bool = typer.Option(False, "--equal-weight", help="使用等权分配（默认 20 日逆波动率加权）"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """输出美股跨资产主力 ETF（SPY/QQQ/SOXX/GLD/EEM/美债）动量趋势排名与 SHY 避险配置。"""
    from cairn.data.tushare import MacroDataStore
    from cairn.research.rotation_scores import score_us_cross_asset_etfs

    settings = load_settings()
    macro = MacroDataStore(settings.cairn_data_dir)
    try:
        snap = score_us_cross_asset_etfs(
            macro,
            as_of_date=as_of,
            top_k=top_k,
            trend_ma_period=ma_period,
            inv_vol_weight=not equal_weight,
            safe_haven_symbol=safe_haven,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return

    t = Table(
        title=f"美股跨资产 ETF 动量轮动排名 ({snap.as_of_date} · Top-{snap.top_k} · MA{ma_period}→{snap.safe_haven_symbol})",
        show_lines=False,
    )
    t.add_column("#", justify="right", style="bold")
    t.add_column("代码", style="cyan")
    t.add_column("资产名称", style="bold")
    t.add_column("综合得分", justify="right")
    t.add_column("建议仓位", justify="right")
    t.add_column("R²斜率(25d)", justify="right")
    t.add_column("20日日波", justify="right")
    t.add_column("MA60状态", justify="center")
    t.add_column("说明")
    for r in snap.rows:
        w_style = "bold green" if r.target_weight_pct > 0 else "dim"
        vol_s = f"{r.vol_20d_pct:.2f}%" if r.vol_20d_pct is not None else "N/A"
        t.add_row(
            str(r.rank),
            r.symbol,
            r.name,
            f"{r.score:+.3f}",
            f"[{w_style}]{r.target_weight_pct:5.1f}%[/{w_style}]",
            f"{r.r2_slope_25d:+.3f}",
            vol_s,
            "[green]↑ 站上[/green]" if r.above_ma60 else "[yellow]↓ 跌破[/yellow]",
            r.status_note,
        )
    console.print(t)
    alloc_txt = ", ".join(f"{k}: {v:.1f}%" for k, v in snap.target_allocations.items()) or "100% 现金"
    console.print(f"[bold]最新目标配置：[/bold]{alloc_txt}")


@factor_app.command("us-stocks")
def factor_us_stocks_cmd(
    top: int = typer.Option(10, "--top", "-n", min=1, max=30, help="展示前 N 只四维共振精选美股与后 N 只弱势回避美股"),
    show_all: bool = typer.Option(False, "--all", help="展示全部已同步美股完整排名"),
    as_of: str | None = typer.Option(None, "--date", help="指定截止交易日（YYYYMMDD 或 YYYY-MM-DD）"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """输出美股四维正交多因子打分（12-1m动量 + 盈利超预期SUE + TTM毛利率 + 日内机构承接，严格按 notice_date 零未来函数）。"""
    from cairn.data.tushare import MacroDataStore
    from cairn.research.rotation_scores import score_us_stocks

    settings, _, store, _, _ = _load_runtime()
    macro = MacroDataStore(settings.cairn_data_dir)
    try:
        snap = score_us_stocks(macro, store, as_of_date=as_of, top_n=top)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return

    def _render_table(title: str, rows: list[Any]) -> Table:
        t = Table(title=title, show_lines=False)
        t.add_column("#", justify="right", style="bold")
        t.add_column("代码", style="cyan")
        t.add_column("名称", style="bold")
        t.add_column("综合得分", justify="right")
        t.add_column("现价", justify="right")
        t.add_column("12-1m动量", justify="right")
        t.add_column("SUE盈利超预期", justify="right")
        t.add_column("TTM毛利率", justify="right")
        t.add_column("20d日内均值", justify="right")
        t.add_column("MA60", justify="center")
        t.add_column("财报公告日", justify="center")
        for r in rows:
            sc_style = "green" if r.score > 0.3 else ("red" if r.score < -0.3 else "white")
            m_s = f"{r.mom_240_20_pct:+.1f}%" if r.mom_240_20_pct is not None else "N/A"
            sue_s = f"{r.sue_eps:+.2f}" if r.sue_eps is not None else "N/A"
            gm_s = f"{r.ttm_gm_pct:.1f}%" if r.ttm_gm_pct is not None else "N/A"
            in_s = f"{r.intraday_ret_20d_pct:+.2f}%" if r.intraday_ret_20d_pct is not None else "N/A"
            t.add_row(
                str(r.rank),
                r.symbol,
                r.name,
                f"[{sc_style}]{r.score:+.3f}[/{sc_style}]",
                f"${r.close:.2f}",
                m_s,
                sue_s,
                gm_s,
                in_s,
                "[green]↑[/green]" if r.above_ma60 else "[yellow]↓[/yellow]",
                r.pit_date or "-",
            )
        return t

    console.print(
        f"\n[bold cyan]美股四维正交多因子打分面板 (us_comp4_mqsi)[/bold cyan] · 截止 [bold]{snap.as_of_date}[/bold] · 共 {snap.total_stocks} 只美股"
    )
    if show_all:
        console.print(_render_table("全部美股排名", snap.all_stocks))
    else:
        console.print(_render_table(f"四维共振精选 Top-{snap.top_n}（12-1m动量 + SUE + TTM毛利 + 日内承接）", snap.top_stocks))
        console.print(_render_table(f"弱势回避 Bottom-{snap.top_n}", snap.bottom_stocks))


@factor_app.command("short-term")
def factor_short_term_cmd(
    market: str = typer.Option("US", "--market", "-m", help="目标市场: US（美股科技池）或 HK（港股高波池）"),
    symbols: str | None = typer.Option(None, "--symbols", "-s", help="可选：自定义逗号分隔标的池（如 MU.US,SNDK.US,GOOGL.US）"),
    top: int = typer.Option(10, "--top", "-n", min=1, max=30, help="展示前 N 只短线强共振与后 N 只过热回避标的"),
    show_all: bool = typer.Option(False, "--all", help="展示全部候选标的完整排名"),
    as_of: str | None = typer.Option(None, "--date", help="指定截止交易日（YYYYMMDD 或 YYYY-MM-DD）"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """输出美股科技/港股高波 3~5 日短线四因子打分面板（隔夜-日内背离 + 隔夜跳空吞没 + 趋势回踩 + 3日反转，零网络离线）。"""
    from cairn.research.rotation_scores import score_short_term_factors

    _, _, store, _, _ = _load_runtime()
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
    try:
        snap = score_short_term_factors(
            store,
            market=market,
            symbols=sym_list,
            as_of_date=as_of,
            top_n=top,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return

    ccy = "$" if snap.market == "US" else "HK$"

    def _render_table(title: str, rows: list[Any]) -> Table:
        t = Table(title=title, show_lines=False)
        t.add_column("#", justify="right", style="bold")
        t.add_column("代码", style="cyan")
        t.add_column("名称", style="bold")
        t.add_column("短线得分", justify="right")
        t.add_column("现价", justify="right")
        t.add_column("5d隔夜-日内", justify="right")
        t.add_column("1d隔夜-日内", justify="right")
        t.add_column("3d涨跌", justify="right")
        t.add_column("20d动量", justify="right")
        t.add_column("20d年化波动", justify="right")
        t.add_column("EMA20", justify="center")
        for r in rows:
            sc_style = "green" if r.score > 0.1 else ("red" if r.score < -0.1 else "white")
            t.add_row(
                str(r.rank),
                r.symbol,
                r.name,
                f"[{sc_style}]{r.score:+.3f}[/{sc_style}]",
                f"{ccy}{r.close:.2f}",
                f"{r.on_minus_id_5d_pct:+.2f}%",
                f"{r.gap_vs_id_1d_pct:+.2f}%",
                f"{r.ret_3d_pct:+.2f}%",
                f"{r.mom_20d_pct:+.1f}%",
                f"{r.ann_vol_20d_pct:.1f}%",
                "[green]↑[/green]" if r.above_ema20 else "[yellow]↓[/yellow]",
            )
        return t

    console.print(
        f"\n[bold cyan]{snap.market} 3~5日短线四因子打分面板[/bold cyan] · 截止 [bold]{snap.as_of_date}[/bold] · 共 {snap.total_stocks} 只标的"
    )
    if show_all:
        console.print(_render_table(f"全部 {snap.market} 短线候选排名", snap.all_stocks))
    else:
        console.print(_render_table(f"短线强共振 Top-{snap.top_n}（隔夜-日内背离 + 趋势回踩 + 3日反转）", snap.top_stocks))
        console.print(_render_table(f"短期过热回避 Bottom-{snap.top_n}", snap.bottom_stocks))


@app.command("paper")
def paper_ledger_cmd(
    only_open: bool = typer.Option(False, "--open", help="仅显示当前仍有持仓的策略模拟仓位"),
    trades: int = typer.Option(20, "--trades", "-n", min=1, max=200, help="展示最近 N 笔双写模拟成交记录"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """查看本地 SQLite 影子模拟盘账本（按策略隔离持仓、已实现盈亏、胜率与长桥模拟单映射）。"""
    _, state_db, _, _, _ = _load_runtime()
    positions = state_db.list_paper_positions(only_open=only_open)
    recent_trades = state_db.list_paper_trades(limit=trades)
    if as_json:
        typer.echo(
            json.dumps(
                {"positions": positions, "recent_trades": recent_trades},
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    pt = Table(title="Cairn 本地影子模拟盘（按策略隔离 · 与长桥模拟盘双写）", show_lines=False)
    pt.add_column("策略", style="cyan")
    pt.add_column("标的", style="bold")
    pt.add_column("币种", justify="center")
    pt.add_column("持仓股数", justify="right")
    pt.add_column("成本均价", justify="right")
    pt.add_column("已实现盈亏", justify="right")
    pt.add_column("累计费用", justify="right")
    pt.add_column("胜/负 (胜率)", justify="right")
    for p in positions:
        w, l = int(p["wins"]), int(p["losses"])
        wr = f"{w}/{l} ({(w / (w + l) * 100.0):.0f}%)" if (w + l) > 0 else "0/0 (-)"
        rp = float(p["realized_pnl"])
        rp_style = "green" if rp > 0 else ("red" if rp < 0 else "white")
        pt.add_row(
            str(p["strategy"]),
            str(p["symbol"]),
            str(p["currency"]),
            str(p["quantity"]),
            f"{float(p['avg_cost']):.3f}" if int(p["quantity"]) > 0 else "-",
            f"[{rp_style}]{rp:+.2f}[/{rp_style}]",
            f"{float(p['total_fees']):.2f}",
            wr,
        )
    console.print(pt if positions else "[dim]暂无本地模拟盘持仓记录（等待策略触发首个信号）。[/dim]")

    if recent_trades:
        tt = Table(title=f"最近 {len(recent_trades)} 笔双写模拟成交", show_lines=False)
        tt.add_column("时间 (UTC)", style="dim")
        tt.add_column("策略", style="cyan")
        tt.add_column("标的", style="bold")
        tt.add_column("方向", justify="center")
        tt.add_column("数量", justify="right")
        tt.add_column("价格", justify="right")
        tt.add_column("费用", justify="right")
        tt.add_column("本笔盈亏", justify="right")
        tt.add_column("长桥单号 / 状态", style="dim")
        for r in recent_trades:
            sd = str(r["side"])
            sd_s = f"[green]{sd}[/green]" if sd == "BUY" else f"[red]{sd}[/red]"
            rp = r["realized_pnl"]
            rp_s = f"{float(rp):+.2f} ({float(r['return_pct'] or 0.0):+.2f}%)" if rp is not None else "-"
            bk = f"{r['broker_order_id'] or '-'} ({r['broker_status']})"
            tt.add_row(
                str(r["executed_at"])[:19],
                str(r["strategy"]),
                str(r["symbol"]),
                sd_s,
                str(r["quantity"]),
                f"{float(r['fill_price']):.3f}",
                f"{float(r['fees']):.2f}",
                rp_s,
                bk,
            )
        console.print(tt)


@factor_app.command("sync-us")
def factor_sync_us_cmd(
    scopes: str = typer.Option(
        "macro,etfs,fina_indicator",
        "--scopes",
        help="逗号分隔同步范围：macro,etfs,stocks_adj,fina_indicator,statements",
    ),
    symbols: Optional[str] = typer.Option(None, "--symbols", help="可选：指定美股个股列表（逗号分隔）"),
    start_date: str = typer.Option("20150101", "--start", help="起始日期 YYYYMMDD（默认 20150101）"),
    interval: float = typer.Option(2.0, "--interval", help="Tushare 请求最小间隔秒数（默认 2.0）"),
    force: bool = typer.Option(False, "--force", help="忽略断点续传状态强制全量刷新"),
) -> None:
    """断点续传拉取 Tushare 美股研究归档（美债/TIPS/国库券、25只美股行业与跨资产ETF、美股财务指标与三大表科目）。"""
    from cairn.data.tushare import MacroDataStore

    settings, state_db, store, auth_svc, _ = _load_runtime()
    macro = MacroDataStore(settings.cairn_data_dir)
    sync_svc = DataSyncService(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        macro_store=macro,
        universe_path=settings.universe_file,
    )
    if not sync_svc.is_tushare_configured:
        console.print("[bold red]✗ 未配置 TUSHARE_TOKEN，无法同步美股研究归档。[/bold red]")
        raise typer.Exit(code=1)

    scope_set = {x.strip().lower() for x in scopes.split(",") if x.strip()}
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
    res = sync_svc.sync_us_research_archive(
        scopes=scope_set,
        stock_symbols=sym_list,
        start_date=start_date,
        force_refresh=force,
        interval=interval,
    )
    console.print(
        f"[bold green]✓ 美股研究归档同步完成[/bold green] · 耗时 {res['elapsed_seconds']}s · "
        f"请求 {res['requests']} 次 · 限频退避 {res['rate_limit_hits']} 次"
    )


# ---------------------------------------------------------------------------
# Jin10 Financial Data MCP Commands (`cairn jin10 ...`)
# ---------------------------------------------------------------------------


def _build_jin10_service() -> Jin10Service:
    settings, state_db, _, auth_svc, _ = _load_runtime()
    ops_db = OpsLogDatabase(settings.cairn_data_dir / "cairn_ops.sqlite")
    return Jin10Service(auth_service=auth_svc, state_db=state_db, ops_log=ops_db)


@jin10_app.command("status")
def jin10_status() -> None:
    """查看金十数据 MCP 配置状态与今日各工具配额使用情况（北京时间自然日）。"""
    svc = _build_jin10_service()
    st = svc.get_status()
    badge = "[bold green]就绪[/bold green]" if st["ready"] else "[bold yellow]未就绪[/bold yellow]"
    console.print(
        f"金十数据 MCP: {badge} | 开关={'启用' if st['enabled'] else '停用'} | "
        f"Token={st['token_hint'] or '(未配置)'} | 协议={st['protocol_version']} | "
        f"北京时间={st['day_cst']} | 今日总调用={st['total_calls_today']}"
    )
    table = Table(title=f"金十 MCP 每日工具配额（{st['day_cst']}，官方上限 {st['official_limit_per_tool']}/日）")
    table.add_column("工具名称", style="cyan")
    table.add_column("已用", justify="right")
    table.add_column("本地安全上限", justify="right")
    table.add_column("剩余", justify="right", style="green")
    table.add_column("最近调用 (UTC)", style="dim")
    for row in st["tools_quota"]:
        table.add_row(
            row["tool"],
            str(row["used"]),
            str(row["budget"]),
            str(row["remaining"]),
            str(row["last_called_at"] or "—")[:19],
        )
    console.print(table)


@jin10_app.command("config")
def jin10_config(
    token: Optional[str] = typer.Option(None, "--token", help="写入 JIN10_MCP_TOKEN 到 ~/.cairn/.env"),
    url: Optional[str] = typer.Option(None, "--url", help="MCP Server URL"),
    enable: Optional[bool] = typer.Option(None, "--enable/--disable", help="启用或停用金十数据 MCP"),
    budget: Optional[int] = typer.Option(None, "--budget", help="单工具每日安全上限 (10~1500)"),
) -> None:
    """配置并热保存金十数据 MCP 参数到 ~/.cairn/.env。"""
    svc = _build_jin10_service()
    try:
        st = svc.update_config(enabled=enable, token=token, server_url=url, daily_budget=budget)
    except ValueError as exc:
        console.print(f"[bold red]✗ 配置失败:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[bold green]✓ 已更新金十 MCP 配置[/bold green] · 开关={'启用' if st['enabled'] else '停用'} · "
        f"Token={st['token_hint'] or '(未配置)'} · 上限={st['daily_budget_per_tool']}/日"
    )


@jin10_app.command("test")
def jin10_test() -> None:
    """测试金十 MCP 标准协议握手（initialize -> notifications/initialized -> quote://codes，不耗工具日配额）。"""
    svc = _build_jin10_service()
    try:
        res = asyncio.run(svc.test_connection())
    except Exception as exc:
        console.print(f"[bold red]✗ 连通测试失败:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    info = res.get("server_info") or {}
    console.print(
        f"[bold green]✓ 金十 MCP 连通正常[/bold green] · {info.get('title') or info.get('name')} v{info.get('version', '')} · "
        f"协议={res['protocol_version']} · 工具={res['tools_count']} 个 · "
        f"品种={res['quote_codes_count']} 个 · 耗时={res['latency_ms']}ms"
    )


@jin10_app.command("flash")
def jin10_flash(
    keyword: Optional[str] = typer.Option(None, "--keyword", "-k", help="按关键词搜索快讯（最多150条）"),
    limit: int = typer.Option(15, "--limit", "-n", min=1, max=150, help="显示条数"),
) -> None:
    """查看金十 7x24 实时财经快讯或按关键词检索。"""
    svc = _build_jin10_service()
    try:
        res = asyncio.run(svc.search_flash(keyword) if keyword else svc.list_flash())
    except Exception as exc:
        console.print(f"[bold red]✗ 获取快讯失败:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    items = (res.get("items") or [])[:limit]
    title = f"金十快讯搜索「{keyword}」({len(items)}/{len(res.get('items') or [])})" if keyword else f"金十 7x24 最新快讯 ({len(items)})"
    table = Table(title=title, show_lines=True)
    table.add_column("时间", style="cyan", width=19)
    table.add_column("内容", style="white")
    for it in items:
        table.add_row(str(it.get("time") or "")[:19].replace("T", " "), str(it.get("content") or ""))
    console.print(table)


@jin10_app.command("news")
def jin10_news(
    keyword: Optional[str] = typer.Option(None, "--keyword", "-k", help="按关键词搜索深度文章"),
    news_id: Optional[str] = typer.Option(None, "--id", help="查看指定文章 ID 的完整正文"),
    limit: int = typer.Option(10, "--limit", "-n", min=1, max=50),
) -> None:
    """浏览、搜索或阅读金十深度财经文章。"""
    svc = _build_jin10_service()
    try:
        if news_id:
            art = asyncio.run(svc.get_news(news_id))
            console.print(f"[bold cyan]{art['title']}[/bold cyan]")
            console.print(f"[dim]{art['time']} · ID={art['id']} · {art['url']}[/dim]\n")
            if art.get("introduction"):
                console.print(f"[italic]{art['introduction']}[/italic]\n")
            console.print(art.get("content") or "")
            return
        res = asyncio.run(svc.search_news(keyword) if keyword else svc.list_news())
    except Exception as exc:
        console.print(f"[bold red]✗ 获取文章失败:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    items = (res.get("items") or [])[:limit]
    table = Table(title=f"金十深度资讯{' · ' + keyword if keyword else ''}", show_lines=True)
    table.add_column("ID", style="cyan", width=8)
    table.add_column("发布时间", style="dim", width=19)
    table.add_column("标题与摘要")
    for it in items:
        body = f"[bold]{it.get('title', '')}[/bold]\n[dim]{it.get('introduction', '')}[/dim]"
        table.add_row(str(it.get("id", "")), str(it.get("time", ""))[:19].replace("T", " "), body)
    console.print(table)


@jin10_app.command("calendar")
def jin10_calendar(
    min_star: int = typer.Option(3, "--min-star", "-s", min=1, max=5, help="最低星级重要度（默认 3 星）"),
    date_filter: Optional[str] = typer.Option(None, "--date", "-d", help="过滤日期 YYYY-MM-DD"),
    upcoming: bool = typer.Option(False, "--upcoming", help="仅看本周待公布指标"),
    keyword: Optional[str] = typer.Option(None, "--keyword", "-k", help="指标名称关键词"),
) -> None:
    """查看本周全球宏观财经日历。"""
    svc = _build_jin10_service()
    try:
        res = asyncio.run(
            svc.get_calendar(
                min_star=min_star,
                date_filter=date_filter,
                keyword=keyword,
                upcoming_only=upcoming,
            )
        )
    except Exception as exc:
        console.print(f"[bold red]✗ 获取财经日历失败:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    table = Table(
        title=f"金十本周财经日历（筛选 {res['filtered_count']}/{res['total_week_count']} 条 · >=3星 {res['high_impact_count']} 条）"
    )
    table.add_column("公布时间", style="cyan", width=16)
    table.add_column("星级", justify="center", width=6)
    table.add_column("指标名称")
    table.add_column("前值", justify="right")
    table.add_column("预期", justify="right")
    table.add_column("公布", justify="right", style="bold")
    table.add_column("影响", width=10)
    for it in res["items"]:
        stars = "★" * int(it.get("star") or 1)
        table.add_row(
            str(it.get("pub_time") or ""),
            f"[yellow]{stars}[/yellow]",
            str(it.get("title") or ""),
            str(it.get("previous") if it.get("previous") is not None else "—"),
            str(it.get("consensus") if it.get("consensus") is not None else "—"),
            str(it.get("actual") if it.get("actual") is not None else "待公布"),
            str(it.get("affect_txt") or "—"),
        )
    console.print(table)


@jin10_app.command("quote")
def jin10_quote(
    code: str = typer.Argument(..., help="金十品种代码，如 XAUUSD / USOIL / USDCNH / 000300"),
) -> None:
    """查询金十宏观/商品/外汇/股指实时行情。"""
    svc = _build_jin10_service()
    try:
        q = asyncio.run(svc.get_quote(code))
    except Exception as exc:
        console.print(f"[bold red]✗ 查询行情失败:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    pct = q.get("ups_percent")
    color = "green" if (pct or 0) >= 0 else "red"
    console.print(
        f"[bold]{q['code']}[/bold] {q['name']}  最新 [bold {color}]{q['close']}[/bold {color}] "
        f"([{color}]{q['ups_price']} / {pct}%[/{color}])  "
        f"开 {q['open']} · 高 {q['high']} · 低 {q['low']} · 量 {q['volume']} · {q['time']}"
    )


@jin10_app.command("codes")
def jin10_codes(
    group: Optional[str] = typer.Option(None, "--group", "-g", help="过滤分类: commodities | fx | indices | bank_metals"),
) -> None:
    """列出金十支持查询的 97 个宏观/大宗/外汇/股指代码。"""
    svc = _build_jin10_service()
    try:
        res = asyncio.run(svc.get_codes())
    except Exception as exc:
        console.print(f"[bold red]✗ 获取品种列表失败:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc
    rows = res["codes"]
    if group:
        rows = [r for r in rows if r["group"] == group.strip().lower()]
    table = Table(title=f"金十支持行情品种 ({len(rows)}/{res['total']})")
    table.add_column("代码", style="cyan")
    table.add_column("名称")
    table.add_column("分类", style="dim")
    for r in rows:
        table.add_row(r["code"], r["name"], r["group"])
    console.print(table)


@campaign_app.command("plan")
def campaign_plan_cmd(
    markets: str = typer.Option("US,HK", "--markets", "-m", help="目标市场（逗号分隔：US,HK）"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """离线预览当前多因子战役目标组合权重与仓位计划（零交易下单）。"""
    from cairn.execution.paper_rebalancer import compute_current_drawdown_pct, load_campaign_state
    from cairn.research.alpha_campaign import AlphaCampaignConfig, build_alpha_plan

    settings, _, store, _, _ = _load_runtime()
    cfg = AlphaCampaignConfig()
    state = load_campaign_state(settings.cairn_data_dir / "alpha_campaign_state.json", cfg)
    dd = compute_current_drawdown_pct(state, float(state.get("latest_nav_hkd") or cfg.baseline_nav_hkd))
    plan = build_alpha_plan(store, cfg, current_drawdown_pct=dd)
    mkt_set = {m.strip().upper() for m in markets.split(",") if m.strip()}
    merged = plan.merged_weights(markets=mkt_set or None)

    if as_json:
        typer.echo(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
        return

    table = Table(
        title=(
            f"Cairn Alpha 战役目标组合（US={plan.us_as_of_date} · HK={plan.hk_as_of_date} · "
            f"杠杆系数={plan.leverage_scale:.2f}x · 总敞口={plan.diagnostics.get('total_gross_leverage', 0):.2f}x）"
        )
    )
    table.add_column("标的", style="bold cyan")
    table.add_column("市场", justify="center")
    table.add_column("袖子", style="dim")
    table.add_column("方向", justify="center")
    table.add_column("目标权重", justify="right")
    table.add_column("评分", justify="right")
    table.add_column("收盘价", justify="right")
    table.add_column("年化波动", justify="right")
    table.add_column("因子依据")
    for leg in sorted(merged.values(), key=lambda x: x.target_weight, reverse=True):
        side_s = "[green]LONG[/green]" if leg.target_weight > 0 else "[red]SHORT[/red]"
        table.add_row(
            leg.symbol,
            leg.market,
            leg.sleeve,
            side_s,
            f"{leg.target_weight * 100:+.1f}%",
            f"{leg.score:+.3f}",
            f"{leg.close:.2f}",
            f"{leg.ann_vol_pct:.0f}%",
            leg.reason,
        )
    console.print(table)


@campaign_app.command("rebalance")
def campaign_rebalance_cmd(
    markets: str = typer.Option("US,HK", "--markets", "-m", help="执行调仓市场（US / HK / US,HK）"),
    execute: bool = typer.Option(False, "--execute", help="真实提交至长桥模拟盘（默认仅演练预览）"),
    semi_only: bool = typer.Option(False, "--semi-only", help="仅调整港股免印花税半导体 2x ETP 袖子（7709.HK/7747.HK），不动 HK Core 个股"),
    outside_rth: str = typer.Option(
        "RTH_ONLY",
        "--outside-rth",
        help="美股交易时段模式：RTH_ONLY（常规盘，默认）/ ANY_TIME（含盘前盘后）/ OVERNIGHT（23小时夜盘，强制限价单 LO）",
    ),
    force_close: Optional[str] = typer.Option(None, "--force-close", help="强制平仓指定标的（逗号分隔）"),
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """对齐长桥模拟盘实时持仓并执行多因子目标权重调仓（默认 dry-run，加 --execute 真实下模拟单）。"""
    from longbridge.openapi import AsyncQuoteContext, AsyncTradeContext

    from cairn.broker.auth import build_sdk_config_and_http
    from cairn.core.models import ExecutionMode
    from cairn.execution.paper_rebalancer import PaperPortfolioRebalancer
    from cairn.research.alpha_campaign import AlphaCampaignConfig

    settings, state_db, store, _, _ = _load_runtime()
    mkt_set = {m.strip().upper() for m in markets.split(",") if m.strip()}
    fc_set = {s.strip().upper() for s in (force_close or "").split(",") if s.strip()}

    async def _run() -> dict[str, Any]:
        cfg_sdk, _ = await build_sdk_config_and_http(
            settings,
            use_http_pull=True,
            execution_mode=ExecutionMode.PAPER,
            allow_interactive_oauth=False,
        )
        tctx = AsyncTradeContext.create(cfg_sdk, loop_=asyncio.get_running_loop())
        qctx = AsyncQuoteContext.create(cfg_sdk, loop_=asyncio.get_running_loop())
        rebal = PaperPortfolioRebalancer(
            settings=settings,
            state_db=state_db,
            store=store,
            trade_ctx=tctx,
            quote_ctx=qctx,
            config=AlphaCampaignConfig(),
        )
        return await rebal.execute_rebalance(
            markets=mkt_set,
            execute=execute,
            force_close_symbols=fc_set or None,
            only_symbols={"7709.HK", "7747.HK"} if semi_only else None,
            outside_rth=outside_rth,
        )

    res = asyncio.run(_run())
    if as_json:
        typer.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return

    acct = res["account"]
    console.print(
        f"[bold]Cairn 模拟盘战役[/bold] · 模式={'[bold green]EXECUTE[/bold green]' if execute else '[yellow]DRY-RUN[/yellow]'} "
        f"· 市场={','.join(res['markets'])}\n"
        f"净资产: [bold cyan]{acct['nav_hkd']:,.2f} HKD[/bold cyan] · "
        f"累计盈亏: [{'green' if res['profit_hkd'] >= 0 else 'red'}]{res['profit_hkd']:+,.2f} HKD[/{'green' if res['profit_hkd'] >= 0 else 'red'}] "
        f"(目标进度 {res['progress_pct']:+.2f}% / 100万) · 回撤 {res['drawdown_pct']:.2f}%"
    )
    items = res["execution_results"] if execute else res["orders_plan"]
    if not items:
        console.print("[dim]当前组合已与目标权重对齐，无需调仓。[/dim]")
        return
    tbl = Table(title="模拟盘调仓清单" + ("（已提交）" if execute else "（预览）"))
    tbl.add_column("标的", style="bold")
    tbl.add_column("方向", justify="center")
    tbl.add_column("现有", justify="right")
    tbl.add_column("目标", justify="right")
    tbl.add_column("变动", justify="right")
    tbl.add_column("参考价", justify="right")
    tbl.add_column("估算金额(HKD)", justify="right")
    if execute:
        tbl.add_column("状态", style="cyan")
    for it in items:
        sd = "[green]BUY[/green]" if it["side"] == "BUY" else "[red]SELL[/red]"
        row = [
            str(it["symbol"]),
            sd,
            str(it["current_qty"]),
            str(it["target_qty"]),
            f"{it['delta_qty']:+d}",
            f"{float(it['ref_price']):.2f}",
            f"{float(it['est_notional_hkd']):,.0f}",
        ]
        if execute:
            st = str(it.get("status", ""))
            oid = it.get("order_id") or it.get("reason") or ""
            row.append(f"{st} {oid}".strip())
        tbl.add_row(*row)
    console.print(tbl)


@campaign_app.command("status")
def campaign_status_cmd(
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """查看模拟盘战役实时净值、累计收益、目标进度与当前持仓。"""
    from longbridge.openapi import AsyncQuoteContext, AsyncTradeContext

    from cairn.broker.auth import build_sdk_config_and_http
    from cairn.core.models import ExecutionMode
    from cairn.execution.paper_rebalancer import (
        PaperPortfolioRebalancer,
        compute_current_drawdown_pct,
        load_campaign_state,
    )
    from cairn.research.alpha_campaign import AlphaCampaignConfig

    settings, state_db, store, _, _ = _load_runtime()
    cfg = AlphaCampaignConfig()

    async def _snap() -> dict[str, Any]:
        cfg_sdk, _ = await build_sdk_config_and_http(
            settings,
            use_http_pull=True,
            execution_mode=ExecutionMode.PAPER,
            allow_interactive_oauth=False,
        )
        tctx = AsyncTradeContext.create(cfg_sdk, loop_=asyncio.get_running_loop())
        qctx = AsyncQuoteContext.create(cfg_sdk, loop_=asyncio.get_running_loop())
        rebal = PaperPortfolioRebalancer(
            settings=settings,
            state_db=state_db,
            store=store,
            trade_ctx=tctx,
            quote_ctx=qctx,
            config=cfg,
        )
        return await rebal.fetch_account_snapshot()

    acct = asyncio.run(_snap())
    state = load_campaign_state(settings.cairn_data_dir / "alpha_campaign_state.json", cfg)
    nav = float(acct["nav_hkd"])
    base = float(state.get("baseline_nav_hkd") or cfg.baseline_nav_hkd)
    profit = nav - base
    prog = (profit / cfg.target_profit_hkd) * 100.0
    dd = compute_current_drawdown_pct(state, nav) * 100.0
    out = {
        "campaign": cfg.campaign_name,
        "window": f"{cfg.start_date} -> {cfg.end_date}",
        "baseline_nav_hkd": base,
        "current_nav_hkd": nav,
        "profit_hkd": round(profit, 2),
        "target_profit_hkd": cfg.target_profit_hkd,
        "progress_pct": round(prog, 2),
        "drawdown_pct": round(dd, 2),
        "buy_power_hkd": acct["buy_power_hkd"],
        "max_finance_hkd": acct["max_finance_hkd"],
        "positions": acct["positions"],
        "last_rebalance_by_market": state.get("last_rebalance_by_market", {}),
    }
    if as_json:
        typer.echo(json.dumps(out, ensure_ascii=False, indent=2))
        return

    console.print(
        f"[bold]Cairn 1个月100万模拟盘战役[/bold] ({cfg.start_date} → {cfg.end_date})\n"
        f"起始净值: {base:,.2f} HKD · 当前净值: [bold cyan]{nav:,.2f} HKD[/bold cyan] · "
        f"累计盈亏: [{'green' if profit >= 0 else 'red'}]{profit:+,.2f} HKD[/{'green' if profit >= 0 else 'red'}] "
        f"([bold]{prog:+.2f}%[/bold] / 100万) · 回撤: {dd:.2f}%\n"
        f"购买力: {acct['buy_power_hkd']:,.2f} HKD · 融资额度: {acct['max_finance_hkd']:,.2f} HKD"
    )
    pt = Table(title=f"长桥模拟盘实时持仓 ({len(acct['positions'])} 只)")
    pt.add_column("标的", style="bold")
    pt.add_column("数量", justify="right")
    pt.add_column("可用", justify="right")
    pt.add_column("成本价", justify="right")
    pt.add_column("币种", justify="center")
    for p in acct["positions"].values():
        pt.add_row(p["symbol"], str(p["quantity"]), str(p["available_quantity"]), f"{p['cost_price']:.3f}", p["currency"])
    console.print(pt)


@campaign_app.command("mine")
def campaign_mine_cmd(
    as_json: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
) -> None:
    """运行滚动因子健康度体检与样本外 IC 追踪审计，写入 ~/.cairn/reports/alpha_campaign/。"""
    from cairn.research.alpha_campaign import run_rolling_factor_audit

    settings, _, store, _, _ = _load_runtime()
    rep_path = settings.cairn_reports_dir / "alpha_campaign" / "factor_audit_latest.json"
    audit = run_rolling_factor_audit(store, report_path=rep_path)
    if as_json:
        typer.echo(json.dumps(audit, ensure_ascii=False, indent=2))
        return
    for mkt, info in audit.get("markets", {}).items():
        tbl = Table(title=f"{mkt} 滚动因子审计（截至 {info['latest_date']} · {info['symbols']} 标的）")
        tbl.add_column("因子", style="cyan")
        tbl.add_column("Train IC", justify="right")
        tbl.add_column("Valid IC", justify="right")
        tbl.add_column("近期 OOS IC", justify="right")
        tbl.add_column("近期 ICIR", justify="right")
        tbl.add_column("近期 Q5 年化", justify="right")
        tbl.add_column("L/S Sharpe", justify="right")
        tbl.add_column("防火墙", justify="center")
        for r in info["factors"]:
            fw_s = "[green]PASS[/green]" if r["passed_firewall"] else "[yellow]WATCH[/yellow]"
            tbl.add_row(
                r["factor"],
                f"{r['train_ic']:+.4f}",
                f"{r['valid_ic']:+.4f}",
                f"{r['recent_oos_ic']:+.4f}",
                f"{r['recent_oos_icir']:+.3f}",
                f"{r['recent_q5_ann_pct']:+.1f}%",
                f"{r['recent_ls_sharpe']:+.2f}",
                fw_s,
            )
        console.print(tbl)
    console.print(f"[dim]已归档至 {rep_path}[/dim]")


@campaign_app.command("schedule")
def campaign_schedule_cmd(
    install: bool = typer.Option(False, "--install", help="安装并加载 macOS launchd 模拟盘自动调仓与因子挖掘定时任务"),
    uninstall: bool = typer.Option(False, "--uninstall", help="卸载并移除模拟盘战役 launchd 定时任务"),
) -> None:
    """管理模拟盘战役的 macOS launchd 定时任务（美股周一/四 22:35、港股周一 09:35 全量 + 周二~五 09:35 半导体2x联动、每日因子体检）。"""
    import plistlib
    import shutil
    import subprocess

    settings, _, _, _, _ = _load_runtime()
    la_dir = Path.home() / "Library" / "LaunchAgents"
    la_dir.mkdir(parents=True, exist_ok=True)
    cairn_bin = shutil.which("cairn") or str(Path.home() / ".local" / "bin" / "cairn")
    logs_dir = settings.cairn_logs_dir
    logs_dir.mkdir(parents=True, exist_ok=True)

    jobs: list[tuple[str, list[str], list[dict[str, int]], str]] = [
        (
            "com.cairn.campaign-us",
            ["/usr/bin/caffeinate", "-i", cairn_bin, "campaign", "rebalance", "--markets", "US", "--execute"],
            [{"Weekday": 1, "Hour": 22, "Minute": 35}, {"Weekday": 4, "Hour": 22, "Minute": 35}],
            str(logs_dir / "campaign-us.log"),
        ),
        (
            "com.cairn.campaign-hk-core",
            ["/usr/bin/caffeinate", "-i", cairn_bin, "campaign", "rebalance", "--markets", "HK", "--execute"],
            [{"Weekday": 1, "Hour": 9, "Minute": 35}],
            str(logs_dir / "campaign-hk.log"),
        ),
        (
            "com.cairn.campaign-hk-semi",
            ["/usr/bin/caffeinate", "-i", cairn_bin, "campaign", "rebalance", "--markets", "HK", "--semi-only", "--execute"],
            [{"Weekday": d, "Hour": 9, "Minute": 35} for d in (2, 3, 4, 5)],
            str(logs_dir / "campaign-hk.log"),
        ),
        (
            "com.cairn.campaign-mine",
            ["/usr/bin/caffeinate", "-i", cairn_bin, "campaign", "mine"],
            [
                *[{"Weekday": d, "Hour": 7, "Minute": 15} for d in (1, 2, 3, 4, 5)],
                *[{"Weekday": d, "Hour": 17, "Minute": 15} for d in (1, 2, 3, 4, 5)],
            ],
            str(logs_dir / "campaign-mine.log"),
        ),
    ]

    if uninstall:
        for label, _, _, _ in jobs:
            plist_path = la_dir / f"{label}.plist"
            subprocess.run(["launchctl", "unload", str(plist_path)], check=False, capture_output=True)
            if plist_path.exists():
                plist_path.unlink()
            console.print(f"[yellow]已卸载 {label}[/yellow]")
        return

    if install:
        env = {
            "CAIRN_HOME": str(settings.cairn_home),
            "HOME": str(Path.home()),
            "PATH": f"{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONUNBUFFERED": "1",
        }
        for label, args, cal, log_file in jobs:
            plist_path = la_dir / f"{label}.plist"
            payload = {
                "Label": label,
                "ProgramArguments": args,
                "EnvironmentVariables": env,
                "WorkingDirectory": str(settings.cairn_home),
                "StartCalendarInterval": cal,
                "RunAtLoad": False,
                "KeepAlive": False,
                "Nice": 10,
                "ProcessType": "Background",
                "StandardOutPath": log_file,
                "StandardErrorPath": log_file,
            }
            tmp = plist_path.with_suffix(".plist.tmp")
            tmp.write_bytes(plistlib.dumps(payload))
            os.replace(tmp, plist_path)
            subprocess.run(["launchctl", "unload", str(plist_path)], check=False, capture_output=True)
            subprocess.run(["launchctl", "load", str(plist_path)], check=False, capture_output=True)
            console.print(f"[green]✓ 已安装并加载 {label}[/green] -> {plist_path}")
        return

    tbl = Table(title="Cairn 模拟盘战役 launchd 定时任务")
    tbl.add_column("Label", style="cyan")
    tbl.add_column("已安装", justify="center")
    tbl.add_column("日志路径", style="dim")
    for label, _, _, log_file in jobs:
        exists = (la_dir / f"{label}.plist").exists()
        tbl.add_row(label, "[green]YES[/green]" if exists else "[dim]NO[/dim]", log_file)
    console.print(tbl)


@campaign_app.command("news")
def campaign_news_cmd(
    symbols: Optional[str] = typer.Option(
        None, "--symbols", "-s", help="逗号分隔标的（默认自动拉取当前计划标的 + 主题观察池）"
    ),
    limit: int = typer.Option(3, "--limit", "-n", min=1, max=10, help="每个标的展示最新长桥资讯条数"),
    flash_limit: int = typer.Option(10, "--flash", min=0, max=30, help="展示金十 7x24 最新宏观快讯条数"),
) -> None:
    """聚合长桥个股实时新闻、三地市场温度与金十 7x24 快讯，用于盘前/盘中消息面催化与避雷审计。"""
    from cairn.research.alpha_campaign import AlphaCampaignConfig, build_alpha_plan
    from cairn.service.news_service import NewsService

    settings, state_db, store, auth_svc, _ = _load_runtime()
    if symbols:
        sym_list = [x.strip().upper() for x in symbols.split(",") if x.strip()]
    else:
        plan = build_alpha_plan(store, AlphaCampaignConfig())
        sym_list = list(dict.fromkeys([l.symbol for l in plan.legs]))[:12]

    async def _fetch() -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
        ns = NewsService(auth_service=auth_svc)
        temps: dict[str, Any] = {}
        for m in (Market.US, Market.HK):
            try:
                temps[m.value] = await ns.get_market_temperature(m)
            except Exception as exc:
                temps[m.value] = {"error": str(exc)}
        news_map: dict[str, list[dict[str, Any]]] = {}
        for sym in sym_list:
            try:
                news_map[sym] = await ns.get_news(sym, limit=limit)
            except Exception as exc:
                news_map[sym] = [{"title": f"获取失败: {exc}", "published_at": ""}]
        flashes: list[dict[str, Any]] = []
        if flash_limit > 0 and settings.jin10_mcp_enabled and settings.jin10_mcp_token.strip():
            try:
                jsvc = Jin10Service(settings=settings, state_db=state_db)
                res_f = await jsvc.list_flash(limit=flash_limit)
                flashes = list(res_f.get("items") or [])
            except Exception:
                pass
        return temps, news_map, flashes

    temps, news_map, flashes = asyncio.run(_fetch())
    for m, t in temps.items():
        if "temperature" in t:
            console.print(
                f"[bold cyan]{m} 市场温度[/bold cyan]: {t['temperature']}/100 "
                f"(估值={t.get('valuation')} · 情绪={t.get('sentiment')} · {t.get('description')})"
            )
    if flashes:
        ft = Table(title=f"金十 7x24 最新快讯 ({len(flashes)})")
        ft.add_column("时间", style="dim", width=19)
        ft.add_column("快讯内容")
        for f in flashes:
            ft.add_row(str(f.get("time") or "")[:19], str(f.get("content") or f.get("title") or "")[:140])
        console.print(ft)

    nt = Table(title=f"长桥标的实时消息面 ({len(news_map)} 只)")
    nt.add_column("标的", style="bold cyan", width=10)
    nt.add_column("时间 (UTC)", style="dim", width=16)
    nt.add_column("标题")
    for sym, items in news_map.items():
        if not items:
            nt.add_row(sym, "-", "[dim]暂无最新资讯[/dim]")
        for it in items[:limit]:
            nt.add_row(sym, str(it.get("published_at") or "")[:16], str(it.get("title") or "")[:120])
    console.print(nt)


@campaign_app.command("catalyst-list")
def campaign_catalyst_list_cmd() -> None:
    """查看当前生效的消息面/事件驱动叠加配置（alpha_campaign_catalysts.json）。"""
    from cairn.research.alpha_campaign import load_active_catalysts

    settings, _, _, _, _ = _load_runtime()
    path = settings.cairn_data_dir / "alpha_campaign_catalysts.json"
    items = load_active_catalysts(path)
    if not items:
        console.print("[dim]当前没有生效的消息面催化或风控否决配置。[/dim]")
        return
    tbl = Table(title=f"当前生效消息面催化叠加 ({len(items)} 项)")
    tbl.add_column("标的", style="bold cyan")
    tbl.add_column("指令", justify="center")
    tbl.add_column("权重", justify="right")
    tbl.add_column("主题", style="magenta")
    tbl.add_column("有效期至", justify="center")
    tbl.add_column("逻辑依据")
    for it in items:
        tbl.add_row(it.symbol, it.direction, f"{it.weight * 100:.1f}%", it.theme, it.expires_at or "-", it.thesis)
    console.print(tbl)


@campaign_app.command("catalyst-add")
def campaign_catalyst_add_cmd(
    symbol: str = typer.Argument(..., help="标的，如 PANW.US / CRWD.US / NET.US"),
    direction: str = typer.Option("LONG", "--dir", "-d", help="LONG | SHORT | VETO_LONG | VETO_SHORT"),
    weight: float = typer.Option(0.10, "--weight", "-w", help="占净值权重（如 0.10 表示 10%，VETO 填 0）"),
    theme: str = typer.Option(..., "--theme", "-t", help="催化主题标签，如 NSA_PQC_Cybersecurity"),
    thesis: str = typer.Option(..., "--thesis", help="催化逻辑与研报/新闻依据"),
    expires: str = typer.Option(..., "--expires", "-e", help="自动过期日期 YYYY-MM-DD（防旧叙事残留）"),
) -> None:
    """添加或更新一条带有效期的消息面催化/事件避雷叠加配置。"""
    from cairn.research.alpha_campaign import CatalystOverlayItem, upsert_catalyst

    settings, _, _, _, _ = _load_runtime()
    path = settings.cairn_data_dir / "alpha_campaign_catalysts.json"
    items = upsert_catalyst(
        path,
        CatalystOverlayItem(
            symbol=symbol,
            direction=direction,
            weight=weight,
            theme=theme,
            thesis=thesis,
            expires_at=expires,
        ),
    )
    console.print(f"[green]✓ 已保存消息面催化 {symbol.upper()} ({direction.upper()} {weight*100:.1f}% · 至 {expires})，当前共 {len(items)} 项生效[/green]")


@campaign_app.command("catalyst-remove")
def campaign_catalyst_remove_cmd(
    symbol: str = typer.Argument(..., help="要移除的标的，如 PANW.US"),
) -> None:
    """移除指定标的的消息面催化配置。"""
    from cairn.research.alpha_campaign import remove_catalyst

    settings, _, _, _, _ = _load_runtime()
    path = settings.cairn_data_dir / "alpha_campaign_catalysts.json"
    rem = remove_catalyst(path, symbol)
    console.print(f"[yellow]已移除 {symbol.upper()} 的消息面催化配置，当前剩余 {len(rem)} 项生效[/yellow]")


if __name__ == "__main__":
    app()
