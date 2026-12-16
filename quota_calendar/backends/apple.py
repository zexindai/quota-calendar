"""Apple Calendar backend for macOS via JXA (osascript, stdlib only)."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from typing import Any, Dict

from . import BackendError, CalendarBackend

JXA_SCRIPT = r"""
function run(argv) {
  try {
    var req = JSON.parse(argv[0] || '{}');
    return JSON.stringify(handle_(req));
  } catch (err) {
    return JSON.stringify({ ok: false, error: String(err && err.message ? err.message : err) });
  }
}

function resolveCalendar_(app, name) {
  if (name) {
    var cal = app.calendars.byName(name);
    if (!cal.exists()) throw new Error('calendar not found: ' + name);
    return cal;
  }
  var all = app.calendars();
  if (!all.length) throw new Error('no calendars found in Calendar.app');
  return all[0];
}

function findEvent_(app, cal, key, eventId) {
  if (eventId) {
    var byUid = cal.events.whose({ uid: eventId })();
    if (byUid.length) return { ev: byUid[0], hadMapping: true };
  }
  var marker = '[qcal:' + key + ']';
  var matches = cal.events.whose({ description: { _contains: marker } })();
  if (!matches.length) return { ev: null, hadMapping: !!eventId };
  for (var i = 1; i < matches.length; i++) {
    try { app.delete(matches[i]); } catch (e) {}
  }
  return { ev: matches[0], hadMapping: !!eventId };
}

function applyAlarms_(app, ev, reminders) {
  if (!Array.isArray(reminders)) return;
  try {
    var existing = ev.displayAlarms();
    for (var i = existing.length - 1; i >= 0; i--) {
      app.delete(existing[i]);
    }
  } catch (e) {}
  reminders.slice(0, 5).forEach(function (m) {
    var n = Number(m);
    if (isFinite(n) && n >= 0 && n <= 40320) {
      ev.displayAlarms.push(app.DisplayAlarm({ triggerInterval: -Math.round(n) }));
    }
  });
}

function handle_(req) {
  var app = Application('Calendar');
  var cal = resolveCalendar_(app, req.calendar_id || '');
  var action = req.action || 'upsert';
  if (action === 'ping') {
    var tz = 'local';
    try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || 'local'; } catch (e) {}
    return { ok: true, result: 'pong', calendar: cal.name(), timezone: tz };
  }
  var found = findEvent_(app, cal, req.key, req.event_id || '');
  var ev = found.ev;
  if (action === 'get') {
    if (!ev) return { ok: true, result: 'absent' };
    return {
      ok: true,
      result: 'found',
      event_id: ev.uid(),
      start: ev.startDate().toISOString(),
      end: ev.endDate().toISOString(),
      title: ev.summary()
    };
  }
  if (action === 'delete') {
    if (!ev) return { ok: true, result: 'absent' };
    var uid = ev.uid();
    app.delete(ev);
    return { ok: true, result: 'deleted', event_id: uid };
  }
  if (action !== 'upsert') throw new Error('unknown action: ' + action);

  var start = new Date(req.start);
  var end = req.end ? new Date(req.end) : new Date(start.getTime() + 15 * 60000);
  if (isNaN(start.getTime())) throw new Error('invalid start: ' + req.start);
  if (end.getTime() <= start.getTime()) end = new Date(start.getTime() + 60000);
  var marker = '[qcal:' + req.key + ']';
  var desc = (req.description ? String(req.description) + '\n' : '') + marker;
  var title = String(req.title || ('Quota reset: ' + req.key));
  var result;

  if (!ev) {
    ev = app.Event({ summary: title, startDate: start, endDate: end, description: desc });
    cal.events.push(ev);
    result = found.hadMapping ? 'recreated' : 'created';
  } else {
    var curStart = ev.startDate().getTime();
    var curEnd = ev.endDate().getTime();
    var sameTime = Math.abs(curStart - start.getTime()) < 1000 && Math.abs(curEnd - end.getTime()) < 1000;
    var sameText = ev.summary() === title && String(ev.description() || '') === desc;
    if (!sameTime) {
      ev.startDate = start;
      ev.endDate = end;
    }
    if (ev.summary() !== title) ev.summary = title;
    if (String(ev.description() || '') !== desc) ev.description = desc;
    result = !sameTime ? 'moved' : (sameText ? 'unchanged' : 'updated');
  }
  applyAlarms_(app, ev, req.reminders);
  return {
    ok: true,
    result: result,
    event_id: ev.uid(),
    start: ev.startDate().toISOString(),
    end: ev.endDate().toISOString()
  };
}
"""


class AppleBackend(CalendarBackend):
    name = "apple"

    def __init__(self, calendar_name: str = "", timeout: float = 30.0):
        super().__init__(calendar_name)
        self.timeout = timeout

    def _run(self, req: Dict[str, Any]) -> Dict[str, Any]:
        if sys.platform != "darwin":
            raise BackendError("Apple 日历后端仅支持 macOS")
        osascript = shutil.which("osascript")
        if not osascript:
            raise BackendError("未找到 osascript 命令")
        try:
            cp = subprocess.run(
                [osascript, "-l", "JavaScript", "-", json.dumps(req)],
                input=JXA_SCRIPT, capture_output=True, text=True, timeout=self.timeout,
            )
        except subprocess.TimeoutExpired:
            raise BackendError("Apple Calendar (osascript) timed out") from None
        except OSError as exc:
            raise BackendError(f"cannot run osascript: {exc}") from exc
        raw = (cp.stdout or "").strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            err = (cp.stderr or raw or "").strip()
            raise BackendError(f"Apple Calendar 调用失败: {err or f'exit {cp.returncode}'}") from None
        if not data.get("ok"):
            raise BackendError(f"Apple Calendar error: {data.get('error', 'unknown')}")
        return data

    def ping(self, calendar_id: str = "") -> Dict[str, Any]:
        return self._run({"action": "ping", "calendar_id": calendar_id or self.default_calendar_id})

    def get(self, key: str, calendar_id: str = "", event_id: str = "") -> Dict[str, Any]:
        return self._run({"action": "get", "key": key, "calendar_id": calendar_id, "event_id": event_id})

    def upsert(self, payload: Dict[str, Any], event_id: str = "") -> Dict[str, Any]:
        return self._run({**payload, "action": "upsert", "event_id": event_id})

    def delete(self, key: str, calendar_id: str = "", event_id: str = "") -> Dict[str, Any]:
        return self._run({"action": "delete", "key": key, "calendar_id": calendar_id, "event_id": event_id})
