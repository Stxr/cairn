"""Feishu Bot Slash Command (`/`) registry and OpenAPI v7 idempotent syncer.

Single source of truth for Cairn's Feishu slash commands (aligned with `cairn` CLI):
- Drives Feishu OpenAPI `/open-apis/application/v7/app_slash_commands` registration so typing `/`
  in Feishu desktop/mobile chat shows native command autocomplete with Chinese/English hints.
- Drives `build_help_card()` so `/help` never drifts from registered `/` commands.

Required Feishu tenant scopes:
- `application:app_slash_command:read`
- `application:app_slash_command:write`
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import lark_oapi as lark

SLASH_COMMANDS_ENDPOINT = "/open-apis/application/v7/app_slash_commands"
DEFAULT_ICON_KEY = "skill_outlined"


@dataclass(frozen=True)
class SlashCommandSpec:
    """Declarative specification for one Feishu `/` slash command."""

    command: str
    description_zh: str
    description_en: str
    example: str
    cli_equivalent: str = ""
    icon_key: str = DEFAULT_ICON_KEY

    def __post_init__(self) -> None:
        clean = self.command.strip().lstrip("/").lower()
        object.__setattr__(self, "command", clean)

    def to_create_body(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "description": {
                "default_value": self.description_zh,
                "i18n": {
                    "zh_cn": self.description_zh,
                    "en_us": self.description_en,
                },
            },
            "icon": {
                "icon_key": self.icon_key or DEFAULT_ICON_KEY,
            },
        }

    def to_update_body(self) -> dict[str, Any]:
        return {
            "description": {
                "default_value": self.description_zh,
                "i18n": {
                    "zh_cn": self.description_zh,
                    "en_us": self.description_en,
                },
            },
            "icon": {
                "icon_key": self.icon_key or DEFAULT_ICON_KEY,
            },
        }


# Authoritative Cairn Feishu Slash Command catalog — aligned with `cairn` CLI + bot essentials.
CAIRN_SLASH_COMMANDS: tuple[SlashCommandSpec, ...] = (
    SlashCommandSpec(
        command="ping",
        description_zh="连通检测，返回 open_id 与 chat_id",
        description_en="Check bot connectivity and echo open_id / chat_id",
        example="`/ping`",
        cli_equivalent="cairn bot",
    ),
    SlashCommandSpec(
        command="help",
        description_zh="查看全部可用斜杠指令、说明与示例",
        description_en="Show all Cairn slash commands and examples",
        example="`/help`",
        cli_equivalent="cairn --help",
    ),
    SlashCommandSpec(
        command="status",
        description_zh="查看运行模式、配额、缓存与实时监控状态",
        description_en="View monitor mode, quota, cache and signal push status",
        example="`/status`",
        cli_equivalent="cairn daemon status",
    ),
    SlashCommandSpec(
        command="doctor",
        description_zh="全链路体检：账户档位、行情权限与三地探针",
        description_en="Run full account, quote package and HK/US/CN diagnostics",
        example="`/doctor`",
        cli_equivalent="cairn doctor",
    ),
    SlashCommandSpec(
        command="quote",
        description_zh="查询港/美/A 三地实时行情卡片（支持刷新）",
        description_en="Fetch real-time HK/US/CN quote snapshot card",
        example="`/quote AAPL.US`",
        cli_equivalent="",
    ),
    SlashCommandSpec(
        command="cache",
        description_zh="查看本地 Parquet 分钟线缓存清单与体积",
        description_en="Inspect local Parquet minute-bar cache coverage",
        example="`/cache`",
        cli_equivalent="cairn cache",
    ),
    SlashCommandSpec(
        command="quota",
        description_zh="查看当月免费标的配额账本，支持补登标的",
        description_en="View monthly free symbol quota ledger or seed symbols",
        example="`/quota` 或 `/quota seed 700.HK`",
        cli_equivalent="cairn quota",
    ),
    SlashCommandSpec(
        command="sync",
        description_zh="缓存优先增量同步历史 K 线（HTTP，不占 WS）",
        description_en="Cache-first incremental historical K-line sync via HTTP",
        example="`/sync 700.HK 1m 15`",
        cli_equivalent="cairn sync",
    ),
    SlashCommandSpec(
        command="backtest",
        description_zh="基于本地缓存运行三地零未来函数回测",
        description_en="Run local-cache backtest with HK/US/CN market rules",
        example="`/backtest 700.HK ema_cross 1m 15`",
        cli_equivalent="cairn backtest",
    ),
    SlashCommandSpec(
        command="watchlist",
        description_zh="查看或增删三地观察池（与 CLI/Web 同步）",
        description_en="View, add or remove HK/US/CN watchlist symbols",
        example="`/watchlist add NVDA.US` / `/watchlist rm 700.HK`",
        cli_equivalent="cairn watchlist",
    ),
    SlashCommandSpec(
        command="catalog",
        description_zh="检索本地三地证券目录或同步全市场代码库",
        description_en="Search or sync local HK/US/CN security catalog",
        example="`/catalog 腾讯` 或 `/catalog sync`",
        cli_equivalent="cairn catalog",
    ),
    SlashCommandSpec(
        command="ai",
        description_zh="查看或一键切换 AI 模型与推理思考档位",
        description_en="Inspect or switch AI model and thinking level",
        example="`/ai` 或 `/ai gemini-4-neon medium`",
        cli_equivalent="cairn ai",
    ),
    SlashCommandSpec(
        command="backup",
        description_zh="Google Drive 云端增量备份与定时同步控制",
        description_en="Control Google Drive incremental backup and schedule",
        example="`/backup` / `/backup run` / `/backup schedule on 6`",
        cli_equivalent="cairn backup",
    ),
    SlashCommandSpec(
        command="notify-test",
        description_zh="发送测试信号卡片，联调终端/macOS/飞书通道",
        description_en="Send a test signal across console, macOS and Feishu",
        example="`/notify-test 600519.SH`",
        cli_equivalent="cairn notify-test",
    ),
    SlashCommandSpec(
        command="pause",
        description_zh="暂停实时信号推送（本地缓存照常写入）",
        description_en="Pause live trading signal notifications",
        example="`/pause`",
        cli_equivalent="",
    ),
    SlashCommandSpec(
        command="resume",
        description_zh="恢复实时信号推送",
        description_en="Resume live trading signal notifications",
        example="`/resume`",
        cli_equivalent="",
    ),
)


@dataclass(frozen=True)
class RemoteSlashCommand:
    """Normalized slash command item returned by Feishu OpenAPI v7."""

    command_id: str
    command: str
    default_value: str = ""
    i18n: dict[str, str] = field(default_factory=dict)
    icon_key: str = DEFAULT_ICON_KEY

    @classmethod
    def from_api_dict(cls, raw: dict[str, Any]) -> RemoteSlashCommand:
        desc = raw.get("description") or {}
        if isinstance(desc, str):
            default_val = desc
            i18n_map: dict[str, str] = {}
        else:
            default_val = str(desc.get("default_value") or "")
            raw_i18n = desc.get("i18n") or {}
            i18n_map = (
                {str(k): str(v) for k, v in raw_i18n.items() if v is not None}
                if isinstance(raw_i18n, dict)
                else {}
            )
        icon = raw.get("icon") or {}
        if isinstance(icon, dict):
            icon_key = str(icon.get("icon_key") or raw.get("icon_key") or DEFAULT_ICON_KEY)
        else:
            icon_key = str(raw.get("icon_key") or DEFAULT_ICON_KEY)

        return cls(
            command_id=str(raw.get("command_id") or ""),
            command=str(raw.get("command") or "").strip().lstrip("/").lower(),
            default_value=default_val,
            i18n=i18n_map,
            icon_key=icon_key or DEFAULT_ICON_KEY,
        )

    def matches_spec(self, spec: SlashCommandSpec) -> bool:
        return (
            self.command == spec.command
            and self.default_value == spec.description_zh
            and self.i18n.get("zh_cn", "") == spec.description_zh
            and self.i18n.get("en_us", "") == spec.description_en
            and (self.icon_key or DEFAULT_ICON_KEY) == (spec.icon_key or DEFAULT_ICON_KEY)
        )


@dataclass
class SlashCommandSyncReport:
    """Result summary of reconciling local specs against Feishu OpenAPI."""

    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    dry_run: bool = False
    remote_total: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "dry_run": self.dry_run,
            "created": list(self.created),
            "updated": list(self.updated),
            "unchanged": list(self.unchanged),
            "deleted": list(self.deleted),
            "errors": dict(self.errors),
            "remote_total": self.remote_total,
        }


class SlashCommandApiError(RuntimeError):
    """Raised when Feishu `/open-apis/application/v7/app_slash_commands` returns an error."""

    def __init__(self, code: int, msg: str, *, operation: str = "") -> None:
        self.code = code
        self.api_msg = msg
        self.operation = operation
        hint = ""
        if code in (99991640, 99991672):
            hint = (
                "（请在飞书开放平台「权限管理」开通 "
                "`application:app_slash_command:read` 与 `application:app_slash_command:write` "
                "并发布应用版本）"
            )
        prefix = f"[{operation}] " if operation else ""
        super().__init__(f"{prefix}Feishu Slash Command API error code={code}: {msg}{hint}")


def _parse_response_payload(resp: Any) -> dict[str, Any]:
    raw = getattr(resp, "raw", None)
    content = getattr(raw, "content", None) if raw is not None else None
    if isinstance(content, (bytes, bytearray)) and content:
        try:
            parsed = json.loads(content.decode("utf-8"))
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    elif isinstance(content, str) and content.strip():
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    data = getattr(resp, "data", None)
    return {"code": getattr(resp, "code", 0), "msg": getattr(resp, "msg", ""), "data": data or {}}


class LarkSlashCommandManager:
    """Manages Feishu Bot Slash Commands via `/open-apis/application/v7/app_slash_commands`."""

    def __init__(
        self,
        *,
        app_id: str = "",
        app_secret: str = "",
        domain: str = "feishu",
        client: Any | None = None,
    ) -> None:
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        domain_url = lark.LARK_DOMAIN if domain.strip().lower() == "lark" else lark.FEISHU_DOMAIN
        self._client = client or (
            lark.Client.builder()
            .app_id(self.app_id)
            .app_secret(self.app_secret)
            .domain(domain_url)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    async def _call(
        self,
        method: lark.HttpMethod,
        uri: str,
        *,
        body: dict[str, Any] | None = None,
        operation: str = "",
    ) -> dict[str, Any]:
        builder = (
            lark.BaseRequest.builder()
            .http_method(method)
            .uri(uri)
            .token_types({lark.AccessTokenType.TENANT})
        )
        if body is not None:
            builder = builder.body(body)
        req = builder.build()

        if hasattr(self._client, "arequest"):
            resp = await self._client.arequest(req)
        else:
            resp = self._client.request(req)

        payload = _parse_response_payload(resp)
        code = int(payload.get("code", getattr(resp, "code", 0)) or 0)
        msg = str(payload.get("msg", getattr(resp, "msg", "")) or "")
        ok = bool(resp.success()) if hasattr(resp, "success") else (code == 0)
        if not ok or code != 0:
            raise SlashCommandApiError(code=code, msg=msg, operation=operation)
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    async def list_commands(self) -> list[RemoteSlashCommand]:
        data = await self._call(
            lark.HttpMethod.GET,
            SLASH_COMMANDS_ENDPOINT,
            operation="list",
        )
        raw_items = data.get("items") or data.get("app_slash_commands") or []
        return [
            RemoteSlashCommand.from_api_dict(item)
            for item in raw_items
            if isinstance(item, dict)
        ]

    async def create_command(self, spec: SlashCommandSpec) -> RemoteSlashCommand:
        data = await self._call(
            lark.HttpMethod.POST,
            SLASH_COMMANDS_ENDPOINT,
            body=spec.to_create_body(),
            operation=f"create /{spec.command}",
        )
        raw = data.get("app_slash_command") or data.get("command") or data
        if isinstance(raw, dict) and raw.get("command"):
            return RemoteSlashCommand.from_api_dict(raw)
        return RemoteSlashCommand(
            command_id=str(data.get("command_id") or ""),
            command=spec.command,
            default_value=spec.description_zh,
            i18n={"zh_cn": spec.description_zh, "en_us": spec.description_en},
            icon_key=spec.icon_key,
        )

    async def update_command(self, command_id: str, spec: SlashCommandSpec) -> RemoteSlashCommand:
        data = await self._call(
            lark.HttpMethod.PATCH,
            f"{SLASH_COMMANDS_ENDPOINT}/{command_id}",
            body=spec.to_update_body(),
            operation=f"update /{spec.command}",
        )
        raw = data.get("app_slash_command") or data
        if isinstance(raw, dict) and raw.get("command"):
            return RemoteSlashCommand.from_api_dict(raw)
        return RemoteSlashCommand(
            command_id=command_id,
            command=spec.command,
            default_value=spec.description_zh,
            i18n={"zh_cn": spec.description_zh, "en_us": spec.description_en},
            icon_key=spec.icon_key,
        )

    async def delete_command(self, command_id: str, *, command_name: str = "") -> None:
        op = f"delete /{command_name}" if command_name else f"delete {command_id}"
        await self._call(
            lark.HttpMethod.DELETE,
            f"{SLASH_COMMANDS_ENDPOINT}/{command_id}",
            operation=op,
        )

    async def sync_commands(
        self,
        specs: Sequence[SlashCommandSpec] = CAIRN_SLASH_COMMANDS,
        *,
        prune: bool = False,
        dry_run: bool = False,
    ) -> SlashCommandSyncReport:
        """Idempotently reconcile Feishu slash commands with `specs`.

        - Missing commands are created (`POST`).
        - Commands whose description/i18n/icon differ are updated in-place (`PATCH`).
        - Identical commands are left untouched (zero redundant writes).
        - Extra remote commands are removed (`DELETE`) only when `prune=True`.
        """
        remote_list = await self.list_commands()
        remote_by_name = {item.command: item for item in remote_list if item.command}
        desired_names = {s.command for s in specs}

        report = SlashCommandSyncReport(dry_run=dry_run, remote_total=len(remote_list))

        for spec in specs:
            existing = remote_by_name.get(spec.command)
            if existing is None:
                if dry_run:
                    report.created.append(spec.command)
                    continue
                try:
                    await self.create_command(spec)
                    report.created.append(spec.command)
                except Exception as exc:
                    report.errors[spec.command] = str(exc)
            elif existing.matches_spec(spec):
                report.unchanged.append(spec.command)
            else:
                if dry_run:
                    report.updated.append(spec.command)
                    continue
                try:
                    await self.update_command(existing.command_id, spec)
                    report.updated.append(spec.command)
                except Exception as exc:
                    report.errors[spec.command] = str(exc)

        if prune:
            for remote in remote_list:
                if remote.command not in desired_names and remote.command_id:
                    if dry_run:
                        report.deleted.append(remote.command)
                        continue
                    try:
                        await self.delete_command(remote.command_id, command_name=remote.command)
                        report.deleted.append(remote.command)
                    except Exception as exc:
                        report.errors[remote.command] = str(exc)

        if not dry_run:
            report.remote_total = (
                len(remote_list) + len(report.created) - len(report.deleted)
            )
        return report


__all__ = [
    "CAIRN_SLASH_COMMANDS",
    "DEFAULT_ICON_KEY",
    "LarkSlashCommandManager",
    "RemoteSlashCommand",
    "SLASH_COMMANDS_ENDPOINT",
    "SlashCommandApiError",
    "SlashCommandSpec",
    "SlashCommandSyncReport",
]
