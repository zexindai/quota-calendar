"""Local probes for quota reset times.

All probing goes through the tools' own official local clients / local state:
  * Codex       -> `codex app-server` (JSON-RPC `account/rateLimits/read`),
                   falling back to the rate-limit snapshots Codex writes into
                   ~/.codex/sessions/**/rollout-*.jsonl
  * Antigravity -> `agy usage --json` (official CLI subcommand)
  * Claude Code -> quota windows from the local status line cache
No third-party quota tools are used.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO

from .config import state_dir
from .state import save_json

WEEK_MINUTES = 7 * 24 * 60
CLAUDE_VIA = "claude statusline"


class ProbeError(Exception):
    """Probe could not produce data (tool missing, not running, not logged in...)."""


@dataclass
class Window:
    reset: datetime
    used_percent: Optional[float] = None   # 0..100
    label: str = ""
    detail: Dict[str, Any] = field(default_factory=dict)


def find_bin(name: str, configured: str = "") -> Optional[str]:
    if configured:
        p = os.path.expanduser(configured)
        return p if os.path.exists(p) else None
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    for cand in (home / ".local/bin", home / ".npm-global/bin", home / "bin",
                 Path("/usr/local/bin"), Path("/opt/homebrew/bin")):
        p = cand / name
        if p.exists() and os.access(p, os.X_OK):
            return str(p)
    return None


def _epoch(v: Any) -> Optional[datetime]:
    if v in (None, "", 0):
        return None
    try:
        return datetime.fromtimestamp(float(v), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


# --------------------------------------------------------------------------- Claude Code

def _claude_window(raw: Any, period: str, include_expired: bool = False) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    reset = raw.get("resets_at")
    now = time.time()
    # Unix seconds only. Allow a little clock skew, but never accept milliseconds.
    duration = 5 * 3600 if period == "five_hour" else 7 * 86400
    lower = now - duration if include_expired else now
    if type(reset) not in (int, float) or not lower < reset <= now + duration + 3600:
        return None
    used = raw.get("used_percentage")
    if used is not None and (type(used) not in (int, float) or not 0 <= used <= 100):
        return None
    return {"resets_at": reset, "used_percentage": used}


def _claude_path(period: str) -> Path:
    return state_dir() / ("claude-5h.json" if period == "five_hour" else "claude-weekly.json")


def probe_claude(period: str = "weekly", *, include_expired=False) -> Optional[Window]:
    try:
        data = json.loads(_claude_path(period).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    data = _claude_window(data, period, include_expired)
    if not data:
        return None
    return Window(datetime.fromtimestamp(data["resets_at"], timezone.utc),
                  data["used_percentage"], f"Claude {period}", {"via": CLAUDE_VIA})


def capture_claude_statusline(stream: TextIO) -> None:
    """Keep only two fields per quota window. Never log or echo session input."""
    try:
        data = json.load(stream)
    except (ValueError, RecursionError):
        return
    limits = data.get("rate_limits") if isinstance(data, dict) else None
    if not isinstance(limits, dict):
        return
    for key, period in (("seven_day", "weekly"), ("five_hour", "five_hour")):
        window = _claude_window(limits.get(key), period)
        if not window:
            continue
        old = probe_claude(period)
        if old and old.reset.timestamp() == window["resets_at"]:
            if window["used_percentage"] is None or old.used_percent == window["used_percentage"]:
                continue
        save_json(_claude_path(period), window)


# --------------------------------------------------------------------------- Codex

def codex_windows(limits: Dict[str, Any], camel: bool) -> Dict[str, Window]:
    """Window order varies by account. Never substitute one period for another."""
    win_key = "windowDurationMins" if camel else "window_minutes"
    reset_key = "resetsAt" if camel else "resets_at"
    used_key = "usedPercent" if camel else "used_percent"
    out = {}
    for slot in ("primary", "secondary"):
        w = limits.get(slot)
        if not isinstance(w, dict):
            continue
        reset = _epoch(w.get(reset_key))
        mins = w.get(win_key)
        period = {300: "five_hour", WEEK_MINUTES: "weekly"}.get(mins) if type(mins) is int else None
        if not reset or not period:
            continue
        used = w.get(used_key)
        if type(used) not in (int, float) or not 0 <= used <= 100:
            used = None
        out[period] = Window(reset, used, "codex " + period,
                             {"slot": slot, "window_minutes": mins,
                              "limit_id": limits.get("limitId") or limits.get("limit_id"),
                              "plan": limits.get("planType") or limits.get("plan_type")})
    return out


def codex_reset_details(summary: Any, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Keep the authoritative count and nearest known expiry, never credit IDs.

    A missing expiry key means unknown. Explicit None means no expiry to track.
    """
    count = summary.get("availableCount") if isinstance(summary, dict) else None
    if type(count) is not int or count < 0:
        return {}
    details = {"banked_resets": count}
    if count == 0:
        return {**details, "next_expiry_utc": None}
    rows = summary.get("credits")
    if not isinstance(rows, list):
        return details
    now = now or datetime.now(timezone.utc)
    expiries = []
    permanent = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("status") != "available" or "expiresAt" not in row:
            continue
        ts = row["expiresAt"]
        if ts is None:
            permanent += 1
        elif type(ts) is int and now.timestamp() < ts < 253402300800:
            expiries.append(ts)
    if expiries:
        expiry = datetime.fromtimestamp(min(expiries), timezone.utc)
        details["next_expiry_utc"] = expiry.strftime("%Y-%m-%dT%H:%M:%SZ")
    elif permanent == count:
        details["next_expiry_utc"] = None
    return details


