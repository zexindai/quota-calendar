import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from quota_calendar import cli, probes, wake
from quota_calendar.config import ConfigError, load_config

# Monday 08:00, Europe/Paris
MORNING = datetime(2026, 12, 14, 7, tzinfo=timezone.utc)


def windows(now, weekly=0, short=0):
    return {"weekly": probes.Window(now + timedelta(days=7), weekly),
            "five_hour": probes.Window(now + timedelta(hours=5), short)}


class WakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"QCAL_CONFIG": str(self.root / "config.json"),
                                          "XDG_STATE_HOME": tmp.name,
                                          "QCAL_STATE": str(self.root / "state.json")})
        env.start()
        self.addCleanup(env.stop)
        self.history = self.root / "quota-calendar" / "wake-state.json"
        self.cfg = load_config(sync=False)
        self.ui = cli.UI(quiet=True)
        for key in ("send_prompt", "live_windows"):
            patch = mock.patch.object(wake, key)
            setattr(self, key, patch.start())
            self.addCleanup(patch.stop)
        self.live_windows.return_value = windows(MORNING)
        self.configure()

    def configure(self, **overrides):
        policy = {"targets": {"codex": {"enabled": True, **overrides}}}
        (self.root / "wake.json").write_text(json.dumps(policy))

    def check(self, now=MORNING, dry=False):
        with mock.patch.object(wake, "datetime") as clock:
            clock.now.return_value = now
            return wake.run_wake(self.cfg, [], self.ui, dry)

    def test_opt_in_and_dry_run(self):
        self.configure(enabled=False)
        self.assertEqual(self.check(), ([], 0))
        self.live_windows.assert_not_called()
        self.configure()
        self.assertEqual(self.check(dry=True), ([], 0))
        self.live_windows.assert_called_once()
        self.send_prompt.assert_not_called()
        self.assertFalse(self.history.exists())

    def test_weekly_five_am_starts_both_and_eight_skips(self):
        early = MORNING - timedelta(hours=3)
        self.live_windows.return_value = windows(early)
        self.assertEqual(self.check(early), (["codex"], 0))
        self.assertEqual(self.check(), ([], 0))
        self.assertEqual(self.check(MORNING + timedelta(hours=5)), ([], 0))
        self.send_prompt.assert_called_once()
        self.live_windows.assert_called_once()
        self.live_windows.return_value = windows(MORNING + timedelta(days=1), weekly=5)
        self.assertEqual(self.check(MORNING + timedelta(days=1)), (["codex"], 0))

    def test_shared_schedule_one_prompt_and_floating_resets(self):
        self.assertEqual(self.check(), (["codex"], 0))
        self.live_windows.return_value = windows(MORNING + timedelta(hours=6))
        self.assertEqual(self.check(MORNING + timedelta(hours=6)), ([], 0))
        self.send_prompt.assert_called_once()
        self.assertEqual(json.loads(self.history.read_text())["codex"]["five_hour_slot"], "2026-12-14T08:00")

    def test_scheduled_only_no_probes_outside_grace(self):
        self.configure(weekly={"enabled": False}, five_hour={"weekdays": [1, 2, 3, 4, 5]})
        for delta in [timedelta(minutes=-1), timedelta(minutes=11), timedelta(days=6)]:
            self.check(MORNING + delta)
        self.live_windows.assert_not_called()
        self.check(MORNING + timedelta(minutes=10))
        self.send_prompt.assert_called_once()

    def test_active_short_does_not_prevent_weekly(self):
        self.live_windows.return_value = windows(MORNING, short=15)
        self.assertEqual(self.check(), (["codex"], 0))
        self.send_prompt.assert_called_once()

    def test_no_prompt_if_active_or_low_or_missing(self):
        for weekly, short in [(7, 45), (97, 0), (None, 0), (10, 100), (1, None)]:
            self.history.unlink(missing_ok=True)
            self.live_windows.return_value = windows(MORNING, weekly, short)
            self.check()
        self.send_prompt.assert_not_called()

    def test_failed_attempt_does_not_repeat_each_minute(self):
        self.send_prompt.side_effect = probes.ProbeError("error")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.check(), ([], 1))
        self.assertEqual(self.check(MORNING + timedelta(minutes=1)), ([], 0))
        self.send_prompt.assert_called_once()

    def test_validation_before_any_requests(self):
        for spec in ({"enabled": "false"}, {"timezone": "bogus"}, {"model": "--help"},
                     {"weekly": {"mode": "always"}}, {"five_hour": {"times": ["25:00"]}},
                     {"five_hour": {"weekdays": [0]}}, {"five_hour": {"enabled": 0}}):
            self.configure(**spec)
            with self.assertRaises(ConfigError):
                self.check()
        self.live_windows.assert_not_called()
        self.send_prompt.assert_not_called()

    def test_independent_rules_and_post_wake_sync(self):
        data = {"defaults": {"weekly": {"enabled": False}, "five_hour": {"times": ["12:00"]}},
                "targets": {"codex": {"enabled": True, "five_hour": {"times": ["08:00"]}},
                            "agy-gemini": {"enabled": True, "model": "gemini-4-hydrogen-low"}}}
        (self.root / "wake.json").write_text(json.dumps(data))
        (self.root / "sync.json").write_text(json.dumps({"sync": {"codex": {
            "weekly": False, "five_hour": True, "reset_expiry": False}}}))
        with mock.patch.object(wake, "datetime") as clock, mock.patch.object(cli, "cmd_sync", return_value=0) as sync:
            clock.now.return_value = MORNING
            self.assertEqual(cli.main(["-q", "wake"]), 0)
            self.assertEqual(sync.call_args.args[0].targets, ["codex-5h"])
            self.send_prompt.assert_called_once()
            self.assertEqual(self.send_prompt.call_args.args[0], "codex")

    def test_dst_and_midnight(self):
        schedule = {"times": ["08:00"], "weekdays": list(range(1, 8)), "grace_minutes": 10}
        for now in ("2026-12-14T07:00:00+00:00", "2026-07-14T06:00:00+00:00"):
            self.assertTrue(wake.scheduled_slot(schedule, datetime.fromisoformat(now), "Europe/Paris"))
        schedule["times"] = ["23:58"]
        self.assertEqual(wake.scheduled_slot(schedule, MORNING - timedelta(hours=8), "Europe/Paris"),
                         "2026-12-13T23:58")

    def test_missing_claude_statusline_never_uses_schedule(self):
        (self.root / "wake.json").write_text(json.dumps({"targets": {"claude": {"enabled": True}}}))
        self.live_windows.return_value = {"weekly": None, "five_hour": None}
        self.check()
        self.send_prompt.assert_not_called()

    def test_real_deadlines_replace_estimates(self):
        self.check()
        actual = windows(MORNING, 2, 1)
        actual["five_hour"].reset -= timedelta(minutes=10)
        self.live_windows.return_value = actual
        with mock.patch.object(wake, "datetime") as clock:
            clock.now.return_value = MORNING
            shared = wake.refresh_after_wake(["codex"], self.cfg)
        self.assertEqual(shared["codex"], (actual, None))
        self.assertEqual(json.loads(self.history.read_text())["codex"]["five_hour"],
                         actual["five_hour"].reset.timestamp())

    def test_disabled_target_preview_only(self):
        self.configure(enabled=False)
        with mock.patch.object(wake, "datetime") as clock, redirect_stdout(io.StringIO()) as out:
            clock.now.return_value = MORNING
            cli.main(["wake", "codex", "--dry-run"])
            self.assertIn("将唤醒一次", out.getvalue())
            self.assertIn("model=gpt-6-luna effort=low", out.getvalue())
            cli.main(["wake", "codex"])
        self.assertFalse(self.history.exists())
        self.send_prompt.assert_not_called()

    def test_corrupt_state_stops_prompt(self):
        self.history.parent.mkdir(exist_ok=True)
        self.history.write_text("{")
        with self.assertRaises(ConfigError):
            self.check()
        self.send_prompt.assert_not_called()

    def test_early_reset_triggers_wake_immediately_in_combined_run(self):
        self.history.parent.mkdir(parents=True, exist_ok=True)
        self.history.write_text(json.dumps({"codex": {"weekly": (MORNING + timedelta(days=4)).timestamp()}}))
        self.live_windows.return_value = windows(MORNING, weekly=0, short=0)
        with mock.patch.object(wake, "datetime") as clock:
            clock.now.return_value = MORNING
            self.assertEqual(wake.run_wake(self.cfg, [], self.ui, False, snapshots={}), (["codex"], 0))
        self.send_prompt.assert_called_once()
        saved = json.loads(self.history.read_text())["codex"]
        self.assertEqual(saved["weekly"], (MORNING + timedelta(days=7)).timestamp())

    def test_post_wake_zero_percent_stays_anchored(self):
        self.assertEqual(self.check(MORNING), (["codex"], 0))
        anchored = {
            "weekly": probes.Window(MORNING + timedelta(days=7) - timedelta(seconds=15), 0),
            "five_hour": probes.Window(MORNING + timedelta(hours=5) - timedelta(seconds=15), 0),
        }
        self.live_windows.return_value = anchored
        with mock.patch.object(wake, "datetime") as clock:
            clock.now.return_value = MORNING
            wake.refresh_after_wake(["codex"], self.cfg)
        saved = json.loads(self.history.read_text())["codex"]
        self.assertEqual(saved["weekly"], anchored["weekly"].reset.timestamp())
        self.assertEqual(saved["five_hour"], anchored["five_hour"].reset.timestamp())

        with mock.patch.object(wake, "datetime") as clock:
            clock.now.return_value = MORNING + timedelta(minutes=30)
            self.assertEqual(wake.run_wake(self.cfg, [], self.ui, False, snapshots={}), ([], 0))
        self.send_prompt.assert_called_once()
        saved_after = json.loads(self.history.read_text())["codex"]
        self.assertEqual(saved_after["weekly"], anchored["weekly"].reset.timestamp())
        self.assertEqual(saved_after["five_hour"], anchored["five_hour"].reset.timestamp())


