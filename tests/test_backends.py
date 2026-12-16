import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from quota_calendar import backends, cli, config, probes  # noqa: E402
from quota_calendar.backends import BackendError, apple, outlook  # noqa: E402
from quota_calendar.config import ConfigError  # noqa: E402
from tests.test_qcal import FakeAppsScript, make_server  # noqa: E402


class _FakeResponse:
    def __init__(self, data, status=200):
        self._raw = json.dumps(data).encode("utf-8") if data is not None else b""
        self.status = status

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_err(url, code, body, headers=None):
    return urllib.error.HTTPError(url, code, "ERR", headers or {}, io.BytesIO(json.dumps(body).encode("utf-8")))


class OutlookBackendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp.name, "XDG_CONFIG_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_device_code_auth_and_permissions(self):
        url_calls = []

        def fake_open(req, timeout=30):
            url = req.full_url
            url_calls.append(url)
            if url.endswith("/devicecode"):
                return _FakeResponse({
                    "device_code": "dc-1", "user_code": "ABCD-1234",
                    "verification_uri": "https://microsoft.com/devicelogin",
                    "expires_in": 600, "interval": 1, "message": "Enter ABCD-1234",
                })
            if len(url_calls) == 2:
                raise _http_err(url, 400, {"error": "authorization_pending"})
            if len(url_calls) == 3:
                raise _http_err(url, 400, {"error": "slow_down"})
            return _FakeResponse({"access_token": "tok-1", "refresh_token": "ref-1", "expires_in": 3600})

        with mock.patch("quota_calendar.backends.outlook.urllib.request.urlopen", side_effect=fake_open), \
                mock.patch("quota_calendar.backends.outlook.time.sleep") as sleep, \
                redirect_stdout(io.StringIO()) as out:
            res = outlook.authenticate("cid-123", "common")
        self.assertEqual(res["access_token"], "tok-1")
        self.assertIn("ABCD-1234", out.getvalue())
        self.assertEqual(sleep.call_count, 3)
        saved = json.loads(outlook.auth_path().read_text())
        self.assertEqual(saved["refresh_token"], "ref-1")
        if os.name == "posix":
            self.assertEqual(outlook.auth_path().stat().st_mode & 0o777, 0o600)

    def test_token_refresh_and_crud_lifecycle(self):
        outlook.auth_path().parent.mkdir(parents=True, exist_ok=True)
        outlook.auth_path().write_text(json.dumps({
            "client_id": "cid-1", "tenant": "common",
            "access_token": "stale", "refresh_token": "ref-old", "expires_at": 1,
        }))

        events = {}
        requests = []
        seq = [0]

        def fake_open(req, timeout=30):
            url = req.full_url
            method = req.get_method()
            body = json.loads(req.data.decode()) if req.data and req.headers.get("Content-type") == "application/json" else None
            requests.append((method, url, body))
            if url.endswith("/oauth2/v2.0/token"):
                return _FakeResponse({"access_token": "fresh-tok", "refresh_token": "ref-new", "expires_in": 3600})
            if url.endswith("/me/calendar?$select=id,name"):
                return _FakeResponse({"id": "cal-1", "name": "Outlook Calendar"})
            if "/me/mailboxSettings" in url:
                return _FakeResponse({"timeZone": "W. Europe Standard Time"})
            if method == "GET" and "/me/events/" in url:
                eid = url.split("/me/events/")[1].split("?")[0]
                if eid not in events:
                    raise _http_err(url, 404, {"error": {"code": "ErrorItemNotFound"}})
                return _FakeResponse(events[eid])
            if method == "GET" and "/events?" in url:
                # Match by qcal_key value in filter.
                found = [e for e in events.values() if e["_key"] in url]
                return _FakeResponse({"value": found})
            if method == "POST" and url.endswith("/events"):
                seq[0] += 1
                eid = f"ol-{seq[0]}"
                rec = {**body, "id": eid, "_key": body["singleValueExtendedProperties"][0]["value"], "isCancelled": False}
                events[eid] = rec
                return _FakeResponse(rec, status=201)
            if method == "PATCH" and "/me/events/" in url:
                eid = url.split("/me/events/")[1].split("?")[0]
                events[eid].update(body)
                return _FakeResponse(events[eid])
            if method == "DELETE" and "/me/events/" in url:
                eid = url.split("/me/events/")[1].split("?")[0]
                events.pop(eid, None)
                return _FakeResponse(None, status=204)
            raise AssertionError(f"unexpected {method} {url}")

        b = outlook.OutlookBackend("cid-1")
        with mock.patch("quota_calendar.backends.outlook.urllib.request.urlopen", side_effect=fake_open):
            pong = b.ping()
            self.assertEqual(pong["calendar"], "Outlook Calendar")
            self.assertEqual(pong["timezone"], "W. Europe Standard Time")
            # Refresh token persisted rotated ref-new.
            self.assertEqual(json.loads(outlook.auth_path().read_text())["refresh_token"], "ref-new")

            p1 = {
                "key": "codex", "title": "Codex Weekly Reset (50% left)",
                "start": "2026-12-22T22:00:00Z", "end": "2026-12-22T22:15:00Z",
                "description": "Quota: Weekly", "calendar_id": "", "reminders": [10], "color": "",
            }
            c = b.upsert(p1)
            self.assertEqual(c["result"], "created")
            eid = c["event_id"]
            self.assertEqual(events[eid]["singleValueExtendedProperties"][0]["value"], "codex")

            self.assertEqual(b.get("codex", event_id=eid)["result"], "found")
            self.assertEqual(b.upsert(p1, event_id=eid)["result"], "unchanged")

            p2 = {**p1, "start": "2026-12-22T23:00:00Z", "end": "2026-12-22T23:15:00Z"}
            self.assertEqual(b.upsert(p2, event_id=eid)["result"], "moved")

            p3 = {**p2, "title": "Codex Weekly Reset (40% left)"}
            self.assertEqual(b.upsert(p3, event_id=eid)["result"], "updated")

            # Simulated manual deletion -> recreated.
            events.pop(eid)
            self.assertEqual(b.get("codex", event_id=eid)["result"], "absent")
            rec = b.upsert(p3, event_id=eid)
            self.assertEqual(rec["result"], "recreated")
            self.assertNotEqual(rec["event_id"], eid)

            self.assertEqual(b.delete("codex", event_id=rec["event_id"])["result"], "deleted")
            self.assertEqual(b.delete("codex")["result"], "absent")

    def test_retries_transient_only(self):
        outlook.auth_path().parent.mkdir(parents=True, exist_ok=True)
        outlook.auth_path().write_text(json.dumps({
            "client_id": "cid-1", "tenant": "common",
            "access_token": "valid", "refresh_token": "ref", "expires_at": 9999999999,
        }))
        b = outlook.OutlookBackend("cid-1")
        with mock.patch("quota_calendar.backends.outlook.time.sleep") as sleep:
            with mock.patch("quota_calendar.backends.outlook.urllib.request.urlopen",
                            side_effect=[_http_err("https://g", 503, {}),
                                         _FakeResponse({"id": "1", "name": "Cal"}),
                                         _FakeResponse({"timeZone": "UTC"})]):
                self.assertEqual(b.ping()["calendar"], "Cal")
            sleep.assert_called_once()

            sleep.reset_mock()
            with mock.patch("quota_calendar.backends.outlook.urllib.request.urlopen",
                            side_effect=_http_err("https://g", 401, {})):
                with self.assertRaises(BackendError):
                    b.ping()
            sleep.assert_not_called()


