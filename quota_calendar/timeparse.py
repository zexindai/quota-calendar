"""Parse user-supplied reset times: absolute dates or relative countdowns."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Optional

_REL_RE = re.compile(r"^\+?\s*((?:\d+(?:\.\d+)?\s*[wdhms]\s*)+)$", re.IGNORECASE)
_REL_PART = re.compile(r"(\d+(?:\.\d+)?)\s*([wdhms])", re.IGNORECASE)
_UNIT = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}

_ABS_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d",
)
_SHORT_FORMATS = ("%m-%d %H:%M", "%m/%d %H:%M")  # current year (rolls to next year if in the past)


class TimeParseError(ValueError):
    pass


def local_tz(name: Optional[str] = None) -> tzinfo:
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception as exc:  # pragma: no cover - depends on system tzdata
            raise TimeParseError(f"unknown timezone: {name}") from exc
    return datetime.now().astimezone().tzinfo  # type: ignore[return-value]


def next_weekly(schedule: str, now: Optional[datetime] = None) -> datetime:
    """Return the next local wall-clock occurrence as UTC, e.g. Fri 02:00 Europe/Paris."""
    match = re.fullmatch(r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) ([01]\d|2[0-3]):([0-5]\d) (\S+)", str(schedule))
    if not match:
        raise TimeParseError("expected weekly schedule like 'Fri 02:00 Europe/Paris'")
    day, hour, minute, zone = match.groups()
    weekday = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun").index(day)
    local = (now or datetime.now(timezone.utc)).astimezone(local_tz(zone))
    candidate = local.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0, fold=0)
    candidate += timedelta(days=(weekday - local.weekday()) % 7)
    if candidate <= local:
        candidate += timedelta(weeks=1)
    return candidate.astimezone(timezone.utc)


def parse_when(text: str, now: Optional[datetime] = None, tz: Optional[tzinfo] = None) -> datetime:
    """Return an aware datetime.

    Accepted:
      +6d12h, +3d, +90m, 1w, +2h30m        (relative to now)
      2026-12-21 15:00, 2026-12-21T15:00   (local timezone)
      12-21 15:00                          (local, current/next year)
      2026-12-21T15:00:00Z / +08:00        (explicit offset kept)
      @1797721596                          (unix epoch seconds)
    """
    s = (text or "").strip()
    if not s:
        raise TimeParseError("empty time")
    tz = tz or local_tz()
    now = (now or datetime.now(timezone.utc)).astimezone(tz)

    if s.startswith("@") and s[1:].isdigit():
        return datetime.fromtimestamp(int(s[1:]), tz)

    m = _REL_RE.match(s)
    if m:
        seconds = sum(float(v) * _UNIT[u.lower()] for v, u in _REL_PART.findall(m.group(1)))
        if seconds <= 0:
            raise TimeParseError("relative time must be positive")
        return now + timedelta(seconds=seconds)

    iso = s.replace("Z", "+00:00") if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            return dt
    except ValueError:
        pass

    for fmt in _ABS_FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    for fmt in _SHORT_FORMATS:
        try:
            dt = datetime.strptime(f"{now.year}-{s}", "%Y-" + fmt).replace(tzinfo=tz)
        except ValueError:
            continue
        if dt < now - timedelta(days=1):
            dt = dt.replace(year=now.year + 1)
        return dt
    raise TimeParseError(
        f"cannot parse time {text!r}; use e.g. '2026-12-21 15:00', '12-21 15:00' or '+6d12h'"
    )


def round_minute(dt: datetime) -> datetime:
    """Round to the nearest minute (reset times jitter by a few seconds between probes)."""
    dt = dt + timedelta(seconds=30)
    return dt.replace(second=0, microsecond=0)


def fmt_local(dt: datetime, tz: Optional[tzinfo] = None) -> str:
    return dt.astimezone(tz or local_tz()).strftime("%Y-%m-%d %H:%M %Z (%a)")


def fmt_delta(dt: datetime, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    raw = (dt - now).total_seconds()
    sign = "-" if raw < 0 else "+"
    secs = int(abs(raw) + 30) // 60 * 60  # nearest minute
    d, r = divmod(secs, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    parts = [f"{d}d" if d else "", f"{h}h" if h else "", f"{m}m" if (m or not (d or h)) else ""]
    return sign + "".join(parts)


def to_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))
