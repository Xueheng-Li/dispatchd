"""Graceful hot-restart coordinator, exit-75 marker handoff, and watchdogs.

Supports planned zero-loss hot restarts (default ``wait_idle=False``) using an
atomic one-shot marker file claimed on startup, plus explicit drain restarts
(``wait_idle=True``) for database schema migrations. Process supervisors such
as systemd (``Restart=on-failure``) or launchd (``KeepAlive.SuccessfulExit=false``)
relaunch the daemon automatically on exit code 75.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .limits import default_core_data_dir
from .models import ACTIVE

logger = logging.getLogger("dispatchd.selfrestart")

EXIT_CODE = 75
GRACEFUL_SECONDS = 3.0
HOT_GRACE_SECONDS = 3.0
DRAIN_ASK_AFTER_SECONDS = 900.0
REQUEST_MAX_BYTES = 4096
HARD_EXIT_SECONDS = 20.0
MARKER_NAME = "dispatchd-restart-pending"
MARKER_MAX_AGE = 120.0
LIVENESS_INTERVAL = 20.0
LIVENESS_TIMEOUT = 5.0
LIVENESS_FAILURES = 3

_DRAIN_PREFIXES = (
    "drain:",
    "drain ",
    "wait_idle:",
    "wait_idle=",
    "db_migration:",
    "db_migration=",
    "mode=drain",
    "mode=wait_idle",
)
_DRAIN_EXACT = frozenset({"drain", "wait_idle", "db_migration"})
_DRAIN_FALSE_PREFIXES = ("wait_idle=0", "wait_idle=false", "db_migration=0", "db_migration=false")


def default_request_file(data_dir: Path | str | None = None) -> Path:
    base = Path(data_dir).expanduser() if data_dir is not None else default_core_data_dir().parent
    return base / "dispatchd-restart-request"


def _soft_log(level: int, msg: str, *args: Any, wait: float = 0.0) -> None:
    def emit() -> None:
        with contextlib.suppress(Exception):
            logger.log(level, msg, *args)
            for h in logging.getLogger().handlers:
                h.flush()

    t = threading.Thread(target=emit, name="dispatchd-watchdog-log", daemon=True)
    t.start()
    if wait > 0:
        t.join(wait)


class ShutdownWatchdog:
    """Hard wall-clock deadline thread ensuring shutdown never hangs indefinitely."""

    def __init__(
        self,
        deadline: float = HARD_EXIT_SECONDS,
        *,
        code: Callable[[], int] = lambda: 1,
        exit_fn: Callable[[int], Any] | None = None,
    ) -> None:
        self.deadline = deadline
        self.code = code
        self.exit_fn = exit_fn or os._exit
        self.armed_at: float | None = None
        self.fired = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def arm(self, why: str = "") -> None:
        with self._lock:
            if self._thread is not None:
                return
            self.armed_at = time.monotonic()
            self._thread = threading.Thread(
                target=self._run,
                args=(why,),
                name="dispatchd-shutdown-watchdog",
                daemon=True,
            )
            self._thread.start()
        _soft_log(logging.INFO, "shutdown armed (%s): hard exit in %.0fs", why or "shutdown", self.deadline)

    def _run(self, why: str) -> None:
        time.sleep(self.deadline)
        rc = self.code()
        alive = sorted(t.name for t in threading.enumerate() if t is not threading.current_thread())
        _soft_log(
            logging.ERROR,
            "shutdown exceeded %.0fs (%s), forcing exit %d; threads: %s",
            self.deadline,
            why or "shutdown",
            rc,
            ", ".join(alive) or "none",
            wait=2.0,
        )
        self.fired.set()
        self.exit_fn(rc)


def probe_health(port: int, timeout: float = LIVENESS_TIMEOUT, host: str = "127.0.0.1") -> bool:
    """Blocking loopback GET /health probe safe to execute from a watchdog thread."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(
                f"GET /health HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            buf = b""
            while b"\r\n" not in buf and len(buf) < 256:
                chunk = sock.recv(256)
                if not chunk:
                    break
                buf += chunk
            return b" 200 " in buf.split(b"\r\n", 1)[0] + b" "
    except OSError:
        return False