class AppleBackendTests(unittest.TestCase):
    def test_requires_macos(self):
        b = apple.AppleBackend()
        with mock.patch("quota_calendar.backends.apple.sys.platform", "linux"):
            with self.assertRaises(BackendError):
                b.ping()

    def test_jxa_invocation_and_syntax(self):
        node = shutil.which("node") or (str(Path.home() / ".local/bin/node")
                                        if (Path.home() / ".local/bin/node").exists() else None)
        if node:
            cp = subprocess.run([node, "-e", f"new Function({json.dumps(apple.JXA_SCRIPT)})"],
                                capture_output=True, text=True)
            self.assertEqual(cp.returncode, 0, cp.stderr)

        b = apple.AppleBackend("AI Quota")
        fake_res = mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "result": "created", "event_id": "uid-1"}),
                             stderr="")
        with mock.patch("quota_calendar.backends.apple.sys.platform", "darwin"), \
                mock.patch("quota_calendar.backends.apple.shutil.which", return_value="/usr/bin/osascript"), \
                mock.patch("quota_calendar.backends.apple.subprocess.run", return_value=fake_res) as run:
            resp = b.upsert({
                "key": "codex", "title": "Codex Weekly Reset", "start": "2026-12-22T22:00:00Z",
                "end": "2026-12-22T22:15:00Z", "description": "Quota: Weekly",
                "calendar_id": "AI Quota", "reminders": [10],
            })
        self.assertEqual(resp["event_id"], "uid-1")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:3], ["/usr/bin/osascript", "-l", "JavaScript"])
        self.assertEqual(run.call_args.kwargs["input"], apple.JXA_SCRIPT)
        req = json.loads(cmd[4])
        self.assertEqual(req["calendar_id"], "AI Quota")
        self.assertEqual(req["action"], "upsert")


