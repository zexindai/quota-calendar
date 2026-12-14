"""Minimal client for the Apps Script webhook (stdlib only)."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict


class WebhookError(Exception):
    pass


def call(url: str, secret: str, payload: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
    if not url or not secret:
        raise WebhookError("webhook_url / secret not configured (run `qcal init`)")
    body = json.dumps({**payload, "secret": secret}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "quota-calendar/0.1"})
    # Apps Script answers POST with a 302 to script.googleusercontent.com;
    # urllib follows it as a GET, which is exactly what Apps Script expects.
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise WebhookError(f"HTTP {exc.code} from webhook") from exc
    except urllib.error.URLError as exc:
        raise WebhookError(f"webhook unreachable: {exc.reason}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        hint = " (is the web app deployed with access 'Anyone'?)" if "<html" in raw[:200].lower() else ""
        raise WebhookError(f"webhook returned non-JSON response{hint}") from None
    if not data.get("ok"):
        raise WebhookError(f"webhook error: {data.get('error', 'unknown')}")
    return data
