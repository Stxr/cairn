"""Unit tests for ~/.cairn home directory resolution, initialization, and CWD independence."""

from __future__ import annotations

from pathlib import Path

from cairn.core.config import (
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
