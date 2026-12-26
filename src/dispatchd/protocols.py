"""Five runtime-checkable plugin Protocols and headless configuration types.

All interfaces are pure Python Protocols with zero dependency on any host
application. Downstream hosts supply custom implementations while standalone
dispatchd ships lightweight defaults.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from .limits import MAX_SCHEDULED_DEFAULT, QUESTION_TIMEOUT_DEFAULT, default_core_data_dir
from .models import Task

ApprovalAction = Literal["allow", "deny", "ask"]


@dataclass(frozen=True)
class ApprovalDecision:
    """Structured outcome returned by an ApprovalPolicy implementation."""

    action: ApprovalAction
    reason: str
    tier: str = ""
    must_escalate: bool = False
    require_review: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class CoreSettings:
    """Headless kernel configuration free of personal paths or host defaults."""

    data_dir: Path | None = None
    work_roots: tuple[Path, ...] = ()
    max_active: int = 3
    max_scheduled: int = MAX_SCHEDULED_DEFAULT
    poll_interval: float = 3.0
    server_key: str = ""
    port: int = 8420
    default_executor: str = "default"
    owner_label: str = "owner"
    question_timeout_minutes: int = QUESTION_TIMEOUT_DEFAULT
    user: str | None = None
    role: str = "admin"
    tasks_enabled: bool = True
    models: list[dict[str, str]] = field(default_factory=list)
    project_roots: tuple[str, ...] = ()
    excluded_roots: tuple[str, ...] = ()

    def resolved_data_dir(self) -> Path:
        if self.data_dir is not None:
            return Path(self.data_dir).expanduser()
        return default_core_data_dir()


@runtime_checkable
class ExecutorAdapter(Protocol):
    """Unified bidirectional session interface for background agent runners.

    Covers standard ACP, Claude Code SDK, Codex app-server, and HTTP agents.
    """

    async def connect(self) -> Any:
        """Start or resume the underlying executor session."""

    async def send(self, text: str) -> Any:
        """Send an initial or follow-up prompt turn to the executor."""

    async def steer(self, text: str) -> Any:
        """Deliver a mid-run steering message to an active executor session."""

    async def interrupt(self) -> Any:
        """Request cooperative interruption of the current executor turn."""

    def raw_events(self) -> AsyncIterator[Any]:
        """Yield raw protocol events emitted by the executor session."""

    async def set_model(self, model: str | None) -> Any:
        """Switch the active model inside a running session when supported."""

    async def set_permission_mode(self, mode: str) -> Any:
        """Update the active permission mode inside a running session."""

    async def close(self, *, interrupt: bool = False) -> Any:
        """Release session resources and terminate any child process."""


@dataclass
class ExecutorLaunchSpec:
    """Typed launch parameters passed to ExecutorAdapterFactory implementations."""

    cwd: str | None = None
    session_id: str | None = None
    model: str | None = None
    permission_mode: str = "default"
    can_use_tool: Any = None
    pre_tool_use: Any = None
    mcp_config: Any = None
    cli_auth_file: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ExecutorAdapterFactory(Protocol):
    """Factory that instantiates an ExecutorAdapter for a scheduled Task."""

    def __call__(self, task: Task, **kwargs: Any) -> ExecutorAdapter:
        """Create a configured ExecutorAdapter instance for *task*."""


@runtime_checkable
class ApprovalPolicy(Protocol):
    """Deterministic or policy-backed command/write approval decision plugin."""

    def decide_command(
        self,
        task: Any,
        command: str,
        *,
        mode: str = "default",
        workdir: str | None = None,
        cwd: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ApprovalDecision:
        """Evaluate whether a shell/tool command is allowed, denied, or escalated."""

    def decide_write(
        self,
        task: Any,
        path: str,
        *,
        mode: str = "default",
        workdir: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ApprovalDecision:
        """Evaluate whether writing to *path* is allowed, denied, or escalated."""

    def on_pending(self, task: Any, request: Mapping[str, Any]) -> Any:
        """Hook invoked when an approval request enters pending human review."""


@runtime_checkable
class NotifySink(Protocol):
    """Event emission and external notification sink plugin."""

    def emit_event(self, event: str, payload: Mapping[str, Any]) -> None:
        """Publish a real-time event to subscribers (SSE, bus, telemetry)."""

    def notify_terminal(
        self,
        task: Any,
        status: str,
        *,
        summary: str = "",
        error: str | None = None,
    ) -> Any:
        """Deliver a terminal task notification (completed/failed/interrupted)."""

    def notify_gate(self, task: Any, gate: Mapping[str, Any]) -> Any:
        """Deliver a pending approval gate notification."""

    def notify_question(self, task: Any, question: Mapping[str, Any]) -> Any:
        """Deliver a pending user question notification."""


@runtime_checkable
class CredentialProvider(Protocol):
    """Blind credential lookup, execution, input request, and output scrubbing."""

    def get_meta(self, handle_or_system: str) -> dict[str, Any] | None:
        """Return non-secret metadata for a credential handle or system name."""

    async def use(self, handle: str, mode: str, **kwargs: Any) -> Any:
        """Execute a blind credential operation without exposing secret values."""

    def scrub_text(self, text: str) -> str:
        """Redact any known secret byte sequences from *text*."""

    async def request_input(self, task_id: str, **kwargs: Any) -> Any:
        """Request credential input or QR login from an authorized owner."""


@runtime_checkable
class StateStore(Protocol):
    """Atomic persistence contract for tasks, metadata, audit trail, and prefs."""

    root: Path
    mode: str

    @property
    def transactional(self) -> bool:
        """Return True when transaction() provides atomic multi-record commits."""

    def transaction(self) -> AbstractContextManager[None]:
        """Enter an atomic transaction scope (supporting nested savepoints)."""

    def close(self) -> None:
        """Close underlying file/database handles."""

    def next_seq(self) -> int:
        """Allocate and persist the next monotonically increasing task sequence."""

    def task_dir(self, task_id: str) -> Path:
        """Return the per-task artifact/report directory path."""

    def save(self, task: Task) -> None:
        """Upsert *task* state."""

    def insert_new(self, task: Task) -> None:
        """Insert a brand-new task record, failing on duplicate task_id."""

    def load_all(self) -> list[Task]:
        """Load all persisted task records."""

    def write_report(self, task_id: str, markdown: str) -> Path:
        """Persist the task report markdown atomically and return its path."""

    def load_meta(self) -> dict[str, Any]:
        """Load store-level key/value metadata."""

    def save_meta(self, meta: dict[str, Any]) -> None:
        """Persist store-level key/value metadata."""

    def append_audit(self, record: dict[str, Any]) -> None:
        """Append an approval/policy audit entry."""

    def load_audit(
        self,
        since: float | None = None,
        until: float | None = None,
        task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query persisted approval/policy audit entries."""

    def load_prefs(self) -> dict[str, Any]:
        """Load runtime scheduler preferences."""

    def save_prefs(self, prefs: dict[str, Any]) -> None:
        """Persist runtime scheduler preferences."""


