"""Structured domain exceptions shared cleanly across CLI, Web, and Feishu Bot adapters."""

from __future__ import annotations

from typing import Any


class CairnDomainError(RuntimeError):
    """Base domain error carrying a machine-readable code and optional UI action."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "CAIRN_ERROR",
        status_code: int = 400,
        action: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.action = action
        self.details = details or {}

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "detail": self.message,
            "message": self.message,
            "action": self.action,
            "details": self.details,
        }


class AuthRequiredError(CairnDomainError):
    """Raised when Longbridge credentials are missing or OAuth authorization is required."""

    def __init__(
        self,
        message: str = "尚未完成 Longbridge 认证或授权，请先连接 Longbridge 账户。",
        *,
        reason: str = "not_configured",
        auth_url: str | None = None,
    ) -> None:
        details: dict[str, Any] = {"reason": reason}
        if auth_url:
            details["auth_url"] = auth_url
        super().__init__(
            message,
            code="AUTH_REQUIRED",
            status_code=401,
            action="connect_longbridge",
            details=details,
        )


class MonitorLockError(CairnDomainError):
    """Raised when another Cairn process already owns the account's sole quote WebSocket."""

    def __init__(
        self,
        message: str,
        *,
        pid: int | None = None,
        source: str | None = None,
    ) -> None:
        super().__init__(
            message,
            code="MONITOR_LOCKED",
            status_code=409,
            action="view_monitor",
            details={"pid": pid, "source": source},
        )
