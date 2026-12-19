"""Configuration and state locations (kept outside the repository)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Dict

APP = "quota-calendar"


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(Path.home(), ".config")
    return Path(base) / APP


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(Path.home(), ".local", "state")
    return Path(base) / APP


def config_path() -> Path:
    if os.environ.get("QCAL_CONFIG"):
        return Path(os.environ["QCAL_CONFIG"])
    toml = config_dir() / "config.toml"
    legacy = config_dir() / "config.json"
    return legacy if not toml.exists() and legacy.is_file() else toml


DEFAULTS: Dict[str, Any] = {
    "webhook_url": "",
    "secret": "",
    "calendar_id": "",            # empty = your default Google Calendar
    "timezone": "",               # empty = system local timezone (for parsing/printing)
    "event_duration_minutes": 15,
    "reminder_minutes": [10],     # popup reminders; [] = none, null = leave as-is
    "color": "",                  # e.g. "PALE_BLUE", "11"; empty = calendar default
    "dedupe_tolerance_seconds": 120,
    "skip_when_unused": True,     # quota untouched => reset time floats; don't chase it
    "event_language": "en",
    "event_title_quota": "remaining",
    "verify_interval_hours": 24,
    "http_timeout_seconds": 30,
    "probe_timeout_seconds": 45,
    "codex_bin": "",              # empty = auto-detect
    "agy_bin": "",                # empty = auto-detect
    "targets": {
        "codex": {
            "title": "Codex Reset",
            "source": "codex",
            "enabled": True,
        },
        "codex-expiry": {
            "title": "Codex Reset Expiry",
            "source": "codex-expiry",
            "reminder_minutes": [4320, 1440],
            "enabled": True,
        },
        "agy-claude": {
            "title": "AGY Claude Reset",
            "source": "agy",
            "bucket": "3p-weekly",
            "enabled": True,
        },
        "agy-gemini": {
            "title": "AGY Gemini Reset",
            "source": "agy",
            "bucket": "gemini-weekly",
            "enabled": True,
        },
        "claude": {
            "title": "Claude Reset",
            "source": "manual",
            "oauth_probe": False,
            "enabled": True,
        },
    },
    "aliases": {
        "agy": "agy-gemini",
        "antigravity": "agy-gemini",
        "gemini": "agy-gemini",
        "cx": "codex",
    },
}

TOOLS = ("codex", "agy-claude", "agy-gemini", "claude")
PERIODS = {"weekly": "", "five_hour": "-5h", "reset_expiry": "-expiry"}
ZH_TITLES = {
    "codex": "Codex 额度刷新",
    "codex-5h": "Codex 5小时额度刷新",
    "codex-expiry": "Codex 重置卡到期",
    "agy-claude": "AGY Claude 额度刷新",
    "agy-claude-5h": "AGY Claude 5小时额度刷新",
    "agy-gemini": "AGY Gemini 额度刷新",
    "agy-gemini-5h": "AGY Gemini 5小时额度刷新",
    "claude": "Claude 额度刷新",
    "claude-5h": "Claude 5小时额度刷新",
}

for _name in TOOLS:
    _base = DEFAULTS["targets"][_name]
    DEFAULTS["targets"][_name + "-5h"] = {
        "title": _base["title"].replace("Reset", "5h Reset"),
        "source": "claude" if _name == "claude" else _base["source"],
        "enabled": False,
        "reminder_minutes": [],
        **({"oauth_probe": _base["oauth_probe"]} if "oauth_probe" in _base else {}),
        **({"bucket": _base["bucket"].replace("weekly", "5h")} if "bucket" in _base else {}),
    }

SECRET_KEYS = ("secret", "webhook_url")


class ConfigError(Exception):
    pass


def _merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if k == "targets" and isinstance(v, dict):
            tg = out.setdefault("targets", {})
            for name, spec in v.items():
                if spec is None:
                    tg.pop(name, None)
                elif isinstance(spec, dict):
                    tg[name] = {**tg.get(name, {}), **spec}
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        else:
            out[k] = v
    return out


def check_keys(data, allowed, where):
    if not isinstance(data, dict):
        raise ConfigError(f"{where} 必须是配置表")
    extra = set(data) - set(allowed)
    if extra:
        raise ConfigError(f"{where} 未知选项 {sorted(extra)}")


def _read_file(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".toml":
            try:
                import tomllib
            except ImportError:
                try:
                    import tomli as tomllib
                except ImportError as exc:
                    raise ConfigError("读取 TOML 需要 Python 3.11+ 或安装 tomli") from exc
            data = tomllib.loads(raw)
        else:
            data = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} 必须是 JSON 对象")
    return data


def read_wake_settings():
    path = config_path()
    if path.suffix.lower() != ".toml":
        return _read_file(path.with_name("wake.json"))
    section = _read_file(path).get("wake", {})
    if not isinstance(section, dict):
        raise ConfigError("wake 必须是配置表")
    if not section:
        return {}
    targets = section.pop("targets", {})
    return {"defaults": section, "targets": targets}


def _validate_backend_section(section, allowed, name):
    check_keys(section, allowed, name)
    for key, value in section.items():
        if key == "enabled":
            if type(value) is not bool:
                raise ConfigError(f"{name}.enabled 必须为布尔值")
        elif not isinstance(value, str):
            raise ConfigError(f"{name}.{key} 必须是字符串")


def _toml_settings(data):
    """Translate the public TOML tables to the same settings used by the CLI."""
    check_keys(data, ("general", "google", "outlook", "apple", "aliases", "sync", "reminders", "targets", "wake"),
               "config.toml")
    general = data.get("general", {})
    google = data.get("google", {})
    outlook = data.get("outlook", {})
    apple = data.get("apple", {})
    _validate_backend_section(google, ("enabled", "webhook_url", "secret", "calendar_id"), "google")
    _validate_backend_section(outlook, ("enabled", "client_id", "tenant", "calendar_id"), "outlook")
    _validate_backend_section(apple, ("enabled", "calendar_name", "calendar_id"), "apple")
    check_keys(general, (set(DEFAULTS) - {"webhook_url", "secret", "calendar_id", "targets", "aliases"})
               | {"claude_bin"}, "general")
    for key, value in general.items():
        if type(value) is not type(DEFAULTS.get(key, "")):
            raise ConfigError(f"general.{key} 类型错误")
        if type(value) is int and value < (0 if key in ("dedupe_tolerance_seconds", "verify_interval_hours") else 1):
            raise ConfigError(f"general.{key} 数值无效")
    aliases = data.get("aliases", {})
    if not isinstance(aliases, dict):
        raise ConfigError("aliases 必须是配置表")
    for key, value in aliases.items():
        if not isinstance(value, str) and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise ConfigError(f"aliases.{key} 必须是目标名或目标名列表")
    google_top = {k: google[k] for k in ("webhook_url", "secret", "calendar_id") if k in google}
    user = {**general, **google_top, "aliases": aliases, "targets": {},
            "_backends": {"google": google, "outlook": outlook, "apple": apple}}
    settings = {key: data[key] for key in ("sync", "reminders", "targets") if key in data}
    switches = settings.get("sync", {})
    if isinstance(switches, dict) and isinstance(switches.get("claude"), dict):
        claude = switches["claude"]
        spec = {key: claude.pop(key) for key in ("source", "schedule", "oauth_probe") if key in claude}
        if "oauth_probe" in spec and type(spec["oauth_probe"]) is not bool:
            raise ConfigError("sync.claude.oauth_probe 必须为布尔值")
        if "schedule" in spec or "oauth_probe" in spec:
            spec.setdefault("source", "claude")
        if spec.get("source", "claude") not in ("manual", "weekly", "claude"):
            raise ConfigError("sync.claude.source 应为 manual、weekly 或 claude")
        if spec:
            user["targets"]["claude"] = spec
        if "oauth_probe" in spec:
            user["targets"]["claude-5h"] = {"oauth_probe": spec["oauth_probe"]}
    return user, settings


def apply_sync_settings(cfg, data, manual_claude=False):
    check_keys(data, ("sync", "targets", "reminders"), "sync")
    switches, overrides, reminders = (data.get(k, {}) for k in ("sync", "targets", "reminders"))
    targets = cfg["targets"]
    check_keys(switches, TOOLS, "sync")
    check_keys(overrides, targets, "targets")
    check_keys(reminders, PERIODS, "reminders")
    for tool, rules in switches.items():
        check_keys(rules, PERIODS if tool == "codex" else ("weekly", "five_hour"), tool)
        for period, enabled in rules.items():
            name = tool + PERIODS[period]
            if type(enabled) is not bool or name not in targets:
                raise ConfigError(f"sync.{tool}.{period} 无效")
            spec = targets[name]
            spec["enabled"] = enabled
            # Only explicitly opted-out calendar targets are candidates for removal.
            spec["remove_disabled"] = not enabled
            if name == "claude" and enabled and spec["source"] == "manual" and not manual_claude:
                spec["source"] = "claude"
    for name, spec in targets.items():
        period = "reset_expiry" if name == "codex-expiry" else "five_hour" if name.endswith("-5h") else "weekly"
        if period in reminders:
            spec["reminder_minutes"] = reminders[period]
        override = overrides.get(name, {})
        check_keys(override, ("title", "reminder_minutes", "color", "event_duration_minutes",
                              "calendar_id", "outlook_calendar_id", "apple_calendar_id", "bucket"), name)
        spec.update(override)
        if "title" in override and (not isinstance(spec["title"], str) or not spec["title"].strip()):
            raise ConfigError(f"{name}.title 无效")
        duration = spec.get("event_duration_minutes", 15)
        if type(duration) is not int or duration < 1:
            raise ConfigError(f"{name}.event_duration_minutes 无效")
        times = spec.get("reminder_minutes")
        if times is not None and (not isinstance(times, list) or len(times) > 5 or
                                  any(type(t) is not int or not 5 <= t <= 40320 for t in times)):
            raise ConfigError(f"{name}.reminder_minutes 需要 0–5 个介于 5–40320 的整数")


def load_config(*, sync=True) -> Dict[str, Any]:
    path = config_path()
    user = _read_file(path)
    settings: Dict[str, Any] = {}
    if path.suffix.lower() == ".toml":
        user, settings = _toml_settings(user)
    elif sync:
        settings = _read_file(path.with_name("sync.json"))
    explicit_titles = set()
    for src in (user.get("targets"), settings.get("targets")):
        if isinstance(src, dict):
            explicit_titles.update(k for k, v in src.items() if isinstance(v, dict) and "title" in v)
    backends_raw = user.pop("_backends", None)
    if backends_raw is None:
        backends_raw = {
            "google": user.get("google") if isinstance(user.get("google"), dict) else {},
            "outlook": user.get("outlook") if isinstance(user.get("outlook"), dict) else {},
            "apple": user.get("apple") if isinstance(user.get("apple"), dict) else {},
        }
    cfg = _merge(DEFAULTS, user)
    if sync:
        manual = (user.get("targets", {}).get("claude") or {}).get("source") == "manual"
        apply_sync_settings(cfg, settings, manual_claude=manual)
    if cfg.get("event_language") not in ("en", "zh"):
        raise ConfigError("general.event_language 必须为 'en' 或 'zh'")
    if cfg.get("event_title_quota") not in ("remaining", "used", "off"):
        raise ConfigError("general.event_title_quota 必须为 'remaining'、'used' 或 'off'")
    if type(cfg.get("verify_interval_hours")) is not int or cfg["verify_interval_hours"] < 0:
        raise ConfigError("general.verify_interval_hours 必须为非负整数")
    if cfg["event_language"] == "zh":
        for name, zh_title in ZH_TITLES.items():
            if name in cfg["targets"] and name not in explicit_titles:
                cfg["targets"][name]["title"] = zh_title
    # Environment overrides (handy for CI / secret managers).
    if os.environ.get("QCAL_WEBHOOK_URL"):
        cfg["webhook_url"] = os.environ["QCAL_WEBHOOK_URL"]
    if os.environ.get("QCAL_SECRET"):
        cfg["secret"] = os.environ["QCAL_SECRET"]
    g_sec = backends_raw.get("google") or {}
    o_sec = backends_raw.get("outlook") or {}
    a_sec = backends_raw.get("apple") or {}
    cfg["backends"] = {
        "google": {
            "enabled": g_sec.get("enabled") if isinstance(g_sec.get("enabled"), bool) else None,
            "webhook_url": cfg["webhook_url"],
            "secret": cfg["secret"],
            "calendar_id": cfg["calendar_id"],
        },
        "outlook": {
            "enabled": bool(o_sec.get("enabled", False)),
            "client_id": os.environ.get("QCAL_OUTLOOK_CLIENT_ID") or str(o_sec.get("client_id", "")),
            "tenant": str(o_sec.get("tenant") or "common"),
            "calendar_id": str(o_sec.get("calendar_id", "")),
        },
        "apple": {
            "enabled": bool(a_sec.get("enabled", False)),
            "calendar_name": str(a_sec.get("calendar_name") or a_sec.get("calendar_id") or ""),
        },
    }
    cfg["_path"] = str(path)
    return cfg


def resolve_targets(cfg: Dict[str, Any], names) -> list:
    targets = cfg["targets"]
    aliases = cfg.get("aliases", {})
    out = []
    for raw in names:
        name = raw.strip().lower()
        val = aliases.get(name, name)
        for n in (val if isinstance(val, list) else [val]):
            if n not in targets:
                raise ConfigError(
                    f"unknown target {raw!r}; known: {', '.join(sorted(targets))}"
                    + (f"; aliases: {', '.join(sorted(aliases))}" if aliases else "")
                )
            if n not in out:
                out.append(n)
    return out


TEMPLATE = {
    "webhook_url": "https://script.google.com/macros/s/XXXXXXXX/exec",
    "secret": "change-me-to-the-same-value-as-QCAL_SECRET",
    "calendar_id": "",
    "event_duration_minutes": 15,
    "reminder_minutes": [10],
    "aliases": {"agy": "agy-gemini"},
}


def write_template(path: Path, webhook_url: str = "", secret: str = "") -> None:
    data = dict(TEMPLATE)
    if webhook_url:
        data["webhook_url"] = webhook_url
    if secret:
        data["secret"] = secret
    if path.suffix.lower() == ".toml":
        template = Path(__file__).with_name("config.example.toml").read_text(encoding="utf-8")
        lines = []
        for line in template.splitlines():
            key = line.partition("=")[0].strip()
            if key in SECRET_KEYS:
                line = f"{key} = " + json.dumps(data[key], ensure_ascii=False).replace("\x7f", "\\u007f")
            lines.append(line)
        content = "\n".join(lines) + "\n"
    else:
        content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.chmod(path, 0o600)
        fh.write(content)
