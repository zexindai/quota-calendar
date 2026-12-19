import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from quota_calendar import cli, probes, webhook  # noqa: E402
from quota_calendar.timeparse import TimeParseError, next_weekly, parse_when, round_minute  # noqa: E402

CET = timezone(timedelta(hours=1))
NOW = datetime(2026, 12, 14, 2, 30, tzinfo=CET)


class TimeParseTests(unittest.TestCase):
    @unittest.skipIf(sys.version_info < (3, 9), "requires zoneinfo")
    def test_friday_paris(self):
        for now, expected in (
            ("2026-12-18T00:59", "2026-12-18T01:00"),
            ("2026-12-18T01:00", "2026-12-25T01:00"),
            ("2026-03-27T01:00", "2026-04-03T00:00"),
            ("2026-10-23T00:00", "2026-10-30T01:00"),
        ):
            with self.subTest(now=now):
                result = next_weekly("Fri 02:00 Europe/Paris", datetime.fromisoformat(now + "+00:00"))
                self.assertEqual(result, datetime.fromisoformat(expected + "+00:00"))

    def test_relative(self):
        self.assertEqual(parse_when("+6d12h", now=NOW, tz=CET), NOW + timedelta(days=6, hours=12))
        self.assertEqual(parse_when("+3d", now=NOW, tz=CET), NOW + timedelta(days=3))
        self.assertEqual(parse_when("2h30m", now=NOW, tz=CET), NOW + timedelta(hours=2, minutes=30))
        self.assertEqual(parse_when("1w", now=NOW, tz=CET), NOW + timedelta(days=7))

    def test_absolute_local(self):
        dt = parse_when("2026-12-21 15:00", now=NOW, tz=CET)
        self.assertEqual(dt, datetime(2026, 12, 21, 15, 0, tzinfo=CET))
        self.assertEqual(parse_when("2026-12-21T15:00", now=NOW, tz=CET), dt)

    def test_short_date_rolls_year(self):
        self.assertEqual(parse_when("12-21 15:00", now=NOW, tz=CET).year, 2026)
        self.assertEqual(parse_when("01-03 09:00", now=NOW, tz=CET).year, 2027)

    def test_explicit_offset_and_epoch(self):
        dt = parse_when("2026-12-20T12:38:17Z", now=NOW, tz=CET)
        self.assertEqual(dt.utcoffset(), timedelta(0))
        self.assertEqual(parse_when("@1797721596", tz=CET).timestamp(), 1797721596)

    def test_bad(self):
        for bad in ("", "tomorrow", "+0d", "2026-13-01 10:00"):
            with self.assertRaises(TimeParseError):
                parse_when(bad, now=NOW, tz=CET)

    def test_round_minute(self):
        self.assertEqual(round_minute(datetime(2026, 1, 1, 0, 0, 31, tzinfo=CET)).minute, 1)
        self.assertEqual(round_minute(datetime(2026, 1, 1, 0, 0, 29, tzinfo=CET)).minute, 0)


AGY_JSON = {
    "status": "SUCCESS",
    "response": "Gemini Models\tWeekly Limit Remaining\t40%\t2026-12-14T14:02:27Z\n",
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 0.4, "reset_time": "2026-12-14T14:02:27Z"},
            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
             "remaining_fraction": 0.01, "reset_time": "2026-12-14T03:09:04Z"}]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 0.45, "reset_time": "2026-12-20T12:38:17Z"}]}]}},
}


