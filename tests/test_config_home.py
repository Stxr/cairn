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
    wt3.mkdir()
    (wt3 / "pyproject.toml").write_text('[project]\nname = "cairn"\n', encoding="utf-8")
    res3 = runner.invoke(app, ["upgrade", "--no-restart", "--source", str(wt3)])
    assert res3.exit_code == 0, res3.output
    assert calls[-1][4] == str(wt3.resolve())

