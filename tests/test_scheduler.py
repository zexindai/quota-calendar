import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from quota_calendar import cli, probes, scheduler, wake
from quota_calendar.config import ConfigError, state_dir
from quota_calendar.state import save_json

NOW = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)  # 15:00 Paris
RESET = NOW + timedelta(minutes=2, seconds=27)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp.name,
                                          "QCAL_CONFIG": str(self.root / "config.json"),
                                          "QCAL_STATE": str(self.root / "state.json")})
        env.start()
        self.addCleanup(env.stop)
        self.path = self.root / "50-qcal-next.conf"
        self.history = state_dir() / "wake-state.json"
        self.config = self.root / "wake.json"
        self.config.write_text(json.dumps({"targets": {"codex": {"enabled": True}}}))
        self.rules = wake.policies()
        self.state = {"codex": {"weekly": RESET.timestamp()}}
        self.due = RESET + timedelta(seconds=180)

    def test_exact_timestamp_and_live_confirmation(self):
        save_json(self.history, self.state)
        self.assertEqual(scheduler.planned_wake(NOW), (self.due.timestamp(), "codex", "weekly"))
        with mock.patch.object(wake, "datetime") as clock, mock.patch.object(wake, "live_windows") as live, \
                mock.patch.object(wake, "send_prompt") as prompt:
            clock.now.return_value = self.due - timedelta(seconds=1)
            wake.run_wake({}, [], cli.UI(True), False)
            live.assert_not_called()
            clock.now.return_value = self.due
            live.return_value = {"weekly": probes.Window(NOW + timedelta(days=7), 20),
                                 "five_hour": probes.Window(NOW + timedelta(hours=5), 10)}
            wake.run_wake({}, [], cli.UI(True), False)
            live.assert_called_once()
            prompt.assert_not_called()
            self.assertEqual(json.loads(self.history.read_text())["codex"]["weekly"],
                             (NOW + timedelta(days=7)).timestamp())

    def test_defaults_override_validation_and_zero(self):
        self.config.write_text(json.dumps({"defaults": {"reset_lag_seconds": 8},
                                          "targets": {"codex": {"enabled": True, "reset_lag_seconds": 0},
                                                      "claude": {"enabled": True}}}))
        rules = wake.policies()
        self.assertEqual(rules["claude"]["reset_lag_seconds"], 8)
        self.assertEqual(wake.ready_at(rules["claude"], self.state["codex"], "weekly"),
                         RESET.timestamp() + 8)
        self.assertEqual(scheduler.next_wake(rules, self.state, NOW)[0], RESET.timestamp())
        for bad in (True, -1, 86401, "5", 0.1):
            with self.assertRaises(ConfigError):
                wake._policy(wake.DEFAULTS, {"reset_lag_seconds": bad}, "test")

    def test_scheduled_times_no_buffer_and_no_disabled_targets(self):
        policy = self.rules["codex"]
        policy["five_hour"]["times"] = ["15:03"]
        scheduled = NOW + timedelta(minutes=3)
        self.assertEqual(scheduler.next_wake(self.rules, self.state, NOW),
                         (scheduled.timestamp(), "codex", "five_hour"))
        self.assertEqual(set(wake.due_periods(policy, self.state["codex"], scheduled)), {"five_hour"})
        policy["enabled"] = False
        self.assertIsNone(scheduler.next_wake(self.rules, self.state, NOW))

    def test_cooldown_and_no_rearming_past_deadlines(self):
        self.state["codex"]["attempt"] = NOW.timestamp() - 900
        self.rules["codex"]["five_hour"]["enabled"] = False
        self.assertEqual(scheduler.next_wake(self.rules, self.state, NOW)[0], NOW.timestamp() + 900)
        self.assertIsNone(scheduler.next_wake(self.rules, self.state, NOW + timedelta(minutes=16)))

    def test_sync_keeps_exact_deadlines_even_if_calendar_skips(self):
        first = {"weekly": probes.Window(RESET, 10), "five_hour": probes.Window(RESET, 20)}
        with mock.patch.object(probes, "probe_codex", return_value=first), \
                mock.patch.object(cli, "datetime") as clock, \
                mock.patch.object(cli, "push", return_value="unchanged"):
            clock.now.return_value = NOW
            self.assertEqual(cli.main(["-q", "sync", "codex", "--dry-run"]), 0)
            self.assertFalse(self.history.exists())
            self.assertEqual(cli.main(["-q", "sync", "codex"]), 0)
            self.assertEqual(json.loads(self.history.read_text())["codex"]["five_hour"], RESET.timestamp())
            self.assertEqual(scheduler.planned_wake(NOW)[0], self.due.timestamp())
            first["weekly"].reset += timedelta(seconds=20)
            self.assertEqual(cli.main(["-q", "sync", "codex"]), 0)
            self.assertEqual(scheduler.planned_wake(NOW)[0], self.due.timestamp() + 20)

    def test_floating_and_fallback_values_do_not_shift_deadlines(self):
        save_json(self.history, self.state)
        # Fallback session log never shifts deadlines.
        data = {"weekly": probes.Window(NOW + timedelta(days=7), 50, detail={"via": "codex session log"})}
        wake.remember_sync({"codex": (data, None)}, NOW)
        self.assertEqual(json.loads(self.history.read_text()), self.state)

        # Freshly anchored used=0 within 120s of RESET keeps the existing deadline.
        near = {"weekly": probes.Window(RESET + timedelta(seconds=60), 0, detail={"via": "codex app-server"})}
        wake.remember_sync({"codex": (near, None)}, NOW)
        self.assertEqual(json.loads(self.history.read_text()), self.state)

        # Floating used=0 with no prior deadline or an already-expired deadline does not record NOW + 7d.
        self.history.unlink()
        floating = {"weekly": probes.Window(NOW + timedelta(days=7), 0, detail={"via": "codex app-server"})}
        wake.remember_sync({"codex": (floating, None)}, NOW)
        self.assertFalse(self.history.exists())

        expired = {"codex": {"weekly": (NOW - timedelta(seconds=10)).timestamp()}}
        save_json(self.history, expired)
        wake.remember_sync({"codex": (floating, None)}, NOW)
        self.assertEqual(json.loads(self.history.read_text()), expired)

    def test_early_reset_clears_stale_future_deadline(self):
        stale = {"codex": {"weekly": (NOW + timedelta(days=4)).timestamp()}}
        save_json(self.history, stale)
        live = {"weekly": probes.Window(NOW + timedelta(days=7), 0, detail={"via": "codex app-server"})}
        wake.remember_sync({"codex": (live, None)}, NOW)
        self.assertEqual(json.loads(self.history.read_text()), {})

        # Natural expiry inside reset_lag_seconds must NOT be cleared prematurely.
        natural = {"codex": {"weekly": (NOW - timedelta(seconds=10)).timestamp()}}
        save_json(self.history, natural)
        wake.remember_sync({"codex": (live, None)}, NOW)
        self.assertEqual(json.loads(self.history.read_text()), natural)

    @mock.patch.object(scheduler.subprocess, "run")
    def test_single_dynamic_timer_and_regular_fallback(self, run):
        scheduler.set_deadline(self.path, self.due.timestamp())
        scheduler.set_deadline(self.path, self.due.timestamp())
        self.assertEqual(run.call_count, 1)
        self.assertIn("OnCalendar=2026-12-14 14:05:27 UTC", self.path.read_text())
        self.assertFalse(scheduler.extra_tick(self.path, NOW))
        self.assertTrue(scheduler.extra_tick(self.path, self.due))
        self.assertFalse(scheduler.extra_tick(self.path, NOW + timedelta(minutes=30)))
        scheduler.set_deadline(self.path, None)
        self.assertFalse(self.path.exists())
        self.assertEqual(run.call_count, 2)

    def test_only_arm_deadlines_before_next_sync(self):
        save_json(self.history, self.state)
        with mock.patch.object(scheduler, "datetime") as clock, \
                mock.patch.object(scheduler, "timer_path", return_value=self.path), \
                mock.patch.object(scheduler, "set_deadline") as arm:
            clock.now.return_value = NOW
            scheduler.replan(NOW)
            arm.assert_called_once_with(self.path, self.due.timestamp())
            self.state["codex"]["weekly"] = NOW.timestamp() + 27 * 60
            save_json(self.history, self.state)
            scheduler.replan(NOW)
            arm.assert_called_with(self.path, None)

    def test_extra_tick_does_not_run_full_sync(self):
        with mock.patch.object(scheduler, "extra_tick", return_value=True), \
                mock.patch.object(wake, "run_wake", return_value=([], 0)), \
                mock.patch.object(cli, "cmd_sync") as sync, mock.patch.object(scheduler, "replan") as replan:
            self.assertEqual(cli.main(["-q", "run", "--timer"]), 0)
            sync.assert_not_called()
            replan.assert_called_once()

    def test_skip_hopeless_five_hour_slot_when_weekly_exhausted(self):
        policy = self.rules["codex"]
        policy["five_hour"]["times"] = ["15:03"]
        weekly_future = (NOW + timedelta(days=3, hours=1)).timestamp()
        state = {"codex": {"weekly": weekly_future, "weekly_used": 95}}
        self.assertEqual(scheduler.next_wake(self.rules, state, NOW),
                         (int(weekly_future + 180), "codex", "weekly"))
        state["codex"]["weekly_used"] = 100
        self.assertEqual(scheduler.next_wake(self.rules, state, NOW),
                         (int(weekly_future + 180), "codex", "weekly"))

        # Slot at or after weekly reset is still scheduled; non-exhausted keeps 15:03.
        policy["weekly"]["enabled"] = False
        policy["five_hour"]["times"] = ["15:30"]
        state["codex"]["weekly"] = (NOW + timedelta(minutes=10)).timestamp()
        self.assertEqual(scheduler.next_wake(self.rules, state, NOW),
                         (int((NOW + timedelta(minutes=30)).timestamp()), "codex", "five_hour"))
        state["codex"]["weekly_used"] = 50
        policy["five_hour"]["times"] = ["15:03"]
        state["codex"]["weekly"] = weekly_future
        self.assertEqual(scheduler.next_wake(self.rules, state, NOW),
                         (int((NOW + timedelta(minutes=3)).timestamp()), "codex", "five_hour"))

    def test_macos_launchd_timer_and_deadline(self):
        with mock.patch("quota_calendar.scheduler.sys.platform", "darwin"), \
                mock.patch.object(Path, "home", return_value=self.root), \
                mock.patch("quota_calendar.scheduler.config_dir", return_value=self.root / ".config/quota-calendar"), \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / ".config"),
                                             "QCAL_CONFIG": str(self.root / ".config/quota-calendar/config.toml")}), \
                mock.patch.object(scheduler.subprocess, "run") as run:
            cfg_file = self.root / ".config/quota-calendar/config.toml"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text("")
            self.assertIsNone(scheduler.timer_path())

            main_plist = scheduler.launchd_main_plist()
            main_plist.parent.mkdir(parents=True)
            import plistlib
            main_plist.write_bytes(plistlib.dumps({
                "Label": scheduler.LAUNCHD_MAIN_LABEL,
                "ProgramArguments": ["/usr/local/bin/qcal", "--quiet", "run", "--timer"],
                "EnvironmentVariables": {"PATH": "/usr/local/bin:/usr/bin:/bin"},
            }))
            next_plist = scheduler.timer_path()
            self.assertEqual(next_plist, scheduler.launchd_next_plist())

            scheduler.set_deadline(next_plist, self.due.timestamp())
            self.assertTrue(next_plist.is_file())
            self.assertEqual(run.call_count, 2)  # bootout + bootstrap
            # Idempotent rewrite skips launchctl calls.
            scheduler.set_deadline(next_plist, self.due.timestamp())
            self.assertEqual(run.call_count, 2)

            fire_ts = ((int(self.due.timestamp()) + 59) // 60) * 60
            fire_dt = datetime.fromtimestamp(fire_ts, timezone.utc)
            self.assertFalse(scheduler.extra_tick(next_plist, NOW))
            self.assertTrue(scheduler.extra_tick(next_plist, fire_dt))
            self.assertFalse(scheduler.extra_tick(next_plist, NOW + timedelta(minutes=30)))

            scheduler.set_deadline(next_plist, None)
            self.assertFalse(next_plist.exists())
            self.assertEqual(run.call_count, 3)  # bootout on clear
