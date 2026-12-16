"""Outlook Calendar backend via Microsoft Graph API + OAuth2 Device Code Flow (stdlib only)."""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..config import state_dir
from ..state import save_json
from . import BackendError, CalendarBackend

log = logging.getLogger("qcal")

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
AUTH_BASE = "https://login.microsoftonline.com"
SCOPES = "offline_access Calendars.ReadWrite"
EXT_PROP_ID = "String {00020329-0000-0000-C000-000000000046} Name qcal_key"
AUTH_FILE = "outlook-auth.json"
RETRYABLE_HTTP = (429, 500, 502, 503, 504)

EVENT_SELECT = "id,subject,start,end,body,isReminderOn,reminderMinutesBeforeStart,isCancelled,categories"


def auth_path() -> Path:
    return state_dir() / AUTH_FILE


def _graph_dt(iso_utc: str) -> Dict[str, str]:
    dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).astimezone(timezone.utc)
    return {"dateTime": dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}


def _parse_graph_dt(dt_obj: Optional[Dict[str, Any]]) -> str:
    if not isinstance(dt_obj, dict) or not dt_obj.get("dateTime"):
        return ""
    raw = str(dt_obj["dateTime"]).split(".", 1)[0].rstrip("Z")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return str(dt_obj["dateTime"])
    if dt.tzinfo is None:
        tz_name = dt_obj.get("timeZone") or "UTC"
        if tz_name.upper() == "UTC":
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            try:
                from zoneinfo import ZoneInfo
                dt = dt.replace(tzinfo=ZoneInfo(tz_name))
            except Exception:
                dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _post_form(url: str, params: Dict[str, str], timeout: float) -> Tuple[int, Dict[str, Any]]:
    body = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "quota-calendar/0.1"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            raise BackendError(f"Outlook OAuth HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise BackendError(f"Outlook OAuth unreachable: {exc}") from exc


def authenticate(client_id: str, tenant: str = "common", ui=None, timeout: float = 30.0) -> Dict[str, Any]:
    if not client_id:
        raise BackendError("outlook.client_id 未配置（请在 config.toml [outlook] 中填写或传入 --client-id）")
    t = urllib.parse.quote(tenant or "common", safe="")
    status, dc = _post_form(f"{AUTH_BASE}/{t}/oauth2/v2.0/devicecode",
                           {"client_id": client_id, "scope": SCOPES}, timeout)
    if status >= 400 or not dc.get("device_code"):
        raise BackendError(f"Outlook 发起设备码登录失败：{dc.get('error_description') or dc.get('error') or status}")

    msg = dc.get("message") or f"请打开 {dc.get('verification_uri')} 并输入代码：{dc.get('user_code')}"
    if ui:
        ui.info(msg)
    else:
        print(msg)

    interval = max(1, int(dc.get("interval", 5)))
    deadline = time.monotonic() + int(dc.get("expires_in", 900))
    token_url = f"{AUTH_BASE}/{t}/oauth2/v2.0/token"
    while True:
        if time.monotonic() >= deadline:
            raise BackendError("Outlook 设备码已过期，请重试 `qcal auth outlook`")
        time.sleep(interval)
        code, tok = _post_form(token_url, {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": client_id,
            "device_code": dc["device_code"],
        }, timeout)
        if code < 400 and tok.get("access_token"):
            record = {
                "client_id": client_id,
                "tenant": tenant or "common",
                "access_token": tok["access_token"],
                "refresh_token": tok.get("refresh_token", ""),
                "expires_at": time.time() + int(tok.get("expires_in", 3600)),
                "scope": tok.get("scope", SCOPES),
            }
            save_json(auth_path(), record)
            return record
        err = tok.get("error", "")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise BackendError(f"Outlook 授权失败：{tok.get('error_description') or err or code}")


class OutlookBackend(CalendarBackend):
    name = "outlook"

    def __init__(self, client_id: str, tenant: str = "common",
                 default_calendar_id: str = "", timeout: float = 30.0):
        super().__init__(default_calendar_id)
        self.client_id = client_id
        self.tenant = tenant or "common"
        self.timeout = timeout

    def _access_token(self) -> str:
        p = auth_path()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise BackendError("Outlook 尚未授权，请先运行 `qcal auth outlook`") from None
        if data.get("access_token") and float(data.get("expires_at", 0)) > time.time() + 60:
            return str(data["access_token"])

        refresh = data.get("refresh_token")
        cid = self.client_id or data.get("client_id", "")
        ten = self.tenant or data.get("tenant", "common")
        if not refresh or not cid:
            raise BackendError("Outlook 授权信息不完整，请重新运行 `qcal auth outlook`")
        t = urllib.parse.quote(ten, safe="")
        code, tok = _post_form(f"{AUTH_BASE}/{t}/oauth2/v2.0/token", {
            "grant_type": "refresh_token",
            "client_id": cid,
            "refresh_token": str(refresh),
            "scope": SCOPES,
        }, self.timeout)
        if code >= 400 or not tok.get("access_token"):
            raise BackendError(
                f"Outlook 刷新令牌失败（{tok.get('error') or code}），请重新运行 `qcal auth outlook`"
            )
        data.update({
            "client_id": cid,
            "tenant": ten,
            "access_token": tok["access_token"],
            "refresh_token": tok.get("refresh_token", refresh),
            "expires_at": time.time() + int(tok.get("expires_in", 3600)),
        })
        save_json(p, data)
        return str(data["access_token"])

    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None,
                 allow_404: bool = False, retries: int = 2, retry_delay: float = 1.0) -> Optional[Dict[str, Any]]:
        url = path if path.startswith("https://") else f"{GRAPH_BASE}{path}"
        token = self._access_token()
        raw_body = None if body is None else json.dumps(body).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Prefer": 'outlook.timezone="UTC"',
            "User-Agent": "quota-calendar/0.1",
        }
        if raw_body is not None:
            headers["Content-Type"] = "application/json"

        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=raw_body, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace").strip()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                if allow_404 and exc.code == 404:
                    return None
                if exc.code in RETRYABLE_HTTP and attempt < retries:
                    wait = retry_delay * (2 ** attempt)
                    if exc.headers and exc.headers.get("Retry-After"):
                        try:
                            wait = max(wait, float(exc.headers["Retry-After"]))
                        except ValueError:
                            pass
                    log.warning("outlook HTTP %s, retrying (%d/%d)", exc.code, attempt + 1, retries)
                    time.sleep(wait)
                    continue
                if exc.code == 401:
                    raise BackendError("Outlook 鉴权失败 (HTTP 401)，请重新运行 `qcal auth outlook`") from exc
                detail = ""
                try:
                    err_json = json.loads(exc.read().decode("utf-8", "replace"))
                    detail = (err_json.get("error") or {}).get("message", "")
                except Exception:
                    pass
                raise BackendError(f"Outlook Graph HTTP {exc.code}" + (f": {detail}" if detail else "")) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < retries:
                    log.warning("outlook unreachable (%s), retrying (%d/%d)", exc, attempt + 1, retries)
                    time.sleep(retry_delay * (2 ** attempt))
                    continue
                raise BackendError(f"Outlook Graph unreachable: {exc}") from exc
        return None  # pragma: no cover

    def _cal_prefix(self, calendar_id: str) -> str:
        cid = calendar_id or ""
        return "/me/calendar" if not cid else f"/me/calendars/{urllib.parse.quote(cid, safe='')}"

    def ping(self, calendar_id: str = "") -> Dict[str, Any]:
        cid = calendar_id if calendar_id != "" else self.default_calendar_id
        cal = self._request("GET", f"{self._cal_prefix(cid)}?$select=id,name") or {}
        tz = "UTC"
        try:
            mb = self._request("GET", "/me/mailboxSettings?$select=timeZone") or {}
            tz = mb.get("timeZone") or "UTC"
        except BackendError:
            pass
        return {"ok": True, "result": "pong", "calendar": cal.get("name", "Outlook"), "timezone": tz}

    def _find_event(self, key: str, calendar_id: str = "", event_id: str = "") -> Tuple[Optional[Dict[str, Any]], bool]:
        had_mapping = bool(event_id)
        if event_id:
            ev = self._request(
                "GET", f"/me/events/{urllib.parse.quote(event_id, safe='')}?$select={EVENT_SELECT}",
                allow_404=True,
            )
            if ev and not ev.get("isCancelled"):
                return ev, True

        safe_key = key.replace("'", "''")
        flt = f"singleValueExtendedProperties/Any(ep: ep/id eq '{EXT_PROP_ID}' and ep/value eq '{safe_key}')"
        query = urllib.parse.urlencode({"$filter": flt, "$select": EVENT_SELECT, "$top": "10"})
        data = self._request("GET", f"{self._cal_prefix(calendar_id)}/events?{query}") or {}
        matches = [item for item in (data.get("value") or []) if not item.get("isCancelled")]
        if not matches:
            return None, had_mapping
        for extra in matches[1:]:
            try:
                self._request("DELETE", f"/me/events/{urllib.parse.quote(extra['id'], safe='')}", allow_404=True)
            except BackendError:
                pass
        return matches[0], had_mapping

    def get(self, key: str, calendar_id: str = "", event_id: str = "") -> Dict[str, Any]:
        ev, _ = self._find_event(key, calendar_id, event_id)
        if not ev:
            return {"ok": True, "result": "absent"}
        return {
            "ok": True,
            "result": "found",
            "event_id": ev["id"],
            "start": _parse_graph_dt(ev.get("start")),
            "end": _parse_graph_dt(ev.get("end")),
            "title": ev.get("subject", ""),
        }

    def upsert(self, payload: Dict[str, Any], event_id: str = "") -> Dict[str, Any]:
        key = payload["key"]
        cal_id = payload.get("calendar_id", "")
        ev, had_mapping = self._find_event(key, cal_id, event_id)
        body: Dict[str, Any] = {
            "subject": str(payload.get("title") or f"{key} Reset"),
            "start": _graph_dt(payload["start"]),
            "end": _graph_dt(payload["end"]),
            "body": {"contentType": "text", "content": str(payload.get("description") or "")},
        }
        reminders = payload.get("reminders")
        if isinstance(reminders, list):
            if reminders:
                mins = max(0, min(40320, int(round(float(reminders[0])))))
                body["isReminderOn"] = True
                body["reminderMinutesBeforeStart"] = mins
            else:
                body["isReminderOn"] = False
                body["reminderMinutesBeforeStart"] = 0
        if payload.get("color"):
            body["categories"] = [str(payload["color"])]

        if not ev:
            body["singleValueExtendedProperties"] = [{"id": EXT_PROP_ID, "value": key}]
            created = self._request("POST", f"{self._cal_prefix(cal_id)}/events", body) or {}
            return {
                "ok": True,
                "result": "recreated" if had_mapping else "created",
                "event_id": created.get("id", ""),
                "start": payload["start"],
                "end": payload["end"],
            }

        same_time = (
            _parse_graph_dt(ev.get("start")) == payload["start"]
            and _parse_graph_dt(ev.get("end")) == payload["end"]
        )
        cur_desc = (ev.get("body") or {}).get("content") or ""
        same_text = ev.get("subject", "") == body["subject"] and cur_desc.strip() == body["body"]["content"].strip()
        same_rem = True
        if isinstance(reminders, list):
            same_rem = (
                bool(ev.get("isReminderOn")) == bool(body["isReminderOn"])
                and (not body["isReminderOn"] or ev.get("reminderMinutesBeforeStart") == body["reminderMinutesBeforeStart"])
            )
        if same_time and same_text and same_rem:
            return {
                "ok": True,
                "result": "unchanged",
                "event_id": ev["id"],
                "start": payload["start"],
                "end": payload["end"],
            }
        self._request("PATCH", f"/me/events/{urllib.parse.quote(ev['id'], safe='')}", body)
        return {
            "ok": True,
            "result": "moved" if not same_time else "updated",
            "event_id": ev["id"],
            "start": payload["start"],
            "end": payload["end"],
        }

    def delete(self, key: str, calendar_id: str = "", event_id: str = "") -> Dict[str, Any]:
        ev, _ = self._find_event(key, calendar_id, event_id)
        if not ev:
            return {"ok": True, "result": "absent"}
        self._request("DELETE", f"/me/events/{urllib.parse.quote(ev['id'], safe='')}", allow_404=True)
        return {"ok": True, "result": "deleted", "event_id": ev["id"]}
