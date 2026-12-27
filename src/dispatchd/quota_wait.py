"""Provider quota-exhaustion detection, reset-time parsing, and auto-resume."""

from __future__ import annotations

import datetime as dt
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("dispatchd.quota_wait")

DEFAULT_TZ = "UTC"
MARGIN_S = 120.0
FALLBACK_S = (30 * 60, 60 * 60, 2 * 3600, 4 * 3600)
MAX_AHEAD_S = 8 * 86400
MAX_RESUMES = 6
TEXT_LIMIT = 600

PROVIDER_LABEL = {"claude": "Claude", "codex": "Codex", "gemini": "Gemini"}
WINDOW_LABEL = {"five_hour": "5-hour window", "seven_day": "weekly window", "daily": "daily window", "usage": "quota"}


def enabled() -> bool:
    return (os.environ.get("DISPATCHD_QUOTA_RESUME") or "on").strip().lower() not in (
        "off",
        "0",
        "false",
        "no",
    )


@dataclass
class Hit:
    provider: str
    window: str
    resets_at: float | None
    text: str
    source: str = "text"

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "window": self.window,
            "resets_at": self.resets_at,
            "text": self.text,
            "source": self.source,
        }


_CLAUDE = [
    re.compile(r"\b(?:you['’]ve|you have)\s+hit\s+your\s+(?P<win>[\w\- ]{0,24}?)\s*limit\b", re.I),
    re.compile(r"claude(?: ai)? usage limit reached", re.I),
    re.compile(r"\b(?P<win>5-hour|five-hour|weekly|opus weekly|sonnet weekly|session)\s+limit\s+reached", re.I),
]
_CODEX = [
    re.compile(r"usage_?limit_?(?:exceeded|reached)", re.I),
    re.compile(r"usageLimitExceeded"),
    re.compile(r"\byou['’]ve hit your usage limit", re.I),
]
_GEMINI = [
    re.compile(r"(?:you(?:['’]ve| have)\s+)?exhausted your (?:capacity|quota)", re.I),
    re.compile(r"quota will reset", re.I),
    re.compile(r"RESOURCE_EXHAUSTED"),
    re.compile(r"(?:exceeded your current quota|quota exceeded)", re.I),
]
_ALL = [("claude", p) for p in _CLAUDE] + [("codex", p) for p in _CODEX] + [("gemini", p) for p in _GEMINI]
_STRONG = [("claude", _CLAUDE[0]), ("claude", _CLAUDE[1]), ("codex", _CODEX[2]), ("gemini", _GEMINI[0])]
_TAIL_OK = re.compile(r"\s*[.!。]?\s*$|.*\b(?:resets?|try again|upgrade)\b|\|\d{10,13}", re.I | re.S)
TAIL_CHARS = 200
_LEAD_OK = re.compile(r"\s*(?:(?:API\s+)?Error(?:\s*\d{3})?\s*[:：]\s*)?", re.I)


def _window(word: str, text: str) -> str:
    w = (word or "").lower()
    low = text.lower()
    if "5-hour" in w or "five" in w or "session" in w or "5-hour" in low or "5 hour" in low:
        return "five_hour"
    if "week" in w or "weekly" in low:
        return "seven_day"
    if "daily" in low or "per day" in low:
        return "daily"
    return "usage"


def _epoch(v: Any, now: float) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x > 1e12:
        x /= 1000.0
    return x if now - 600 <= x <= now + MAX_AHEAD_S else None


_MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        1,
    )
}
_RESETS = re.compile(
    r"resets?\s+(?:at\s+|on\s+)?(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:(?P<year>\d{4}),?\s+)?"
    r"(?:at\s+)?)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?(?:\s*\((?P<tz>[A-Za-z_]+(?:/[A-Za-z_]+)*)\))?",
    re.I,
)
_AT = re.compile(
    r"try again (?:at|after)\s+(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:(?P<year>\d{4}),?\s+)?)?"
    r"(?P<h>\d{1,2}):(?P<m>\d{2})\s*(?P<ap>am|pm)?",
    re.I,
)
_IN = re.compile(
    r"(?:try again|retry|reset|resets)\s+(?:in|after)\s+(?P<span>(?:\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|h|"
    r"minutes?|mins?|m|seconds?|secs?|s)(?![a-z])[\s,]*(?:and\s+)?)+)",
    re.I,
)
_PIPE = re.compile(r"usage limit reached\|(\d{10,13})", re.I)
_UNIT = re.compile(r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])", re.I)


def _zone(name: str | None, default_tz: str = DEFAULT_TZ) -> dt.tzinfo:
    target = (name or default_tz or "UTC").strip()
    if target.upper() in ("UTC", "GMT", "Z"):
        return dt.timezone.utc
    try:
        return ZoneInfo(target)
    except (ZoneInfoNotFoundError, ValueError):
        return dt.timezone.utc


