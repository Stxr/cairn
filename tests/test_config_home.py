"""Unit tests for ~/.cairn home directory resolution, initialization, and CWD independence."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from typer.testing import CliRunner

from cairn.cli.main import app
from cairn.core.config import (
    find_cwd_repo_root,
    find_repo_root,
    init_cairn_home,
    load_settings,
    load_strategies_config,
    load_universe,
    resolve_cairn_home,
)


def test_init_and_load_settings_from_arbitrary_cwd(tmp_path: Path, monkeypatch) -> None:
    custom_home = tmp_path / "my_cairn_home"
    unrelated_cwd = tmp_path / "somewhere_else"
    unrelated_cwd.mkdir()

    monkeypatch.setenv("CAIRN_HOME", str(custom_home))
    monkeypatch.chdir(unrelated_cwd)

    assert resolve_cairn_home() == custom_home.resolve()

    root, statuses = init_cairn_home()
    assert root == custom_home.resolve()
    assert statuses == {
        ".env": "created",
        "config/universe.yaml": "created",
        "config/strategies.yaml": "created",
    }

    # Re-running init must preserve existing files
    _, statuses2 = init_cairn_home()
    assert all(v == "exists" for v in statuses2.values())

    # Write custom values into CAIRN_HOME/.env with relative CAIRN_DATA_DIR
    (custom_home / ".env").write_text(
        "CAIRN_MONTHLY_QUOTA_BUDGET=512\nCAIRN_DATA_DIR=data\nCAIRN_LOGS_DIR=logs\n",
        encoding="utf-8",
    )

    s = load_settings()
    assert s.cairn_home == custom_home.resolve()
    assert s.cairn_monthly_quota_budget == 512
    # Relative data/logs/reports MUST resolve under CAIRN_HOME, NOT unrelated_cwd!
    assert s.cairn_data_dir == (custom_home / "data").resolve()
    assert s.cairn_logs_dir == (custom_home / "logs").resolve()
    assert s.cairn_reports_dir == (custom_home / "reports").resolve()
    assert not (unrelated_cwd / "data").exists()

    # YAML loaders also default to CAIRN_HOME/config/*.yaml from unrelated_cwd
    uni = load_universe()
    strat = load_strategies_config()
    assert len(uni.all_symbols()) >= 4
    assert len(strat.strategies) >= 2


def test_absolute_data_dir_override_respected(tmp_path: Path, monkeypatch) -> None:
    custom_home = tmp_path / "home"
    ext_data = tmp_path / "external_ssd_data"
    custom_home.mkdir()
    (custom_home / ".env").write_text(f"CAIRN_DATA_DIR={ext_data}\n", encoding="utf-8")
    monkeypatch.setenv("CAIRN_HOME", str(custom_home))

    s = load_settings()
    assert s.cairn_data_dir == ext_data.resolve()


def test_find_repo_root_and_upgrade_cli_worktree_priority(tmp_path: Path, monkeypatch) -> None:
    installed_repo = find_repo_root()
    assert installed_repo is not None and (installed_repo / "pyproject.toml").exists()

    monkeypatch.setenv("CAIRN_HOME", str(tmp_path / "home"))
    calls: list[list[str]] = []

    monkeypatch.setattr("cairn.cli.main.shutil.which", lambda name: "/usr/local/bin/uv" if name == "uv" else None)

    def _fake_run(cmd, check=False):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("cairn.cli.main.subprocess.run", _fake_run)
    runner = CliRunner()

    # 1) Outside any Cairn repo -> falls back to currently installed editable repo
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    assert find_cwd_repo_root() is None

    res1 = runner.invoke(app, ["upgrade", "--no-restart"])
    assert res1.exit_code == 0, res1.output
    assert calls[-1] == [
        "/usr/local/bin/uv",
        "tool",
        "install",
        "--editable",
        str(installed_repo),
        "--python",
        "3.12",
        "--reinstall",
    ]

    # 2) Inside a second git worktree (even from a nested subdir) -> prefers current worktree!
    wt2 = tmp_path / "cairn-worktree-2"
    nested = wt2 / "src" / "cairn" / "notify"
    nested.mkdir(parents=True)
    (wt2 / "pyproject.toml").write_text('[project]\nname = "cairn"\n', encoding="utf-8")
    (wt2 / "src" / "cairn" / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.chdir(nested)
    assert find_cwd_repo_root() == wt2.resolve()

    res2 = runner.invoke(app, ["upgrade", "--no-restart"])
    assert res2.exit_code == 0, res2.output
    assert "切换全局 cairn 源码" in res2.output
    assert calls[-1][4] == str(wt2.resolve())

    # 3) Explicit --source overrides both CWD worktree and installed repo
    wt3 = tmp_path / "cairn-worktree-3"
    (wt3 / "scripts").mkdir(parents=True)
    (wt3 / "pyproject.toml").write_text('[project]\nname = "cairn"\n', encoding="utf-8")
    res3 = runner.invoke(app, ["upgrade", "--no-restart", "--source", str(wt3)])
    assert res3.exit_code == 0, res3.output
    assert calls[-1][4] == str(wt3.resolve())
    scripts_link = tmp_path / "home" / "scripts"
    assert scripts_link.is_symlink()
    assert scripts_link.resolve() == (wt3 / "scripts").resolve()


def test_upgrade_restarts_daemon_with_refreshed_global_python(tmp_path: Path, monkeypatch) -> None:
    from cairn.live.daemon import DaemonState, DaemonStatus

    repo = tmp_path / "new-worktree"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "cairn"\n', encoding="utf-8")

    fake_tool_python = tmp_path / "uv-tool-bin" / "python3"
    fake_tool_python.parent.mkdir(parents=True)
    fake_tool_python.write_text("", encoding="utf-8")

    fake_cairn_bin = tmp_path / "bin" / "cairn"
    fake_cairn_bin.parent.mkdir(parents=True)
    fake_cairn_bin.write_text(f"#!{fake_tool_python}\nimport sys\n", encoding="utf-8")

    monkeypatch.setenv("CAIRN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        "cairn.cli.main.shutil.which",
        lambda name: "/usr/local/bin/uv" if name == "uv" else (str(fake_cairn_bin) if name == "cairn" else None),
    )
    monkeypatch.setattr(
        "cairn.cli.main.subprocess.run",
        lambda cmd, check=False: SimpleNamespace(returncode=0),
    )

    prev = DaemonState(
        pid=43210,
        target="all",
        mode="signal_only",
        argv=[
            "/old/worktree/.venv/bin/python",
            "-m",
            "cairn.cli.main",
            "web",
            "--host",
            "127.0.0.1",
            "--port",
            "8787",
            "--no-open",
            "--auto-monitor",
        ],
        cwd=str(tmp_path / "home"),
        log_file=str(tmp_path / "home" / "logs" / "cairn-daemon.log"),
        started_at="2026-11-28T10:00:00+08:00",
        web_url="http://127.0.0.1:8787",
    )
    started_argvs: list[list[str]] = []
    stopped_calls: list[float] = []

    class _FakeMgr:
        def status(self, *, clean_stale: bool = True) -> DaemonStatus:
            return DaemonStatus(running=True, state=prev, uptime_seconds=12.0)

        def stop(self, *, timeout: float = 10.0, force: bool = False) -> DaemonState:
            stopped_calls.append(timeout)
            return prev

        def start(self, argv: list[str], *, target: str, mode: str, web_url: str, startup_wait: float) -> DaemonState:
            started_argvs.append(list(argv))
            return DaemonState(
                pid=54321,
                target=target,
                mode=mode,
                argv=list(argv),
                cwd=prev.cwd,
                log_file=prev.log_file,
                started_at="2026-11-28T10:01:00+08:00",
                web_url=web_url,
            )

    monkeypatch.setattr("cairn.cli.main._build_daemon_manager", lambda: (None, _FakeMgr()))

    runner = CliRunner()
    res = runner.invoke(app, ["upgrade", "--source", str(repo)])
    assert res.exit_code == 0, res.output
    assert stopped_calls == [10.0]
    assert len(started_argvs) == 1
    assert started_argvs[0][0] == str(fake_tool_python)
    assert started_argvs[0][1:] == prev.argv[1:]


def test_upgrade_builds_web_dist_when_present_and_respects_no_web(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "cairn-main"
    (repo / "web" / "node_modules").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "cairn"\n', encoding="utf-8")
    (repo / "web" / "package.json").write_text('{"name": "cairn-web"}\n', encoding="utf-8")

    monkeypatch.setenv("CAIRN_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        "cairn.cli.main.shutil.which",
        lambda name: f"/usr/local/bin/{name}" if name in ("uv", "npm") else None,
    )

    calls: list[tuple[list[str], str | None]] = []

    def _fake_run(cmd: list[str], cwd: str | None = None, check: bool = False):
        calls.append((list(cmd), cwd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("cairn.cli.main.subprocess.run", _fake_run)
    runner = CliRunner()

    # Default (--web): runs `npm run build` inside web/ BEFORE `uv tool install`
    res_web = runner.invoke(app, ["upgrade", "--no-restart", "--source", str(repo)])
    assert res_web.exit_code == 0, res_web.output
    assert len(calls) == 2
    assert calls[0] == (["/usr/local/bin/npm", "run", "build"], str((repo / "web").resolve()))
    assert calls[1][0][0] == "/usr/local/bin/uv"

    # --no-web skips frontend build cleanly
    calls.clear()
    res_no_web = runner.invoke(app, ["upgrade", "--no-web", "--no-restart", "--source", str(repo)])
    assert res_no_web.exit_code == 0, res_no_web.output
    assert len(calls) == 1
    assert calls[0][0][0] == "/usr/local/bin/uv"


