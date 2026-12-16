"""Plan the next wake between two regular ticks of the same systemd user timer."""
from __future__ import annotations

import logging
import math
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import wake
from .config import config_dir, config_path, state_dir
from .state import state_lock

log = logging.getLogger("qcal")
CALENDAR_FORMAT = "%Y-%m-%d %H:%M:%S UTC"
INTERVAL = 30 * 60


def next_sync(now):
    return (int(now.timestamp()) // INTERVAL + 1) * INTERVAL


def next_wake(rules, history, now):
    """Return (UTC timestamp, tool, period). Never continually re-arm a past deadline."""
    candidates = []
    for name, policy in rules.items():
        if not policy["enabled"]:
            continue
        state = history.get(name, {})
        weekly_reset = state.get("weekly", 0)
        weekly_used = state.get("weekly_used")
        weekly_exhausted = (
            weekly_used is not None
            and (weekly_used >= 100 or 100 - weekly_used < policy["min_weekly_remaining"])
        )
        for period in wake.PERIOD_SECONDS:
            rule = policy[period]
            if not rule["enabled"]:
                continue
            ready = wake.ready_at(policy, state, period)
            if rule["mode"] == "continuous":
                if state.get(period) and ready > now.timestamp():
                    candidates.append((math.ceil(ready), name, period))
            else:
                for start, slot in wake.schedule_times(rule, now, policy["timezone"], range(8)):
                    if start <= now.timestamp() or state.get(period + "_slot") == slot:
                        continue
                    if period == "five_hour" and weekly_exhausted and start < weekly_reset:
                        continue
                    if start >= ready:
                        candidates.append((int(start), name, period))
    return min(candidates, default=None)


def planned_wake(now):
    rules = wake.policies()
    if not any(policy["enabled"] for policy in rules.values()):
        return None
    history = wake._load_history(state_dir() / "wake-state.json")
    return next_wake(rules, history, now)


def timer_path():
    # Only update the matching local installation. Custom/test configs stay isolated.
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime or config_path() not in (config_dir() / "config.toml", config_dir() / "config.json"):
        return None
    unit = config_dir().parent / "systemd/user/qcal.service"
    if not unit.is_file() or "run --timer" not in unit.read_text(encoding="utf-8"):
        return None
    return Path(runtime) / "systemd/user/qcal.timer.d/50-qcal-next.conf"


def extra_tick(path, now):
    """A late extra tick past the next half hour should perform a full sync."""
    if not path or not path.is_file():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("OnCalendar="):
            try:
                due = datetime.strptime(line.split("=", 1)[1], CALENDAR_FORMAT).replace(tzinfo=timezone.utc)
            except ValueError:
                return False
            return due <= now and now.timestamp() < next_sync(due)
    return False


def set_deadline(path, timestamp):
    """Add one dated UTC trigger without replacing the permanent half-hour rule."""
    path = Path(path)
    if timestamp is None:
        if not path.exists():
            return
        path.unlink()
    else:
        stamp = datetime.fromtimestamp(timestamp, timezone.utc).strftime(CALENDAR_FORMAT)
        content = f"[Timer]\nOnCalendar={stamp}\n"
        if path.is_file() and path.read_text(encoding="utf-8") == content:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".qcal-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(content)
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=20)
    log.info("timer extra deadline: %s", timestamp)


def replan(started):
    path = timer_path()
    if path is None:
        return
    with state_lock("schedule"):
        planned = planned_wake(started)
        now = datetime.now(timezone.utc)
        deadline = None
        if planned:
            # Catch a deadline that elapsed while probes or calendar requests ran.
            candidate = max(planned[0], math.ceil(now.timestamp()) + 2)
            if candidate < next_sync(now):
                deadline = candidate
        set_deadline(path, deadline)
