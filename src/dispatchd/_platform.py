"""Cross-platform OS primitives for POSIX (macOS/Linux) and native Windows.

Centralizes platform-sensitive behaviors so core modules stay portable without
weakening POSIX security semantics:
- Private file/directory permissions (strict 0600/0700 on POSIX; safe Windows
  handling without ``os.fchmod`` or false POSIX mode-bit rejections).
- Atomic file replacement with transient ``PermissionError`` retry on Windows.
- Subprocess executable resolution (``.exe``/``.cmd``/``.bat`` via ``PATHEXT``)
  and Windows-aware command-line string splitting preserving backslashes.
- Cross-platform process liveness checks, Windows Job Object kill-on-close
  process-tree ownership, and graceful/forced termination.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger("dispatchd._platform")

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WINDOWS_REPLACE_RETRIES = 12
_WINDOWS_REPLACE_BASE_DELAY = 0.015


def is_windows() -> bool:
    """Return True when running on native Windows."""
    return os.name == "nt"


def ensure_private_dir(path: Path, *, tighten_existing: bool = True) -> None:
    """Create *path* (and parents) with 0700 mode on POSIX, safely on Windows.

    When ``tighten_existing=False`` and *path* already exists, existing
    directory permissions are left untouched (important for caller-supplied or
    shared parent directories such as ``/tmp``).
    """
    existed = path.exists()
    if is_windows():
        path.mkdir(parents=True, exist_ok=True)
        return
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if tighten_existing or not existed:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)


def chmod_private_fd(fd: int, mode: int = 0o600) -> None:
    """Apply restrictive POSIX permissions to an open file descriptor when supported."""
    if is_windows():
        return
    fchmod = getattr(os, "fchmod", None)
    if callable(fchmod):
        fchmod(fd, mode)


def chmod_private_path(path: Path, mode: int = 0o600) -> None:
    """Apply restrictive POSIX permissions to *path* (no-op on Windows)."""
    if is_windows():
        return
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def check_private_file_permissions(path: Path, *, label: str = "file") -> None:
    """Verify *path* is not a symlink and enforces owner-only permissions on POSIX.

    On POSIX, strictly requires current-user ownership and ``mode & 0o077 == 0``.
    On Windows, POSIX mode bits are synthesized as ``0o666`` by the C runtime
    and do not reflect NTFS ACLs; symlinks/non-regular files are rejected while
    avoiding false-positive POSIX mode errors.
    """
    if path.is_symlink():
        raise ValueError(f"refusing symlink {label}: {path}")
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{label} is not a regular file: {path}")
    if is_windows():
        return
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise PermissionError(f"{label} {path} must be owned by current user")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise PermissionError(f"{label} {path} permissions must be 0600 (no group/other access)")


def atomic_replace(src: Path | str, dst: Path | str) -> None:
    """Atomically replace *dst* with *src*, retrying transient Windows sharing locks."""
    if not is_windows():
        os.replace(src, dst)
        return
    delay = _WINDOWS_REPLACE_BASE_DELAY
    last_err: PermissionError | None = None
    for attempt in range(_WINDOWS_REPLACE_RETRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_err = exc
            if attempt + 1 >= _WINDOWS_REPLACE_RETRIES:
                break
            time.sleep(delay)
            delay = min(delay * 1.5, 0.12)
    assert last_err is not None
    raise last_err


def atomic_write_private_text(
    path: Path,
    text: str,
    *,
    prefix: str | None = None,
    fsync: bool = False,
    reject_symlink: bool = False,
    chmod_parent: bool = False,
) -> None:
    """Atomically write UTF-8 text to *path* with 0600 permissions on POSIX."""
    if reject_symlink and path.is_symlink():
        raise OSError(f"refusing to write symlink: {path}")
    ensure_private_dir(path.parent, tighten_existing=chmod_parent)
    tmp_prefix = prefix or f".{path.name}."
    fd, tmp_name = tempfile.mkstemp(prefix=tmp_prefix, suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    fd_owned = True
    try:
        chmod_private_fd(fd, 0o600)
        fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        fd_owned = False
        with fh:
            fh.write(text)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        atomic_replace(tmp, path)
    except BaseException:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def default_local_root(environ: Mapping[str, str] | None = None) -> Path:
    """Return the per-user non-roaming local root directory for Windows."""
    env = os.environ if environ is None else environ
    local_app = str(env.get("LOCALAPPDATA") or "").strip()
    if local_app:
        return Path(local_app).expanduser() / "dispatchd"
    return Path.home() / "AppData" / "Local" / "dispatchd"


def default_core_config_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve default config directory (``~/.config/dispatchd`` on POSIX, ``%LOCALAPPDATA%\\dispatchd\\config`` on Windows)."""
    if is_windows():
        return default_local_root(environ) / "config"
    return Path.home() / ".config" / "dispatchd"


