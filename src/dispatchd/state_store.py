"""Pure headless StateStore implementations (JSON and single-file SQLite WAL).

Contains only the generic core ledger schema (tasks, meta, audit, task_events),
explicitly excluding host-specific tables and personal imports.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from .limits import (
    default_core_data_dir,
    valid_max_active,
    valid_max_scheduled,
    valid_question_timeout,
)
from .models import Task
from .protocols import PrefsCodec

logger = logging.getLogger("dispatchd.state_store")

CORE_SCHEMA_VERSION = 1
CORE_TASKS_COLUMNS: frozenset[str] = frozenset({
    "task_id",
    "seq",
    "status",
    "created_at",
    "updated_at",
    "finished_at",
    "body",
})

CORE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    finished_at REAL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_core_tasks_seq ON tasks(seq);
CREATE INDEX IF NOT EXISTS idx_core_tasks_status ON tasks(status);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    task_id TEXT,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_core_audit_ts ON audit(ts);
CREATE INDEX IF NOT EXISTS idx_core_audit_task ON audit(task_id);

CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_core_events_task ON task_events(task_id, id);
"""


class CoreTaskExists(RuntimeError):
    """Raised when insert_new encounters an existing task_id."""


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=1))


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("failed reading %s: %s", path, exc)
        return default


def _audit_match(record: Any, since: float | None, until: float | None, task_id: str | None) -> bool:
    if not isinstance(record, dict):
        return False
    ts = float(record["ts"]) if isinstance(record.get("ts"), (int, float)) else 0.0
    if (since is not None and ts < since) or (until is not None and ts > until):
        return False
    return not (task_id and record.get("task_id") != task_id)


def _valid_segment(seg: str) -> bool:
    return bool(
        isinstance(seg, str)
        and seg
        and seg not in (".", "..")
        and "/" not in seg
        and "\\" not in seg
        and "\x00" not in seg
        and not seg.startswith(".")
    )


class _LockedRows(list[Any]):
    """Materialized row list that also supports sqlite3.Cursor fetchone()/fetchall()."""

    def __init__(self, rows: list[Any], *, rowcount: int = -1) -> None:
        super().__init__(rows)
        self._pos = 0
        self.rowcount = rowcount

    def fetchone(self) -> Any:
        if self._pos >= len(self):
            return None
        row = self[self._pos]
        self._pos += 1
        return row

    def fetchall(self) -> list[Any]:
        rest = list(self[self._pos :])
        self._pos = len(self)
        return rest


