"""Plan the next wake between two regular ticks of the same systemd or launchd timer."""
from __future__ import annotations

import logging
import math
import os
import plistlib
import subprocess
import sys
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


LAUNCHD_MAIN_LABEL = "com.quota-calendar.qcal"
LAUNCHD_NEXT_LABEL = "com.quota-calendar.qcal-next"


def launchd_main_plist():
    return Path.home() / "Library/LaunchAgents" / f"{LAUNCHD_MAIN_LABEL}.plist"


def launchd_next_plist():
    return Path.home() / "Library/LaunchAgents" / f"{LAUNCHD_NEXT_LABEL}.plist"


def timer_path():
    # Only update the matching local installation. Custom/test configs stay isolated.
    if config_path() not in (config_dir() / "config.toml", config_dir() / "config.json"):
        return None
    if sys.platform == "darwin":
        main_plist = launchd_main_plist()
        if not main_plist.is_file():
            return None
        try:
            data = plistlib.loads(main_plist.read_bytes())
        except Exception:
            return None
        args = data.get("ProgramArguments") or []
        if "run" in args and "--timer" in args:
            return launchd_next_plist()
        return None
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    unit = config_dir().parent / "systemd/user/qcal.service"
    if not unit.is_file() or "run --timer" not in unit.read_text(encoding="utf-8"):
        return None
    return Path(runtime) / "systemd/user/qcal.timer.d/50-qcal-next.conf"


def extra_tick(path, now):
    """A late extra tick past the next half hour should perform a full sync."""
    if not path or not path.is_file():
        return False
    if path.suffix == ".plist":
        try:
            data = plistlib.loads(path.read_bytes())
            raw = (data.get("EnvironmentVariables") or {}).get("QCAL_NEXT_DUE")
            if raw is None:
                return False
            due = datetime.fromtimestamp(float(raw), timezone.utc)
        except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
            return False
        return due <= now and now.timestamp() < next_sync(due)
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("OnCalendar="):
            try:
                due = datetime.strptime(line.split("=", 1)[1], CALENDAR_FORMAT).replace(tzinfo=timezone.utc)
            except ValueError:
                return False
            return due <= now and now.timestamp() < next_sync(due)
    return False


def _launchd_set_deadline(path, timestamp):
    domain = f"gui/{getattr(os, 'getuid', lambda: 0)()}"
    if timestamp is None:
        if not path.exists():
            return
        subprocess.run(["launchctl", "bootout", domain, str(path)], capture_output=True, timeout=20)
        path.unlink()
        log.info("launchd extra deadline cleared")
        return

    # launchd StartCalendarInterval has minute granularity; fire at ceiling minute.
    fire_ts = ((int(math.ceil(timestamp)) + 59) // 60) * 60
    local_dt = datetime.fromtimestamp(fire_ts, timezone.utc).astimezone()
    main_plist = launchd_main_plist()
    main_data = {}
    if main_plist.is_file():
        try:
            main_data = plistlib.loads(main_plist.read_bytes())
        except Exception:
            main_data = {}
    args = list(main_data.get("ProgramArguments") or [
        str(Path.home() / ".local/bin/qcal"), "--quiet", "run", "--timer"
    ])
    env = dict(main_data.get("EnvironmentVariables") or {
        "PATH": f"{Path.home() / '.local/bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    })
    env["QCAL_NEXT_DUE"] = str(fire_ts)
    plist_data = {
        "Label": LAUNCHD_NEXT_LABEL,
        "ProgramArguments": args,
        "EnvironmentVariables": env,
        "StartCalendarInterval": {
            "Month": local_dt.month,
            "Day": local_dt.day,
            "Hour": local_dt.hour,
            "Minute": local_dt.minute,
        },
    }
    raw = plistlib.dumps(plist_data)
    if path.is_file() and path.read_bytes() == raw:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".qcal-")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(raw)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    subprocess.run(["launchctl", "bootout", domain, str(path)], capture_output=True, timeout=20)
    subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True, timeout=20)
    log.info("launchd extra deadline: %s", fire_ts)


def set_deadline(path, timestamp):
    """Add one dated UTC trigger without replacing the permanent half-hour rule."""
    path = Path(path)
    if path.suffix == ".plist":
        _launchd_set_deadline(path, timestamp)
        return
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
                if path.suffix == ".plist" and ((int(math.ceil(candidate)) + 59) // 60) * 60 >= next_sync(now):
                    deadline = None
                else:
                    deadline = candidate
        set_deadline(path, deadline)