def _clock(m: re.Match[str], now: float, *, need_marker: bool, default_tz: str) -> float | None:
    h = int(m.group("h"))
    mi = int(m.group("m") or 0)
    ap = (m.group("ap") or "").lower()
    if need_marker and not ap and m.group("m") is None:
        return None
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap == "pm" else 0)
    if h > 23 or mi > 59:
        return None
    tz = _zone(m.groupdict().get("tz"), default_tz=default_tz)
    base = dt.datetime.fromtimestamp(now, tz)
    mon = (m.group("mon") or "").lower()[:3]
    if mon:
        if mon not in _MONTHS:
            return None
        year = int(m.group("year") or base.year)
        try:
            cand = dt.datetime(year, _MONTHS[mon], int(m.group("day")), h, mi, tzinfo=tz)
        except ValueError:
            return None
        if not m.group("year") and cand.timestamp() < now - 86400:
            cand = cand.replace(year=year + 1)
    else:
        cand = base.replace(hour=h, minute=mi, second=0, microsecond=0)
        if cand.timestamp() < now - 600:
            cand += dt.timedelta(days=1)
    x = cand.timestamp()
    return x if now - 600 <= x <= now + MAX_AHEAD_S else None


def parse_reset(text: str, now: float | None = None, *, default_tz: str = DEFAULT_TZ) -> float | None:
    """Parse provider quota reset timestamp (epoch seconds) across Claude, Codex, and Gemini."""
    now = time.time() if now is None else now
    if not text:
        return None
    m = _PIPE.search(text)
    if m:
        return _epoch(m.group(1), now)
    m = _RESETS.search(text)
    if m:
        x = _clock(m, now, need_marker=True, default_tz=default_tz)
        if x is not None:
            return x
    m = _AT.search(text)
    if m:
        x = _clock(m, now, need_marker=False, default_tz=default_tz)
        if x is not None:
            return x
    m = _IN.search(text)
    if m:
        secs = 0.0
        for n, u in _UNIT.findall(m.group("span")):
            u = u.lower()
            mul = 86400 if u.startswith("d") else 3600 if u.startswith("h") else 60 if u.startswith("m") else 1
            secs += float(n) * mul
        if 0 < secs <= MAX_AHEAD_S:
            return now + secs
    return None


def detect(
    text: str | None,
    *,
    errors: list[str] | tuple[str, ...] = (),
    api_error: str | None = None,
    provider: str | None = None,
    rate_info: dict[str, Any] | None = None,
    now: float | None = None,
    default_tz: str = DEFAULT_TZ,
) -> Hit | None:
    """Detect genuine provider quota exhaustion while avoiding false positives in long prose."""
    now = time.time() if now is None else now
    parts = [str(e) for e in errors if e]
    errs = "\n".join(parts)
    t = (text or "").strip()
    if t and len(t) <= TEXT_LIMIT:
        parts.insert(0, t)
    else:
        t = ""
    blob = "\n".join(parts)
    found: tuple[str, re.Match[str]] | None = None
    for prov, pat in _ALL:
        m = pat.search(errs) if errs else None
        if m:
            found = (prov, m)
            break
    if found is None and t:
        for prov, pat in _STRONG:
            m = pat.search(t)
            tail = t[m.end() :] if m else ""
            if (
                m
                and _LEAD_OK.fullmatch(t[: m.start()])
                and len(tail) <= TAIL_CHARS
                and "\n" not in tail.strip()
                and _TAIL_OK.match(tail)
            ):
                found = (prov, m)
                break
    rejected = isinstance(rate_info, dict) and rate_info.get("status") == "rejected"
    if found is None and api_error != "rate_limit":
        return None
    prov = provider or (found[0] if found else "claude")
    word = (found[1].groupdict().get("win") if found else "") or ""
    win = _window(word, blob)
    if rejected and win == "usage":
        kind = str(rate_info.get("rateLimitType") or "")
        win = {
            "five_hour": "five_hour",
            "seven_day": "seven_day",
            "seven_day_opus": "seven_day",
            "seven_day_sonnet": "seven_day",
        }.get(kind, win)
    resets: float | None = None
    src = "text"
    if rejected:
        resets = _epoch(rate_info.get("resetsAt"), now)
        src = "event"
    if resets is None:
        resets = parse_reset(blob, now, default_tz=default_tz)
        src = "text"
    clip = (blob.strip().splitlines() or [""])[0][:200] or f"{PROVIDER_LABEL.get(prov, prov)} quota exhausted"
    return Hit(prov, win, resets, clip, src)


def provider_of(kind: str | None, model_provider: str | None, model: str | None) -> str | None:
    if kind == "claude_code":
        return "claude"
    if kind == "codex":
        return "codex"
    if kind in ("gemini", "acp"):
        pass
    p = f"{model_provider or ''} {model or ''}".lower()
    if "anthropic" in p or "claude" in p:
        return "claude"
    if "codex" in p or "openai" in p or "gpt-" in p:
        return "codex"
    if "gemini" in p or "google" in p:
        return "gemini"
    return None


def next_resume_timestamp(hit: Hit, *, count: int = 0, now: float | None = None) -> tuple[float, str]:
    """Compute the resume epoch timestamp (resets_at + margin or exponential fallback)."""
    cur = time.time() if now is None else now
    if hit.resets_at is not None:
        return max(float(hit.resets_at), cur) + MARGIN_S, hit.source
    delay = FALLBACK_S[min(max(0, int(count)), len(FALLBACK_S) - 1)]
    return cur + delay + MARGIN_S, "fallback"
