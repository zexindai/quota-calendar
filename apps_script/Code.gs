// quota-calendar — Google Apps Script Webhook
//
// Maintains exactly ONE calendar event per quota "key" (codex, agy-claude, ...).
//   - If the event exists      -> move it in place (setTime), never duplicate.
//   - If it was deleted by hand -> recreate it.
//
// One-time setup (see README):
//   Project Settings -> Script Properties -> add  QCAL_SECRET = <long random string>
//   Deploy -> New deployment -> Web app (Execute as: Me, Access: Anyone)
//
// Request (POST, JSON body):
//   { "secret": "...", "action": "upsert" | "delete" | "ping" | "get",
//     "key": "codex", "title": "...", "start": "<ISO8601>", "end": "<ISO8601>",
//     "description": "...", "calendar_id": "" (empty = default calendar),
//     "reminders": [10], "color": "" (CalendarApp.EventColor name or "1".."11") }
//
// Response JSON: { "ok": true, "result": "created|moved|unchanged|recreated|updated|deleted|absent|pong",
//                  "event_id": "...", "start": "...", "end": "..." }

var TAG_KEY = 'qcal_key';
var PROP_PREFIX = 'qcal_event:';
var SEARCH_BACK_DAYS = 45;
var SEARCH_AHEAD_DAYS = 180;

function doPost(e) {
  try {
    var body = JSON.parse((e && e.postData && e.postData.contents) || '{}');
    return json_(handle_(body));
  } catch (err) {
    return json_({ ok: false, error: String(err && err.message ? err.message : err) });
  }
}

function doGet() {
  // No secrets / data exposed on GET.
  return json_({ ok: true, service: 'quota-calendar', hint: 'use POST' });
}

function handle_(body) {
  var expected = PropertiesService.getScriptProperties().getProperty('QCAL_SECRET');
  if (!expected) return { ok: false, error: 'QCAL_SECRET script property is not configured' };
  if (!body.secret || !safeEqual_(String(body.secret), expected)) {
    return { ok: false, error: 'unauthorized' };
  }

  var action = body.action || 'upsert';
  if (action === 'ping') {
    var calP = getCalendar_(body.calendar_id);
    return { ok: true, result: 'pong', calendar: calP.getName(), timezone: calP.getTimeZone() };
  }

  if (!body.key || !/^[A-Za-z0-9_.:-]{1,64}$/.test(body.key)) {
    return { ok: false, error: 'invalid key' };
  }

  var lock = LockService.getScriptLock();
  lock.waitLock(20000);
  try {
    var cal = getCalendar_(body.calendar_id);
    if (action === 'upsert') return upsert_(cal, body);
    if (action === 'delete') return remove_(cal, body);
    if (action === 'get') {
      var ev = findEvent_(cal, body.key);
      return ev ? { ok: true, result: 'found', event_id: ev.getId(), start: iso_(ev.getStartTime()), end: iso_(ev.getEndTime()), title: ev.getTitle() }
                : { ok: true, result: 'absent' };
    }
    return { ok: false, error: 'unknown action: ' + action };
  } finally {
    lock.releaseLock();
  }
}

function upsert_(cal, body) {
  var start = parseDate_(body.start, 'start');
  var end = body.end ? parseDate_(body.end, 'end') : new Date(start.getTime() + 15 * 60000);
  if (end.getTime() <= start.getTime()) end = new Date(start.getTime() + 60000);
  var title = String(body.title || ('Quota reset: ' + body.key));
  var description = String(body.description || '');

  var props = PropertiesService.getScriptProperties();
  var hadMapping = !!props.getProperty(PROP_PREFIX + cal.getId() + ':' + body.key);
  var ev = findEvent_(cal, body.key, start);
  var result;

  if (!ev) {
    ev = cal.createEvent(title, start, end, { description: description });
    ev.setTag(TAG_KEY, body.key);
    result = hadMapping ? 'recreated' : 'created';
  } else {
    var sameTime = ev.getStartTime().getTime() === start.getTime() && ev.getEndTime().getTime() === end.getTime();
    var sameText = ev.getTitle() === title && ev.getDescription() === description;
    if (!sameTime) ev.setTime(start, end);
    if (ev.getTitle() !== title) ev.setTitle(title);
    if (ev.getDescription() !== description) ev.setDescription(description);
    result = !sameTime ? 'moved' : (sameText ? 'unchanged' : 'updated');
  }

  applyReminders_(ev, body.reminders);
  applyColor_(ev, body.color);
  props.setProperty(PROP_PREFIX + cal.getId() + ':' + body.key, ev.getId());

  return { ok: true, result: result, event_id: ev.getId(), start: iso_(ev.getStartTime()), end: iso_(ev.getEndTime()) };
}

