"""Default headless implementations of the five core plugin Protocols.

Provides zero-dependency, neutral implementations for standalone dispatchd:
- DefaultApprovalPolicy (re-exported from dispatchd.approval)
- NullNotifySink / WebhookNotifySink (re-exported from dispatchd.notify)
- NullCredentialProvider (disabled credential stub)
- CoreExecutorRouter (workspace/git classifier & generic model-family router)
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from .approval import (
    DEFAULT_DENY_PATTERNS,
    DEFAULT_READONLY_BINS,
    DEFAULT_SAFE_GIT_SUBS,
    DefaultApprovalPolicy,
    load_approval_policy,
)
from .common import TaskError
from .notify import FeishuWebhookSink, NullNotifySink, SlackWebhookSink, WebhookNotifySink

__all__ = [
    "CoreExecutorRouter",
    "DEFAULT_DENY_PATTERNS",
    "DEFAULT_READONLY_BINS",
    "DEFAULT_SAFE_GIT_SUBS",
    "DefaultApprovalPolicy",
    "FeishuWebhookSink",
    "NullCredentialProvider",
    "NullNotifySink",
    "SlackWebhookSink",
    "WebhookNotifySink",
    "load_approval_policy",
]


class NullCredentialProvider:
    """Default disabled CredentialProvider (no vault attached)."""

    def get_meta(self, handle_or_system: str) -> dict[str, Any] | None:
        del handle_or_system
        return None

    async def use(self, handle: str, mode: str, **kwargs: Any) -> Any:
        del handle, mode, kwargs
        raise TaskError("task_unavailable", "credential provider is not configured")

    def scrub_text(self, text: str) -> str:
        return text

    async def request_input(self, task_id: str, **kwargs: Any) -> Any:
        del task_id, kwargs
        raise TaskError("task_unavailable", "credential provider is not configured")


class CoreExecutorRouter:
    """Pure workspace/git classifier and generic model-family router."""

    KIND_CODE = "code"
    KIND_PROJECT = "project"

    def __init__(
        self,
        *,
        home: str | None = None,
        project_roots: Sequence[str] = (),
        excluded_roots: Sequence[str] = (),
        project_kind: str = KIND_PROJECT,
        workdir_optional_kinds: Sequence[str] = ("", "http", "default"),
    ) -> None:
        self.home = os.path.realpath(os.path.expanduser(home or os.path.expanduser("~")))
        self.project_roots = tuple(project_roots)
        self.excluded_roots = tuple(excluded_roots)
        self.project_kind = project_kind
        self.workdir_optional_kinds = frozenset(workdir_optional_kinds)

    @staticmethod
    def norm(path: str) -> str:
        return os.path.realpath(os.path.expanduser(path))

    @classmethod
    def under(cls, path: str, root: str, *, strict: bool = False) -> bool:
        p = os.path.normcase(cls.norm(path))
        r = os.path.normcase(cls.norm(root))
        if p == r:
            return not strict
        return p.startswith(r.rstrip(os.sep) + os.sep)

    @staticmethod
    def in_git_repo(path: str, home: str | None) -> bool:
        p = os.path.normcase(path)
        h = os.path.normcase(home) if home is not None else None
        h_prefix = (h.rstrip(os.sep) + os.sep) if h is not None else None
        raw = path
        while True:
            if p in (h, os.sep, "") or (h_prefix is not None and not p.startswith(h_prefix)):
                return False
            if os.path.exists(os.path.join(raw, ".git")):
                return True
            parent = os.path.dirname(raw)
            if parent == raw:
                return False
            raw = parent
            p = os.path.normcase(raw)

    @classmethod
    def abs_workdir(cls, workdir: Any) -> str | None:
        if not isinstance(workdir, str) or not workdir.strip():
            return None
        path = cls.norm(workdir.strip())
        return path if os.path.isabs(path) else None

    def classify_workdir(
        self,
        workdir: Any,
        *,
        home: str | None = None,
        project_roots: Sequence[str] | None = None,
        excluded_roots: Sequence[str] | None = None,
    ) -> str | None:
        path = self.abs_workdir(workdir)
        if path is None:
            return None
        excl = self.excluded_roots if excluded_roots is None else excluded_roots
        for root in excl:
            if root and self.under(path, root):
                return None
        proj = self.project_roots if project_roots is None else project_roots
        for root in proj:
            if root and self.under(path, root, strict=True):
                return self.project_kind
        stop_home = self.norm(home) if home is not None else self.home
        if self.in_git_repo(path, stop_home):
            return self.KIND_CODE
        return None

    def in_code_repo(self, workdir: Any) -> bool:
        path = self.abs_workdir(workdir)
        if path is None:
            return False
        if any(root and self.under(path, root) for root in self.excluded_roots):
            return False
        return self.in_git_repo(path, self.home)

    @staticmethod
    def model_family(model: Any) -> str | None:
        if not isinstance(model, str):
            return None
        m = model.strip().lower()
        if m.startswith("claude-"):
            return "claude"
        if m.startswith(("gpt-", "o3", "o4", "codex-")):
            return "openai"
        if m.startswith("gemini-"):
            return "gemini"
        return None

    def require_workdir(self, executor: str | None, workdir: Any, *, service: Any = None) -> None:
        if isinstance(workdir, str) and workdir.strip():
            return
        reg = getattr(service, "executors", None) if service is not None else None
        ex = reg.get(executor) if (reg is not None and executor) else None
        if ex is not None and str(getattr(ex, "kind", "") or "") not in self.workdir_optional_kinds:
            raise TaskError("task_bad_request", f"executor {executor} requires an explicit workdir")
