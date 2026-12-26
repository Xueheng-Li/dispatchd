"""Shared exception types, constants, and report-grant context helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

DEFAULT_OWNER = "default"
EXTERNAL_ROUTES: tuple[str, ...] = ("webhook", "slack", "feishu")


class TaskError(Exception):
    """Structured scheduler error mapped to HTTP and MCP error responses.

    Standard codes: ``task_not_found``, ``task_ambiguous``, ``task_bad_request``,
    ``task_conflict``, ``task_unavailable``, ``task_forbidden``.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        candidates: list[dict[str, Any]] | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.candidates = candidates or []
        if reason is not None:
            self.reason = reason


report_grant: ContextVar[Callable[[], Awaitable[bool]] | None] = ContextVar(
    "dispatchd_report_grant", default=None
)


async def check_report_grant() -> None:
    """Ensure the active report-grant callback (if any) is still authorized."""
    guard = report_grant.get()
    if guard is not None and not await guard():
        raise TaskError("task_conflict", "session disconnected or report grant expired")