class ProbeParseTests(unittest.TestCase):
    def test_codex_reset_details(self):
        now = int(NOW.timestamp())
        rows = [
            {"status": "redeemed", "expiresAt": now + 1},
            {"status": "available", "expiresAt": now - 1},
            {"status": "available", "expiresAt": now + 80},
            {"status": "available", "expiresAt": now + 40, "id": "private"},
        ]
        parse = probes.codex_reset_details
        self.assertEqual(parse({"availableCount": 5, "credits": rows}, NOW),
                         {"banked_resets": 5, "next_expiry_utc": "2026-12-14T01:30:40Z"})
        for bad in (None, {}, {"availableCount": -1}, {"availableCount": False}):
            self.assertEqual(parse(bad), {})
        for rows in (None, [], [{}], [{"status": "unknown"}], [{"status": "available", "expiresAt": "bad"}]):
            self.assertEqual(parse({"availableCount": 1, "credits": rows}), {"banked_resets": 1})
        self.assertEqual(parse({"availableCount": 0}), {"banked_resets": 0, "next_expiry_utc": None})
        permanent = [{"status": "available", "expiresAt": None}]
        self.assertIsNone(parse({"availableCount": 1, "credits": permanent})["next_expiry_utc"])

    def test_claude_statusline_minimal_cache(self):
        reset = int((datetime.now(timezone.utc) + timedelta(days=3)).timestamp())
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_STATE_HOME": d}):
            cache = Path(d) / "quota-calendar" / "claude-weekly.json"
            sample = {"session_id": "private", "rate_limits": {
                "five_hour": {"resets_at": reset - 1200, "used_percentage": 95},
                "seven_day": {"resets_at": reset, "used_percentage": 27.5, "extra": "private"}}}
            with mock.patch("sys.stdin", io.StringIO(json.dumps(sample))), \
                    mock.patch.object(cli, "load_config", side_effect=AssertionError), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(cli.main(["claude-statusline"]), 0)
                self.assertEqual(out.getvalue(), "")
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(cache.read_text()), {"resets_at": reset, "used_percentage": 27.5})
            probes.capture_claude_statusline(io.StringIO("invalid"))
            for bad in [None, [], {}, {"resets_at": reset}, {"resets_at": 1}, {"resets_at": reset * 1000},
                        {"resets_at": reset, "used_percentage": -1}, {"resets_at": reset, "used_percentage": True}]:
                probes.capture_claude_statusline(io.StringIO(json.dumps({"rate_limits": {"seven_day": bad}})))
                self.assertEqual(probes.probe_claude().used_percent, 27.5)
            with mock.patch("quota_calendar.probes.time.time", return_value=reset):
                self.assertIsNone(probes.probe_claude())

    def test_agy_json(self):
        w = probes.parse_agy_usage(AGY_JSON)
        self.assertEqual(set(w), {"gemini-weekly", "gemini-5h", "3p-weekly"})
        self.assertEqual(w["3p-weekly"].reset, datetime(2026, 12, 20, 12, 38, 17, tzinfo=timezone.utc))
        self.assertAlmostEqual(w["3p-weekly"].used_percent, 55.0)
        self.assertIs(probes.pick_agy_bucket(w, "3p-weekly"), w["3p-weekly"])

    def test_agy_text_fallback(self):
        w = probes.parse_agy_usage({"response": AGY_JSON["response"]})
        self.assertIn("gemini-weekly", w)
        self.assertAlmostEqual(w["gemini-weekly"].used_percent, 60.0)

    def test_codex_weekly_pick(self):
        snap = {"primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1797213230},
                "secondary": {"usedPercent": 63, "windowDurationMins": 10080, "resetsAt": 1797721596}}
        w = probes.codex_windows(snap, camel=True)["weekly"]
        self.assertEqual(w.reset.timestamp(), 1797721596)
        self.assertEqual(w.used_percent, 63)
        self.assertEqual(probes.codex_windows({"primary": None, "secondary": None}, camel=True), {})

    def test_codex_session_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            sess = Path(d) / "sessions" / "2026" / "12" / "13"
            sess.mkdir(parents=True)
            lines = [
                {"timestamp": "2026-12-13T10:00:00Z", "payload": {"rate_limits": {"limit_id": "codex",
                 "primary": {"used_percent": 1, "window_minutes": 300, "resets_at": 1797200000},
                 "secondary": {"used_percent": 40, "window_minutes": 10080, "resets_at": 1797721596}}}},
                {"timestamp": "2026-12-13T11:00:00Z", "payload": {"rate_limits": {"limit_id": "premium",
                 "primary": None, "secondary": None}}},
            ]
            (sess / "rollout-x.jsonl").write_text("\n".join(json.dumps(x) for x in lines))
            w = probes.probe_codex_sessions(Path(d), now=NOW)["weekly"]
            self.assertEqual(w.reset.timestamp(), 1797721596)
            self.assertEqual(w.detail["via"], "codex session log")


# ---------------------------------------------------------------- fake Apps Script webhook

class FakeAppsScript:
    """Mimics the Code.gs semantics + Apps Script's POST -> 302 -> GET dance."""

    def __init__(self, secret):
        self.secret = secret
        self.calendars = {"": {}}
        self.events = self.calendars[""]
        self.calls = []
        self.pending = {}

    def handle(self, body):
        self.calls.append(body)
        if body.get("secret") != self.secret:
            return {"ok": False, "error": "unauthorized"}
        if body["action"] == "ping":
            return {"ok": True, "result": "pong", "calendar": "Test", "timezone": "Europe/Berlin"}
        key = body["key"]
        cal = self.calendars.setdefault(body.get("calendar_id", ""), {})
        if body["action"] == "get":
            ev = cal.get(key)
            return ({"ok": True, "result": "found", "event_id": f"id-{key}", "start": ev["start"],
                     "end": ev["end"], "title": ev["title"]} if ev else {"ok": True, "result": "absent"})
        if body["action"] == "delete":
            return {"ok": True, "result": "deleted" if cal.pop(key, None) else "absent"}
        ev = cal.get(key)
        if ev is None:
            cal[key] = {"start": body["start"], "end": body["end"], "title": body["title"],
                        "description": body.get("description", "")}
            return {"ok": True, "result": "created", "event_id": f"id-{key}"}
        moved = ev["start"] != body["start"]
        ev.update(start=body["start"], end=body["end"], title=body["title"],
                  description=body.get("description", ""))
        return {"ok": True, "result": "moved" if moved else "unchanged", "event_id": f"id-{key}"}