@runtime_checkable
class PrefsCodec(Protocol):
    """Optional host codec for extending StateStore preference serialization."""

    def load(self, raw: Mapping[str, Any], prefs: dict[str, Any]) -> None:
        """Merge host-specific preference fields from *raw* into *prefs*."""

    def save(self, prefs: Mapping[str, Any], out: dict[str, Any]) -> None:
        """Copy host-specific preference fields from *prefs* into *out*."""


@runtime_checkable
class ExecutorRouter(Protocol):
    """Workspace classification and executor/model routing hook."""

    def classify_workdir(self, workdir: Any) -> str | None:
        """Return workspace kind (e.g. 'code', 'project') or None."""

    def require_workdir(self, executor: str | None, workdir: Any, *, service: Any = None) -> None:
        """Validate that a required workdir is present for *executor*."""


class SessionExecutorAdapter:
    """Adapter wrapping legacy runner sessions into the ExecutorAdapter Protocol."""

    def __init__(self, session: Any, *, kind: str = "") -> None:
        object.__setattr__(self, "_session", session)
        object.__setattr__(self, "kind", kind or str(getattr(session, "kind", "") or ""))

    @property
    def inner(self) -> Any:
        return self._session

    @property
    def pid(self) -> int | None:
        return getattr(self._session, "pid", None)

    @property
    def alive(self) -> bool:
        return bool(getattr(self._session, "alive", False))

    async def connect(self) -> Any:
        return await self._session.connect()

    async def send(self, text: str) -> Any:
        return await self._session.send(text)

    async def steer(self, text: str) -> Any:
        fn = getattr(self._session, "steer", None)
        if callable(fn):
            return await fn(text)
        return await self._session.send(text)

    async def interrupt(self) -> Any:
        return await self._session.interrupt()

    def raw_events(self) -> AsyncIterator[Any]:
        fn = getattr(self._session, "raw_events", None)
        if callable(fn):
            return fn()
        return self._session.raw_messages()

    async def set_model(self, model: str | None) -> Any:
        return await self._session.set_model(model)

    async def set_permission_mode(self, mode: str) -> Any:
        return await self._session.set_permission_mode(mode)

    async def close(self, *, interrupt: bool = False) -> Any:
        return await self._session.close(interrupt=interrupt)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("_session", "kind"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._session, name, value)
