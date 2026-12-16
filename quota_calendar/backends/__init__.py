"""Calendar backend abstraction supporting Google, Outlook, and Apple Calendar."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .. import webhook
from ..config import ConfigError

BACKENDS = ("google", "outlook", "apple")


class BackendError(webhook.WebhookError):
    """Raised when a calendar backend operation fails."""


class CalendarBackend:
    name = ""

    def __init__(self, default_calendar_id: str = ""):
        self.default_calendar_id = default_calendar_id

    def ping(self, calendar_id: str = "") -> Dict[str, Any]:  # pragma: no cover - interface
        raise NotImplementedError

    def get(self, key: str, calendar_id: str = "", event_id: str = "") -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def upsert(self, payload: Dict[str, Any], event_id: str = "") -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def delete(self, key: str, calendar_id: str = "", event_id: str = "") -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError


def _has_real_google(g: Dict[str, Any]) -> bool:
    url = str(g.get("webhook_url") or "").strip()
    secret = str(g.get("secret") or "").strip()
    if not url or not secret:
        return False
    if "XXXXXXXX" in url or secret == "change-me-to-the-same-value-as-QCAL_SECRET":
        return False
    return True


def build_backend(cfg: Dict[str, Any], name: str) -> CalendarBackend:
    from .apple import AppleBackend
    from .google import GoogleBackend
    from .outlook import OutlookBackend

    timeout = float(cfg.get("http_timeout_seconds", 30))
    backends_cfg = cfg.get("backends") or {}
    if name == "google":
        g = backends_cfg.get("google") or {
            "webhook_url": cfg.get("webhook_url", ""),
            "secret": cfg.get("secret", ""),
            "calendar_id": cfg.get("calendar_id", ""),
        }
        return GoogleBackend(g.get("webhook_url", ""), g.get("secret", ""), g.get("calendar_id", ""), timeout)
    if name == "outlook":
        o = backends_cfg.get("outlook") or {}
        return OutlookBackend(o.get("client_id", ""), o.get("tenant", "common") or "common",
                              o.get("calendar_id", ""), timeout)
    if name == "apple":
        a = backends_cfg.get("apple") or {}
        return AppleBackend(a.get("calendar_name", ""), timeout)
    raise ConfigError(f"未知日历后端 {name!r}；可选: {', '.join(BACKENDS)}")


def enabled_backends(cfg: Dict[str, Any], only: Optional[Sequence[str]] = None) -> List[CalendarBackend]:
    if only:
        names: List[str] = []
        for raw in only:
            name = raw.strip().lower()
            if name not in BACKENDS:
                raise ConfigError(f"未知日历后端 {raw!r}；可选: {', '.join(BACKENDS)}")
            if name not in names:
                names.append(name)
        return [build_backend(cfg, name) for name in names]

    backends_cfg = cfg.get("backends") or {}
    g = backends_cfg.get("google") or {
        "enabled": None,
        "webhook_url": cfg.get("webhook_url", ""),
        "secret": cfg.get("secret", ""),
        "calendar_id": cfg.get("calendar_id", ""),
    }
    o = backends_cfg.get("outlook") or {}
    a = backends_cfg.get("apple") or {}

    outlook_on = bool(o.get("enabled"))
    apple_on = bool(a.get("enabled"))
    g_flag = g.get("enabled")
    if isinstance(g_flag, bool):
        google_on = g_flag
    else:
        google_on = _has_real_google(g) or (not outlook_on and not apple_on)

    chosen = []
    if google_on:
        chosen.append(build_backend(cfg, "google"))
    if outlook_on:
        chosen.append(build_backend(cfg, "outlook"))
    if apple_on:
        chosen.append(build_backend(cfg, "apple"))
    if not chosen:
        raise ConfigError("未启用任何日历后端（请在配置中启用 google、outlook 或 apple）")
    return chosen
