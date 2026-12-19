import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from quota_calendar import cli, config, scheduler, wake


class TomlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name, "XDG_STATE_HOME": tmp.name,
                                          "XDG_RUNTIME_DIR": tmp.name, "QCAL_CONFIG": "",
                                          "QCAL_SECRET": "", "QCAL_WEBHOOK_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        self.root = config.config_dir()
        self.root.mkdir()
        self.path = self.root / "config.toml"

    def test_init_creates_private_toml_and_status_hides_credentials(self):
        secret = 'hidden-"\\🗝\n#'
        url = "https://example.invalid/sensitive"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["init", "--secret", secret, "--webhook-url", url]), 0)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        cfg = config.load_config()
        self.assertEqual(cfg["secret"], secret)
        self.assertEqual(cfg["webhook_url"], url)
        self.assertEqual(cfg["targets"]["codex-expiry"]["reminder_minutes"], [4320, 1440])
        self.assertFalse(any(t["enabled"] for n, t in cfg["targets"].items() if n.endswith("-5h")))
        self.assertEqual(set(wake.policies()), set(config.TOOLS))
        self.assertFalse(any(p["enabled"] for p in wake.policies().values()))
        self.assertFalse(list(self.root.glob("*.json")))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["status"]), 0)
        self.assertIn("config.toml", out.getvalue())
        for unexpected in ("hidden-", "sensitive", "wake.json", "sync.json"):
            self.assertNotIn(unexpected, out.getvalue())
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["init"]), 2)
        self.assertEqual(config.load_config()["secret"], secret)

    def test_single_file_precedence_and_no_mixed_legacy_settings(self):
        legacy = self.root / "config.json"
        legacy.write_text(json.dumps({"secret": "legacy"}))
        (self.root / "sync.json").write_text('{"sync":{"codex":{"five_hour":true}}}')
        (self.root / "wake.json").write_text('{"targets":{"codex":{"enabled":true}}}')
        self.assertEqual(config.config_path(), legacy)
        self.assertTrue(config.load_config()["targets"]["codex-5h"]["enabled"])
        self.assertTrue(wake.policies()["codex"]["enabled"])
        self.path.write_text('[google]\nsecret = "new"\n')
        self.assertEqual(config.load_config()["secret"], "new")
        self.assertFalse(config.load_config()["targets"]["codex-5h"]["enabled"])
        self.assertEqual(wake.policies(), {})
        with mock.patch.dict(os.environ, {"QCAL_SECRET": "env", "QCAL_WEBHOOK_URL": "url"}):
            self.assertEqual(config.load_config()["secret"], "env")
            self.assertEqual(config.load_config()["webhook_url"], "url")
        self.path.write_text('[google\nsecret = "hidden"')
        with self.assertRaises(config.ConfigError):
            config.load_config()
        with self.assertRaises(config.ConfigError):
            wake.policies()

    def test_custom_path_and_per_tool_rules(self):
        target = self.root / "other.toml"
        target.write_text("""
[general]
timezone = "Europe/Paris"
event_duration_minutes = 20
[aliases]
both = ["codex", "agy-claude"]
[sync.claude]
weekly = true
schedule = "Fri 02:00 Europe/Paris"
[sync.agy-gemini]
five_hour = true
[reminders]
five_hour = [30]
[targets.agy-gemini-5h]
title = "Short"
reminder_minutes = [15]
[wake]
reset_lag_seconds = 180
[wake.five_hour]
times = ["08:00"]
[wake.targets.codex]
enabled = true
reset_lag_seconds = 7
[wake.targets.codex.five_hour]
times = ["07:30"]
[wake.targets.claude]
enabled = false
""")
        with mock.patch.dict(os.environ, {"QCAL_CONFIG": str(target)}):
            cfg = config.load_config()
            self.assertEqual(cfg["event_duration_minutes"], 20)
            self.assertEqual(config.resolve_targets(cfg, ["both"]), ["codex", "agy-claude"])
            self.assertEqual(cfg["targets"]["claude"]["source"], "claude")
            self.assertEqual(cfg["targets"]["claude"]["schedule"], "Fri 02:00 Europe/Paris")
            short = cfg["targets"]["agy-gemini-5h"]
            self.assertTrue(short["enabled"])
            self.assertEqual(short["title"], "Short")
            self.assertEqual(short["reminder_minutes"], [15])
            self.assertEqual(cfg["targets"]["codex-5h"]["reminder_minutes"], [30])
            rules = wake.policies()
            self.assertEqual(rules["codex"]["five_hour"]["times"], ["07:30"])
            self.assertEqual(rules["codex"]["reset_lag_seconds"], 7)
            self.assertEqual(rules["claude"]["five_hour"]["times"], ["08:00"])
            self.assertEqual(rules["claude"]["reset_lag_seconds"], 180)
            self.assertIsNone(scheduler.timer_path())

    def test_timer_uses_default_toml_path(self):
        unit = self.root.parent / "systemd/user/qcal.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("ExecStart=qcal run --timer")
        config.write_template(self.path)
        with mock.patch.object(scheduler.sys, "platform", "linux"):
            self.assertIsNotNone(scheduler.timer_path())

    def test_reject_config_typos(self):
        for text in ('[generall]', '[sync.codex]\nweekly = "false"', '[google]\nsecrett = "x"',
                     '[google]\nsecret = 42', '[general]\nevent_duration_minutes = 0',
                     '[general]\nevent_language = "fr"', '[general]\nevent_title_quota = "pct"',
                     '[general]\nverify_interval_hours = -1', '[general]\nverify_interval_hours = false'):
            self.path.write_text(text)
            with self.assertRaises(config.ConfigError):
                config.load_config()
        self.path.write_text('[wake.targets.codex]\nenabled = "false"')
        with self.assertRaises(config.ConfigError):
            wake.policies()

    def test_event_display_and_verify_options(self):
        self.path.write_text("""
[general]
event_language = "zh"
event_title_quota = "used"
verify_interval_hours = 0

[targets.codex]
title = "My Codex"
""")
        cfg = config.load_config()
        self.assertEqual(cfg["event_language"], "zh")
        self.assertEqual(cfg["event_title_quota"], "used")
        self.assertEqual(cfg["verify_interval_hours"], 0)
        self.assertEqual(cfg["targets"]["codex"]["title"], "My Codex")
        self.assertEqual(cfg["targets"]["agy-gemini"]["title"], "AGY Gemini 额度刷新")
        self.path.write_text('[general]\nevent_title_quota = "off"\n')
        self.assertEqual(config.load_config()["event_title_quota"], "off")

    def test_claude_oauth_probe_option(self):
        self.path.write_text("""
[sync.claude]
weekly = true
five_hour = true
oauth_probe = true
""")
        cfg = config.load_config()
        self.assertEqual(cfg["targets"]["claude"]["source"], "claude")
        self.assertTrue(cfg["targets"]["claude"]["oauth_probe"])
        self.assertTrue(cfg["targets"]["claude-5h"]["oauth_probe"])
        self.path.write_text('[sync.claude]\noauth_probe = "yes"\n')
        with self.assertRaises(config.ConfigError):
            config.load_config()