class LivenessWatchdog:
    """Background thread exiting with code 1 after consecutive /health failures."""

    def __init__(
        self,
        port: int,
        *,
        ready: Callable[[], bool] = lambda: True,
        interval: float = LIVENESS_INTERVAL,
        failures: int = LIVENESS_FAILURES,
        timeout: float = LIVENESS_TIMEOUT,
        probe: Callable[[int, float], bool] | None = None,
        exit_fn: Callable[[int], Any] | None = None,
    ) -> None:
        self.port = port
        self.ready = ready
        self.interval = interval
        self.failures = failures
        self.timeout = timeout
        self.probe = probe or probe_health
        self.exit_fn = exit_fn or os._exit
        self.misses = 0
        self.checks = 0
        self.fired = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="dispatchd-liveness-watchdog", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            if not self.ready():
                continue
            ok = self.probe(self.port, self.timeout)
            if self._stop.is_set():
                return
            self.checks += 1
            if ok:
                if self.misses:
                    _soft_log(logging.WARNING, "liveness recovered after %d misses", self.misses)
                self.misses = 0
                continue
            self.misses += 1
            _soft_log(logging.WARNING, "liveness miss %d/%d on port %d", self.misses, self.failures, self.port)
            if self.misses >= self.failures:
                _soft_log(logging.ERROR, "liveness failed %d consecutive times; exiting 1", self.misses, wait=2.0)
                self.fired.set()
                self.exit_fn(1)
                return


