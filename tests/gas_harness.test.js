// Offline test for apps_script/Code.gs with a mocked CalendarApp.
// Run: node tests/gas_harness.test.js
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

function makeEnv() {
  const props = { QCAL_SECRET: 'sek' };
  let seq = 0;
  const all = []; // includes deleted events (getEventById still returns them, like the real API)
  class Ev {
    constructor(title, s, e, opts) {
      this.id = 'ev' + (++seq) + '@google.com'; this.title = title; this.s = s; this.e = e;
      this.desc = (opts && opts.description) || ''; this.tags = {}; this.deleted = false; this.rem = []; this.color = '';
    }
    getId() { return this.id; } getTitle() { return this.title; } setTitle(t) { this.title = t; }
    getDescription() { return this.desc; } setDescription(d) { this.desc = d; }
    getStartTime() { return new Date(this.s); } getEndTime() { return new Date(this.e); }
    setTime(s, e) { this.s = s; this.e = e; }
    setTag(k, v) { this.tags[k] = v; } getTag(k) { return this.tags[k] || null; }
    deleteEvent() { this.deleted = true; }
    removeAllReminders() { this.rem = []; } addPopupReminder(m) { this.rem.push(m); }
    getColor() { return this.color; } setColor(c) { this.color = c; }
  }
  const cal = {
    getId: () => 'primary', getName: () => 'Test', getTimeZone: () => 'Europe/Berlin',
    createEvent: (t, s, e, o) => { const ev = new Ev(t, s, e, o); all.push(ev); return ev; },
    getEventById: (id) => all.find(x => x.id === id) || null,
    getEvents: (s, e) => all.filter(x => !x.deleted && x.s < e && x.e > s),
  };
  const ctx = {
    CalendarApp: { getDefaultCalendar: () => cal, getCalendarById: () => cal, EventColor: { PALE_BLUE: '1' } },
    PropertiesService: { getScriptProperties: () => ({
      getProperty: k => (k in props ? props[k] : null), setProperty: (k, v) => { props[k] = v; },
      deleteProperty: k => { delete props[k]; } }) },
    LockService: { getScriptLock: () => ({ waitLock() {}, releaseLock() {} }) },
    ContentService: { MimeType: { JSON: 'json' }, createTextOutput: s => ({ s, setMimeType() { return this; } }) },
    Logger: { log() {} }, Date, JSON, Math, Number, String, Array, isFinite, isNaN,
  };
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'apps_script', 'Code.gs'), 'utf8'), ctx);
  const post = body => JSON.parse(ctx.doPost({ postData: { contents: JSON.stringify(body) } }).s);
  return {
    post,
    all,
    live: () => all.filter(x => !x.deleted),
    clearProps: () => {
      for (const k of Object.keys(props)) if (k !== 'QCAL_SECRET') delete props[k];
    },
  };
}

const t0 = Date.now() + 5 * 86400000;
const iso = ms => new Date(ms).toISOString();
const up = (env, ms, extra) => env.post(Object.assign({ secret: 'sek', action: 'upsert', key: 'codex', title: 'Codex',
  start: iso(ms), end: iso(ms + 900000), reminders: [10] }, extra || {}));

let env = makeEnv();
assert.strictEqual(env.post({ secret: 'bad', action: 'ping' }).error, 'unauthorized');
assert.strictEqual(env.post({ secret: 'sek', action: 'ping' }).result, 'pong');

let r = up(env, t0); assert.strictEqual(r.result, 'created');
assert.strictEqual(up(env, t0).result, 'unchanged');
r = up(env, t0 + 3600000); assert.strictEqual(r.result, 'moved');
assert.strictEqual(env.live().length, 1, 'moved in place, no duplicate');
assert.strictEqual(env.live()[0].rem[0], 10);

env.live()[0].deleteEvent(); // user deletes the event by hand
r = up(env, t0 + 7200000); assert.strictEqual(r.result, 'recreated');
assert.strictEqual(env.live().length, 1);

// Independent second key; delete is idempotent; validation.
const expiry = {key: 'codex-expiry', title: 'Codex Reset Expiry', reminders: [4320, 1440]};
const firstExpiry = up(env, t0, expiry);
const nextExpiry = up(env, t0 + 86400000, expiry);
assert.strictEqual(firstExpiry.result, 'created');
assert.strictEqual(nextExpiry.result, 'moved');
assert.strictEqual(firstExpiry.event_id, nextExpiry.event_id);
assert.deepStrictEqual(env.live().find(ev => ev.id === nextExpiry.event_id).rem, [4320, 1440]);
assert.strictEqual(env.post({secret: 'sek', action: 'delete', key: expiry.key}).result, 'deleted');
assert.strictEqual(env.live().length, 1);
assert.strictEqual(env.live()[0].id, r.event_id);
env.post({ secret: 'sek', action: 'upsert', key: 'agy-claude', title: 'A', start: iso(t0), end: iso(t0 + 60000) });
assert.strictEqual(env.live().length, 2);
assert.strictEqual(env.post({ secret: 'sek', action: 'delete', key: 'codex' }).result, 'deleted');
assert.strictEqual(env.post({ secret: 'sek', action: 'delete', key: 'codex' }).result, 'absent');
assert.strictEqual(env.live().length, 1);
assert.strictEqual(env.post({ secret: 'sek', action: 'upsert', key: 'bad key!', start: iso(t0) }).error, 'invalid key');
assert.ok(env.post({ secret: 'sek', action: 'upsert', key: 'x', start: 'nope' }).error.includes('invalid start'));

// Widened search window (>60d ahead) + get action.
const far = Date.now() + 250 * 86400000;
const farCreated = up(env, far, { key: 'codex-expiry', title: 'Codex Reset Expiry' });
assert.strictEqual(farCreated.result, 'created');
assert.strictEqual(env.post({ secret: 'sek', action: 'get', key: 'codex-expiry' }).result, 'found');
assert.strictEqual(env.post({ secret: 'sek', action: 'get', key: 'missing' }).result, 'absent');
env.clearProps();
const farMoved = up(env, far + 3600000, { key: 'codex-expiry', title: 'Codex Reset Expiry' });
assert.strictEqual(farMoved.result, 'moved');
assert.strictEqual(farMoved.event_id, farCreated.event_id);

console.log('Code.gs harness: all assertions passed');