class _MemoryBackend(backends.CalendarBackend):
    def __init__(self, name, default_cal=""):
        super().__init__(default_cal)
        self.name = name
        self.events = {}
        self.fail_on_upsert = False
        self.calls = []

    def ping(self, calendar_id=""):
        self.calls.append(("ping", calendar_id or self.default_calendar_id))
        return {"ok": True, "result": "pong", "calendar": f"{self.name}-cal", "timezone": "UTC"}

    def get(self, key, calendar_id="", event_id=""):
        self.calls.append(("get", key))
        ev = self.events.get(key)
        return {"ok": True, "result": "found", "event_id": f"{self.name}-{key}", **ev} if ev else {"ok": True, "result": "absent"}

    def upsert(self, payload, event_id=""):
        self.calls.append(("upsert", payload["key"]))
        if self.fail_on_upsert:
            raise BackendError(f"{self.name} down")
        key = payload["key"]
        old = self.events.get(key)
        self.events[key] = {"start": payload["start"], "end": payload["end"], "title": payload["title"]}
        res = "created" if old is None else ("moved" if old["start"] != payload["start"] else "updated")
        return {"ok": True, "result": res, "event_id": f"{self.name}-{key}"}

    def delete(self, key, calendar_id="", event_id=""):
        self.calls.append(("delete", key))
        return {"ok": True, "result": "deleted" if self.events.pop(key, None) else "absent"}


class MultiBackendCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.fake_google = FakeAppsScript("s3cret")
        self.srv = make_server(self.fake_google)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.cfg_path = d / "config.toml"
        self.cfg_path.write_text(f"""
[google]
webhook_url = "http://127.0.0.1:{self.srv.server_port}/exec"
secret = "s3cret"

[outlook]
enabled = true
client_id = "cid-outlook"

[apple]
enabled = true
calendar_name = "AI Quota"
""")
        self.state_path = d / "state.json"
        env = mock.patch.dict(os.environ, {
            "QCAL_CONFIG": str(self.cfg_path),
            "QCAL_STATE": str(self.state_path),
            "XDG_STATE_HOME": str(d / "st"),
        })
        env.start()
        self.addCleanup(env.stop)

        future = datetime.now(timezone.utc) + timedelta(days=5)
        self.codex_w = probes.Window(future, 40, "codex weekly", {"via": "codex app-server"})
        self.agy_w = {"3p-weekly": probes.Window(future + timedelta(days=1), 50, detail={"via": "agy usage", "window": "weekly"}),
                      "gemini-weekly": probes.Window(future + timedelta(days=2), 20, detail={"via": "agy usage", "window": "weekly"})}
        self.mem_outlook = _MemoryBackend("outlook")
        self.mem_apple = _MemoryBackend("apple", "AI Quota")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def patch_runtime(self):
        real_build = backends.build_backend

        def build(cfg, name):
            if name == "outlook":
                return self.mem_outlook
            if name == "apple":
                return self.mem_apple
            return real_build(cfg, name)

        return mock.patch.multiple(
            backends, build_backend=build,
        ), mock.patch.multiple(
            probes,
            probe_codex=mock.Mock(return_value={"weekly": self.codex_w}),
            probe_agy=mock.Mock(return_value=self.agy_w),
        )

    def test_config_selection_and_validation(self):
        # Placeholder google + outlook enabled -> auto-picks outlook only.
        p = Path(self.tmp.name) / "outlook-only.toml"
        p.write_text('[google]\nwebhook_url = "https://script.google.com/macros/s/XXXXXXXX/exec"\n'
                     'secret = "change-me-to-the-same-value-as-QCAL_SECRET"\n[outlook]\nenabled = true\nclient_id = "c"\n')
        with mock.patch.dict(os.environ, {"QCAL_CONFIG": str(p)}):
            cfg = config.load_config()
            self.assertEqual([b.name for b in backends.enabled_backends(cfg)], ["outlook"])

        # Explicit google enabled=false with nothing else raises ConfigError.
        p.write_text('[google]\nenabled = false\n')
        with mock.patch.dict(os.environ, {"QCAL_CONFIG": str(p)}):
            with self.assertRaises(ConfigError):
                backends.enabled_backends(config.load_config())

        # Typos rejected.
        for bad in ('[google]\nenabled = "yes"\n', '[outlook]\nfoo = "bar"\n', '[apple]\ncalendar_name = 1\n'):
            p.write_text(bad)
            with mock.patch.dict(os.environ, {"QCAL_CONFIG": str(p)}):
                with self.assertRaises(ConfigError):
                    config.load_config()

    def test_simultaneous_sync_isolation_filter_and_heal(self):
        p_back, p_probes = self.patch_runtime()
        with p_back, p_probes:
            # 1. Sync all three backends simultaneously; each tool probed once.
            rc, out, err = self.run_cli("sync")
            self.assertEqual(rc, 0, err)
            self.assertEqual(probes.probe_codex.call_count, 1)
            self.assertEqual(probes.probe_agy.call_count, 1)
            for name in ("codex", "agy-claude", "agy-gemini"):
                self.assertIn(name, self.fake_google.events)
                self.assertIn(name, self.mem_outlook.events)
                self.assertIn(name, self.mem_apple.events)

            st = json.loads(self.state_path.read_text())
            self.assertIn("codex", st)                   # google stays flat
            self.assertIn("outlook", st["_backends"])
            self.assertIn("apple", st["_backends"])

            # 2. Backend filtering (--backend outlook) and failure isolation.
            self.mem_outlook.fail_on_upsert = True
            rc, _, err = self.run_cli("set", "claude", "+4d")
            self.assertEqual(rc, 1)
            self.assertIn("outlook down", err)
            self.assertIn("claude", self.fake_google.events)
            self.assertIn("claude", self.mem_apple.events)
            self.assertNotIn("claude", self.mem_outlook.events)

            self.mem_outlook.fail_on_upsert = False
            rc, _, _ = self.run_cli("set", "claude", "+4d", "--backend", "outlook")
            self.assertEqual(rc, 0)
            self.assertIn("claude", self.mem_outlook.events)

            # 3. Ping and status across multiple backends.
            rc, out, _ = self.run_cli("ping")
            self.assertEqual(rc, 0)
            for bname in ("google OK", "outlook OK", "apple OK"):
                self.assertIn(bname, out)
            rc, out, _ = self.run_cli("status")
            self.assertEqual(rc, 0)
            self.assertIn("backends: google, outlook, apple", out)

            # 4. Doctor detects missing event on outlook only and heals it.
            self.mem_outlook.events.pop("codex")
            self.assertEqual(self.run_cli("doctor", "--no-probe")[0], 1)
            self.assertEqual(self.run_cli("doctor", "--heal", "--no-probe")[0], 0)
            self.assertIn("codex", self.mem_outlook.events)

            # 5. Delete scoped to --backend apple leaves google & outlook intact.
            self.assertEqual(self.run_cli("delete", "codex", "--backend", "apple")[0], 0)
            self.assertNotIn("codex", self.mem_apple.events)
            self.assertIn("codex", self.fake_google.events)
            self.assertIn("codex", self.mem_outlook.events)

    def test_auth_outlook_cli(self):
        with mock.patch("quota_calendar.backends.outlook.authenticate") as auth:
            rc, out, _ = self.run_cli("auth", "outlook", "--tenant", "organizations")
        self.assertEqual(rc, 0)
        self.assertIn("Outlook 授权成功", out)
        self.assertEqual(auth.call_args.args[:2], ("cid-outlook", "organizations"))


if __name__ == "__main__":
    unittest.main()
