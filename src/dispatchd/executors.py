"""Config-driven hot-reloading executor registry for dispatchd."""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger("dispatchd.executors")

EXECUTOR_KINDS: tuple[str, ...] = ("acp", "claude_code", "codex", "http")
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_")


@dataclass(frozen=True)
class ExecutorConfig:
    """Declarative specification for a registered background executor."""

    id: str
    name: str
    kind: str = "acp"
    command: tuple[str, ...] = ()
    preset: str | None = None
    default_model: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    good_for: str = ""
    not_for: str = ""
    internal: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "preset": self.preset,
            "default_model": self.default_model,
            "good_for": self.good_for,
            "not_for": self.not_for,
        }


def _parse_executor(d: Mapping[str, Any]) -> ExecutorConfig | None:
    eid = str(d.get("id") or "").strip()
    if not eid or not set(eid) <= _ID_CHARS:
        logger.warning("skipping executor with invalid id: %r", eid)
        return None
    kind = str(d.get("kind") or "acp").strip()
    if kind not in EXECUTOR_KINDS:
        logger.warning("unknown executor kind %r for %s; falling back to acp", kind, eid)
        kind = "acp"
    raw_cmd = d.get("command") or ()
    cmd = tuple(str(x) for x in raw_cmd) if isinstance(raw_cmd, (list, tuple)) else ()
    extra = dict(d.get("extra")) if isinstance(d.get("extra"), Mapping) else {}
    return ExecutorConfig(
        id=eid,
        name=str(d.get("name") or eid).strip(),
        kind=kind,
        command=cmd,
        preset=(str(d.get("preset") or "").strip() or None),
        default_model=(str(d.get("default_model") or "").strip() or None),
        base_url=(str(d.get("base_url") or "").strip() or None),
        api_key_env=(str(d.get("api_key_env") or "").strip() or None),
        good_for=str(d.get("good_for") or "").strip(),
        not_for=str(d.get("not_for") or "").strip(),
        internal=bool(d.get("internal", False)),
        extra=extra,
    )


class ExecutorRegistry:
    """Hot-reloading JSON/YAML registry of configured background executors."""

    def __init__(self, path: str | Path | None = None, *, default_executor: str = "acp") -> None:
        env_path = os.environ.get("DISPATCHD_EXECUTORS_FILE", "").strip()
        self.path = Path(path or env_path).expanduser() if (path or env_path) else None
        self._fallback_default = default_executor
        self._lock = threading.Lock()
        self._sig: tuple[float, int] | None = None
        self._items: list[ExecutorConfig] = []
        self._default: str = default_executor

    @classmethod
    def from_items(
        cls,
        items: list[ExecutorConfig],
        *,
        default_executor: str | None = None,
    ) -> ExecutorRegistry:
        reg = cls(None, default_executor=default_executor or (items[0].id if items else "acp"))
        reg._items = list(items)
        reg._default = reg._fallback_default
        reg._sig = (0.0, len(items))
        return reg

    def _load(self) -> None:
        if self.path is None:
            with self._lock:
                if not self._items:
                    self._items = [ExecutorConfig(id=self._fallback_default, name=self._fallback_default, kind="acp")]
                    self._default = self._fallback_default
            return
        try:
            st = self.path.stat()
            sig: tuple[float, int] | None = (st.st_mtime, st.st_size)
        except OSError:
            sig = None
        with self._lock:
            if sig is not None and sig == self._sig:
                return
            items: list[ExecutorConfig] = []
            default_id = self._fallback_default
            if sig is not None:
                try:
                    text = self.path.read_text(encoding="utf-8")
                    raw = yaml.safe_load(text) if self.path.suffix.lower() in (".yaml", ".yml") else json.loads(text)
                    if isinstance(raw, Mapping):
                        default_id = str(raw.get("default_executor") or default_id).strip()
                        seen: set[str] = set()
                        for entry in raw.get("executors") or ():
                            if isinstance(entry, Mapping):
                                parsed = _parse_executor(entry)
                                if parsed is not None and parsed.id not in seen:
                                    seen.add(parsed.id)
                                    items.append(parsed)
                except (OSError, ValueError, yaml.YAMLError) as exc:
                    logger.warning("failed reading executor registry %s: %s", self.path, exc)
                    items = []
            if not any(e.id == default_id for e in items):
                items.insert(0, ExecutorConfig(id=default_id, name=default_id, kind="acp"))
            self._items = items
            self._default = default_id
            self._sig = sig

    @property
    def default_id(self) -> str:
        self._load()
        return self._default

    def all(self) -> list[ExecutorConfig]:
        self._load()
        return list(self._items)

    def public_all(self) -> list[ExecutorConfig]:
        return [e for e in self.all() if not e.internal]

    def get(self, eid: str | None) -> ExecutorConfig | None:
        self._load()
        key = str(eid or "").strip() or self._default
        return next((e for e in self._items if e.id == key), None)
