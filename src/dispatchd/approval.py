"""Compact deterministic command and file-write approval gate for dispatchd.

Evaluates commands via cross-platform shell tokenization (no OS sandboxes, no
LLM guessing) across POSIX shells (``sh``/``bash``/``zsh``) and native Windows
shells (``cmd /c``, ``powershell``, ``pwsh``):
1. Hard-deny shortlist: privilege elevation (``sudo``/``su``/``runas``/``gsudo``/
   ``Start-Process -Verb RunAs``), ``git push --force``, remote script
   download-and-execute (``curl|sh``, ``wget|sh``, ``irm|iex``, ``iwr|iex``),
   disk formatting (``format``/``Format-Volume``/``Clear-Disk``/``diskpart``),
   root/system-directory deletion, plus any user-configured deny patterns.
2. Permission modes: ``bypassPermissions`` (except hard-deny), ``plan``
   (read-only only), ``default`` / ``acceptEdits`` / ``auto``.
3. Read-only command allowlist with anti-bypass checks (blocks ``rg --pre``,
   ``ag --pager``, ``git -c`` config injection, ``git branch -D``,
   ``git diff --output``/``-o``, PowerShell scriptblocks/subexpressions,
   ``cmd /v:on`` delayed expansion, carriage-return injection, and encoded
   commands).
4. Workspace-scoped write checks with symlink resolution, Windows extended-path
   (``\\\\?\\``) / device-path / ADS / trailing-dot hardening, and
   protected-path escalation.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import ntpath
import os
import posixpath
import re
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

from .protocols import ApprovalDecision

logger = logging.getLogger("dispatchd.approval")

_PIPE_TARGET = (
    r"\|\s*(?:(?:&|\.|command|exec|env(?:\s+-\S+)*|nohup)\s+)*"
    r"(?:[\w.:/\\-]+[/\\])?"
    r"(?:(?:ba|z|da)?sh(?:\.exe)?|iex|invoke-expression|powershell(?:\.exe)?|pwsh(?:\.exe)?|cmd(?:\.exe)?|"
    r"python(?:3(?:\.\d+)?)?(?:\.exe)?|perl(?:\.exe)?|ruby(?:\.exe)?|node(?:\.exe)?|php(?:\.exe)?)\b"
)

_PROC_SUBST_DOWNLOAD = (
    r"\b(?:(?:ba|z|da)?sh)\b[^\r\n]*<\s*\(\s*(?:[\w.:/\\-]+[/\\])?(?:curl|wget)\b"
)

DEFAULT_DENY_PATTERNS: tuple[str, ...] = (
    r"(?:^|[;&|\r\n]\s*)(?:[\w.:/\\-]+[/\\])?(?:sudo|su)(?:\.exe)?\b",
    r"\bgit(?:\.exe)?\s+push\b[^\r\n]*(?:\s(?:-f|--force(?:-with-lease|-if-includes)?|--mirror|--delete|-d|-[A-Za-z]*f[A-Za-z]*)\b|\s[+:][^\s]+)",
    rf"\bcurl(?:\.exe)?\b[^\r\n]*{_PIPE_TARGET}",
    rf"\bwget(?:\.exe)?\b[^\r\n]*{_PIPE_TARGET}",
    _PROC_SUBST_DOWNLOAD,
    rf"\b(?:irm|iwr|invoke-restmethod|invoke-webrequest)\b[^\r\n]*{_PIPE_TARGET}",
    r"\b(?:iex|invoke-expression)\b[^\r\n]*(?:\b(?:irm|iwr|invoke-restmethod|invoke-webrequest)\b|\.downloadstring\s*\()",
    r"\.downloadstring\s*\([^\r\n]*\|\s*(?:(?:&|\.)\s+)*(?:iex|invoke-expression)\b",
)

_DEFAULT_DENY_LABELS: dict[str, str] = {
    DEFAULT_DENY_PATTERNS[0]: "privilege elevation (sudo/su)",
    DEFAULT_DENY_PATTERNS[1]: "destructive git push (force/delete)",
    DEFAULT_DENY_PATTERNS[2]: "remote script download-and-execute (curl pipe)",
    DEFAULT_DENY_PATTERNS[3]: "remote script download-and-execute (wget pipe)",
    DEFAULT_DENY_PATTERNS[4]: "remote script download-and-execute (process substitution)",
    DEFAULT_DENY_PATTERNS[5]: "remote script download-and-execute (PowerShell pipe)",
    DEFAULT_DENY_PATTERNS[6]: "remote script download-and-execute (Invoke-Expression)",
    DEFAULT_DENY_PATTERNS[7]: "remote script download-and-execute (DownloadString)",
}

DEFAULT_READONLY_BINS: frozenset[str] = frozenset({
    "ls",
    "cat",
    "head",
    "tail",
    "wc",
    "pwd",
    "echo",
    "printf",
    "grep",
    "rg",
    "ag",
    "stat",
    "file",
    "which",
    "uname",
})

WINDOWS_READONLY_BINS: frozenset[str] = frozenset({
    "dir",
    "type",
    "findstr",
    "get-childitem",
    "get-content",
    "get-location",
    "select-string",
    "test-path",
    "write-output",
})

DEFAULT_SAFE_GIT_SUBS: frozenset[str] = frozenset({
    "status",
    "diff",
    "log",
    "show",
    "rev-parse",
    "branch",
    "tag",
    "ls-files",
})

_WRAPPER_BINS: frozenset[str] = frozenset({"command", "builtin", "exec", "env", "nohup", "nice", "time", "timeout", "stdbuf"})
_WRAPPER_VALUE_OPTS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-P"}),
    "exec": frozenset({"-a"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
}
_SHELL_KEYWORDS: frozenset[str] = frozenset({"if", "then", "elif", "else", "do", "while", "until", "!", "{", "("})
_GIT_SAFE_BRANCH_FLAGS: frozenset[str] = frozenset({
    "-a",
    "--all",
    "-r",
    "--remotes",
    "-v",
    "-vv",
    "--verbose",
    "-l",
    "--list",
    "--show-current",
})
_GIT_SAFE_TAG_FLAGS: frozenset[str] = frozenset({"-l", "--list", "-n"})
_SHELL_META_RE = re.compile(r"[;&|`$<>\r\n]")
_WINDOWS_STRICT_META_RE = re.compile(r"[;&|`$<>{}()%^!\r\n]")

_ELEVATION_BINS: frozenset[str] = frozenset({"sudo", "su", "runas", "gsudo"})
_DISK_DESTRUCTIVE_BINS: frozenset[str] = frozenset({"format-volume", "clear-disk", "initialize-disk", "diskpart"})
_DELETE_BINS: frozenset[str] = frozenset({"rm", "remove-item", "ri", "del", "erase", "rd", "rmdir"})
_START_PROCESS_BINS: frozenset[str] = frozenset({"start-process", "saps", "start"})

_POSIX_SHELL_BINS: frozenset[str] = frozenset({"sh", "bash", "zsh", "dash"})
_PS_SHELL_BINS: frozenset[str] = frozenset({"powershell", "pwsh"})
_PS_VALUE_OPT_FULL: tuple[str, ...] = (
    "-executionpolicy",
    "-windowstyle",
    "-inputformat",
    "-outputformat",
    "-workingdirectory",
    "-configurationname",
    "-settingsfile",
    "-custompipename",
    "-version",
)
_PS_VALUE_OPT_ALIASES: frozenset[str] = frozenset({"-ep", "-if", "-of", "-wd"})
_PS_READONLY_SAFE_FLAGS: frozenset[str] = frozenset({
    "-noprofile",
    "-nop",
    "-nologo",
    "-nol",
    "-noninteractive",
    "-noni",
})
_CMD_READONLY_SAFE_FLAGS: frozenset[str] = frozenset({
    "/d",
    "/s",
    "/a",
    "/u",
    "/q",
    "/e:on",
    "/e:off",
    "/f:on",
    "/f:off",
})

_WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")
_WIN_EXT_DRIVE_RE = re.compile(r"^[\\/]{2}\?[\\/]([A-Za-z]:[\\/].*)$")
_WIN_EXT_UNC_RE = re.compile(r"^[\\/]{2}\?[\\/]unc[\\/](.+)$", re.I)
_WIN_DEVICE_ANY_RE = re.compile(r"^[\\/]{2}[.?][\\/]")
_WIN_DRIVE_ROOT_RE = re.compile(r"^[a-z]:/*(?:\*(?:\.\*)?|\.\*)?$", re.I)
_WIN_SYS_ROOT_RE = re.compile(
    r"^(?:(?:[a-z]:)?/(?:windows(?:/system32|/syswow64)?|program files(?: \(x86\))?|users)|"
    r"%(?:systemroot|windir|systemdrive|programfiles|programfiles\(x86\)|userprofile)%(?:/system32|/syswow64)?|"
    r"\$env:(?:systemroot|windir|systemdrive|userprofile)(?:/system32|/syswow64)?)$",
    re.I,
)
_POSIX_SYS_ROOTS: frozenset[str] = frozenset({
    "/",
    "/etc",
    "/private/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/boot",
    "/var",
    "/private/var",
    "/system",
    "/library",
    "/users",
    "/windows",
    "/windows/system32",
    "/windows/syswow64",
    "~",
    "$home",
    "${home}",
})
_CRITICAL_SYS_PREFIXES: tuple[str, ...] = (
    "/etc/",
    "/private/etc/",
    "/system/",
    "/windows/system32/",
    "/windows/syswow64/",
)


def _cmd_head(token: str) -> str:
    """Normalize a POSIX or Windows executable path to its lowercase bare command name."""
    raw = str(token or "").strip().strip("\"'")
    if not raw:
        return ""
    name = re.split(r"[\\/]", raw)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".com", ".ps1"):
        if name.endswith(ext) and len(name) > len(ext):
            name = name[: -len(ext)]
            break
    return name


def _is_windows_format_disk_cmd(raw_token: str) -> bool:
    """Match Windows disk formatter (``format``, ``format.com``, or system path) without hitting ``./scripts/format``."""
    cleaned = str(raw_token or "").strip().strip("\"'")
    if not cleaned:
        return False
    low = cleaned.replace("\\", "/").lower()
    if low in ("format", "format.com"):
        return True
    if re.fullmatch(r"(?:[a-z]:)?/windows/(?:system32|syswow64)/format(?:\.com)?", low):
        return True
    return False


def _strip_single_outer_quotes(text: str, *, backslash_escapes: bool = False) -> str:
    """Strip one balanced pair of outer quotes only if they wrap the entire string."""
    s = text.strip()
    if len(s) < 2 or s[0] not in ('"', "'") or s[-1] != s[0]:
        return s
    quote = s[0]
    i = 1
    n = len(s)
    while i < n:
        ch = s[i]
        if backslash_escapes and quote == '"' and ch == "\\" and i + 1 < n and s[i + 1] in ('"', "\\"):
            i += 2
            continue
        if quote == "'" and ch == "'" and i + 1 < n and s[i + 1] == "'":
            i += 2
            continue
        if ch == quote:
            if i == n - 1:
                inner = s[1:-1]
                if quote == '"' and backslash_escapes:
                    inner = inner.replace('\\"', '"')
                elif quote == "'":
                    inner = inner.replace("''", "'")
                return inner.strip()
            # Closing quote appeared before the end (e.g. '"a" && "b"'): do not strip.
            return s
        i += 1
    return s


def _has_unquoted_grouping_chars(text: str) -> bool:
    """Return True if *text* contains unquoted ``(``, ``)``, ``{``, or ``}``."""
    quote = ""
    esc = False
    for ch in text:
        if esc:
            esc = False
            continue
        if ch == "\\" and quote != "'":
            esc = True
            continue
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch in ("(", ")", "{", "}"):
            return True
    return False


_WINDOWS_PATH_CMD_BINS: frozenset[str] = frozenset({
    "del",
    "erase",
    "rd",
    "rmdir",
    "remove-item",
    "ri",
    "format",
    "format-volume",
    "clear-disk",
    "initialize-disk",
    "diskpart",
    "cmd",
    "powershell",
    "pwsh",
    "start-process",
    "saps",
    "runas",
    "gsudo",
    "dir",
    "type",
    "findstr",
    "get-childitem",
    "get-content",
    "get-location",
    "select-string",
    "test-path",
})


def _split_tokens_preserving_windows(seg: str) -> list[str]:
    """Tokenize a command segment while preserving Windows drive/UNC/env backslashes."""
    s = seg.strip()
    if not s:
        return []
    head_tokens = s.split()[:3]
    has_win_slash = "\\" in s and (
        bool(re.search(r"[A-Za-z]:\\", s))
        or "\\\\" in s
        or bool(re.search(r"\\[\w.-]+\.(?:exe|cmd|bat|com|ps1)\b", s, re.I))
        or bool(re.search(r"(?:%[A-Za-z0-9_()]+%|\$env:[A-Za-z0-9_]+)\\", s, re.I))
        or any(_cmd_head(tok) in _WINDOWS_PATH_CMD_BINS for tok in head_tokens)
    )
    if has_win_slash or os.name == "nt":
        try:
            parts = shlex.split(s, posix=False)
        except ValueError:
            parts = s.split()
        out: list[str] = []
        for p in parts:
            if not p:
                continue
            unq = _strip_single_outer_quotes(p, backslash_escapes=False)
            if unq == p and '\\"' in p:
                unq = _strip_single_outer_quotes(p, backslash_escapes=True)
            out.append(unq)
        return out
    try:
        return shlex.split(s, posix=True)
    except ValueError:
        return s.split()


def _is_ps_command_flag(flag: str) -> bool:
    f = flag.lower().split(":", 1)[0]
    return f.startswith("-c") and "-command".startswith(f) and not f.startswith(("-conf", "-cu"))


def _is_ps_encoded_flag(flag: str) -> bool:
    f = flag.lower().split(":", 1)[0]
    return f in ("-e", "-ec") or (len(f) >= 3 and f.startswith("-en") and "-encodedcommand".startswith(f))


def _is_ps_value_opt(flag: str) -> bool:
    f = flag.lower()
    if ":" in f:
        return False  # Colon-attached value is already inside this single token
    if f in _PS_VALUE_OPT_ALIASES:
        return True
    if not f.startswith("-") or len(f) < 2:
        return False
    # PowerShell matches unambiguous option prefixes (e.g. -Exec, -Win, -v, -Conf)
    if f.startswith("-e") and len(f) == 2:
        return False  # -e is -EncodedCommand
    if f.startswith("-c") and not f.startswith(("-conf", "-cu")):
        return False  # -c / -co is -Command
    return any(full.startswith(f) for full in _PS_VALUE_OPT_FULL)


def _decode_ps_encoded_command(payload: str) -> str:
    raw = str(payload or "").strip().strip("\"'")
    if not raw:
        return ""
    padded = raw + ("=" * ((4 - len(raw) % 4) % 4))
    try:
        decoded = base64.b64decode(padded, validate=False)
        return decoded.decode("utf-16le", errors="replace").lstrip("\ufeff").strip()
    except Exception:  # noqa: BLE001
        return ""


def _scan_shell_tokens_with_offsets(command: str, *, backslash_escapes: bool = False) -> list[tuple[str, int, int]]:
    """Tokenize with start/end offsets (quote-aware) for exact remainder slicing."""
    out: list[tuple[str, int, int]] = []
    i = 0
    n = len(command)
    while i < n:
        while i < n and command[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        quote = ""
        while i < n:
            ch = command[i]
            if quote:
                if backslash_escapes and quote == '"' and ch == "\\" and i + 1 < n and command[i + 1] == '"':
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
                i += 1
                continue
            if ch in ('"', "'"):
                quote = ch
                i += 1
                continue
            if ch.isspace():
                break
            i += 1
        out.append((command[start:i], start, i))
    return out


def _unwrap_cmd_rest(rest_after_cmd: str, *, for_readonly: bool) -> tuple[str, str | None]:
    """Parse ``cmd.exe`` switches (including attached ``/d/s/c"..."``) and extract inner command."""
    s = rest_after_cmd.lstrip()
    i = 0
    n = len(s)
    saw_s = False
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n or s[i] != "/":
            return "", None
        m = re.match(r"/([a-z])(?::([^\s/\"']+))?", s[i:], re.I)
        if not m:
            return "", None
        letter = m.group(1).lower()
        full_flag = m.group(0).lower()
        next_pos = i + m.end()
        if letter in ("c", "k") and m.group(2) is None:
            if for_readonly:
                if letter == "k":
                    return "", None
                # Require whitespace between /c and payload for read-only auto-allow
                if next_pos < n and not s[next_pos].isspace():
                    return "", None
            rest = s[next_pos:].strip()
            if not rest:
                return "", None
            if for_readonly:
                unq = _strip_single_outer_quotes(rest, backslash_escapes=False)
                if _WINDOWS_STRICT_META_RE.search(unq):
                    return "", None
                return unq, "cmd"
            if saw_s and len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
                return rest[1:-1].strip(), "cmd"
            unq = _strip_single_outer_quotes(rest, backslash_escapes=False)
            if unq == rest and '\\"' in rest:
                unq = _strip_single_outer_quotes(rest, backslash_escapes=True)
            # Handle cmd /c""format C:"" double-wrapped quotes
            while len(unq) >= 4 and unq.startswith('""') and unq.endswith('""'):
                unq = unq[2:-2].strip()
            return unq, "cmd"
        if for_readonly and full_flag not in _CMD_READONLY_SAFE_FLAGS:
            return "", None
        if letter == "s":
            saw_s = True
        i = next_pos
    return "", None


def unwrap_shell_command(command: str, *, for_readonly: bool = False) -> tuple[str, str | None]:
    """Unwrap one outer POSIX (``sh -c``) or Windows (``cmd /c``, ``powershell -Command``) wrapper.

    Returns ``(inner_command, kind)`` where *kind* is ``"posix"``, ``"cmd"``,
    ``"powershell"``, ``"powershell_encoded"``, or ``None`` when not wrapped.
    When ``for_readonly=True``, strictly refuses encoded commands, ``cmd /k``,
    ``cmd /v:on``, ``-ExecutionPolicy``, ``-NoExit``, and any Windows
    metacharacters in the unwrapped payload.
    """
    s = (command or "").strip()
    if not s:
        return s, None
    toks = _scan_shell_tokens_with_offsets(s, backslash_escapes=False)
    if len(toks) < 2:
        return s, None

    head = _cmd_head(toks[0][0])

    # 1. POSIX shell wrapper: sh/bash/zsh/dash [flags...] -c / -lc '<cmd>' [$0 ...]
    if head in _POSIX_SHELL_BINS:
        idx = 1
        while idx < len(toks):
            raw_tok = toks[idx][0]
            is_c_flag = raw_tok in ("-c", "-lc", "--command") or (
                not for_readonly
                and raw_tok.startswith("-")
                and not raw_tok.startswith("--")
                and "c" in raw_tok[1:]
                and raw_tok[1:].isalpha()
            )
            if is_c_flag:
                rest = s[toks[idx][2] :].strip()
                if not rest:
                    return s, None
                try:
                    parsed = shlex.split(rest, posix=True)
                except ValueError:
                    return (s, None) if for_readonly else (rest, "posix")
                if not parsed:
                    return s, None
                if len(parsed) == 1:
                    return parsed[0].strip(), "posix"
                # Standard POSIX `sh -c '<script>' <arg0> ...`: parsed[0] is the script
                return (s, None) if for_readonly else (parsed[0].strip(), "posix")
            if for_readonly:
                if raw_tok in ("-l", "--login"):
                    idx += 1
                    continue
                return s, None
            if raw_tok in ("-o", "+o"):
                idx += 2
                continue
            if raw_tok.startswith(("-", "+")) and raw_tok not in ("-", "--"):
                idx += 1
                continue
            break
        return s, None

    # 2. Windows cmd.exe wrapper: cmd [/d] [/s] /c <cmd>
    if head == "cmd":
        rest_after_cmd = s[toks[0][2] :]
        inner, kind = _unwrap_cmd_rest(rest_after_cmd, for_readonly=for_readonly)
        if kind is not None:
            return inner, kind
        return s, None

    # 3. PowerShell / pwsh wrapper: powershell [-NoProfile ...] -Command <cmd> / -EncodedCommand <b64>
    if head in _PS_SHELL_BINS:
        idx = 1
        while idx < len(toks):
            raw_flag = toks[idx][0]
            flag = raw_flag.lower()
            flag_base, has_colon, colon_val = flag.partition(":")
            if flag_base in ("-file", "-f") or (len(flag_base) >= 3 and "-file".startswith(flag_base)):
                return s, None
            if _is_ps_encoded_flag(flag):
                if for_readonly:
                    return s, None
                payload = raw_flag.split(":", 1)[1] if has_colon else (toks[idx + 1][0] if idx + 1 < len(toks) else "")
                decoded = _decode_ps_encoded_command(payload)
                return (decoded, "powershell_encoded") if decoded else (s, None)
            if _is_ps_command_flag(flag):
                rest = (raw_flag.split(":", 1)[1] + " " + s[toks[idx][2] :]).strip() if has_colon else s[toks[idx][2] :].strip()
                if not rest or rest == "-":
                    return s, None
                unq = _strip_single_outer_quotes(rest, backslash_escapes=False)
                if unq == rest and '\\"' in rest:
                    unq = _strip_single_outer_quotes(rest, backslash_escapes=True)
                if for_readonly and _WINDOWS_STRICT_META_RE.search(unq):
                    return s, None
                return unq, "powershell"
            if has_colon:
                if for_readonly:
                    return s, None
                del colon_val
                idx += 1
                continue
            if _is_ps_value_opt(flag):
                if for_readonly:
                    return s, None
                idx += 2
                continue
            if flag.startswith("-"):
                if for_readonly and flag not in _PS_READONLY_SAFE_FLAGS:
                    return s, None
                idx += 1
                continue
            # Positional command without explicit -Command flag (e.g. `pwsh "git status"`)
            if for_readonly:
                return s, None
            rest = s[toks[idx][1] :].strip()
            unq = _strip_single_outer_quotes(rest, backslash_escapes=False)
            if unq == rest and '\\"' in rest:
                unq = _strip_single_outer_quotes(rest, backslash_escapes=True)
            return unq, "powershell"
        return s, None

    return s, None


def _split_shell_segments_impl(command: str, *, windows_quoting: bool = False) -> list[str]:
    """Split compound shell command on unquoted ``;``, ``&&``, ``||``, ``|``, ``&``, ``\\r``, or ``\\n``."""
    segs: list[str] = []
    buf: list[str] = []
    quote = ""
    esc = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if esc:
            buf.append(ch)
            esc = False
            i += 1
            continue
        if not windows_quoting and ch == "\\" and quote != "'":
            buf.append(ch)
            esc = True
            i += 1
            continue
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n", "\r"):
            seg = "".join(buf).strip()
            if seg:
                segs.append(seg)
            buf.clear()
            i += 1
            continue
        if ch in ("&", "|"):
            if i + 1 < n and command[i + 1] == ch:
                seg = "".join(buf).strip()
                if seg:
                    segs.append(seg)
                buf.clear()
                i += 2
                continue
            if ch == "|":
                seg = "".join(buf).strip()
                if seg:
                    segs.append(seg)
                buf.clear()
                i += 1
                continue
            # Split single '&' separator, while preserving redirections like 2>&1 / <&0 / &>file
            prev = command[i - 1] if i > 0 else ""
            nxt = command[i + 1] if i + 1 < n else ""
            if prev not in (">", "<") and nxt != ">":
                seg = "".join(buf).strip()
                if seg:
                    segs.append(seg)
                buf.clear()
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segs.append(tail)
    return segs


def split_shell_segments(command: str) -> list[str]:
    """Split compound shell command on unquoted ``;``, ``&&``, ``||``, ``|``, ``\\r``, or ``\\n``."""
    return _split_shell_segments_impl(command, windows_quoting=False)


def _extract_balanced_enclosures(text: str) -> list[str]:
    """Extract inner text of balanced ``$(...)``, ``<(...)``, ``>(...)``, ``(...)``, ``{...}``, and backticks."""
    out: list[str] = []
    n = len(text)
    i = 0
    quote = ""
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "`":
            end = text.find("`", i + 1)
            if end != -1:
                inner = text[i + 1 : end].strip()
                if inner:
                    out.append(inner)
                i = end + 1
                continue
            i += 1
            continue
        if ch in ("(", "{"):
            close = ")" if ch == "(" else "}"
            depth = 1
            j = i + 1
            inner_q = ""
            while j < n and depth > 0:
                c2 = text[j]
                if inner_q:
                    if c2 == inner_q:
                        inner_q = ""
                elif c2 in ("'", '"'):
                    inner_q = c2
                elif c2 == ch:
                    depth += 1
                elif c2 == close:
                    depth -= 1
                j += 1
            if depth == 0:
                inner = text[i + 1 : j - 1].strip()
                if inner:
                    out.append(inner)
            i += 1
            continue
        i += 1
    return out


def _deobfuscate_shell_variant(seg: str, kind: str | None) -> list[str]:
    """Generate de-obfuscated variants (cmd ``^`` / ``""``, PowerShell backtick, line continuations)."""
    out: list[str] = []
    # Collapse POSIX backslash and PowerShell backtick line continuations
    if "\\\n" in seg or "\\\r" in seg or "`\n" in seg or "`\r" in seg:
        joined = re.sub(r"[\\`]\r?\n", " ", seg)
        if joined != seg:
            out.append(joined)
    # cmd.exe caret escape (^format, g^it, ^-f, ^+HEAD)
    if "^" in seg and (
        kind == "cmd"
        or re.search(r"(?:^|[\s\"'/\\-])\^[A-Za-z+-]|[A-Za-z]\^[A-Za-z]", seg)
    ):
        de_caret = re.sub(r"\^([A-Za-z0-9_./\\:+-])", r"\1", seg)
        if de_caret != seg:
            out.append(de_caret)
    # PowerShell backtick escape (`format, g`it, `-f, `+HEAD, C:`\)
    if "`" in seg and (
        kind in ("powershell", "powershell_encoded")
        or re.search(r"(?:^|[\s\"'/\\:-])`[A-Za-z\\+-]|[A-Za-z]`[A-Za-z]", seg)
    ):
        de_tick = re.sub(r"`([A-Za-z0-9_./\\:+-])", r"\1", seg)
        if de_tick != seg:
            out.append(de_tick)
    # cmd.exe inline empty quotes (d""el, r""unas, g""it)
    if '""' in seg:
        de_q = re.sub(r'(?<=[A-Za-z0-9_./\\-])""(?=[A-Za-z0-9_./\\-])', "", seg)
        if de_q != seg:
            out.append(de_q)
    return out


def _expand_commands_and_segments(command: str) -> tuple[list[str], list[str]]:
    """Expand nested shell wrappers, subshells, enclosures, and compound segments (bounded)."""
    commands: list[str] = []
    segments: list[str] = []
    queue: list[tuple[str, str | None, int]] = [(command, None, 0)]
    seen_cmds: set[str] = set()
    seen_segs: set[str] = set()
    max_depth = 6
    max_items = 96

    def _enqueue(text: str, k: str | None, d: int) -> None:
        t = text.strip()
        if t and d <= max_depth and t not in seen_cmds and len(commands) + len(queue) < max_items * 2:
            queue.append((t, k, d))

    while queue and len(commands) < max_items:
        cur, kind, depth = queue.pop(0)
        cur_s = cur.strip()
        if not cur_s or cur_s in seen_cmds:
            continue
        seen_cmds.add(cur_s)
        commands.append(cur_s)

        for alt in _deobfuscate_shell_variant(cur_s, kind):
            _enqueue(alt, kind, depth + 1)

        if depth < max_depth:
            inner, inner_kind = unwrap_shell_command(cur_s, for_readonly=False)
            if inner_kind is not None and inner:
                _enqueue(inner, inner_kind, depth + 1)
            # Extract balanced subshells/scriptblocks BEFORE splitting so `echo $(sudo id; true)` works
            for enc in _extract_balanced_enclosures(cur_s):
                _enqueue(enc, kind, depth + 1)
            # Handle PowerShell call operator `&('format') C:` -> `format C:`
            m_call = re.match(r"^[&.]\s*\(\s*['\"]([^'\"]+)['\"]\s*\)\s*(.*)$", cur_s, re.S)
            if m_call:
                _enqueue(f"{m_call.group(1)} {m_call.group(2)}", kind, depth + 1)

        seg_lists = [_split_shell_segments_impl(cur_s, windows_quoting=False)]
        if '\\"' in cur_s or "\\" in cur_s or kind in ("cmd", "powershell", "powershell_encoded") or os.name == "nt":
            seg_lists.append(_split_shell_segments_impl(cur_s, windows_quoting=True))

        for seg_list in seg_lists:
            for seg in seg_list:
                if seg not in seen_segs:
                    seen_segs.add(seg)
                    segments.append(seg)
                if depth < max_depth:
                    inner_seg, seg_kind = unwrap_shell_command(seg, for_readonly=False)
                    if seg_kind is not None and inner_seg:
                        _enqueue(inner_seg, seg_kind, depth + 1)
                    for alt_seg in _deobfuscate_shell_variant(seg, kind):
                        _enqueue(alt_seg, kind, depth + 1)
                    # Unwrap `eval "<cmd>"`, `env -S "<cmd>"`, `xargs ... <cmd>`, and `find ... -exec <cmd> ;`
                    toks = _split_tokens_preserving_windows(seg)
                    if toks:
                        h0 = _cmd_head(toks[0])
                        if h0 == "eval" and len(toks) >= 2:
                            _enqueue(" ".join(toks[1:]), kind, depth + 1)
                        elif h0 == "env":
                            for idx_e, tok_e in enumerate(toks[1:], 1):
                                if tok_e in ("-S", "--split-string") and idx_e + 1 < len(toks):
                                    _enqueue(" ".join(toks[idx_e + 1 :]), kind, depth + 1)
                                    break
                                if tok_e.startswith("--split-string="):
                                    _enqueue(tok_e.split("=", 1)[1], kind, depth + 1)
                                    break
                        elif h0 == "xargs":
                            idx_x = 1
                            while idx_x < len(toks) and toks[idx_x].startswith("-"):
                                opt_x = toks[idx_x]
                                idx_x += 1
                                if opt_x == "--":
                                    break
                                if opt_x in ("-I", "-L", "-n", "-P", "-s", "-d", "-E", "-R", "-J") and idx_x < len(toks):
                                    idx_x += 1
                            if idx_x < len(toks):
                                _enqueue(" ".join(toks[idx_x:]), kind, depth + 1)
                        elif h0 == "find":
                            for idx_f, tok_f in enumerate(toks[1:], 1):
                                if tok_f in ("-exec", "-execdir", "-ok", "-okdir") and idx_f + 1 < len(toks):
                                    cmd_parts: list[str] = []
                                    for sub_t in toks[idx_f + 1 :]:
                                        if sub_t in (";", "+", r"\;"):
                                            break
                                        cmd_parts.append(sub_t)
                                    if cmd_parts:
                                        _enqueue(" ".join(cmd_parts), kind, depth + 1)
    return commands, segments


def _strip_wrappers(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in _SHELL_KEYWORDS or tok in ("&", "."):
            idx += 1
            continue
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            idx += 1
            continue
        head = _cmd_head(tok)
        if head in _WRAPPER_BINS:
            idx += 1
            val_opts = _WRAPPER_VALUE_OPTS.get(head, frozenset())
            while idx < len(tokens) and tokens[idx].startswith("-"):
                opt = tokens[idx]
                idx += 1
                if opt == "--":
                    break
                if opt in val_opts and idx < len(tokens):
                    idx += 1
            if head == "timeout" and idx < len(tokens):
                # Skip mandatory duration operand (e.g. "5", "10s", "2m").
                idx += 1
            continue
        break
    return tokens[idx:]


def _is_catastrophic_delete_target(raw_arg: str) -> bool:
    """Return True if *raw_arg* targets a drive root or OS system directory."""
    arg = str(raw_arg or "").strip().strip("\"'")
    if not arg:
        return False
    # PowerShell accepts comma-separated path lists (e.g. `Remove-Item C:\Windows,.\x`)
    if "," in arg and not arg.startswith("-"):
        return any(_is_catastrophic_delete_target(part) for part in arg.split(",") if part.strip())
    # Handle PowerShell parameter syntax like -Path:C:\, -Pa:C:\, -LiteralPath:"C:\Windows"
    if arg.startswith("-") and ":" in arg:
        key, _, val = arg.partition(":")
        klow = key.lower()
        if (len(klow) >= 3 and ("-path".startswith(klow) or "-literalpath".startswith(klow))) or klow == "-lp":
            return _is_catastrophic_delete_target(val)
        return False
    elif arg.startswith("-"):
        return False
    # Ignore cmd switches like /s, /q, /f, /p, /a:* (single-letter or /a:... switches)
    if re.fullmatch(r"/[a-z](?::[^\s]*)?", arg, re.I):
        return False

    norm = arg.replace("\\", "/")
    # Strip extended / device drive prefixes (\\?\, \\.\)
    norm = re.sub(r"^//[.?]/", "", norm)
    # Strip trailing wildcard suffix (/*, /*.*, \*.*) before normalizing
    if norm.lower().endswith("/*.*"):
        norm = norm[:-4] or "/"
    elif norm.endswith("/*"):
        norm = norm[:-2] or "/"
    elif norm.endswith(".*") and re.match(r"^[a-z]:/*\*\.\*$", norm, re.I):
        norm = norm[:3]

    # Normalize . and .. components
    m_drive = re.match(r"^([a-z]:)(/.*)?$", norm, re.I)
    if m_drive:
        drive = m_drive.group(1).lower()
        rest = m_drive.group(2) or "/"
        # Check raw drive wildcard like C:* or C:*.*
        if _WIN_DRIVE_ROOT_RE.match(norm.lower()):
            return True
        norm_rest = posixpath.normpath(rest)
        low = f"{drive}{norm_rest}" if norm_rest.startswith("/") else f"{drive}/{norm_rest}"
    elif norm.startswith("/"):
        low = posixpath.normpath(norm).lower()
    else:
        low = re.sub(r"/+", "/", norm).rstrip("/").lower()

    if low in _POSIX_SYS_ROOTS:
        return True
    if any(low.startswith(pref) for pref in _CRITICAL_SYS_PREFIXES):
        return True
    if re.match(r"^[a-z]:/windows/(?:system32|syswow64)/", low):
        return True
    if _WIN_DRIVE_ROOT_RE.match(low):
        return True
    if _WIN_SYS_ROOT_RE.match(low):
        return True
    return False


def _looks_like_windows_path(text: str) -> bool:
    s = str(text or "").strip()
    return (
        bool(_WIN_DRIVE_PATH_RE.match(s))
        or s.startswith(("\\\\", "//?/", "//./", "\\/"))
        or bool(_WIN_DEVICE_ANY_RE.match(s))
    )


def _classify_extended_win_path(text: str) -> tuple[bool, str]:
    """Classify Windows ``\\\\?\\`` / ``\\\\.\\`` paths.

    Returns ``(is_device_path, normalized_path)``. Only ``\\\\?\\<Drive>:\\...``
    and ``\\\\?\\UNC\\...`` (case-insensitive) map to regular files; every other
    ``\\\\?\\`` or ``\\\\.\\`` prefix is treated as a Win32 device namespace path.
    """
    s = str(text or "").strip()
    m_drive = _WIN_EXT_DRIVE_RE.match(s)
    if m_drive:
        return False, m_drive.group(1)
    m_unc = _WIN_EXT_UNC_RE.match(s)
    if m_unc:
        return False, "\\\\" + m_unc.group(1).replace("/", "\\")
    if _WIN_DEVICE_ANY_RE.match(s):
        return True, s
    return False, s


def _has_windows_ads(text: str) -> bool:
    """Detect NTFS Alternate Data Streams (e.g. ``file.txt:hidden`` or ``C:\\a\\b:ads``)."""
    is_dev, clean = _classify_extended_win_path(text)
    if is_dev or not clean:
        return False
    if len(clean) >= 2 and clean[0].isalpha() and clean[1] == ":":
        return ":" in clean[2:]
    return ":" in clean


def _strip_win_trailing_dots_spaces(parts: tuple[str, ...]) -> tuple[str, ...]:
    """Normalize Win32 silent stripping of trailing dots/spaces on non-root path components."""
    out: list[str] = []
    for idx, seg in enumerate(parts):
        if idx == 0 and (seg.endswith("\\") or ":" in seg or seg.startswith("\\\\")):
            out.append(seg)
            continue
        if seg in (".", ".."):
            out.append(seg)
            continue
        stripped = seg.rstrip(". ")
        out.append(stripped if stripped else seg)
    return tuple(out)


def _norm_windows_pure(target: str, workdir: str | None) -> PureWindowsPath:
    _is_dev, clean_t = _classify_extended_win_path(target)
    clean_t = clean_t.replace("/", "\\")
    p_t = PureWindowsPath(clean_t)
    if workdir and not p_t.is_absolute() and not p_t.drive and not clean_t.startswith("\\"):
        _wd_dev, clean_w = _classify_extended_win_path(workdir)
        clean_w = clean_w.replace("/", "\\")
        combined = ntpath.normpath(ntpath.join(clean_w, clean_t))
    else:
        combined = ntpath.normpath(clean_t)
    pw = PureWindowsPath(combined)
    norm_parts = _strip_win_trailing_dots_spaces(pw.parts)
    return PureWindowsPath(*norm_parts) if norm_parts else pw


def _is_ambiguous_win_relative(target: str, *, windows_ctx: bool) -> bool:
    """Detect drive-relative (``C:foo``) or root-relative without drive (``\\Windows\\...``) paths."""
    if not windows_ctx:
        return False
    _is_dev, clean = _classify_extended_win_path(target)
    if not clean:
        return False
    # Drive-relative: `C:foo` (drive letter + colon, NOT followed by slash)
    if len(clean) >= 2 and clean[0].isalpha() and clean[1] == ":" and (len(clean) == 2 or clean[2] not in ("\\", "/")):
        return True
    # Root-relative without drive: starts with single backslash (not UNC `\\`)
    if clean.startswith("\\") and not clean.startswith("\\\\"):
        return True
    return False


class DefaultApprovalPolicy:
    """Config-driven deterministic ApprovalPolicy for headless task execution."""

    def __init__(
        self,
        *,
        deny_patterns: Sequence[str] = DEFAULT_DENY_PATTERNS,
        readonly_bins: Sequence[str] = (),
        extra_readonly_bins: Sequence[str] = (),
        allow_bins: Sequence[str] = (),
        allow_write_in_workdir: bool = True,
        allowed_write_roots: Sequence[str | Path] = (),
        protected_paths: Sequence[str | Path] = (),
        on_pending_hook: Any = None,
    ) -> None:
        self._deny_res = tuple(re.compile(p, re.I) for p in deny_patterns)
        self._custom_readonly_bins = bool(readonly_bins)
        base_ro = frozenset(str(b).lower() for b in readonly_bins) or DEFAULT_READONLY_BINS
        extra_ro = frozenset(str(b).lower() for b in extra_readonly_bins if str(b).strip())
        self._readonly_bins = base_ro | extra_ro
        self._allow_bins = frozenset(str(b).lower() for b in allow_bins)
        self._allow_write_in_workdir = bool(allow_write_in_workdir)
        self._allowed_write_roots = tuple(Path(p).expanduser() for p in allowed_write_roots if str(p).strip())
        self._protected_paths = tuple(Path(p).expanduser() for p in protected_paths if str(p).strip())
        self._protected_raw = tuple(str(p).strip() for p in protected_paths if str(p).strip())
        self._allowed_roots_raw = tuple(str(p).strip() for p in allowed_write_roots if str(p).strip())
        self._on_pending_hook = on_pending_hook

    @classmethod
    def from_config(cls, data: Mapping[str, Any] | None) -> DefaultApprovalPolicy:
        cfg = data if isinstance(data, Mapping) else {}
        deny = cfg.get("deny_patterns")
        ro = cfg.get("readonly_bins")
        extra_ro = cfg.get("extra_readonly_bins")
        allow = cfg.get("allow_bins")
        write_roots = cfg.get("allowed_write_roots")
        protected = cfg.get("protected_paths")
        return cls(
            deny_patterns=tuple(deny) if isinstance(deny, (list, tuple)) else DEFAULT_DENY_PATTERNS,
            readonly_bins=tuple(ro) if isinstance(ro, (list, tuple)) else (),
            extra_readonly_bins=tuple(extra_ro) if isinstance(extra_ro, (list, tuple)) else (),
            allow_bins=tuple(allow) if isinstance(allow, (list, tuple)) else (),
            allow_write_in_workdir=bool(cfg.get("allow_write_in_workdir", True)),
            allowed_write_roots=tuple(write_roots) if isinstance(write_roots, (list, tuple)) else (),
            protected_paths=tuple(protected) if isinstance(protected, (list, tuple)) else (),
        )

    @classmethod
    def from_yaml_file(cls, path: str | Path) -> DefaultApprovalPolicy:
        raw = yaml.safe_load(Path(path).expanduser().read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            return cls()
        return cls.from_config(raw)

    def _matches_deny(self, command: str) -> str | None:
        expanded_cmds, expanded_segs = _expand_commands_and_segments(command)
        for cand in expanded_cmds:
            for pat in self._deny_res:
                if pat.search(cand):
                    label = _DEFAULT_DENY_LABELS.get(pat.pattern, "configured deny pattern")
                    return f"blocked by deny rule: {label}"
        for seg in expanded_segs:
            tokens = _split_tokens_preserving_windows(seg)
            core = _strip_wrappers(tokens)
            if not core:
                continue
            head = _cmd_head(core[0])
            if head in _ELEVATION_BINS:
                return f"blocked by deny rule: {head}"
            if head in _DISK_DESTRUCTIVE_BINS or _is_windows_format_disk_cmd(core[0]):
                return f"blocked by deny rule: destructive disk command ({head})"
            if head in _START_PROCESS_BINS:
                rest_low = [t.lower() for t in core[1:]]
                for i, tok in enumerate(rest_low):
                    if tok.startswith("-") and ":" in tok:
                        k, _, v = tok.partition(":")
                        if len(k) >= 2 and "-verb".startswith(k) and v.strip("\"'") == "runas":
                            return "blocked by deny rule: Start-Process -Verb RunAs"
                    elif len(tok) >= 2 and tok.startswith("-") and "-verb".startswith(tok):
                        if i + 1 < len(rest_low) and rest_low[i + 1].strip("\"'") == "runas":
                            return "blocked by deny rule: Start-Process -Verb RunAs"
            if head in _DELETE_BINS:
                for arg in core[1:]:
                    if _is_catastrophic_delete_target(arg):
                        return f"blocked by deny rule: destructive root/system delete ({head})"
            if head == "git":
                rest = core[1:]
                sub_idx = 0
                while sub_idx < len(rest) and rest[sub_idx].startswith("-"):
                    opt = rest[sub_idx]
                    sub_idx += (
                        2
                        if opt in ("-C", "-c", "--git-dir", "--work-tree", "--config-env", "--exec-path")
                        else 1
                    )
                if sub_idx < len(rest) and rest[sub_idx].lower() == "push":
                    for arg in rest[sub_idx + 1 :]:
                        is_bundled_force = (
                            arg.startswith("-")
                            and not arg.startswith("--")
                            and len(arg) >= 2
                            and arg[1:].isalpha()
                            and "f" in arg[1:]
                        )
                        if (
                            is_bundled_force
                            or arg in (
                                "-f",
                                "--force",
                                "--force-with-lease",
                                "--force-if-includes",
                                "--mirror",
                                "--delete",
                                "-d",
                            )
                            or arg.startswith(("--force-with-lease=", "+", ":"))
                        ):
                            return "blocked by deny rule: git force/delete push"
        return None

    def _reads_protected_path(
        self,
        tokens: list[str],
        *,
        workdir: str | None = None,
        cwd: str | None = None,
    ) -> bool:
        """Return True if a read-only command targets (or searches across) any protected path."""
        if not self._protected_paths and not self._protected_raw:
            return False
        base_dir = cwd or workdir
        base_real: Path | None = None
        if base_dir and not (os.name != "nt" and _looks_like_windows_path(base_dir)):
            with contextlib.suppress(OSError):
                base_real = Path(base_dir).expanduser().resolve(strict=False)
        head = _cmd_head(tokens[0]) if tokens else ""
        dir_scan_bins = {"rg", "grep", "ag", "findstr", "select-string", "ls", "dir", "get-childitem"}

        candidates: list[str] = []
        for tok in tokens[1:]:
            if not tok:
                continue
            if tok.startswith("-"):
                if "=" in tok:
                    val = tok.split("=", 1)[1].strip()
                    if val:
                        candidates.append(val)
                continue
            candidates.append(tok)

        # Also catch implicit cwd inside a protected path (e.g. `cat env` with cwd=~/.config/dispatchd)
        if base_real is not None and self._is_protected(base_real):
            return True

        for raw_arg in candidates:
            s = raw_arg.strip().strip("\"'")
            if not s:
                continue
            win_ctx = os.name == "nt" or _looks_like_windows_path(s) or bool(base_dir and _looks_like_windows_path(base_dir))
            if os.name != "nt" and win_ctx:
                p_win = _norm_windows_pure(s, base_dir)
                for raw_prot in self._protected_raw:
                    if _looks_like_windows_path(raw_prot):
                        prot_win = _norm_windows_pure(raw_prot, None)
                        if p_win == prot_win or p_win.is_relative_to(prot_win):
                            return True
                        if head in dir_scan_bins and prot_win.is_relative_to(p_win):
                            return True
                continue
            try:
                p = Path(s).expanduser()
                if p.is_absolute():
                    cand_real = p.resolve(strict=False)
                elif base_real is not None:
                    cand_real = (base_real / p).resolve(strict=False)
                elif "/" in s or "\\" in s or s in (".", "..") or s.startswith("~"):
                    cand_real = p.resolve(strict=False)
                else:
                    continue
            except OSError:
                continue
            if self._is_protected(cand_real):
                return True
            if head in dir_scan_bins:
                for prot in self._protected_paths:
                    try:
                        prot_real = prot.resolve(strict=False)
                        if prot_real.is_relative_to(cand_real):
                            return True
                    except OSError:
                        continue
        return False

    def _is_simple_readonly(
        self,
        command: str,
        *,
        workdir: str | None = None,
        cwd: str | None = None,
    ) -> bool:
        text = command.strip()
        if not text:
            return False
        unwrapped, wrap_kind = unwrap_shell_command(text, for_readonly=True)
        if wrap_kind is not None:
            text = unwrapped
        if not text:
            return False
        if wrap_kind in ("cmd", "powershell") or os.name == "nt":
            if _WINDOWS_STRICT_META_RE.search(text):
                return False
        elif _SHELL_META_RE.search(text) or _has_unquoted_grouping_chars(text):
            return False
        tokens = _split_tokens_preserving_windows(text)
        if not tokens:
            return False
        if self._reads_protected_path(tokens, workdir=workdir, cwd=cwd):
            return False
        head = _cmd_head(tokens[0])
        args = tokens[1:]
        if head in self._readonly_bins:
            if head in ("rg", "ag"):
                for a in args:
                    if a in ("--pre", "--pre-glob", "--pager") or a.startswith(
                        ("--pre=", "--pre-glob=", "--pager=")
                    ):
                        return False
            return True
        if not self._custom_readonly_bins and head in WINDOWS_READONLY_BINS:
            if _WINDOWS_STRICT_META_RE.search(text):
                return False
            return True
        if head == "git":
            idx = 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                opt = tokens[idx]
                if opt == "-C":
                    idx += 2
                    continue
                if opt in ("--no-pager", "-P", "--literal-pathspecs"):
                    idx += 1
                    continue
                return False
            if idx >= len(tokens):
                return False
            sub = tokens[idx]
            if sub not in DEFAULT_SAFE_GIT_SUBS:
                return False
            sub_args = tokens[idx + 1 :]
            for a in sub_args:
                if a in ("--output", "-o", "--ext-diff", "--textconv") or a.startswith(("--output=", "-o")):
                    return False
            if sub == "branch":
                has_list = False
                for a in sub_args:
                    if a in ("-l", "--list"):
                        has_list = True
                        continue
                    if a in _GIT_SAFE_BRANCH_FLAGS or a.startswith(("--format=", "--sort=")):
                        continue
                    if a.startswith("-") or not has_list:
                        return False
                return True
            if sub == "tag":
                if not sub_args:
                    return True
                if sub_args[0] in _GIT_SAFE_TAG_FLAGS:
                    return all(
                        not a.startswith("-")
                        or a in _GIT_SAFE_TAG_FLAGS
                        or a.startswith(("--format=", "--sort="))
                        for a in sub_args
                    )
                return False
            return True
        return False

    def _is_allow_listed(self, command: str) -> bool:
        if not self._allow_bins:
            return False
        if os.name == "nt":
            if _WINDOWS_STRICT_META_RE.search(command):
                return False
        elif _SHELL_META_RE.search(command) or _has_unquoted_grouping_chars(command):
            return False
        tokens = _split_tokens_preserving_windows(command.strip())
        return bool(tokens) and _cmd_head(tokens[0]) in self._allow_bins

    def _is_protected(self, resolved: Path) -> bool:
        res_win = (
            PureWindowsPath(*_strip_win_trailing_dots_spaces(PureWindowsPath(str(resolved)).parts))
            if os.name == "nt"
            else None
        )
        for prot in self._protected_paths:
            try:
                _dev, clean_prot = _classify_extended_win_path(str(prot.resolve()))
                p_real = Path(clean_prot)
                if resolved == p_real or resolved.is_relative_to(p_real):
                    return True
                if res_win is not None:
                    prot_win = PureWindowsPath(*_strip_win_trailing_dots_spaces(PureWindowsPath(clean_prot).parts))
                    if res_win == prot_win or res_win.is_relative_to(prot_win):
                        return True
            except OSError:
                continue
        return False

    def _decide_write_windows_pure(
        self,
        target: str,
        *,
        mode: str,
        workdir: str | None,
    ) -> ApprovalDecision:
        p_win = _norm_windows_pure(target, workdir)
        # Infer simulated Windows profile root if target/workdir sits under `<Drive>:\Users\<user>`
        inferred_home: str | None = None
        for probe in (workdir or "", str(p_win)):
            m_home = re.match(r"^([A-Za-z]:\\Users\\[^\\]+)", probe.replace("/", "\\"), re.I)
            if m_home:
                inferred_home = m_home.group(1)
                break
        for raw_prot in self._protected_raw:
            cand_prot = raw_prot
            if raw_prot.startswith(("~/", "~\\")) and inferred_home:
                cand_prot = inferred_home + "\\" + raw_prot[2:].replace("/", "\\")
            if _looks_like_windows_path(cand_prot):
                prot_win = _norm_windows_pure(cand_prot, None)
                if p_win == prot_win or p_win.is_relative_to(prot_win):
                    return ApprovalDecision(
                        "ask",
                        "protected path requires explicit confirmation",
                        tier="protected",
                        must_escalate=True,
                    )
        if mode == "bypassPermissions":
            return ApprovalDecision("allow", "permission mode: bypassPermissions", tier="mode")
        if self._allow_write_in_workdir and workdir and _looks_like_windows_path(workdir):
            wd_win = _norm_windows_pure(workdir, None)
            if p_win == wd_win or p_win.is_relative_to(wd_win):
                return ApprovalDecision("allow", "write inside task workdir", tier="workdir")
        for raw_root in self._allowed_roots_raw:
            if _looks_like_windows_path(raw_root):
                root_win = _norm_windows_pure(raw_root, None)
                if p_win == root_win or p_win.is_relative_to(root_win):
                    return ApprovalDecision("allow", "write inside configured allowed_write_roots", tier="policy")
        return ApprovalDecision("ask", "write outside task workdir requires approval", tier="escalate")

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
        del task, metadata
        cmd = str(command or "").strip()
        if deny_reason := self._matches_deny(cmd):
            return ApprovalDecision("deny", deny_reason, tier="hard_deny")
        if mode == "bypassPermissions":
            return ApprovalDecision("allow", "permission mode: bypassPermissions", tier="mode")
        if mode == "plan":
            if self._is_simple_readonly(cmd, workdir=workdir, cwd=cwd):
                return ApprovalDecision("allow", "read-only command in plan mode", tier="readonly")
            return ApprovalDecision("deny", "permission mode: plan (read-only)", tier="mode")
        if self._is_simple_readonly(cmd, workdir=workdir, cwd=cwd):
            return ApprovalDecision("allow", "read-only command", tier="readonly")
        if self._is_allow_listed(cmd):
            return ApprovalDecision("allow", "configured allow_bins command", tier="policy")
        return ApprovalDecision("ask", "command requires approval", tier="escalate")

    def decide_write(
        self,
        task: Any,
        path: str,
        *,
        mode: str = "default",
        workdir: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ApprovalDecision:
        del task, metadata
        target = str(path or "").strip()
        if not target:
            return ApprovalDecision("ask", "empty target path", tier="escalate")
        if mode == "plan":
            return ApprovalDecision("deny", "permission mode: plan (read-only)", tier="mode")

        windows_ctx = os.name == "nt" or _looks_like_windows_path(target) or bool(
            workdir and _looks_like_windows_path(workdir)
        )
        if windows_ctx:
            is_dev, clean_target = _classify_extended_win_path(target)
            if is_dev:
                return ApprovalDecision(
                    "ask",
                    "Windows device path requires explicit confirmation",
                    tier="protected",
                    must_escalate=True,
                )
            if _has_windows_ads(target):
                return ApprovalDecision(
                    "ask",
                    "alternate data stream path requires explicit confirmation",
                    tier="protected",
                    must_escalate=True,
                )
            if _is_ambiguous_win_relative(target, windows_ctx=True):
                return ApprovalDecision(
                    "ask",
                    "ambiguous Windows drive-relative or root-relative path requires confirmation",
                    tier="protected",
                    must_escalate=True,
                )
        else:
            clean_target = target

        # Support pure Windows path validation even when evaluated on POSIX hosts
        if os.name != "nt" and windows_ctx:
            return self._decide_write_windows_pure(target, mode=mode, workdir=workdir)

        clean_workdir = _classify_extended_win_path(workdir)[1] if (workdir and windows_ctx) else workdir
        try:
            p_raw = Path(clean_target).expanduser()
            wd_real = (
                Path(_classify_extended_win_path(str(Path(clean_workdir).expanduser().resolve()))[1])
                if clean_workdir
                else None
            )
            p_real = Path(
                _classify_extended_win_path(
                    str((wd_real / p_raw).resolve() if (wd_real and not p_raw.is_absolute()) else p_raw.resolve())
                )[1]
            )
        except OSError:
            return ApprovalDecision("ask", "cannot resolve target path", tier="escalate")
        if self._is_protected(p_real):
            return ApprovalDecision("ask", "protected path requires explicit confirmation", tier="protected", must_escalate=True)
        if mode == "bypassPermissions":
            return ApprovalDecision("allow", "permission mode: bypassPermissions", tier="mode")
        if self._allow_write_in_workdir and wd_real is not None and p_real.is_relative_to(wd_real):
            return ApprovalDecision("allow", "write inside task workdir", tier="workdir")
        for root in self._allowed_write_roots:
            try:
                r_real = Path(_classify_extended_win_path(str(root.resolve()))[1])
                if p_real.is_relative_to(r_real):
                    return ApprovalDecision("allow", "write inside configured allowed_write_roots", tier="policy")
            except OSError:
                continue
        return ApprovalDecision("ask", "write outside task workdir requires approval", tier="escalate")

    def on_pending(self, task: Any, request: Mapping[str, Any]) -> Any:
        if callable(self._on_pending_hook):
            return self._on_pending_hook(task, request)
        return None


def load_approval_policy(source: str | Path | Mapping[str, Any] | None) -> DefaultApprovalPolicy:
    """Build a DefaultApprovalPolicy from a YAML file path, mapping, or defaults."""
    if source is None:
        return DefaultApprovalPolicy()
    if isinstance(source, Mapping):
        return DefaultApprovalPolicy.from_config(source)
    return DefaultApprovalPolicy.from_yaml_file(source)
