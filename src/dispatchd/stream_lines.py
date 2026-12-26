"""Chunked O(N) async line reader immune to asyncio StreamReader.readline limits.

Subprocess JSON-RPC responses (e.g. full session history or large tool outputs)
frequently exceed Python's default 64 KiB readline limit. Reading fixed chunks
with ``stream.read(chunk_size)`` avoids limit errors while preserving an
explicit configurable ceiling against runaway memory growth.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any, Literal

DEFAULT_CHUNK_BYTES = 256 * 1024
DEFAULT_STREAM_LIMIT = 1024 * 1024
DEFAULT_MAX_STDOUT_LINE_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_STDERR_LINE_BYTES = 1 * 1024 * 1024
DEFAULT_TRUNCATE_PREVIEW_BYTES = 4096
MAX_STDOUT_LINE_ENV = "DISPATCHD_MAX_STDOUT_LINE_BYTES"


class LineTooLongError(RuntimeError):
    """Raised when a single subprocess output line exceeds the configured guard."""

    def __init__(self, *, observed_bytes: int, max_bytes: int, stream_name: str = "stdout") -> None:
        self.observed_bytes = observed_bytes
        self.max_bytes = max_bytes
        self.stream_name = stream_name
        super().__init__(
            f"{stream_name} line exceeded guard limit "
            f"(observed {observed_bytes} bytes, max {max_bytes} bytes)"
        )


def max_stdout_line_bytes(
    override: int | None = None,
    *,
    env_vars: tuple[str, ...] = (MAX_STDOUT_LINE_ENV,),
) -> int:
    """Resolve stdout single-line byte ceiling from override, env vars, or 512 MiB."""
    if override is not None:
        if override <= 0:
            raise ValueError(f"max_line_bytes must be positive, got {override}")
        return int(override)
    for var in env_vars:
        raw = os.environ.get(var, "").strip()
        if raw:
            try:
                val = int(raw)
            except ValueError:
                val = 0
            if val > 0:
                return val
    return DEFAULT_MAX_STDOUT_LINE_BYTES


def _collect_preview(parts: list[bytes], extra: bytes, cap: int) -> bytes:
    if cap <= 0:
        return b""
    out: list[bytes] = []
    left = cap
    for part in parts:
        if left <= 0:
            break
        if len(part) <= left:
            out.append(part)
            left -= len(part)
        else:
            out.append(part[:left])
            left = 0
    if left > 0 and extra:
        out.append(extra[:left])
    return b"".join(out).rstrip(b"\r\n")


class StreamLineReader:
    """Chunk-based async line reader with configurable oversize handling."""

    def __init__(
        self,
        stream: Any,
        *,
        max_line_bytes: int | None = DEFAULT_MAX_STDOUT_LINE_BYTES,
        chunk_size: int = DEFAULT_CHUNK_BYTES,
        on_oversize: Literal["raise", "truncate"] = "raise",
        stream_name: str = "stdout",
        truncate_preview_bytes: int = DEFAULT_TRUNCATE_PREVIEW_BYTES,
    ) -> None:
        if chunk_size <= 0:
            raise ValueError(f"chunk_size must be positive, got {chunk_size}")
        if max_line_bytes is not None and max_line_bytes <= 0:
            raise ValueError(f"max_line_bytes must be positive or None, got {max_line_bytes}")
        if on_oversize not in ("raise", "truncate"):
            raise ValueError(f"unsupported on_oversize mode: {on_oversize}")
        self._stream = stream
        self._max_line_bytes = max_line_bytes
        self._chunk_size = chunk_size
        self._on_oversize = on_oversize
        self._stream_name = stream_name
        self._truncate_preview_bytes = max(0, truncate_preview_bytes)
        self._rem = b""
        self._parts: list[bytes] = []
        self._pending_len = 0
        self._skipping = False
        self._eof = False

    def _clear_line(self) -> None:
        self._parts.clear()
        self._pending_len = 0

    def _preview_cap(self) -> int:
        if self._max_line_bytes is None:
            return self._truncate_preview_bytes
        return min(self._truncate_preview_bytes, self._max_line_bytes)

    async def readline(self) -> bytes:
        """Read next line including trailing newline (or trailing EOF fragment)."""
        while True:
            if self._rem:
                if self._skipping:
                    nl = self._rem.find(b"\n")
                    if nl != -1:
                        self._rem = self._rem[nl + 1 :]
                        self._skipping = False
                        continue
                    self._rem = b""
                else:
                    nl = self._rem.find(b"\n")
                    if nl != -1:
                        seg = self._rem[: nl + 1]
                        self._rem = self._rem[nl + 1 :]
                        total_len = self._pending_len + len(seg)
                        if self._max_line_bytes is not None and total_len > self._max_line_bytes:
                            if self._on_oversize == "raise":
                                self._clear_line()
                                raise LineTooLongError(
                                    observed_bytes=total_len,
                                    max_bytes=self._max_line_bytes,
                                    stream_name=self._stream_name,
                                )
                            preview = _collect_preview(self._parts, seg, self._preview_cap())
                            self._clear_line()
                            return preview + b" ... [truncated]\n"
                        if not self._parts:
                            return seg
                        self._parts.append(seg)
                        line = b"".join(self._parts)
                        self._clear_line()
                        return line

                    rem = self._rem
                    self._rem = b""
                    new_len = self._pending_len + len(rem)
                    if self._max_line_bytes is not None and new_len > self._max_line_bytes:
                        if self._on_oversize == "raise":
                            self._clear_line()
                            raise LineTooLongError(
                                observed_bytes=new_len,
                                max_bytes=self._max_line_bytes,
                                stream_name=self._stream_name,
                            )
                        preview = _collect_preview(self._parts, rem, self._preview_cap())
                        self._clear_line()
                        self._skipping = True
                        return preview + b" ... [truncated]\n"
                    self._parts.append(rem)
                    self._pending_len = new_len

            if self._eof:
                if self._skipping:
                    self._skipping = False
                    return b""
                if self._parts:
                    line = b"".join(self._parts)
                    self._clear_line()
                    return line
                return b""

            chunk = await self._stream.read(self._chunk_size)
            if not chunk:
                self._eof = True
                continue
            self._rem = chunk

    def __aiter__(self) -> StreamLineReader:
        return self

    async def __anext__(self) -> bytes:
        line = await self.readline()
        if not line:
            raise StopAsyncIteration
        return line


async def iter_stream_lines(
    stream: Any,
    *,
    max_line_bytes: int | None = DEFAULT_MAX_STDOUT_LINE_BYTES,
    chunk_size: int = DEFAULT_CHUNK_BYTES,
    on_oversize: Literal["raise", "truncate"] = "raise",
    stream_name: str = "stdout",
    truncate_preview_bytes: int = DEFAULT_TRUNCATE_PREVIEW_BYTES,
) -> AsyncIterator[bytes]:
    """Yield lines from an async byte stream without StreamReader readline limits."""
    reader = StreamLineReader(
        stream,
        max_line_bytes=max_line_bytes,
        chunk_size=chunk_size,
        on_oversize=on_oversize,
        stream_name=stream_name,
        truncate_preview_bytes=truncate_preview_bytes,
    )
    async for line in reader:
        yield line


async def drain_stream(stream: Any, *, chunk_size: int = 65536) -> None:
    """Drain an async byte stream in chunks without StreamReader readline limits."""
    if stream is None:
        return
    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            return