function remove_(cal, body) {
  var props = PropertiesService.getScriptProperties();
  var ev = findEvent_(cal, body.key);
  props.deleteProperty(PROP_PREFIX + cal.getId() + ':' + body.key);
  if (!ev) return { ok: true, result: 'absent' };
  ev.deleteEvent();
  return { ok: true, result: 'deleted', event_id: ev.getId() };
}

// Locate the single live event for a key:
//  1) by the event id remembered in Script Properties (verified to still be live),
//  2) otherwise by scanning a time window for events tagged with the key.
// Any extra tagged duplicates found during the scan are removed.
function findEvent_(cal, key, targetDate) {
  var props = PropertiesService.getScriptProperties();
  var propName = PROP_PREFIX + cal.getId() + ':' + key;
  var id = props.getProperty(propName);
  if (id) {
    var ev = null;
    try { ev = cal.getEventById(id); } catch (err) { ev = null; }
    if (ev && isLive_(cal, ev)) return ev;
  }

  var now = new Date();
  var fromMs = now.getTime() - SEARCH_BACK_DAYS * 86400000;
  var toMs = now.getTime() + SEARCH_AHEAD_DAYS * 86400000;
  if (targetDate instanceof Date && !isNaN(targetDate.getTime())) {
    fromMs = Math.min(fromMs, targetDate.getTime() - 30 * 86400000);
    toMs = Math.max(toMs, targetDate.getTime() + 30 * 86400000);
  }
  var from = new Date(fromMs);
  var to = new Date(toMs);
  var tagged = cal.getEvents(from, to).filter(function (x) { return x.getTag(TAG_KEY) === key; });
  if (!tagged.length) return null;
  for (var i = 1; i < tagged.length; i++) {
    try { tagged[i].deleteEvent(); } catch (err) { /* ignore */ }
  }
  props.setProperty(propName, tagged[0].getId());
  return tagged[0];
}

// CalendarApp.getEventById() may still return events that were deleted by hand.
// A deleted event no longer shows up in getEvents() for its own time range.
function isLive_(cal, ev) {
  try {
    var s = ev.getStartTime(), e = ev.getEndTime();
    var probeEnd = e.getTime() > s.getTime() ? e : new Date(s.getTime() + 60000);
    var id = ev.getId();
    return cal.getEvents(s, probeEnd).some(function (x) { return x.getId() === id; });
  } catch (err) {
    return false;
  }
}

function applyReminders_(ev, reminders) {
  if (!Array.isArray(reminders)) return; // keep whatever is set
  ev.removeAllReminders();
  reminders.slice(0, 5).forEach(function (m) {
    var n = Number(m);
    if (isFinite(n) && n >= 0 && n <= 40320) ev.addPopupReminder(Math.round(n));
  });
}

function applyColor_(ev, color) {
  if (!color) return;
  var c = String(color);
  if (CalendarApp.EventColor[c.toUpperCase()]) c = CalendarApp.EventColor[c.toUpperCase()];
  if (/^([1-9]|1[01])$/.test(c) && ev.getColor() !== c) ev.setColor(c);
}

function getCalendar_(calendarId) {
  var cal = calendarId ? CalendarApp.getCalendarById(calendarId) : CalendarApp.getDefaultCalendar();
  if (!cal) throw new Error('calendar not found: ' + calendarId);
  return cal;
}

function parseDate_(s, name) {
  var d = new Date(s);
  if (!s || isNaN(d.getTime())) throw new Error('invalid ' + name + ': ' + s);
  return d;
}

function iso_(d) { return d.toISOString(); }

function safeEqual_(a, b) {
  if (a.length !== b.length) return false;
  var diff = 0;
  for (var i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

// Run once from the editor to grant Calendar permission and check setup.
function selfTest() {
  var cal = CalendarApp.getDefaultCalendar();
  Logger.log('Default calendar: ' + cal.getName() + ' (' + cal.getTimeZone() + ')');
  Logger.log('QCAL_SECRET configured: ' + !!PropertiesService.getScriptProperties().getProperty('QCAL_SECRET'));
}