def resolve_executable(exe: str, *, env: Mapping[str, str] | None = None) -> str:
    """Resolve an executable name or path, honoring Windows PATHEXT (.exe/.cmd/.bat)."""
    raw = str(exe or "").strip()
    if not raw:
        return raw
    path_env = (env or os.environ).get("PATH")
    if is_windows():
        p = Path(raw)
        if p.is_absolute():
            # If user passed an extensionless path (e.g. C:\npm\codebuddy) where a POSIX
            # shim sits alongside codebuddy.cmd / codebuddy.exe, prefer the native PATHEXT binary.
            if not p.suffix:
                raw_exts = [
                    ext.strip()
                    for ext in ((env or os.environ).get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";")
                    if ext.strip()
                ]
                pathext: list[str] = []
                for ext in raw_exts:
                    for variant in (ext.lower(), ext):
                        if variant not in pathext:
                            pathext.append(variant)
                for ext in pathext:
                    cand = Path(f"{raw}{ext}")
                    if cand.is_file():
                        return str(cand)
            if p.is_file():
                return str(p)
        found = shutil.which(raw, path=path_env)
        if found:
            return found
        return raw
    if not os.path.isabs(raw):
        found = shutil.which(raw, path=path_env)
        if found:
            return found
    return raw


def _split_windows_cmdline(s: str) -> list[str]:
    """Parse a Windows command line preserving literal backslashes and embedded quotes."""
    tokens: list[str] = []
    buf: list[str] = []
    in_token = False
    quote = ""
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if quote:
            if quote == '"' and ch == "\\":
                # Count consecutive backslashes before a quote (Win32 CommandLineToArgvW rule)
                bs = 0
                while i + bs < n and s[i + bs] == "\\":
                    bs += 1
                if i + bs < n and s[i + bs] == '"':
                    buf.append("\\" * (bs // 2))
                    if bs % 2 == 1:
                        buf.append('"')
                        i += bs + 1
                    else:
                        quote = ""
                        i += bs + 1
                    continue
                buf.append("\\" * bs)
                i += bs
                continue
            if ch == quote:
                quote = ""
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue
        if ch.isspace():
            if in_token:
                tokens.append("".join(buf))
                buf.clear()
                in_token = False
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            in_token = True
            i += 1
            continue
        buf.append(ch)
        in_token = True
        i += 1
    if in_token:
        tokens.append("".join(buf))
    return tokens


def split_command_string(raw_cmd: str) -> list[str]:
    """Split a command string into argv tokens without mangling Windows backslashes."""
    s = str(raw_cmd or "").strip()
    if not s:
        return []
    use_win = is_windows() or bool(_WINDOWS_DRIVE_RE.match(s)) or s.startswith("\\\\") or bool(re.search(r'[A-Za-z]:\\', s))
    if use_win:
        return _split_windows_cmdline(s)
    return shlex.split(s, posix=True)


def subprocess_creation_flags() -> int:
    """Return platform-appropriate subprocess creationflags (process group on Windows)."""
    if is_windows():
        return int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    return 0


class _WinJobBasicLimitInfo(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _WinIoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _WinJobExtendedLimitInfo(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _WinJobBasicLimitInfo),
        ("IoInfo", _WinIoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class WindowsJobObject:
    """Windows Job Object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` for leak-free tree teardown."""

    def __init__(self, handle: int) -> None:
        self._handle: int | None = handle

    def close(self) -> None:
        h = self._handle
        if not h:
            return
        self._handle = None
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return
        kernel32 = windll.kernel32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        with contextlib.suppress(Exception):
            kernel32.CloseHandle(ctypes.c_void_p(h))


def create_process_job(pid: int | None) -> WindowsJobObject | None:
    """Attach *pid* to a kill-on-close Windows Job Object so descendants cannot survive teardown."""
    if not is_windows() or not isinstance(pid, int) or pid <= 0:
        return None
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    kernel32 = windll.kernel32
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    kernel32.SetInformationJobObject.restype = ctypes.c_int
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    job_handle = kernel32.CreateJobObjectW(None, None)
    if not job_handle:
        return None
    try:
        info = _WinJobExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok_set = kernel32.SetInformationJobObject(
            ctypes.c_void_p(job_handle),
            9,  # JobObjectExtendedLimitInformation
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok_set:
            kernel32.CloseHandle(ctypes.c_void_p(job_handle))
            return None
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001
        proc_handle = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, 0, int(pid))
        if not proc_handle:
            kernel32.CloseHandle(ctypes.c_void_p(job_handle))
            return None
        try:
            ok_assign = kernel32.AssignProcessToJobObject(ctypes.c_void_p(job_handle), ctypes.c_void_p(proc_handle))
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(proc_handle))
        if not ok_assign:
            kernel32.CloseHandle(ctypes.c_void_p(job_handle))
            return None
        return WindowsJobObject(int(job_handle))
    except Exception:  # noqa: BLE001
        with contextlib.suppress(Exception):
            kernel32.CloseHandle(ctypes.c_void_p(job_handle))
        return None


def is_pid_alive(pid: int) -> bool:
    """Return True if *pid* appears to be a live process on POSIX or Windows."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if is_windows():
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            kernel32 = windll.kernel32
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
            if not handle:
                err = kernel32.GetLastError()
                return err == ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_uint32(0)
                if kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_pgid_alive_posix(pgid: int) -> bool:
    killpg = getattr(os, "killpg", None)
    if not callable(killpg) or pgid <= 0:
        return False
    try:
        killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pid_posix(pid: int, sig_name: str, *, process_group: bool = False) -> None:
    sig = getattr(signal, sig_name, None)
    if sig is None:
        return
    if process_group:
        killpg = getattr(os, "killpg", None)
        if callable(killpg):
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                killpg(pid, sig)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.kill(pid, sig)


async def _taskkill_tree_windows(pid: int) -> bool:
    taskkill = shutil.which("taskkill") or shutil.which("taskkill.exe")
    if not taskkill:
        return False
    try:
        killer = await asyncio.create_subprocess_exec(
            taskkill,
            "/PID",
            str(int(pid)),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(killer.wait(), timeout=10.0)
        return killer.returncode == 0
    except (OSError, asyncio.TimeoutError):
        return False


async def terminate_process(
    pid: int,
    *,
    proc: asyncio.subprocess.Process | None = None,
    job: WindowsJobObject | None = None,
    grace: float = 5.0,
    process_group: bool = False,
) -> None:
    """Gracefully stop *pid*, then force-kill (including Windows Job Objects & POSIX process groups)."""
    if is_windows():
        try:
            if proc is not None and proc.returncode is None and grace > 0:
                with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=min(grace, 1.0))
            if job is not None:
                job.close()
            if proc is not None and proc.returncode is not None:
                return
            if not isinstance(pid, int) or pid <= 0:
                return
            if proc is None and not is_pid_alive(pid):
                return
            killed = await _taskkill_tree_windows(pid)
            if not killed:
                if proc is not None and proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        proc.kill()
                else:
                    sigterm = getattr(signal, "SIGTERM", None)
                    if sigterm is not None:
                        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                            os.kill(pid, sigterm)
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
        finally:
            if job is not None:
                job.close()
        return

    if not isinstance(pid, int) or pid <= 0:
        return
    direct_done = proc is not None and proc.returncode is not None
    pg_alive = process_group and _is_pgid_alive_posix(pid)
    if direct_done and not pg_alive:
        return
    if proc is None and not is_pid_alive(pid) and not pg_alive:
        return

    _terminate_pid_posix(pid, "SIGTERM", process_group=process_group)
    end = time.monotonic() + max(0.0, grace)
    if proc is not None and proc.returncode is None:
        with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
            await asyncio.wait_for(proc.wait(), timeout=max(0.0, grace))
    while time.monotonic() < end:
        still_direct = (proc.returncode is None) if proc is not None else is_pid_alive(pid)
        still_pg = process_group and _is_pgid_alive_posix(pid)
        if not still_direct and not still_pg:
            return
        await asyncio.sleep(0.05)

    still_direct = (proc.returncode is None) if proc is not None else is_pid_alive(pid)
    still_pg = process_group and _is_pgid_alive_posix(pid)
    if still_direct or still_pg:
        _terminate_pid_posix(pid, "SIGKILL", process_group=process_group)
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)


def request_self_terminate() -> None:
    """Ask the current process to shut down gracefully across POSIX and Windows."""
    if is_windows():
        raise_sig = getattr(signal, "raise_signal", None)
        sigterm = getattr(signal, "SIGTERM", None)
        if callable(raise_sig) and sigterm is not None:
            raise_sig(sigterm)
            return
    sigterm = getattr(signal, "SIGTERM", None)
    if sigterm is not None:
        os.kill(os.getpid(), sigterm)


def configure_stdio_utf8() -> None:
    """Reconfigure console stdout/stderr to UTF-8 on Windows to avoid codepage errors."""
    if not is_windows():
        return
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            with contextlib.suppress(Exception):
                reconf(encoding="utf-8", errors="replace")