def probe_codex_app_server(codex_bin: str, timeout: float = 45.0) -> Dict[str, Window]:
    proc = subprocess.Popen(
        [codex_bin, "app-server"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, bufsize=1, cwd=str(Path.home()),
    )
    lines: "queue.Queue[Optional[str]]" = queue.Queue()

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=reader, daemon=True).start()

    def send(obj: Dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def wait_for(req_id: int, deadline: float) -> Dict[str, Any]:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise ProbeError("codex app-server: timed out")
            try:
                line = lines.get(timeout=left)
            except queue.Empty:
                raise ProbeError("codex app-server: timed out") from None
            if line is None:
                raise ProbeError("codex app-server exited unexpectedly")
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise ProbeError(f"codex app-server error: {msg['error']}")
                return msg.get("result") or {}

    deadline = time.monotonic() + timeout
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "qcal", "title": "quota-calendar", "version": "0.1.0"}}})
        wait_for(1, deadline)
        send({"jsonrpc": "2.0", "method": "initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"})
        result = wait_for(2, deadline)
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()

    if not isinstance(result, dict):
        raise ProbeError("invalid codex rate limits")
    by_id = result.get("rateLimitsByLimitId") or {}
    if not isinstance(by_id, dict):
        raise ProbeError("invalid codex rate limit groups")
    snapshots = []
    if isinstance(by_id.get("codex"), dict):
        snapshots.append(by_id["codex"])
    if isinstance(result.get("rateLimits"), dict):
        snapshots.append(result["rateLimits"])
    for snap in snapshots:
        windows = codex_windows(snap, camel=True)
        if windows:
            for w in windows.values():
                w.detail["via"] = "codex app-server"
            if "weekly" in windows:
                windows["weekly"].detail.update(codex_reset_details(result.get("rateLimitResetCredits")))
            return windows
    raise ProbeError("codex app-server returned no rate-limit windows")


def probe_codex_sessions(codex_home: Optional[Path] = None, max_files: int = 40,
                         now: Optional[datetime] = None) -> Dict[str, Window]:
    """Fallback: newest rate-limit snapshot recorded in Codex session logs."""
    home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    root = home / "sessions"
    if not root.is_dir():
        raise ProbeError(f"no Codex sessions directory at {root}")
    files = sorted(root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:max_files]
    now = now or datetime.now(timezone.utc)
    best: Optional[tuple] = None
    for f in files:
        try:
            with f.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 2_000_000))
                tail = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for line in reversed(tail):
            if '"rate_limits"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            limits = (obj.get("payload") or {}).get("rate_limits")
            if not isinstance(limits, dict):
                continue
            if limits.get("limit_id") not in (None, "codex"):
                continue
            windows = codex_windows(limits, camel=False)
            if not windows:
                continue
            ts = obj.get("timestamp") or ""
            if best is None or ts > best[0]:
                best = (ts, windows, f)
            break  # newest snapshot of this file found
    if not best:
        raise ProbeError("no rate-limit snapshot found in Codex session logs")
    ts, windows, f = best
    windows = {key: w for key, w in windows.items() if w.reset > now}
    if not windows:
        raise ProbeError(f"latest Codex session snapshot ({ts}) is stale: reset already passed")
    for w in windows.values():
        w.detail.update({"via": "codex session log", "snapshot_at": ts, "file": f.name})
    return windows