def write_restart_request(path: Path, reason: str = "", *, wait_idle: bool = False) -> None:
    """Atomically write a 0600 restart request file (rejecting symlinks)."""
    if path.is_symlink():
        raise OSError(f"refusing to write symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            clean_reason = str(reason or "").strip()[:300]
            if wait_idle:
                payload = {
                    "wait_idle": True,
                    "mode": "drain",
                    "reason": clean_reason or "drain restart requested",
                }
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
            else:
                fh.write((clean_reason or "hot restart requested") + "\n")
            fh.flush()
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def parse_request_file(path: Path) -> tuple[str, bool]:
    """Parse restart request file into ``(reason, wait_idle)``."""
    default_reason = f"request file {path.name}"
    try:
        with path.open("rb") as fh:
            raw = fh.read(REQUEST_MAX_BYTES).decode("utf-8", errors="replace").strip()
    except OSError:
        return default_reason, False
    if not raw:
        return default_reason, False
    if raw.startswith("{"):
        with contextlib.suppress(ValueError, TypeError):
            obj = json.loads(raw)
            if isinstance(obj, dict):
                mode_val = str(obj.get("mode") or "").strip().lower()
                wait_idle = bool(
                    obj.get("wait_idle")
                    or obj.get("db_migration")
                    or mode_val in ("drain", "wait_idle", "idle")
                )
                reason = str(obj.get("reason") or "").strip() or default_reason
                return reason[:300], wait_idle
    first = raw.splitlines()[0].strip()
    low = first.lower()
    if low.startswith(_DRAIN_FALSE_PREFIXES):
        return (first[:300] or default_reason), False
    if low in _DRAIN_EXACT or low.startswith(_DRAIN_PREFIXES):
        return (first[:300] or default_reason), True
    return (first[:300] or default_reason), False


class SelfRestart:
    """Graceful hot-restart and drain coordinator for one or more CoreTaskService instances."""

    def __init__(
        self,
        services: dict[str, Any],
        *,
        path: Path | None = None,
        interval: float = 5.0,
        grace: float = 10.0,
        hot_grace: float | None = None,
        ask_after: float = DRAIN_ASK_AFTER_SECONDS,
        kill: Callable[[], None] | None = None,
        port: int | None = None,
        health_timeout: float = 30.0,
    ) -> None:
        self.services = services
        self.path = path or default_request_file()
        self.marker = self.path.with_name(MARKER_NAME)
        self.interval = interval
        self.grace = grace
        self.hot_grace = (
            (0.0 if grace == 0 else HOT_GRACE_SECONDS)
            if hot_grace is None
            else max(0.0, float(hot_grace))
        )
        self.ask_after = ask_after
        self.kill = kill or (lambda: os.kill(os.getpid(), signal.SIGTERM))
        self.port = port
        self.health_timeout = health_timeout
        self.on_unhealthy: Callable[[], None] | None = None
        self.reason: str | None = None
        self.wait_idle: bool = False
        self.requested_at: float | None = None
        self.idle_since: float | None = None
        self.asked_at: float | None = None
        self.asks = 0
        self.forced: str | None = None
        self.exiting = False
        self.verified: dict[str, Any] | None = None
        self._startup_marker: dict[str, Any] | None = None
        self._task: asyncio.Task[Any] | None = None
        self._verify_task: asyncio.Task[Any] | None = None

    def request(self, reason: str, *, now: float | None = None, wait_idle: bool = False) -> None:
        now = time.time() if now is None else now
        reason = str(reason or "").strip() or "restart requested"
        want_drain = bool(wait_idle)
        if self.reason is None:
            self.reason = reason
            self.wait_idle = want_drain
            self.requested_at = now
            self.asked_at = None
            self.asks = 0
        elif want_drain and not self.wait_idle and not self.exiting:
            self.wait_idle = True
            self.reason = reason
        for s in self.services.values():
            s.hold_schedule = True
            with contextlib.suppress(Exception):
                s.bus.mark_dirty()

    def release(self, why: str = "cancelled") -> None:
        logger.info("releasing restart request (%s): %s", self.reason, why)
        self.reason = None
        self.wait_idle = False
        self.requested_at = None
        self.idle_since = None
        self.asked_at = None
        self.asks = 0
        self.forced = None
        for s in self.services.values():
            s.hold_schedule = False
            with contextlib.suppress(Exception):
                s._schedule()
            with contextlib.suppress(Exception):
                s.bus.mark_dirty()

    def force(self, why: str = "forced hot restart") -> dict[str, Any]:
        if self.reason is None:
            self.request(why, wait_idle=False)
        if self.exiting:
            return {"ok": True, "active": self.active(), "status": "exiting"}
        self.forced = why or "forced hot restart"
        return {"ok": True, "active": self.active(), "status": "armed"}

    def status(self) -> dict[str, Any] | None:
        if self.reason is None:
            return None
        waited = round(max(0.0, time.time() - self.requested_at), 1) if self.requested_at is not None else 0.0
        return {
            "reason": self.reason,
            "since": self.requested_at,
            "draining": True,
            "wait_idle": bool(self.wait_idle),
            "waited_seconds": waited,
            "forced": bool(self.forced),
            "exiting": self.exiting,
            "active": self.active(),
        }

    def active(self) -> int:
        return sum(s.active_count() for s in self.services.values())

    def running_titles(self) -> list[str]:
        out: list[str] = []
        for s in self.services.values():
            with contextlib.suppress(Exception):
                out.extend(f"#{t.seq} {t.title}" for t in s.tasks.values() if t.status in ACTIVE)
        return out

    def close_streams(self) -> None:
        for s in self.services.values():
            close = getattr(getattr(s, "bus", None), "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()

    def _write_marker(self) -> None:
        data = {
            "old_pid": os.getpid(),
            "reason": self.reason,
            "at": time.time(),
            "hot": not bool(self.wait_idle),
        }
        tmp_name = ""
        try:
            self.marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, tmp_name = tempfile.mkstemp(
                dir=self.marker.parent,
                prefix=f".{self.marker.name}.",
                suffix=".tmp",
            )
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False))
            os.replace(tmp_name, self.marker)
        except OSError:
            if tmp_name:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
            logger.warning("failed writing restart marker %s", self.marker, exc_info=True)

    def check(self, now: float | None = None) -> bool:
        """Evaluate restart trigger; returns True once termination signal is sent."""
        now = time.time() if now is None else now
        with contextlib.suppress(FileNotFoundError):
            if self.path.is_file() and not self.path.is_symlink():
                file_reason, file_wait_idle = parse_request_file(self.path)
                self.path.unlink()
                self.request(file_reason, now=now, wait_idle=file_wait_idle)
        if self.reason is None or self.exiting:
            return False
        if not self.forced:
            if not self.wait_idle:
                elapsed = now - (self.requested_at if self.requested_at is not None else now)
                if elapsed < self.hot_grace:
                    return False
            else:
                if self.active():
                    self.idle_since = None
                    return False
                if self.idle_since is None:
                    self.idle_since = now
                if now - self.idle_since < self.grace:
                    return False
        self.exiting = True
        for s in self.services.values():
            s.hold_schedule = True
        self._write_marker()
        self.kill()
        return True

    def prepare_startup(self) -> bool:
        """Atomically claim one-shot planned-restart marker before service recovery."""
        if self._startup_marker is not None:
            return bool(self._startup_marker)
        self._startup_marker = {}
        claimed = self.marker.with_name(f"{MARKER_NAME}.claimed-{os.getpid()}")
        try:
            if self.marker.is_symlink() or not self.marker.is_file():
                return False
            self.marker.replace(claimed)
            try:
                if claimed.is_symlink() or not claimed.is_file():
                    return False
                raw = json.loads(claimed.read_text(encoding="utf-8"))
            finally:
                claimed.unlink(missing_ok=True)
        except (OSError, ValueError):
            return False
        if not isinstance(raw, dict):
            return False
        pid, at, reason = raw.get("old_pid"), raw.get("at"), raw.get("reason")
        now = time.time()
        if not (
            type(pid) is int
            and pid > 0
            and pid != os.getpid()
            and type(at) in (float, int)
            and now - MARKER_MAX_AGE <= at <= now
            and isinstance(reason, str)
            and reason.strip()
        ):
            return False
        self._startup_marker = raw
        for svc in self.services.values():
            svc.planned_restart = True
        return True

    async def _loop(self) -> None:
        while True:
            try:
                if self.check():
                    return
            except Exception:  # noqa: BLE001
                logger.exception("self-restart check failed")
            await asyncio.sleep(self.interval)

    async def start(self) -> None:
        self.prepare_startup()
        loop = asyncio.get_running_loop()
        if self._task is None:
            self._task = loop.create_task(self._loop(), name="dispatchd-selfrestart")

    async def aclose(self) -> None:
        for attr in ("_task", "_verify_task"):
            task = getattr(self, attr)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                setattr(self, attr, None)