def make_server(fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            token = str(len(fake.pending))
            fake.pending[token] = fake.handle(body)
            self.send_response(302)
            self.send_header("Location", f"/echo?t={token}")
            self.end_headers()

        def do_GET(self):
            token = self.path.split("t=")[-1]
            data = json.dumps(fake.pending.pop(token)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class CliFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.fake = FakeAppsScript("s3cret")
        self.srv = make_server(self.fake)
        (d / "config.json").write_text(json.dumps({
            "webhook_url": f"http://127.0.0.1:{self.srv.server_port}/exec", "secret": "s3cret"}))
        self.env = mock.patch.dict(os.environ, {"QCAL_CONFIG": str(d / "config.json"),
                                                "QCAL_STATE": str(d / "state.json"),
                                                "XDG_STATE_HOME": str(d / "st")})
        self.env.start()
        future = datetime.now(timezone.utc) + timedelta(days=5, hours=3)
        self.codex_w = probes.Window(reset=future, used_percent=63, label="codex weekly",
                                     detail={"via": "codex app-server"})
        self.agy_w = {"3p-weekly": probes.Window(reset=future + timedelta(days=1), used_percent=55,
                                                 detail={"via": "agy usage", "window": "weekly"}),
                      "gemini-weekly": probes.Window(reset=future - timedelta(days=4), used_percent=0,
                                                     detail={"via": "agy usage", "window": "weekly"})}

    def tearDown(self):
        self.env.stop()
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def patch_probes(self, codex=None, agy=None):
        def pc(cfg, log):
            if isinstance(codex, Exception):
                raise codex
            return codex or {"weekly": self.codex_w}

        def pa(cfg, log):
            if isinstance(agy, Exception):
                raise agy
            return agy or self.agy_w
        return mock.patch.multiple(probes, probe_codex=pc, probe_agy=pa)

    def test_combined_run_reuses_live_reads_across_tools(self):
        path = Path(self.tmp.name) / "wake.json"
        path.write_text(json.dumps({"targets": {tool: {"enabled": True}
                                                for tool in ("codex", "agy-gemini", "agy-claude")}}))
        self.agy_w["gemini-weekly"].used_percent = 40
        with mock.patch.object(probes, "find_bin", return_value="/mock/codex"), \
                mock.patch.object(probes, "probe_codex_app_server", return_value={"weekly": self.codex_w}) as cx, \
                mock.patch.object(probes, "probe_codex", side_effect=AssertionError("duplicate read")), \
                mock.patch.object(probes, "probe_agy", return_value=self.agy_w) as agy, \
                mock.patch("quota_calendar.wake.send_prompt") as prompt:
            self.assertEqual(self.run_cli("run")[0], 0)
            cx.assert_called_once()
            agy.assert_called_once()
            prompt.assert_not_called()
        self.assertEqual(set(self.fake.events), {"codex", "agy-gemini", "agy-claude"})

    def test_combined_run_invalid_wake_still_syncs(self):
        (Path(self.tmp.name) / "wake.json").write_text("{")
        with self.patch_probes():
            rc, _, err = self.run_cli("run")
        self.assertEqual(rc, 2)
        self.assertIn("继续同步日历", err)
        self.assertEqual(set(self.fake.events), {"codex", "agy-claude"})

    def test_combined_run_failed_prompt_still_syncs(self):
        (Path(self.tmp.name) / "wake.json").write_text(json.dumps({"targets": {"codex": {"enabled": True}}}))
        full = {"weekly": probes.Window(self.codex_w.reset, 0),
                "five_hour": probes.Window(datetime.now(timezone.utc) + timedelta(hours=5), 0)}
        with self.patch_probes(), mock.patch("quota_calendar.wake.live_windows", return_value=full), \
                mock.patch("quota_calendar.wake.send_prompt", side_effect=probes.ProbeError("failed")) as prompt:
            self.assertEqual(self.run_cli("run")[0], 1)
            prompt.assert_called_once()
        self.assertIn("agy-claude", self.fake.events)

    def test_combined_run_prefers_post_wake_read(self):
        (Path(self.tmp.name) / "wake.json").write_text(json.dumps({"targets": {"codex": {"enabled": True}}}))
        full = {"weekly": probes.Window(self.codex_w.reset, 0),
                "five_hour": probes.Window(datetime.now(timezone.utc) + timedelta(hours=5), 0)}
        with self.patch_probes(codex=AssertionError("duplicate read")), \
                mock.patch("quota_calendar.wake.live_windows", side_effect=[full, {"weekly": self.codex_w}]) as live, \
                mock.patch("quota_calendar.wake.send_prompt") as prompt:
            self.assertEqual(self.run_cli("run")[0], 0)
            self.assertEqual(live.call_count, 2)
            prompt.assert_called_once()
        self.assertEqual(set(self.fake.events), {"codex", "agy-claude"})

    def test_sync_create_dedupe_move_force(self):
        with self.patch_probes():
            rc, out, _ = self.run_cli("sync")
            self.assertEqual(rc, 0)
            self.assertEqual(set(self.fake.events), {"codex", "agy-claude"})  # gemini unused -> skipped
            self.assertEqual(self.fake.events["codex"]["title"], "Codex Reset (37% left)")
            self.assertEqual(self.fake.events["agy-claude"]["title"], "AGY Claude Reset (45% left)")
            self.assertIn("尚未使用", out)
            n = len(self.fake.calls)

            rc, out, _ = self.run_cli("sync")          # unchanged -> no webhook call
            self.assertEqual(len(self.fake.calls), n)
            self.assertIn("跳过", out)

            rc, out, _ = self.run_cli("sync", "--force", "codex")
            self.assertEqual(len(self.fake.calls), n + 1)

        self.codex_w.reset += timedelta(hours=2)
        with self.patch_probes():
            rc, out, _ = self.run_cli("sync", "codex")
            self.assertIn("已移动原日程", out)
        self.assertEqual(len([k for k in self.fake.events if k == "codex"]), 1)

    def test_sync_settings_and_disabled_cleanup(self):
        path = Path(self.tmp.name) / "sync.json"
        settings = {"sync": {"codex": {"five_hour": True}}}
        path.write_text(json.dumps(settings))
        short = probes.Window(datetime.now(timezone.utc) + timedelta(hours=3), 34)
        with self.patch_probes(codex={"weekly": self.codex_w, "five_hour": short}):
            self.run_cli("sync")
            self.assertEqual(self.fake.events["codex-5h"]["title"], "Codex 5h Reset (66% left)")
            self.assertEqual(self.fake.calls[-1]["reminders"], [])
            self.assertIn("Quota: 5h", self.fake.calls[-1]["description"])
            self.fake.calls.clear()
            settings["targets"] = {"codex-5h": {"title": "Short", "reminder_minutes": [30]}}
            path.write_text(json.dumps(settings))
            self.run_cli("sync", "--dry-run")
            self.assertFalse(self.fake.calls)
            self.run_cli("sync")
            self.run_cli("sync")
            self.assertEqual(len(self.fake.calls), 1)
            self.assertEqual(self.fake.calls[0]["reminders"], [30])
            self.assertEqual(self.fake.events["codex-5h"]["title"], "Short (66% left)")
            settings["sync"]["codex"]["five_hour"] = False
            path.write_text(json.dumps(settings))
            self.assertIn("将删除", self.run_cli("sync", "--dry-run")[1])
            self.assertIn("codex-5h", self.fake.events)
            self.run_cli("sync")
            self.assertNotIn("codex-5h", self.fake.events)
            self.assertIn("codex", self.fake.events)

    def test_sync_expiry_independent_and_config_validation(self):
        path = Path(self.tmp.name) / "sync.json"
        self.codex_w.detail.update(banked_resets=1, next_expiry_utc=self.codex_w.reset.isoformat())
        with self.patch_probes():
            path.write_text(json.dumps({"sync": {"codex": {"weekly": False}}}))
            self.run_cli("sync")
            self.assertIn("codex-expiry", self.fake.events)
            self.assertNotIn("codex", self.fake.events)
            self.fake.calls.clear()
            path.write_text(json.dumps({"sync": {"codex": {"reset_expiry": "false"}}}))
            self.assertEqual(self.run_cli("sync")[0], 2)
            self.assertFalse(self.fake.calls)

    def test_banked_resets_lifecycle(self):
        expiry = self.codex_w.reset.replace(second=43, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        data = self.codex_w.detail
        data.update(banked_resets=2, next_expiry_utc=expiry)
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex", "--dry-run")[0], 0)
            self.assertFalse(self.fake.calls)
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
            weekly, exp = self.fake.calls
            self.assertIn("Banked Resets: 2", weekly["description"])
            self.assertEqual(weekly["reminders"], [10])
            self.assertEqual(exp["title"], "Codex Reset Expiry")
            self.assertEqual(exp["start"], expiry)
            self.assertEqual(exp["reminders"], [4320, 1440])
            self.run_cli("sync", "codex")
            self.assertEqual(len(self.fake.calls), 2)

            data.update(banked_resets=1, next_expiry_utc=expiry.replace(":43Z", ":50Z"))
            self.run_cli("sync", "codex")
            self.assertIn("Banked Resets: 1", self.fake.calls[-2]["description"])
            self.assertEqual(self.fake.events["codex-expiry"]["start"], data.pop("next_expiry_utc"))
            self.assertEqual(len(self.fake.events), 2)
            self.run_cli("sync", "codex")
            data.pop("banked_resets")
            self.run_cli("sync", "codex")
            self.assertEqual(len(self.fake.calls), 4)
            data.update(banked_resets=0, next_expiry_utc=None)
            self.codex_w.used_percent = 0
            self.codex_w.reset += timedelta(days=1)
            dry_out = self.run_cli("sync", "codex", "--dry-run")[1]
            self.assertIn("[codex] [dry-run] 将删除日历事件", dry_out)
            self.assertIn("[codex-expiry] [dry-run] 将删除日历事件", dry_out)
            self.assertEqual(len(self.fake.calls), 4)
            self.run_cli("sync", "codex")
            self.assertEqual([c["action"] for c in self.fake.calls[-2:]], ["delete", "delete"])
            self.assertEqual(self.fake.events, {})
            self.run_cli("sync", "codex")
            self.assertEqual(len(self.fake.calls), 6)
            self.codex_w.used_percent = 5
            self.run_cli("sync", "codex")
            self.assertIn("Banked Resets: 0", self.fake.calls[-1]["description"])
            self.assertEqual(set(self.fake.events), {"codex"})

    def test_expiry_runs_even_when_weekly_unused(self):
        self.codex_w.used_percent = 0
        self.codex_w.detail.update(banked_resets=1, next_expiry_utc=self.codex_w.reset.isoformat())
        with self.patch_probes():
            self.run_cli("sync", "codex")
            self.assertEqual(set(self.fake.events), {"codex-expiry"})
        with self.patch_probes(codex=probes.ProbeError("offline")):
            self.run_cli("sync", "codex")
            self.assertEqual(len(self.fake.calls), 1)

    def test_calendar_descriptions(self):
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "--force")[0], 0)
        self.assertEqual(self.run_cli("set", "claude", "+3d")[0], 0)
        expected = {
            "codex": ("Weekly", "63%"),
            "agy-claude": ("Weekly (Claude/GPT)", "55%"),
            "agy-gemini": ("Weekly (Gemini)", "0%"),
            "claude": ("Weekly", "N/A"),
        }
        self.assertEqual({call["key"] for call in self.fake.calls}, set(expected))
        for call in self.fake.calls:
            quota, usage = expected[call["key"]]
            first, second, third, fourth = call["description"].splitlines()
            self.assertEqual(first, f"Quota: {quota}")
            self.assertEqual(second, f"Usage at Sync: {usage}")
            self.assertRegex(third, r"^Last Synced: \d{4}-\d{2}-\d{2} \d{2}:\d{2} \S+$")
            self.assertEqual(fourth, "By quota-calendar / qcal")

    @unittest.skipIf(sys.version_info < (3, 9), "requires zoneinfo")
    def test_weekly_target_auto_sync(self):
        path = Path(os.environ["QCAL_CONFIG"])
        cfg = json.loads(path.read_text())
        cfg["targets"] = {"claude": {"source": "weekly", "schedule": "Fri 02:00 Europe/Paris"}}
        path.write_text(json.dumps(cfg))
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync")[0], 0)
            self.assertIn("claude", self.fake.events)
            self.assertIn("agy-claude", self.fake.events)
            count = len(self.fake.calls)
            self.assertEqual(self.run_cli("sync", "claude")[0], 0)
            self.assertEqual(len(self.fake.calls), count)
        call = next(c for c in self.fake.calls if c["key"] == "claude")
        self.assertIn("Usage at Sync: N/A", call["description"])

    def test_claude_statusline_preferred_then_fallback(self):
        path = Path(os.environ["QCAL_CONFIG"])
        cfg = json.loads(path.read_text())
        cfg["targets"] = {"claude": {"source": "claude", "schedule": "Fri 02:00 Europe/Paris"}}
        path.write_text(json.dumps(cfg))
        estimated = self.codex_w.reset.replace(second=0, microsecond=0)

        def capture(reset, usage):
            data = {"rate_limits": {"seven_day": {"resets_at": int(reset.timestamp()), "used_percentage": usage}}}
            probes.capture_claude_statusline(io.StringIO(json.dumps(data)))

        with mock.patch.object(cli, "next_weekly", return_value=estimated):
            self.assertEqual(self.run_cli("sync", "claude")[0], 0)
            self.assertIn("Usage at Sync: N/A", self.fake.calls[-1]["description"])
            capture(estimated, 0)
            self.assertEqual(self.run_cli("sync", "claude", "--dry-run")[0], 0)
            self.assertEqual(len(self.fake.calls), 1)
            self.assertEqual(self.run_cli("sync", "claude")[0], 0)
            self.assertIn("Usage at Sync: 0%", self.fake.calls[-1]["description"])
            capture(estimated, 50)
            self.run_cli("sync", "claude")
            self.assertEqual(len(self.fake.calls), 3)
            self.assertEqual(self.fake.events["claude"]["title"], "Claude Reset (50% left)")
            capture(estimated + timedelta(hours=1), 55)
            self.assertIn("已移动", self.run_cli("sync", "claude")[1])
            self.assertIn("Usage at Sync: 55%", self.fake.calls[-1]["description"])
            self.assertEqual(set(self.fake.events), {"claude"})
            with mock.patch.object(probes, "probe_claude", return_value=None):
                self.assertIn("weekly Fri", self.run_cli("probe", "claude")[1])

    def test_recreate_after_manual_delete(self):
        with self.patch_probes():
            self.run_cli("sync", "codex")
        self.fake.events.clear()                          # user deleted it in Calendar
        self.codex_w.reset += timedelta(hours=1)
        with self.patch_probes():
            self.run_cli("sync", "codex")
        self.assertIn("codex", self.fake.events)

    def test_agy_down_does_not_block_codex(self):
        with self.patch_probes(agy=probes.ProbeError("agy usage failed: not logged in")):
            rc, out, _ = self.run_cli("sync")
        self.assertEqual(rc, 0)
        self.assertEqual(set(self.fake.events), {"codex"})
        self.assertIn("not logged in", out)
        log = (Path(self.tmp.name) / "st" / "quota-calendar" / "qcal.log").read_text()
        self.assertIn("probe skipped", log)

    def test_dry_run_sends_nothing_and_hides_secret(self):
        with self.patch_probes():
            rc, out, _ = self.run_cli("sync", "--dry-run")
        self.assertEqual(self.fake.calls, [])
        self.assertIn("dry-run", out)
        self.assertNotIn("s3cret", out)
        self.assertFalse((Path(self.tmp.name) / "state.json").exists())

    def test_manual_set_alias_and_relative(self):
        rc, out, _ = self.run_cli("set", "agy", "+6d12h")
        self.assertEqual(rc, 0)
        ev = self.fake.events["agy-gemini"]
        self.assertEqual(ev["title"], "AGY Gemini Reset")
        start = datetime.fromisoformat(ev["start"].replace("Z", "+00:00"))
        delta = start - datetime.now(timezone.utc)
        self.assertTrue(timedelta(days=6, hours=11, minutes=58) < delta < timedelta(days=6, hours=12, minutes=1))
        rc, _, _ = self.run_cli("set", "claude", "2099-01-05", "09:00")
        self.assertEqual(rc, 0)
        self.assertIn("claude", self.fake.events)
        self.assertEqual(self.fake.events["claude"]["title"], "Claude Reset")

    def test_set_rejects_past_and_bad(self):
        self.assertEqual(self.run_cli("set", "codex", "2020-01-01 10:00")[0], 2)
        self.assertEqual(self.run_cli("set", "codex", "whenever")[0], 2)
        self.assertEqual(self.run_cli("set", "nosuch", "+1d")[0], 2)

    def test_bad_secret_reports_error(self):
        self.fake.secret = "other"
        rc, _, err = self.run_cli("set", "codex", "+2d")
        self.assertEqual(rc, 1)
        self.assertIn("unauthorized", err)

    def test_ping_and_delete(self):
        self.assertEqual(self.run_cli("ping")[0], 0)
        self.run_cli("set", "codex", "+2d")
        rc, out, _ = self.run_cli("delete", "codex")
        self.assertIn("已删除", out)
        self.assertNotIn("codex", self.fake.events)


    def test_early_reset_deletes_stale_managed_event_only(self):
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertIn("codex", self.fake.events)

        # Simulate an early reset: unused quota with reset shifted forward >120s.
        self.codex_w.used_percent = 0
        self.codex_w.reset += timedelta(days=2)
        with self.patch_probes():
            rc, out, _ = self.run_cli("sync", "codex", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("将删除", out)
        self.assertIn("codex", self.fake.events)
        state_file = Path(os.environ["QCAL_STATE"])
        self.assertIn("codex", json.loads(state_file.read_text()))

        with self.patch_probes():
            rc, out, _ = self.run_cli("sync", "codex")
        self.assertEqual(rc, 0)
        self.assertIn("已删除", out)
        self.assertNotIn("codex", self.fake.events)
        self.assertNotIn("codex", json.loads(state_file.read_text()))
        calls = len(self.fake.calls)

        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertEqual(len(self.fake.calls), calls)

        # Manually set events must NOT be auto-deleted on early reset.
        self.assertEqual(self.run_cli("set", "codex", "+4d")[0], 0)
        self.assertIn("codex", self.fake.events)
        self.codex_w.reset += timedelta(days=4)
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertIn("codex", self.fake.events)

        # Fallback session log must NOT delete a managed future event.
        self.assertEqual(self.run_cli("delete", "codex")[0], 0)
        self.codex_w.used_percent = 63
        self.codex_w.reset = datetime.now(timezone.utc) + timedelta(days=4)
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.codex_w.used_percent = 0
        self.codex_w.reset += timedelta(days=2)
        self.codex_w.detail["via"] = "codex session log"
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertIn("codex", self.fake.events)

    def test_early_reset_combined_run_wakes_and_syncs_with_zero_post_wake_usage(self):
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        (Path(self.tmp.name) / "wake.json").write_text(json.dumps({"targets": {"codex": {"enabled": True}}}))
        now = datetime.now(timezone.utc)
        new_weekly = now + timedelta(days=7)
        new_short = now + timedelta(hours=5)
        pre_wake = {
            "weekly": probes.Window(new_weekly, 0, label="codex weekly", detail={"via": "codex app-server"}),
            "five_hour": probes.Window(new_short, 0, label="codex five_hour", detail={"via": "codex app-server"}),
        }
        post_wake = {
            "weekly": probes.Window(new_weekly, 0, label="codex weekly", detail={"via": "codex app-server"}),
            "five_hour": probes.Window(new_short, 0, label="codex five_hour", detail={"via": "codex app-server"}),
        }
        again = {
            "weekly": probes.Window(new_weekly, 0, label="codex weekly", detail={"via": "codex app-server"}),
            "five_hour": probes.Window(new_short, 0, label="codex five_hour", detail={"via": "codex app-server"}),
        }
        expected_start = round_minute(new_weekly).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.patch_probes(codex=AssertionError("duplicate read")), \
                mock.patch("quota_calendar.wake.live_windows", side_effect=[pre_wake, post_wake, again]), \
                mock.patch("quota_calendar.wake.send_prompt") as prompt:
            self.assertEqual(self.run_cli("run")[0], 0)
            prompt.assert_called_once()
            self.assertEqual(self.fake.events["codex"]["start"], expected_start)

            self.assertEqual(self.run_cli("run")[0], 0)
            prompt.assert_called_once()
            self.assertEqual(self.fake.events["codex"]["start"], expected_start)

    def test_title_quota_and_language_switches(self):
        cfg_path = Path(os.environ["QCAL_CONFIG"])
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertEqual(self.fake.events["codex"]["title"], "Codex Reset (37% left)")

        # Usage change updates title when remaining/used mode is active.
        self.codex_w.used_percent = 50
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertEqual(self.fake.events["codex"]["title"], "Codex Reset (50% left)")

        # Switch to "used".
        cfg = json.loads(cfg_path.read_text())
        cfg["event_title_quota"] = "used"
        cfg_path.write_text(json.dumps(cfg))
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertEqual(self.fake.events["codex"]["title"], "Codex Reset (50% used)")

        # Switch to "off": hides % and skips usage-only changes.
        cfg["event_title_quota"] = "off"
        cfg_path.write_text(json.dumps(cfg))
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertEqual(self.fake.events["codex"]["title"], "Codex Reset")
        calls = len(self.fake.calls)
        self.codex_w.used_percent = 80
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertEqual(len(self.fake.calls), calls)

        # Switch to Chinese + remaining (via TOML to also test ZH_TITLES).
        toml_path = cfg_path.with_suffix(".toml")
        toml_path.write_text(f"""
[general]
event_language = "zh"
event_title_quota = "remaining"
[google]
webhook_url = {json.dumps(cfg["webhook_url"])}
secret = "s3cret"
""")
        self.codex_w.detail.update(banked_resets=1, next_expiry_utc=self.codex_w.reset.isoformat())
        with mock.patch.dict(os.environ, {"QCAL_CONFIG": str(toml_path)}):
            with self.patch_probes():
                self.assertEqual(self.run_cli("sync", "codex")[0], 0)
            self.assertEqual(self.fake.events["codex"]["title"], "Codex 额度刷新（剩余 20%）")
            self.assertIn("同步时额度：剩余 20%（已用 80%）", self.fake.events["codex"]["description"])
            self.assertIn("可用重置 1 次", self.fake.events["codex"]["description"])
            self.assertEqual(self.fake.events["codex-expiry"]["title"], "Codex 重置卡到期")
            self.assertIn("可用重置次数：1", self.fake.events["codex-expiry"]["description"])
            self.assertEqual(self.run_cli("set", "claude", "+2d")[0], 0)
            self.assertEqual(self.fake.events["claude"]["title"], "Claude 额度刷新")
            self.assertIn("同步时额度：暂无", self.fake.events["claude"]["description"])

    def test_calendar_id_switch_deletes_orphan(self):
        cfg_path = Path(os.environ["QCAL_CONFIG"])
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertIn("codex", self.fake.calendars[""])

        cfg = json.loads(cfg_path.read_text())
        cfg["calendar_id"] = "work@group.calendar.google.com"
        cfg_path.write_text(json.dumps(cfg))
        with self.patch_probes():
            rc, out, _ = self.run_cli("sync", "codex", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("删除旧日历事件", out)
        self.assertIn("codex", self.fake.calendars[""])

        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertIn("codex", self.fake.calendars["work@group.calendar.google.com"])
        self.assertNotIn("codex", self.fake.calendars[""])
        self.assertEqual(self.run_cli("delete", "codex")[0], 0)
        self.assertNotIn("codex", self.fake.calendars["work@group.calendar.google.com"])

    def test_periodic_remote_verify_self_heals(self):
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        state_file = Path(os.environ["QCAL_STATE"])
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
        st = json.loads(state_file.read_text())
        st["codex"]["synced_at"] = old_ts
        st["codex"]["verified_at"] = old_ts
        state_file.write_text(json.dumps(st))

        # Found remotely -> refreshes verified_at without calling upsert.
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertEqual(self.fake.calls[-1]["action"], "get")
        st = json.loads(state_file.read_text())
        self.assertNotEqual(st["codex"]["verified_at"], old_ts)

        # Absent remotely -> recreates via upsert.
        st["codex"]["verified_at"] = old_ts
        state_file.write_text(json.dumps(st))
        self.fake.events.pop("codex")
        with self.patch_probes():
            rc, out, _ = self.run_cli("sync", "codex")
        self.assertEqual(rc, 0)
        self.assertIn("原日程已被删除", out)
        self.assertIn("codex", self.fake.events)

    def test_webhook_retries_transient_errors_only(self):
        url = f"http://127.0.0.1:{self.srv.server_port}/exec"
        real_open = urllib.request.urlopen

        def make_flaky(first_exc):
            seen = []

            def _open(req, *a, **kw):
                seen.append(req)
                if len(seen) == 1:
                    raise first_exc
                return real_open(req, *a, **kw)
            return _open, seen

        with mock.patch("quota_calendar.webhook.time.sleep") as sleep:
            flaky503, seen503 = make_flaky(urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None))
            with mock.patch("quota_calendar.webhook.urllib.request.urlopen", side_effect=flaky503):
                resp = webhook.call(url, "s3cret", {"action": "ping"})
            self.assertEqual(resp["result"], "pong")
            self.assertEqual(len(seen503), 2)
            sleep.assert_called_once()

            sleep.reset_mock()
            flaky_url, seen_url = make_flaky(urllib.error.URLError("temp"))
            with mock.patch("quota_calendar.webhook.urllib.request.urlopen", side_effect=flaky_url):
                resp = webhook.call(url, "s3cret", {"action": "ping"})
            self.assertEqual(resp["result"], "pong")
            self.assertEqual(len(seen_url), 2)
            sleep.assert_called_once()

            sleep.reset_mock()
            err404 = urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            with mock.patch("quota_calendar.webhook.urllib.request.urlopen", side_effect=err404):
                with self.assertRaises(webhook.WebhookError):
                    webhook.call(url, "s3cret", {"action": "ping"})
            sleep.assert_not_called()

            with self.assertRaises(webhook.WebhookError):
                webhook.call(url, "wrong", {"action": "ping"})
            sleep.assert_not_called()

    def test_doctor_and_heal(self):
        with self.patch_probes():
            self.assertEqual(self.run_cli("sync", "codex")[0], 0)
        self.assertEqual(self.run_cli("set", "claude", "+3d")[0], 0)
        with self.patch_probes():
            rc, out, _ = self.run_cli("doctor", "--no-probe")
        self.assertEqual(rc, 0)
        self.assertIn("远端日程存在 [codex]", out)
        self.assertIn("远端日程存在 [claude]", out)

        # Simulate remote deletion of both auto and manual events.
        self.fake.events.pop("codex")
        self.fake.events.pop("claude")
        with self.patch_probes():
            rc, out, _ = self.run_cli("doctor", "--no-probe")
        self.assertEqual(rc, 1)
        self.assertIn("远端日程缺失 [codex]", out)
        self.assertIn("远端日程缺失 [claude]", out)

        with self.patch_probes():
            rc, out, _ = self.run_cli("doctor", "--heal", "--no-probe")
        self.assertEqual(rc, 0)
        self.assertIn("codex", self.fake.events)
        self.assertIn("claude", self.fake.events)

    def test_claude_oauth_probe_cache_429_and_sync(self):
        claude_dir = Path(self.tmp.name) / "claude"
        claude_dir.mkdir()
        secret_tok = "sk-ant-oat01-TESTSECRETTOKEN"
        now = datetime.now(timezone.utc)
        weekly_reset = now + timedelta(days=5)
        short_reset = now + timedelta(hours=4)
        creds = {
            "claudeAiOauth": {
                "accessToken": secret_tok,
                "expiresAt": int((now + timedelta(hours=1)).timestamp() * 1000),
            }
        }
        (claude_dir / ".credentials.json").write_text(json.dumps(creds))
        payload = {
            "seven_day": {"utilization": 39, "resets_at": weekly_reset.isoformat().replace("+00:00", "Z")},
            "five_hour": {"utilization": 12, "resets_at": short_reset.isoformat().replace("+00:00", "Z")},
        }

        class FakeResp:
            def __init__(self, body):
                self._body = json.dumps(body).encode("utf-8")

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        calls = []
        real_open = urllib.request.urlopen

        def fake_open(req, timeout=None):
            if req.full_url.startswith("http://127.0.0.1:"):
                return real_open(req, timeout=timeout)
            calls.append(req)
            self.assertEqual(req.get_header("Authorization"), f"Bearer {secret_tok}")
            return FakeResp(payload)

        toml_path = Path(self.tmp.name) / "config.toml"
        toml_path.write_text(f"""
[google]
webhook_url = {json.dumps(f"http://127.0.0.1:{self.srv.server_port}/exec")}
secret = "s3cret"

[sync.claude]
weekly = true
five_hour = false
source = "claude"
oauth_probe = true
schedule = "Fri 02:00 Europe/Paris"
""")
        env_patch = {
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "QCAL_CONFIG": str(toml_path),
            "CLAUDE_CODE_USE_BEDROCK": "",
            "CLAUDE_CODE_USE_VERTEX": "",
            "ANTHROPIC_BASE_URL": "",
        }
        with mock.patch.dict(os.environ, env_patch), \
                mock.patch.object(probes, "_read_claude_keychain_creds", return_value=None), \
                mock.patch("quota_calendar.probes.urllib.request.urlopen", side_effect=fake_open):
            # First probe hits API once; second hits 5-minute cache.
            rc, out, err = self.run_cli("probe", "claude", "claude-5h")
            self.assertEqual(rc, 0)
            self.assertIn("via claude oauth", out)
            self.assertNotIn(secret_tok, out + err)
            self.assertEqual(len(calls), 1)
            rc2, out2, _ = self.run_cli("probe", "claude")
            self.assertEqual(rc2, 0)
            self.assertIn("via claude oauth", out2)
            self.assertEqual(len(calls), 1)

            # Sync replaces a prior fallback event even when reset minute matches.
            fallback_reset = round_minute(weekly_reset).isoformat().replace("+00:00", "Z")
            self.fake.events["claude"] = {"title": "Claude Reset", "start": fallback_reset}
            Path(os.environ["QCAL_STATE"]).write_text(json.dumps({
                "claude": {"reset": fallback_reset, "via": "weekly Fri 02:00 Europe/Paris", "title": "Claude Reset"}
            }))
            rc, out, err = self.run_cli("sync", "claude")
            self.assertEqual(rc, 0)
            self.assertEqual(self.fake.events["claude"]["title"], "Claude Reset (61% left)")
            self.assertNotIn(secret_tok, out + err)
            self.assertEqual(len(calls), 1)

            # Fresh statusline takes precedence over HTTP call.
            probes._claude_oauth_cache_path().unlink()
            fresh_win = {"resets_at": (now + timedelta(days=4)).timestamp(), "used_percentage": 22}
            probes.capture_claude_statusline(io.StringIO(json.dumps({"rate_limits": {"seven_day": fresh_win}})))
            rc, out, _ = self.run_cli("probe", "claude")
            self.assertEqual(rc, 0)
            self.assertIn("via claude statusline", out)
            self.assertEqual(len(calls), 1)

            # bypass_cache skips the 5-minute TTL and updates the cache.
            probes._claude_path("weekly").unlink()
            res_cached = probes.probe_claude_oauth({}, cli.log)
            self.assertEqual(res_cached["weekly"].used_percent, 39)
            self.assertEqual(len(calls), 2)
            payload["seven_day"]["utilization"] = 41
            res_bypass = probes.probe_claude_oauth({}, cli.log, bypass_cache=True)
            self.assertEqual(res_bypass["weekly"].used_percent, 41)
            self.assertEqual(len(calls), 3)
            saved_cache = json.loads(probes._claude_oauth_cache_path().read_text())
            self.assertEqual(saved_cache["windows"]["weekly"]["used_percentage"], 41)

            # refresh_after_wake passes bypass_cache=True to live_windows.
            from quota_calendar import wake
            wake_state = Path(self.tmp.name) / "st" / "quota-calendar" / "wake-state.json"
            wake_state.write_text(json.dumps({"claude": {}}))
            with mock.patch("quota_calendar.wake.live_windows", return_value=res_bypass) as mock_lw:
                wake.refresh_after_wake(["claude"], {"targets": {"claude": {"oauth_probe": True}}})
                self.assertTrue(mock_lw.call_args.kwargs.get("bypass_cache"))

            # 429 persists cooldown and skips subsequent HTTP requests (even with bypass_cache=True).
            probes._claude_oauth_cache_path().unlink()
            err429 = urllib.error.HTTPError(probes.CLAUDE_OAUTH_URL, 429, "Too Many Requests",
                                            {"Retry-After": "1800"}, None)
            with mock.patch("quota_calendar.probes.urllib.request.urlopen", side_effect=err429) as mock429:
                res1 = probes.probe_claude_oauth({}, cli.log)
                res2 = probes.probe_claude_oauth({}, cli.log, bypass_cache=True)
                self.assertEqual(res1, {})
                self.assertEqual(res2, {})
                self.assertEqual(mock429.call_count, 1)
            cache = json.loads(probes._claude_oauth_cache_path().read_text())
            self.assertGreater(cache["rate_limited_until"], now.timestamp() + 1700)

            # Blocked env and expired token perform 0 HTTP requests.
            probes._claude_oauth_cache_path().unlink()
            with mock.patch("quota_calendar.probes.urllib.request.urlopen") as mock_req:
                with mock.patch.dict(os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1"}):
                    self.assertEqual(probes.probe_claude_oauth({}, cli.log), {})
                with mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": "https://proxy.example.com"}):
                    self.assertEqual(probes.probe_claude_oauth({}, cli.log), {})
                creds["claudeAiOauth"]["expiresAt"] = int((now - timedelta(minutes=5)).timestamp() * 1000)
                (claude_dir / ".credentials.json").write_text(json.dumps(creds))
                self.assertEqual(probes.probe_claude_oauth({}, cli.log), {})
                mock_req.assert_not_called()

        log_text = (Path(self.tmp.name) / "st" / "quota-calendar" / "qcal.log").read_text()
        self.assertNotIn(secret_tok, log_text)


if __name__ == "__main__":
    unittest.main()