def probe_codex(cfg: Dict[str, Any], log) -> Dict[str, Window]:
    errors = []
    codex_bin = find_bin("codex", cfg.get("codex_bin", ""))
    if codex_bin:
        try:
            return probe_codex_app_server(codex_bin, float(cfg.get("probe_timeout_seconds", 45)))
        except (ProbeError, OSError) as exc:
            errors.append(str(exc))
            log.warning("codex app-server probe failed, falling back to session logs: %s", exc)
    else:
        errors.append("codex CLI not found")
    try:
        return probe_codex_sessions()
    except ProbeError as exc:
        errors.append(str(exc))
    raise ProbeError("; ".join(errors))


# --------------------------------------------------------------------------- Antigravity

def parse_agy_usage(payload: Dict[str, Any]) -> Dict[str, Window]:
    """Map bucket id -> Window from `agy usage --json` output."""
    out: Dict[str, Window] = {}
    data = ((payload.get("command") or {}).get("data")) or {}
    for group in data.get("groups") or []:
        gname = group.get("name", "")
        for b in group.get("buckets") or []:
            reset_s = b.get("reset_time")
            if b.get("disabled") or not isinstance(reset_s, str):
                continue
            try:
                reset = datetime.fromisoformat(reset_s.replace("Z", "+00:00"))
            except ValueError:
                continue
            frac = b.get("remaining_fraction")
            if reset.tzinfo is None:
                continue
            used = (1 - frac) * 100 if type(frac) in (float, int) and 0 <= frac <= 1 else None
            bid = b.get("id") or f"{gname}:{b.get('name', '')}"
            out[bid] = Window(reset=reset, used_percent=used, label=f"{gname} / {b.get('name', '')}",
                              detail={"via": "agy usage", "bucket": bid, "window": b.get("window"),
                                      "group": gname})
    if not data.get("groups") and payload.get("response"):
        # Fallback: TSV text "group\tname\tNN%\tISO"
        for line in str(payload["response"]).splitlines():
            parts = line.split("\t")
            if len(parts) < 4:
                continue
            gname, name, pct, reset_s = parts[:4]
            try:
                reset = datetime.fromisoformat(reset_s.strip().replace("Z", "+00:00"))
                used = 100.0 - float(pct.strip().rstrip("%"))
            except ValueError:
                continue
            if reset.tzinfo is None or not 0 <= used <= 100:
                continue
            prefix = "gemini" if "gemini" in gname.lower() else "3p"
            window = "weekly" if "week" in name.lower() else ("5h" if "five" in name.lower() or "5" in name else name)
            bid = f"{prefix}-{window}"
            out[bid] = Window(reset=reset, used_percent=used, label=f"{gname} / {name}",
                              detail={"via": "agy usage (text)", "bucket": bid, "group": gname})
    return out


def probe_agy(cfg: Dict[str, Any], log) -> Dict[str, Window]:
    agy_bin = find_bin("agy", cfg.get("agy_bin", ""))
    if not agy_bin:
        raise ProbeError("Antigravity CLI (agy) not found")
    try:
        cp = subprocess.run([agy_bin, "usage", "--json"], capture_output=True, text=True,
                            timeout=float(cfg.get("probe_timeout_seconds", 45)),
                            stdin=subprocess.DEVNULL, cwd=str(Path.home()))
    except subprocess.TimeoutExpired:
        raise ProbeError("agy usage timed out") from None
    except OSError as exc:
        raise ProbeError(f"cannot run agy: {exc}") from exc
    text = (cp.stdout or "").strip()
    payload = None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if not isinstance(payload, dict) or cp.returncode:
        raise ProbeError(f"agy usage failed (exit {cp.returncode})")
    if payload.get("status") not in (None, "SUCCESS"):
        raise ProbeError(f"agy usage status {payload.get('status')}: {payload.get('response', '')[:200]}")
    try:
        windows = parse_agy_usage(payload)
    except (AttributeError, ValueError, TypeError) as exc:
        raise ProbeError("invalid agy usage data") from exc
    if not windows:
        raise ProbeError("agy usage returned no quota buckets")
    return windows


def pick_agy_bucket(windows: Dict[str, Window], bucket: str) -> Optional[Window]:
    prefix, _, period = bucket.partition("-")
    if bucket in windows:
        w = windows[bucket]
        return w if w.detail.get("window") in (period, None) else None
    for bid, w in windows.items():
        if bid.startswith(prefix + "-") and w.detail.get("window") == period:
            return w
    return None