class PromptTests(unittest.TestCase):
    @mock.patch.object(probes, "find_bin", return_value="/mock/cli")
    @mock.patch.object(wake.subprocess, "run")
    def test_fixed_prompt_and_arguments(self, run, find):
        run.return_value = mock.Mock(returncode=0, stdout=b"2\n")
        for name, model in (("agy-claude", "claude-sonnet-5-5-low"), ("agy-gemini", "gemini-4-hydrogen-low"),
                            ("codex", "auto"), ("claude", "auto")):
            with mock.patch.dict(os.environ, {"QCAL_SECRET": "hidden", "OPENAI_API_KEY": "private",
                                              "CLAUDE_CODE_EFFORT_LEVEL": "max", "MAX_THINKING_TOKENS": "5000",
                                              "ANTHROPIC_DEFAULT_HAIKU_MODEL": "opus"}):
                wake.send_prompt(name, model, {})
            args = run.call_args.args[0]
            options = run.call_args.kwargs
            self.assertEqual(args[-1], wake.PROMPT)
            self.assertNotIn("QCAL_SECRET", options["env"])
            self.assertNotIn("OPENAI_API_KEY", options["env"])
            self.assertFalse(Path(options["cwd"]).exists())
            if name != "codex":
                self.assertEqual(args[args.index("--effort") + 1], "low")
            if name.startswith("agy-"):
                self.assertEqual(args[-4:-1], ["--model", model, "--print"])
            if name == "codex":
                self.assertIn("read-only", args)
                self.assertEqual(args[args.index("--model") + 1], "gpt-6-luna")
                self.assertEqual(args[args.index("-c") + 1], 'model_reasoning_effort="low"')
            if name == "claude":
                self.assertIn("--no-session-persistence", args)
                self.assertEqual(args[args.index("--model") + 1], "haiku")
                self.assertEqual(options["env"]["CLAUDE_CODE_EFFORT_LEVEL"], "low")
                self.assertNotIn("ANTHROPIC_DEFAULT_HAIKU_MODEL", options["env"])
                self.assertNotIn("MAX_THINKING_TOKENS", options["env"])

    @mock.patch.object(wake.subprocess, "run")
    def test_auto_model_matches_group(self, run):
        run.return_value = mock.Mock(returncode=0, stdout=(
            "gemini-4-neon-low Neon\ngemini-4-carbon-low Carbon\ngemini-4-hydrogen-low Hydrogen\n"
            "claude-opus-5-5-low Opus\nclaude-sonnet-5-5-low Sonnet\nclaude-haiku-high Haiku\n"))
        self.assertEqual(wake.agy_model("agy-claude", "agy"), "claude-sonnet-5-5-low")
        self.assertEqual(wake.agy_model("agy-gemini", "agy"), "gemini-4-hydrogen-low")
        run.return_value.stdout += "claude-haiku-low Haiku\n"
        self.assertEqual(wake.agy_model("agy-claude", "agy"), "claude-haiku-low")

    @mock.patch.object(probes, "find_bin", return_value="/mock/agy")
    @mock.patch.object(wake.subprocess, "run")
    def test_no_fallback_to_premium_or_high_effort(self, run, find):
        run.return_value = mock.Mock(returncode=0, stdout=(
            "gemini-4-neon-low Neon\ngemini-4-hydrogen-high Hydrogen\nclaude-opus-low Opus\n"))
        for name in ("agy-gemini", "agy-claude"):
            with self.assertRaises(probes.ProbeError):
                wake.send_prompt(name, "auto", {})
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.args[0], ["/mock/agy", "models"])
        with self.assertRaises(ConfigError):
            wake._policy(wake.DEFAULTS, {"model": "gemini-4-hydrogen-high"}, "agy-gemini")


class WindowTests(unittest.TestCase):
    def test_never_substitute_weekly(self):
        data = {"3p-weekly": probes.Window(MORNING, 80, detail={"window": "weekly"})}
        self.assertIsNone(probes.pick_agy_bucket(data, "3p-5h"))
        self.assertIsNone(probes.pick_agy_bucket(data, "gemini-weekly"))

    def test_codex_five_hour_independent(self):
        snap = {"secondary": {"windowDurationMins": 300, "resetsAt": int(MORNING.timestamp()), "usedPercent": 1}}
        self.assertEqual(set(probes.codex_windows(snap, True)), {"five_hour"})

    def test_claude_five_hour_cache_only(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_STATE_HOME": d}):
            reset = int(datetime.now(timezone.utc).timestamp()) + 600
            data = {"rate_limits": {"five_hour": {"resets_at": reset, "used_percentage": 20, "token": "private"}}}
            probes.capture_claude_statusline(io.StringIO(json.dumps(data)))
            self.assertIsNone(probes.probe_claude())
            self.assertEqual(probes.probe_claude("five_hour").used_percent, 20)
            self.assertNotIn("private", (Path(d) / "quota-calendar/claude-5h.json").read_text())
