"""Offline tests for unified AuthService, RuntimeManager, single-WS lock, and Web auth/monitor APIs."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from cairn.core.config import CairnSettings
from cairn.data.quota import StateDatabase
from cairn.data.storage import MarketDataStore
from cairn.service.auth_service import AuthService
from cairn.service.runtime_manager import RuntimeManager
from cairn.web.app import create_app


def _make_runtime(tmp_path: Path) -> tuple[CairnSettings, StateDatabase, MarketDataStore, Path]:
    env_path = tmp_path / ".env"
    env_path.write_text("CAIRN_AUTH_MODE=oauth\n", encoding="utf-8")
    settings = CairnSettings(
        _env_file=env_path,  # type: ignore[call-arg]
        CAIRN_HOME=tmp_path,
        CAIRN_DATA_DIR=tmp_path / "data",
        CAIRN_REPORTS_DIR=tmp_path / "reports",
        CAIRN_NOTIFY_CONSOLE=False,
        CAIRN_NOTIFY_MACOS=False,
        CAIRN_OAUTH_CLIENT_ID="",
    )
    settings.ensure_dirs()
    state_db = StateDatabase(settings.cairn_data_dir / "cairn_state.sqlite")
    store = MarketDataStore(settings.cairn_data_dir, state_db)
    return settings, state_db, store, env_path


def test_unconfigured_auth_returns_structured_auth_required_without_cli_hint(tmp_path: Path) -> None:
    settings, state_db, store, env_path = _make_runtime(tmp_path)
    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        env_path=env_path,
        dist_dir=tmp_path / "no_dist",
    )
    client = TestClient(app)

    # Attempting backtest on empty cache with auto_sync triggers structured 401 AUTH_REQUIRED
    resp = client.post(
        "/api/backtest/run",
        json={"symbol": "700.HK", "period": "1m", "strategy_type": "ema_cross", "auto_sync": True},
    )
    assert resp.status_code == 401
    body = resp.json()
    assert body["code"] == "AUTH_REQUIRED"
    assert body["action"] == "connect_longbridge"
    assert "uv run cairn" not in body["message"]


def test_web_oauth_auto_register_flow_and_token_hot_reload(tmp_path: Path) -> None:
    settings, state_db, store, env_path = _make_runtime(tmp_path)
    gate = asyncio.Event()
    registered_calls: list[tuple[str, str]] = []

    async def _fake_register(name: str, region: str) -> str:
        registered_calls.append((name, region))
        return "mock-client-id-123456"

    async def _fake_oauth_runner(client_id: str, on_url) -> dict[str, str]:
        assert client_id == "mock-client-id-123456"
        on_url("https://oauth.longbridge.test/authorize?client_id=mock-client-id-123456")
        await gate.wait()
        return {"ok": "yes"}

    async def _fake_doctor(_allow: bool) -> dict[str, Any]:
        return {
            "checked_at": "2026-11-28T00:00:00+00:00",
            "member_id": "999999",
            "quote_level": "LV1",
            "auth_mode": auth_svc.settings.cairn_auth_mode,
            "execution_mode": "signal_only",
            "balances": [],
            "balance_warning": None,
            "packages": [{"key": "US_LV1", "name": "美股LV1", "description": "免费"}],
            "probe_quotes": [{"symbol": "700.HK", "last_done": "400.0", "volume": 1000, "timestamp": "2026-11-28"}],
            "quota": {"used": 0, "budget": 380},
            "disk_usage_mb": 0.0,
        }

    auth_svc = AuthService(
        settings=settings,
        state_db=state_db,
        store=store,
        env_path=env_path,
        register_fn=_fake_register,
        oauth_runner_fn=_fake_oauth_runner,
        doctor_runner_fn=_fake_doctor,
    )
    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        env_path=env_path,
        dist_dir=tmp_path / "no_dist",
        auth_service=auth_svc,
    )
    client = TestClient(app)

    # 1. Start OAuth -> auto registers client_id, persists to .env, returns browser auth_url
    r_start = client.post("/api/auth/oauth/start", json={"region": "cn"})
    assert r_start.status_code == 200
    st = r_start.json()
    assert registered_calls == [("Cairn Quant", "cn")]
    assert st["oauth_flow"]["status"] == "waiting_authorization"
    assert "https://oauth.longbridge.test/authorize" in st["oauth_flow"]["auth_url"]
    assert "CAIRN_OAUTH_CLIENT_ID=mock-client-id-123456" in env_path.read_text(encoding="utf-8")
    # client_id_hint is masked in status response (auth_url naturally carries query param)
    assert st["client_id_hint"] == "mock…3456"

    # 2. Cancel OAuth cleanly
    r_cancel = client.post("/api/auth/oauth/cancel")
    assert r_cancel.status_code == 200
    assert r_cancel.json()["oauth_flow"]["status"] == "idle"

    # 3. Configure Token mode -> writes .env, hot reloads, marks ready, never leaks secret
    r_tok = client.post(
        "/api/auth/token",
        json={
            "app_key": "AK_TEST_1234567890",
            "app_secret": "SECRET_NEVER_LEAK_XYZ",
            "access_token": "TOKEN_NEVER_LEAK_ABC",
            "region": "global",
            "enable_overnight": True,
        },
    )
    assert r_tok.status_code == 200
    tok_data = r_tok.json()
    assert tok_data["auth_mode"] == "token"
    assert tok_data["ready"] is True
    assert "SECRET_NEVER_LEAK_XYZ" not in r_tok.text
    assert "TOKEN_NEVER_LEAK_ABC" not in r_tok.text

    # 4. Run Doctor via Web API
    r_doc = client.post("/api/auth/doctor")
    assert r_doc.status_code == 200
    assert r_doc.json()["member_id"] == "999999"

    # 5. Seed quota via Web API
    r_seed = client.post("/api/quota/seed", json={"symbols": ["700.HK", "AAPL.US"]})
    assert r_seed.status_code == 200
    assert r_seed.json()["added"] == 2
    assert r_seed.json()["used"] == 2


def test_runtime_manager_single_ws_lock_and_notify_test(tmp_path: Path) -> None:
    settings, state_db, store, env_path = _make_runtime(tmp_path)
    auth_svc = AuthService(settings=settings, state_db=state_db, store=store, env_path=env_path)
    rt_mgr = RuntimeManager(
        auth_service=auth_svc,
        state_db=state_db,
        store=store,
        universe_path=Path("config/universe.yaml"),
        strategies_path=Path("config/strategies.yaml"),
    )
    app = create_app(
        settings=settings,
        state_db=state_db,
        store=store,
        env_path=env_path,
        dist_dir=tmp_path / "no_dist",
        auth_service=auth_svc,
        runtime_manager=rt_mgr,
    )
    client = TestClient(app)

    # 1. Stale PID lock is auto-cleaned
    rt_mgr.lock_path.write_text(
        json.dumps({"pid": 999999, "source": "cli", "mode": "signal_only", "started_at": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    assert rt_mgr.read_external_lock() is None
    assert not rt_mgr.lock_path.exists()

    # 2. Live external PID (parent PID) blocks starting a duplicate quote WS with 409 MONITOR_LOCKED
    ext_pid = os.getppid()
    rt_mgr.lock_path.write_text(
        json.dumps({"pid": ext_pid, "source": "cli", "mode": "signal_only", "started_at": "2026-11-28T00:00:00Z"}),
        encoding="utf-8",
    )
    r_mon = client.post("/api/monitor/start", json={"start_feishu_ws": False})
    assert r_mon.status_code == 409
    assert r_mon.json()["code"] == "MONITOR_LOCKED"

    # Snapshot reflects external_monitor cleanly
    r_snap = client.get("/api/monitor/snapshot")
    assert r_snap.status_code == 200
    assert r_snap.json()["runtime"]["external_monitor"]["pid"] == ext_pid

    # 3. Notify test works from Web API & NEVER pollutes signals_log (NotificationKind.TEST)
    r_nt = client.post("/api/monitor/notify-test", json={"symbol": "600519.SH"})
    assert r_nt.status_code == 200
    assert r_nt.json()["symbol"] == "600519.SH"
    assert r_nt.json()["kind"] == "test"
    assert state_db.get_signal_summary()["total_signals"] == 0

    # 4. Channel preferences toggle & SQLite monitor strategy CRUD
    r_ch = client.get("/api/channels")
    assert r_ch.status_code == 200
    keys = {c["key"] for c in r_ch.json()["channels"]}
    assert {"feishu", "weixin", "macos"}.issubset(keys)

    r_tog = client.post("/api/channels/macos/toggle", json={"enabled": False})
    assert r_tog.status_code == 200
    macos_item = next(c for c in r_tog.json()["channels"] if c["key"] == "macos")
    assert macos_item["enabled"] is False

    r_create = client.post(
        "/api/monitor/strategies",
        json={
            "name": "custom_macro_sz",
            "type": "macro_all_weather",
            "enabled": True,
            "period": "day",
            "symbols": ["159915.SZ"],
            "params": {"min_lights": 2},
            "channels": ["feishu", "weixin"],
            "buy_only": True,
        },
    )
    assert r_create.status_code == 200
    assert any(s["name"] == "custom_macro_sz" and s["buy_only"] is True for s in r_create.json()["strategies"])

    r_del = client.delete("/api/monitor/strategies/custom_macro_sz")
    assert r_del.status_code == 200
    assert not any(s["name"] == "custom_macro_sz" for s in r_del.json()["strategies"])