class _CoreLockedConn:
    """Reentrant-locked sqlite3 wrapper safe across event loop and worker threads."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.lock = threading.RLock()

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    def execute(self, sql: str, params: Any = ()) -> _LockedRows:
        with self.lock:
            cur = self._conn.execute(sql, params)
            rows = cur.fetchall() if cur.description is not None else []
            return _LockedRows(rows, rowcount=cur.rowcount)

    def executescript(self, sql: str) -> None:
        with self.lock:
            self._conn.executescript(sql)

    def close(self) -> None:
        with self.lock:
            self._conn.close()


class CoreJsonStateStore:
    """Pure headless JSON-backed StateStore implementation."""

    mode = "json"

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        prefs_codecs: Sequence[PrefsCodec] = (),
    ) -> None:
        self.root = Path(root).expanduser() if root is not None else default_core_data_dir()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            os.chmod(self.root, 0o700)
        self._prefs_codecs = tuple(prefs_codecs)
        self._lock = threading.RLock()

    @property
    def transactional(self) -> bool:
        return False

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        yield

    def close(self) -> None:
        pass

    def next_seq(self) -> int:
        with self._lock:
            path = self.root / "seq"
            try:
                cur = int(path.read_text(encoding="utf-8").strip() or 0)
            except (FileNotFoundError, ValueError):
                cur = max((int(t.seq or 0) for t in self.load_all()), default=0)
            nxt = cur + 1
            atomic_write_text(path, f"{nxt}\n")
            return nxt

    def task_dir(self, task_id: str) -> Path:
        if not _valid_segment(task_id):
            raise ValueError(f"invalid task_id segment: {task_id!r}")
        return self.root / task_id

    def save(self, task: Task) -> None:
        atomic_write_json(self.task_dir(task.task_id) / "task.json", task.to_dict())

    def insert_new(self, task: Task) -> None:
        target = self.task_dir(task.task_id) / "task.json"
        if target.exists():
            raise CoreTaskExists(task.task_id)
        self.save(task)

    def load_all(self) -> list[Task]:
        out: list[Task] = []
        for p in sorted(self.root.glob("*/task.json")):
            raw = read_json(p, None)
            if not isinstance(raw, dict) or not raw.get("task_id"):
                continue
            try:
                out.append(Task.from_dict(raw))
            except TypeError:
                logger.warning("skipping invalid task record: %s", p)
        return out

    def write_report(self, task_id: str, markdown: str) -> Path:
        path = self.task_dir(task_id) / "report.md"
        atomic_write_text(path, markdown)
        return path

    def load_meta(self) -> dict[str, Any]:
        raw = read_json(self.root / "meta.json", {})
        return raw if isinstance(raw, dict) else {}

    def save_meta(self, meta: dict[str, Any]) -> None:
        atomic_write_json(self.root / "meta.json", meta)

    def append_audit(self, record: dict[str, Any]) -> None:
        path = self.root / "audit.jsonl"
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock:
            fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)

    def load_audit(
        self,
        since: float | None = None,
        until: float | None = None,
        task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        path = self.root / "audit.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if _audit_match(rec, since, until, task_id):
                out.append(rec)
        return out

    def load_prefs(self) -> dict[str, Any]:
        raw = read_json(self.root / "prefs.json", {})
        prefs: dict[str, Any] = {}
        if isinstance(raw, dict):
            if valid_max_active(raw.get("max_active")) is not None:
                prefs["max_active"] = raw["max_active"]
            if valid_max_scheduled(raw.get("max_scheduled")) is not None:
                prefs["max_scheduled"] = raw["max_scheduled"]
            if valid_question_timeout(raw.get("question_timeout_minutes")) is not None:
                prefs["question_timeout_minutes"] = raw["question_timeout_minutes"]
            for codec in self._prefs_codecs:
                codec.load(raw, prefs)
        return prefs

    def save_prefs(self, prefs: dict[str, Any]) -> None:
        out: dict[str, Any] = {}
        if valid_max_active(prefs.get("max_active")) is not None:
            out["max_active"] = prefs["max_active"]
        if valid_max_scheduled(prefs.get("max_scheduled")) is not None:
            out["max_scheduled"] = prefs["max_scheduled"]
        if valid_question_timeout(prefs.get("question_timeout_minutes")) is not None:
            out["question_timeout_minutes"] = prefs["question_timeout_minutes"]
        for codec in self._prefs_codecs:
            codec.save(prefs, out)
        atomic_write_json(self.root / "prefs.json", out)

    def append_event(self, task_id: str, kind: str, payload: dict[str, Any]) -> None:
        path = self.task_dir(task_id) / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        line = json.dumps(
            {"task_id": task_id, "ts": time.time(), "kind": kind, "payload": payload},
            ensure_ascii=False,
        )
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def load_events(self, task_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        path = self.task_dir(task_id) / "events.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for raw in lines[-max(1, int(limit)) :]:
            with contextlib.suppress(ValueError):
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    out.append(obj)
        return out


class CoreSqliteStateStore(CoreJsonStateStore):
    """Pure single-file SQLite WAL StateStore without host-specific tables."""

    mode = "sqlite"

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        db_name: str = "dispatchd.db",
        prefs_codecs: Sequence[PrefsCodec] = (),
    ) -> None:
        super().__init__(root, prefs_codecs=prefs_codecs)
        self.db_file = self.root / db_name
        raw = sqlite3.connect(
            str(self.db_file),
            isolation_level=None,
            check_same_thread=False,
            timeout=15.0,
        )
        try:
            with contextlib.suppress(OSError):
                os.chmod(self.db_file, 0o600)
            existing_cols = {str(r[1]) for r in raw.execute("PRAGMA table_info(tasks)").fetchall()}
            if existing_cols and existing_cols != CORE_TASKS_COLUMNS:
                raise RuntimeError(
                    f"refusing to open incompatible tasks schema at {self.db_file}: "
                    f"found columns {sorted(existing_cols)}"
                )
            cur_ver = int(raw.execute("PRAGMA user_version").fetchone()[0] or 0)
            if existing_cols and cur_ver not in (0, CORE_SCHEMA_VERSION):
                raise RuntimeError(
                    f"unsupported core schema version {cur_ver} at {self.db_file} "
                    f"(expected {CORE_SCHEMA_VERSION})"
                )
            raw.execute("PRAGMA journal_mode=WAL")
            raw.execute("PRAGMA synchronous=NORMAL")
            raw.execute("PRAGMA busy_timeout=15000")
            raw.executescript(CORE_SCHEMA_SQL)
            raw.execute(f"PRAGMA user_version = {CORE_SCHEMA_VERSION}")
        except BaseException:
            raw.close()
            raise
        self.conn = _CoreLockedConn(raw)
        self._depth = 0
        self._after: list[Any] = []
        self._undo: list[Any] = []
        self._hook_stack: list[tuple[int, int]] = []

    @property
    def transactional(self) -> bool:
        return True

    def close(self) -> None:
        with contextlib.suppress(sqlite3.Error):
            self.conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        after: list[Any] = []
        with self.conn.lock:
            next_depth = self._depth + 1
            sp = f"sp_{next_depth}"
            if next_depth == 1:
                self.conn.execute("BEGIN IMMEDIATE")
            else:
                self.conn.execute(f"SAVEPOINT {sp}")
            self._depth = next_depth
            self._hook_stack.append((len(self._after), len(self._undo)))
            try:
                yield
            except BaseException:
                self._rollback_level(next_depth, sp)
                raise
            try:
                if next_depth == 1:
                    self.conn.execute("COMMIT")
                    self._hook_stack.pop()
                    after = list(self._after)
                    self._after.clear()
                    self._undo.clear()
                else:
                    self.conn.execute(f"RELEASE SAVEPOINT {sp}")
                    self._hook_stack.pop()
                self._depth -= 1
            except BaseException:
                self._rollback_level(next_depth, sp)
                raise
        for fn in after:
            try:
                fn()
            except Exception:  # noqa: BLE001
                logger.exception("post-commit callback failed")

    def _rollback_level(self, depth: int, sp: str) -> None:
        a0, u0 = self._hook_stack.pop()
        del self._after[a0:]
        undos = self._undo[u0:]
        del self._undo[u0:]
        if depth == 1:
            with contextlib.suppress(sqlite3.Error):
                self.conn.execute("ROLLBACK")
        else:
            with contextlib.suppress(sqlite3.Error):
                self.conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                self.conn.execute(f"RELEASE SAVEPOINT {sp}")
        self._depth = max(0, self._depth - 1)
        for fn in reversed(undos):
            with contextlib.suppress(Exception):
                fn()

    def after_commit(self, fn: Any) -> None:
        if self._depth > 0:
            self._after.append(fn)
        else:
            fn()

    def on_rollback(self, fn: Any) -> None:
        if self._depth > 0:
            self._undo.append(fn)

    def next_seq(self) -> int:
        with self.transaction():
            rows = self.conn.execute("SELECT value FROM meta WHERE key = 'seq'")
            if rows:
                cur = int(json.loads(rows[0][0]) or 0)
            else:
                m = self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM tasks")
                cur = int(m[0][0] or 0) if m else 0
            nxt = cur + 1
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES ('seq', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(nxt),),
            )
            return nxt

    def save(self, task: Task) -> None:
        body = json.dumps(task.to_dict(), ensure_ascii=False)
        with self.transaction():
            self.conn.execute(
                "INSERT INTO tasks(task_id, seq, status, created_at, updated_at, finished_at, body) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET "
                "seq = excluded.seq, status = excluded.status, created_at = excluded.created_at, "
                "updated_at = excluded.updated_at, finished_at = excluded.finished_at, body = excluded.body",
                (
                    task.task_id,
                    int(task.seq or 0),
                    str(task.status),
                    float(task.created_at or 0.0),
                    float(task.updated_at or 0.0),
                    task.finished_at,
                    body,
                ),
            )

    def insert_new(self, task: Task) -> None:
        body = json.dumps(task.to_dict(), ensure_ascii=False)
        try:
            with self.transaction():
                self.conn.execute(
                    "INSERT INTO tasks(task_id, seq, status, created_at, updated_at, finished_at, body) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        task.task_id,
                        int(task.seq or 0),
                        str(task.status),
                        float(task.created_at or 0.0),
                        float(task.updated_at or 0.0),
                        task.finished_at,
                        body,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            msg = str(exc).lower()
            if "unique" in msg or "primary key" in msg:
                raise CoreTaskExists(task.task_id) from exc
            raise

    def load_all(self) -> list[Task]:
        rows = self.conn.execute("SELECT body FROM tasks ORDER BY seq ASC, created_at ASC")
        out: list[Task] = []
        for (raw,) in rows:
            try:
                out.append(Task.from_dict(json.loads(raw)))
            except (ValueError, TypeError):
                logger.warning("skipping malformed core task row")
        return out

    def load_meta(self) -> dict[str, Any]:
        rows = self.conn.execute("SELECT key, value FROM meta WHERE key != 'seq'")
        out: dict[str, Any] = {}
        for k, v in rows:
            with contextlib.suppress(ValueError):
                out[str(k)] = json.loads(v)
        return out

    def save_meta(self, meta: dict[str, Any]) -> None:
        with self.transaction():
            self.conn.execute("DELETE FROM meta WHERE key != 'seq'")
            for k, v in meta.items():
                if k == "seq":
                    continue
                self.conn.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(k), json.dumps(v, ensure_ascii=False)),
                )

    def append_audit(self, record: dict[str, Any]) -> None:
        ts = float(record.get("ts") or time.time())
        tid = str(record.get("task_id") or "") or None
        body = json.dumps(record, ensure_ascii=False)
        with self.transaction():
            self.conn.execute("INSERT INTO audit(ts, task_id, body) VALUES (?, ?, ?)", (ts, tid, body))

    def load_audit(
        self,
        since: float | None = None,
        until: float | None = None,
        task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("ts >= ?")
            params.append(float(since))
        if until is not None:
            clauses.append("ts <= ?")
            params.append(float(until))
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(f"SELECT body FROM audit {where} ORDER BY id ASC", tuple(params))
        out: list[dict[str, Any]] = []
        for (raw,) in rows:
            with contextlib.suppress(ValueError):
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    out.append(obj)
        return out

    def append_event(self, task_id: str, kind: str, payload: dict[str, Any]) -> None:
        with self.transaction():
            self.conn.execute(
                "INSERT INTO task_events(task_id, ts, kind, payload) VALUES (?, ?, ?, ?)",
                (task_id, time.time(), str(kind), json.dumps(payload, ensure_ascii=False)),
            )

    def load_events(self, task_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT id, task_id, ts, kind, payload FROM task_events "
            "WHERE task_id = ? ORDER BY id DESC LIMIT ?",
            (task_id, max(1, int(limit))),
        )
        out: list[dict[str, Any]] = []
        for rid, tid, ts, kind, raw in reversed(rows):
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {}
            out.append({"id": rid, "task_id": tid, "ts": ts, "kind": kind, "payload": payload})
        return out
