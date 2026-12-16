"""Google Calendar backend via Apps Script webhook."""
from __future__ import annotations

from typing import Any, Dict

from .. import webhook
from . import CalendarBackend


class GoogleBackend(CalendarBackend):
    name = "google"

    def __init__(self, url: str, secret: str, default_calendar_id: str = "", timeout: float = 30.0):
        super().__init__(default_calendar_id)
        self.url = url
        self.secret = secret
        self.timeout = timeout

    def ping(self, calendar_id: str = "") -> Dict[str, Any]:
        return webhook.call(
            self.url, self.secret,
            {"action": "ping", "calendar_id": calendar_id or self.default_calendar_id},
            self.timeout,
        )

    def get(self, key: str, calendar_id: str = "", event_id: str = "") -> Dict[str, Any]:
        return webhook.call(
            self.url, self.secret,
            {"action": "get", "key": key, "calendar_id": calendar_id},
            self.timeout,
        )

    def upsert(self, payload: Dict[str, Any], event_id: str = "") -> Dict[str, Any]:
        return webhook.call(self.url, self.secret, payload, self.timeout)

    def delete(self, key: str, calendar_id: str = "", event_id: str = "") -> Dict[str, Any]:
        return webhook.call(
            self.url, self.secret,
            {"action": "delete", "key": key, "calendar_id": calendar_id},
            self.timeout,
        )
