"""Opt-in local quota wake rules. No prompts are sent during quota probes."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone

from . import probes
from .config import ConfigError, TOOLS, check_keys, read_wake_settings, resolve_targets, state_dir
from .state import save_json, state_lock
from .timeparse import TimeParseError, local_tz

log = logging.getLogger("qcal")
PERIOD_SECONDS = {"weekly": 7 * 86400, "five_hour": 5 * 3600}
EARLY_RESET_TOLERANCE = 120
SCHEDULE = {"times": ["08:00"], "weekdays": [1, 2, 3, 4, 5, 6, 7], "grace_minutes": 10}
DEFAULTS = {
    "enabled": False, "model": "auto", "timezone": "Europe/Paris",
    "cooldown_minutes": 30, "min_weekly_remaining": 10, "reset_lag_seconds": 180,
    "weekly": {"enabled": True, "mode": "continuous", **SCHEDULE},
    "five_hour": {"enabled": True, "mode": "scheduled", **SCHEDULE},
}
PROMPT = "Reply with only the digit 2. Do not use any tools."
BASE_MODELS = {"codex": "gpt-6-luna", "claude": "haiku"}
AGY_FAMILIES = {
    "agy-claude": ("haiku", "sonnet"),
    "agy-gemini": ("flash-lite", "hydrogen", "flash"),
}


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _policy(base, override, name):
    check_keys(override, DEFAULTS, name)
    policy = {**base, **override}
    if type(policy["enabled"]) is not bool:
        raise ConfigError(f"{name}.enabled 必须为布尔值")
    if not _integer(policy["cooldown_minutes"], 1, 1440):
        raise ConfigError(f"{name}.cooldown_minutes 无效")
    if not _integer(policy["reset_lag_seconds"], 0, 86400):
        raise ConfigError(f"{name}.reset_lag_seconds 需要 0–86400 的整数秒")
    if not _integer(policy["min_weekly_remaining"], 0, 100):
        raise ConfigError(f"{name}.min_weekly_remaining 无效")
    try:
        if not isinstance(policy["timezone"], str) or not policy["timezone"]:
            raise TimeParseError("需要命名时区")
        local_tz(policy["timezone"])
    except TimeParseError as exc:
        raise ConfigError(f"{name}.timezone: {exc}") from exc
    model = policy["model"]
    if not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*", model):
        raise ConfigError(f"{name}.model 无效")
    if model == "auto" and name in BASE_MODELS:
        policy["model"] = BASE_MODELS[name]
    if name.startswith("agy-") and model != "auto":
        prefix = ("claude-", "gpt-") if name == "agy-claude" else ("gemini-",)
        if not model.startswith(prefix) or not model.endswith("-low"):
            raise ConfigError(f"{name} 需要用 agy models 指定同组的 -low 模型")
    for period in PERIOD_SECONDS:
        fields = override.get(period, {})
        check_keys(fields, DEFAULTS[period], f"{name}.{period}")
        rule = {**base[period], **fields}
        if type(rule["enabled"]) is not bool or rule["mode"] not in ("continuous", "scheduled"):
            raise ConfigError(f"{name}.{period} 开关或模式无效")
        days, times = rule["weekdays"], rule["times"]
        if not isinstance(days, list) or not days or not all(_integer(i, 1, 7) for i in days):
            raise ConfigError(f"{name}.{period}.weekdays 需要 1–7")
        if not isinstance(times, list) or not times or not all(
                isinstance(t, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) for t in times):
            raise ConfigError(f"{name}.{period}.times 需要 HH:MM")
        if not _integer(rule["grace_minutes"], 0, 1439):
            raise ConfigError(f"{name}.{period}.grace_minutes 无效")
        policy[period] = rule
    return policy


def policies():
    data = read_wake_settings()
    check_keys(data, ("defaults", "targets"), "wake")
    targets = data.get("targets", {})
    check_keys(targets, TOOLS, "wake.targets")
    if not targets and not data:
        return {}
    base = _policy(DEFAULTS, data.get("defaults", {}), "defaults")
    return {name: _policy(base, spec, name) for name, spec in targets.items()}


def schedule_times(rule, now, zone, offsets):
    """Yield real UTC instants and local slot IDs, at most once per wall time."""
    local = now.astimezone(local_tz(zone))
    for offset in offsets:
        day = local + timedelta(days=offset)
        if day.isoweekday() not in rule["weekdays"]:
            continue
        for clock in sorted(rule["times"], reverse=True):
            hour, minute = map(int, clock.split(":"))
            start = day.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
            if start.astimezone(timezone.utc).astimezone(local.tzinfo) != start:
                continue  # Nonexistent local hour in spring.
            yield start.timestamp(), f"{start.date()}T{clock}"


def scheduled_slot(rule, now, zone):
    for start, slot in schedule_times(rule, now, zone, (0, -1)):
        if 0 <= now.timestamp() - start < 60 * (rule["grace_minutes"] + 1):
            return slot
    return None


def ready_at(policy, state, period):
    reset = state.get(period, 0)
    if reset and policy[period]["mode"] == "continuous":
        reset += policy["reset_lag_seconds"]
    return max(reset, state.get("attempt", 0) + 60 * policy["cooldown_minutes"])


def due_periods(policy, state, now):
    due = {}
    for period in PERIOD_SECONDS:
        rule = policy[period]
        if not rule["enabled"] or ready_at(policy, state, period) > now.timestamp():
            continue
        if rule["mode"] == "continuous":
            due[period] = None
        else:
            slot = scheduled_slot(rule, now, policy["timezone"])
            if slot and state.get(period + "_slot") != slot:
                due[period] = slot
    return due


def live_windows(name, cfg, cache, *, bypass_cache: bool = False):
    """Never use historical Codex logs or a fixed weekly fallback to authorize a prompt."""
    if name == "claude":
        out = {p: probes.probe_claude(p, include_expired=True) for p in PERIOD_SECONDS}
        if cfg["targets"].get("claude", {}).get("oauth_probe"):
            if bypass_cache or "claude_oauth" not in cache:
                cache["claude_oauth"] = probes.probe_claude_oauth(
                    cfg, log, include_expired=True, bypass_cache=bypass_cache
                )
            oauth = cache["claude_oauth"]
            for p in PERIOD_SECONDS:
                if (bypass_cache or probes.claude_statusline_fresh(p) is None) and oauth.get(p) is not None:
                    out[p] = oauth[p]
        return out
    if name == "codex":
        binary = probes.find_bin("codex", cfg.get("codex_bin"))
        if not binary:
            raise probes.ProbeError("codex CLI not found")
        return probes.probe_codex_app_server(binary, float(cfg["probe_timeout_seconds"]))
    if "agy" not in cache:
        cache["agy"] = probes.probe_agy(cfg, log)
    return agy_windows(name, cache["agy"])


def agy_windows(name, buckets):
    prefix = "3p" if name == "agy-claude" else "gemini"
    return {"weekly": buckets.get(prefix + "-weekly"),
            "five_hour": buckets.get(prefix + "-5h")}


def observe(name, windows, state, now, *, anchored=False):
    """Remember anchored resets, never a floating 100%-remaining timestamp."""
    usage = {}
    now_ts = now.timestamp()
    for period in PERIOD_SECONDS:
        w = windows.get(period)
        if not w or w.used_percent is None or w.detail.get("via") in ("agy usage (text)", "codex session log"):
            continue
        if w.reset <= now:
            if name == "claude":
                # StatusLine is passive. Only a previously observed boundary can be inferred.
                state[period] = max(state.get(period, 0), w.reset.timestamp())
                if period == "weekly":
                    state["weekly_used"] = 0
                usage[period] = 0
            continue
        reset_ts = w.reset.timestamp()
        if name == "claude" or w.used_percent > 0 or anchored:
            state[period] = reset_ts
            if period == "weekly":
                state["weekly_used"] = w.used_percent
        else:
            old_reset = state.get(period, 0)
            if old_reset > now_ts and reset_ts > old_reset + EARLY_RESET_TOLERANCE:
                state.pop(period, None)
                if period == "weekly":
                    state.pop("weekly_used", None)
        usage[period] = w.used_percent
    return usage


def remember_sync(snapshots, now):
    """Persist exact anchored deadlines before calendar filtering or rounding."""
    data = {}
    for source, (windows, err) in snapshots.items():
        if not windows or err:
            continue
        if source == "agy":
            for name in ("agy-claude", "agy-gemini"):
                data[name] = agy_windows(name, windows)
        elif source in ("codex", "claude"):
            data[source] = windows
    if not data:
        return
    path = state_dir() / "wake-state.json"
    with state_lock("wake"):
        history = _load_history(path)
        changed = False
        for name, windows in data.items():
            state = history.get(name, {}).copy()
            # A concurrent prompt supersedes the earlier sync snapshot.
            if state.get("attempt", 0) >= now.timestamp():
                continue
            observe(name, windows, state, now)
            if state != history.get(name, {}):
                if state:
                    history[name] = state
                else:
                    history.pop(name, None)
                changed = True
        if changed:
            save_json(path, history)


def agy_model(name, binary):
    result = subprocess.run([binary, "models"], stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=45, text=True)
    prefix = "claude-" if name == "agy-claude" else "gemini-"
    models = [line.split()[0] for line in result.stdout.splitlines()
              if line.startswith(prefix) and re.fullmatch(r"[a-z0-9._-]+-low", line.split()[0])]
    if not result.returncode:
        for family in AGY_FAMILIES[name]:
            for model in models:
                if f"-{family}-" in model:
                    return model
    raise probes.ProbeError("agy models 找不到同组基础模型的 low 版本")


def send_prompt(name, model, cfg):
    program = "agy" if name.startswith("agy-") else name
    binary = probes.find_bin(program, cfg.get(program + "_bin"))
    if not binary:
        raise probes.ProbeError(f"{program} CLI not found")
    flags = {
        "agy": ["--sandbox", "--disable-slash-commands", "--print-timeout", "60s", "--effort", "low"],
        "codex": ["exec", "--ephemeral", "--ignore-user-config", "--sandbox", "read-only",
                  "--skip-git-repo-check", "-c", 'model_reasoning_effort="low"'],
        "claude": ["--tools", "", "--strict-mcp-config", "--no-session-persistence", "--effort", "low"],
    }[program]
    args = [binary, *flags]
    if model == "auto":
        model = agy_model(name, binary) if program == "agy" else BASE_MODELS[name]
    args += ["--model", model]
    if program != "codex":
        args.append("--print")
    args.append(PROMPT)
    excluded = {"QCAL_SECRET", "QCAL_WEBHOOK_URL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                "GEMINI_API_KEY", "GOOGLE_API_KEY"}
    env = {k: v for k, v in os.environ.items() if k not in excluded}
    if program == "claude":
        # Claude Code gives the environment higher precedence than --effort.
        env["CLAUDE_CODE_EFFORT_LEVEL"] = "low"
        env.pop("ANTHROPIC_DEFAULT_HAIKU_MODEL", None)
        env.pop("MAX_THINKING_TOKENS", None)
    with tempfile.TemporaryDirectory(prefix="qcal-wake-") as workdir:
        proc = subprocess.run(args, cwd=workdir, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=90)
    if proc.returncode or not any(line.strip() == b"2" for line in proc.stdout.splitlines()):
        raise probes.ProbeError(f"{program} 无有效响应 (exit {proc.returncode})")


def _load_history(path):
    if not path.exists():
        return {}
    try:
        history = json.loads(path.read_text(encoding="utf-8"))
        check_keys(history, TOOLS, "wake-state")
        for spec in history.values():
            if not isinstance(spec, dict) or any(
                    not _integer(v, 0, 253402300800) and not (type(v) is float and 0 <= v < 253402300800)
                    for k, v in spec.items() if not k.endswith("_slot")):
                raise ConfigError("wake-state.json 无效")
        return history
    except ValueError as exc:
        raise ConfigError("wake-state.json 损坏，已停止唤醒") from exc


def refresh_after_wake(names, cfg):
    """Update provisional deadlines from live results. Share this read with sync."""
    path = state_dir() / "wake-state.json"
    history = _load_history(path)
    cache, shared = {}, {}
    for name in names:
        source = "agy" if name.startswith("agy-") else name
        try:
            windows = live_windows(name, cfg, cache, bypass_cache=True)
        except (probes.ProbeError, OSError) as exc:
            log.warning("%s post-wake probe skipped: %s", name, exc)
            shared[source] = (None, str(exc))
            continue
        observe(name, windows, history[name], datetime.now(timezone.utc), anchored=True)
        if source != "claude":
            shared[source] = (cache.get(source, windows), None)
    save_json(path, history)
    return shared


def run_wake(cfg, targets, ui, dry_run, *, snapshots=None):
    """Share live CLI reads with this run's sync, never across invocations."""
    rules = policies()
    names = resolve_targets(cfg, targets) if targets else list(rules)
    if any(n not in TOOLS for n in names):
        raise ConfigError("wake 使用工具名，不带 -5h 或 -expiry")
    enabled = []
    for name in names:
        if rules.get(name, {}).get("enabled"):
            enabled.append(name)
        elif targets and dry_run and name in rules:
            ui.info(f"[{name}] [dry-run] 工具已关闭，仅预览开启后的判断")
            enabled.append(name)
    if not enabled:
        ui.info("所选工具均未启用唤醒（wake.targets）")
        return [], 0
    path = state_dir() / "wake-state.json"
    history = _load_history(path)
    woke, cache, failed = [], {}, 0
    for name in enabled:
        policy = rules[name]
        if dry_run:
            ui.info(f"[{name}] [dry-run] model={policy['model']} effort=low")
        state = history.setdefault(name, {})
        now = datetime.now(timezone.utc)
        due = due_periods(policy, state, now)
        # A regular run also refreshes deadlines for wake-only tools. A targeted
        # wake tick skips all probes until a rule is due.
        if not due and snapshots is None:
            ui.info(f"[{name}] 跳过：不在计划内、已启动或冷却中")
            continue
        try:
            windows = live_windows(name, cfg, cache, bypass_cache=True)
        except (probes.ProbeError, OSError) as exc:
            log.warning("%s wake probe skipped: %s", name, exc)
            ui.info(f"[{name}] 跳过：无法核实额度")
            continue
        if snapshots is not None:
            if name == "codex":
                snapshots["codex"] = (windows, None)
            elif name.startswith("agy-") and "agy" in cache:
                # The full response covers both model groups.
                snapshots["agy"] = (cache["agy"], None)
        now = datetime.now(timezone.utc)
        old = state.copy()
        usage = observe(name, windows, state, now)
        if not dry_run and old != state:
            save_json(path, history)
        due = due_periods(policy, state, now)
        if not due or any(period not in usage for period in PERIOD_SECONDS):
            ui.info(f"[{name}] 跳过：已有活跃周期或额度数据不足")
            continue
        if (usage["weekly"] >= 100 or 100 - usage["weekly"] < policy["min_weekly_remaining"]
                or usage["five_hour"] >= 100):
            ui.info(f"[{name}] 跳过：剩余额度不足")
            continue
        reason = ", ".join(due)
        if dry_run:
            ui.info(f"[{name}] [dry-run] 将唤醒一次 ({reason}, {policy['model']})")
            continue
        # Reserve before invoking the CLI. A crash or timeout can leave the result unknown.
        state["attempt"] = now.timestamp()
        for period, slot in due.items():
            if slot:
                state[period + "_slot"] = slot
        save_json(path, history)
        try:
            send_prompt(name, policy["model"], cfg)
        except (subprocess.TimeoutExpired, OSError, probes.ProbeError) as exc:
            log.error("%s wake failed: %s", name, type(exc).__name__)
            ui.error(f"[{name}] 唤醒失败或未确认，已记录尝试并进入冷却")
            failed = 1
            continue
        # One request may start BOTH windows. Preserve already-running deadlines.
        finished = datetime.now(timezone.utc)
        for period, seconds in PERIOD_SECONDS.items():
            if usage[period] == 0 and state.get(period, 0) <= now.timestamp():
                state[period] = finished.timestamp() + seconds
                if period == "weekly":
                    state.pop("weekly_used", None)
        save_json(path, history)
        log.info("%s wake completed (%s)", name, reason)
        ui.info(f"[{name}] 已发送一次唤醒请求 ({reason})")
        woke.append(name)
    return woke, failed
