# quota-calendar

**English** · [简体中文](README.zh-CN.md)

**quota-calendar** is a lightweight command-line tool that puts the next **Codex**, **Claude Code**, and **Antigravity** quota resets on your **Google Calendar**, **Outlook Calendar**, and/or **macOS Apple Calendar**. Run `qcal sync` on demand or on a schedule. Each quota window gets one event per enabled calendar that moves when the reset time changes.

Weekly events are on by default. You can also track 5-hour windows, get reminders before a banked Codex reset expires, or [schedule a wake-up](#optional-wake-ups).

## How it works

`qcal` reads quota data locally through the tools you already use.

- **Codex** — Calls `account/rateLimits/read` over JSON-RPC through `codex app-server`. If the call fails, it looks for quota data in local session logs.
- **Antigravity** — Runs `agy usage --json` and reads separate reset times for the Gemini and Claude/GPT model groups.
- **Claude Code** — Reads the latest `rate_limits` from the [status line](#claude-code) cache (saving only the reset time and usage percentage per window), with an optional `oauth_probe = true` fallback that queries Anthropic's OAuth usage endpoint using Claude Code's existing local token (5-minute cache and HTTP 429 cooldown).

**Calendar sync** — `qcal` checks its local sync history per backend and skips unchanged events. Supported backends (usable singly or simultaneously) are:

- **Google Calendar (`google`)** — Sends event details via HTTPS POST to your Google Apps Script webhook. You authorize Calendar access once in Apps Script, with no local Google OAuth setup.
- **Outlook Calendar (`outlook`)** — Uses Microsoft Graph API with OAuth2 Device Code Flow (`qcal auth outlook`) and refreshes tokens automatically.
- **Apple Calendar (`apple`, macOS)** — Writes directly to Calendar.app via `osascript` (syncs to iPhone/iPad when iCloud is enabled).

`qcal` never sends AI login credentials or session logs to any calendar backend.

## Quick start

Use Python 3.10+ (Python 3.11+ has zero third-party dependencies; Python 3.10 uses `tomli`) and at least one supported calendar (Google, Outlook, or macOS Apple Calendar). Run these commands on the machine where you use your AI tools. Sign in to the CLIs you want to track. You can also enter reset times manually.

### 1. Install and preview

```bash
git clone https://github.com/zexindai/quota-calendar.git
cd quota-calendar
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/qcal" "$HOME/.local/bin/qcal"
export PATH="$HOME/.local/bin:$PATH"

qcal init
qcal probe
qcal sync --dry-run
```

Add the `export` line to your shell profile if needed. Keep the checkout in place when using the symlink. Alternatively, run `pipx install .` from the checkout.

`qcal init` creates `~/.config/quota-calendar/config.toml` and prints a random **QCAL_SECRET** (needed for Option A: Google Calendar). You can probe quotas and preview changes before connecting a calendar. For standalone Claude Code, [connect the status line or enable OAuth probing](#claude-code) first.

### 2. Connect a calendar backend

You can enable one or multiple backends in `~/.config/quota-calendar/config.toml`:

#### Option A: Google Calendar (default)

1. Create a project in [Google Apps Script](https://script.google.com/). Paste [Code.gs](apps_script/Code.gs) into the editor and save.
2. Open **Project Settings → Script properties**. Add `QCAL_SECRET` with the value printed by `qcal init`.
3. Select **selfTest** in the editor, click **Run**, and grant Calendar access. Check the execution log for your calendar name and `QCAL_SECRET configured: true`.
4. Choose **Deploy → New deployment → Web app**. Set **Execute as** to **Me** and **Who has access** to **Anyone**. [Google’s deployment guide](https://developers.google.com/apps-script/guides/web) shows where to find the web app settings.
5. Copy the URL ending in `/exec` into `webhook_url` under `[google]` in `config.toml`. Leave `calendar_id` empty for your default calendar, or enter another calendar’s ID.

The webhook runs with your Calendar permissions. Keep the URL and secret private and the file permissions at `600`. If you change the script, publish a new version under **Deploy → Manage deployments** to keep the same URL.

#### Option B: Outlook Calendar (Microsoft Graph)

1. Register a free **Public client / native** app in Azure Portal (`https://portal.azure.com` → App registrations → Authentication → enable **Allow public client flows**) and copy the **Application (client) ID**. Grant delegated permission `Calendars.ReadWrite` (and `offline_access`).
2. Add to `config.toml` (set `[google]` `enabled = false` if you do not use Google Calendar):
   ```toml
   [outlook]
   enabled = true
   client_id = "your-azure-app-client-id"
   tenant = "common"
   calendar_id = ""
   ```
3. Run `qcal auth outlook` once and complete the browser device-code login. Tokens are stored in `~/.local/state/quota-calendar/outlook-auth.json` (`chmod 600`) and refreshed automatically.

#### Option C: macOS Apple Calendar

Add to `config.toml` and approve macOS Calendar automation permission on first run:
```toml
[apple]
enabled = true
calendar_name = ""   # empty = first calendar, or a specific name like "AI Quota"
```

### 3. Sync your first event

```bash
qcal ping
qcal sync codex --dry-run
qcal sync codex
qcal status
```

Replace `codex` with a target below, or use `qcal sync` for all enabled tools. Check that `qcal ping` reports the intended calendar before writing. A successful Codex sync adds or updates **Codex Reset** when a reset time is available.

## Choose what to track

| Account or model group | Weekly target | 5-hour target |
| --- | --- | --- |
| Codex | `codex` | `codex-5h` |
| Antigravity Claude/GPT | `agy-claude` | `agy-claude-5h` |
| Antigravity Gemini | `agy-gemini` | `agy-gemini-5h` |
| Standalone Claude Code | `claude` | `claude-5h` |

`agy` defaults to `agy-gemini`. To change it, edit `agy` in `[aliases]`. Syncing a weekly target also includes its enabled 5-hour event. Use a target ending in `-5h` to select just that window.

### Calendar settings

Edit `~/.config/quota-calendar/config.toml` using the [example configuration](quota_calendar/config.example.toml) as a reference. Update existing sections in place and add only missing sections. Changes take effect on the next run.

This example enables both Gemini events and sets a 15-minute reminder for the 5-hour event.

```toml
[sync.agy-gemini]
weekly = true
five_hour = true

[reminders]
weekly = [10]
five_hour = []
reset_expiry = [4320, 1440]

[targets.agy-gemini-5h]
reminder_minutes = [15]
```

- Reminder values are minutes before the event. Use `[]` for no reminders. A target can override `title`, `color`, `event_duration_minutes`, `calendar_id`, `outlook_calendar_id`, `apple_calendar_id`, and `reminder_minutes`.
- Set `[general]` → `timezone` to a name such as `Europe/Paris`, or leave it empty to use local time. Events last 15 minutes by default.
- Set `[general]` → `event_language` to `"en"` (default) or `"zh"` to switch default event titles and descriptions between English and Chinese (explicit `[targets.<name>]` `title` overrides still win).
- Set `[general]` → `event_title_quota` to `"remaining"` (default, appends e.g. `(60% left)`), `"used"` (`(40% used)`), or `"off"` to omit quota percentage from event titles.
- Set `[general]` → `verify_interval_hours` (default `24`, `0` disables) to periodically check that synced events still exist in Calendar and recreate deleted ones automatically.
- **Turning a window off** with `false` removes its automatically managed event on the next full sync if there is a local sync record. Preview removals with `qcal sync --dry-run`.
- Use `QCAL_CONFIG` to select a different TOML file. `QCAL_WEBHOOK_URL`, `QCAL_SECRET`, and `QCAL_OUTLOOK_CLIENT_ID` override the values in the file.

### Codex reset credits

When available, the weekly event shows the number of banked resets. The **Codex Reset Expiry** event follows the earliest known expiry and reminds you **3 days and 1 day** in advance. Use `qcal sync codex-expiry` to update it separately. Set `reset_expiry = false` under `[sync.codex]` to turn it off. `qcal` never redeems a reset.

### Claude Code

Merge this setting into `~/.claude/settings.json` for the same user who runs `qcal`. If you already have a custom status line, pass a copy of its JSON input to `qcal claude-statusline` from your existing script to preserve its display.

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 -I -B ~/.local/bin/qcal claude-statusline"
  }
}
```

Start an interactive terminal session with `claude` or `claude --remote-control`. After a reply, run `qcal probe claude claude-5h` in another terminal. Look for `via claude statusline`. For each window, qcal saves only the reset timestamp and usage percentage supplied by the [Claude Code status line](https://code.claude.com/docs/en/statusline).

For an optional weekly fallback, edit `[sync.claude]` in qcal’s TOML file. Replace the example with your own reset time. Omit `schedule` to skip the event when no valid status data is available.

```toml
[sync.claude]
weekly = true
five_hour = false
source = "claude"
# oauth_probe = true
schedule = "Fri 02:00 Europe/Paris"
```

Use `source = "weekly"` for a fixed schedule or `source = "manual"` for manual entry only.

If you run Claude Code headlessly (e.g., via Agent SDK / automation runners, or the headless `claude rc` / `claude remote-control` subcommand), the interactive status line does not fire. As an opt-in fallback, add `oauth_probe = true` under `[sync.claude]` to query Anthropic’s OAuth usage endpoint (`https://api.anthropic.com/api/oauth/usage`) using Claude Code’s existing local OAuth token (never refreshed or logged, skipped for Bedrock/Vertex/custom base URLs, with a 5-minute cache and HTTP 429 `Retry-After` cooldown). Fresh status line data always takes precedence.

## Everyday commands

| Task | Command |
| --- | --- |
| Inspect quota windows as JSON | `qcal probe --json` |
| Preview all changes | `qcal sync --dry-run` |
| Sync all enabled events | `qcal sync` |
| Target one calendar backend (`google`/`outlook`/`apple`) | `qcal sync --backend outlook` |
| Authorize Outlook Calendar (Microsoft Graph) | `qcal auth outlook` |
| Set a countdown | `qcal set agy +6d12h` |
| Preview an absolute local time | `qcal set claude "2030-12-21 15:00" --dry-run` |
| Restore a deleted event when the reset time is unchanged | `qcal sync agy-claude --force` |
| Preview a deletion | `qcal delete codex-5h --dry-run` |
| Check configuration paths and last sync times | `qcal status` |
| Verify config, enabled backends, remote events, and probes | `qcal doctor` |
| Recreate missing remote events automatically | `qcal doctor --heal` |

Remove `--dry-run` to apply a previewed change. A later automatic sync can replace a manual time or recreate a deleted event if the target stays enabled.

## Run automatically

Choose one scheduler. On Linux, run these commands from the repository root to use the **systemd user timer**. The service expects `~/.local/bin/qcal`.

```bash
mkdir -p ~/.config/systemd/user
cp contrib/qcal.service contrib/qcal.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now qcal.timer
qcal sync
systemctl --user list-timers qcal.timer
```

The timer runs at the hour and half hour. With the default configuration path, it can also schedule checks between syncs for specific wake times. Stop scheduled runs with `systemctl --user disable --now qcal.timer`.

For **cron**, add the following line with `crontab -e`. Wake checks run only at these intervals. Choose wake times on the hour or half hour, or allow enough time with `grace_minutes`.

```cron
*/30 * * * * PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin $HOME/.local/bin/qcal --quiet run
```

On **macOS**, edit the placeholder paths in `contrib/com.quota-calendar.qcal.plist` and load it into `launchd` (supports dynamic wake scheduling via `com.quota-calendar.qcal-next.plist` just like Linux `systemd`):

```bash
cp contrib/com.quota-calendar.qcal.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.quota-calendar.qcal.plist
```

## Optional wake-ups

**Wake-ups are off by default. Enabling them sends real model requests that consume quota and may incur charges.** Calendar sync works independently. Use `qcal sync` for calendar updates alone.

Preview a tool’s rules with `qcal wake agy-gemini --dry-run` even while it is disabled. To enable Gemini, edit these sections in `config.toml`. The timer will pick up the change on its next run.

```toml
[wake]
timezone = "Europe/Paris"
reset_lag_seconds = 180
cooldown_minutes = 30
min_weekly_remaining = 10

[wake.weekly]
enabled = true
mode = "continuous"

[wake.five_hour]
enabled = true
mode = "scheduled"
times = ["08:00"]
weekdays = [1, 2, 3, 4, 5, 6, 7]
grace_minutes = 10

[wake.targets.agy-gemini]
enabled = true
model = "auto"
```

- **Continuous** checks a known reset after the configured delay. A 15:02:27 reset gets a check at 15:05:27 with the settings above. If no prior reset is known and the quota is full, the first check may send a request immediately.
- **Scheduled** checks daily at 08:00 Paris time with a 10-minute grace period. It skips an active 5-hour window. To override just one tool, set `times` under `[wake.targets.agy-gemini.five_hour]`. Monday is 1 and Sunday is 7.
- When both rules apply, qcal sends one request per tool at low effort. It skips missing or exhausted windows and checks the weekly balance first. The provider determines when a new window starts. Standalone Claude relies on cached status data unless `sync.claude.oauth_probe = true` is enabled, so keep its wake-ups off if the status line runs infrequently.

Use `qcal run --dry-run` to preview both stages, `qcal wake` to check enabled wake rules, or `qcal run` to check them and sync all events. To stop wake-ups for a tool, set `enabled = false` in its `[wake.targets.<tool>]` section.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `qcal ping` fails | **Google**: check the deployed `/exec` URL, web app access, and matching `QCAL_SECRET` script property. **Outlook**: verify `client_id`, `Calendars.ReadWrite` + `offline_access` permissions, and re-run `qcal auth outlook`. **Apple**: approve macOS Calendar automation permission and verify `calendar_name`. |
| A tool is skipped | Run `qcal probe <target>`. Check CLI login and availability. Unused quotas with moving reset times are skipped by default. |
| Usage in Calendar looks stale | When `event_title_quota` is `"remaining"` or `"used"`, usage updates on each sync when it changes. When set to `"off"`, **Usage at Sync** is a snapshot until the next reset change. Use `qcal probe` for live values or `qcal sync <target> --force` to refresh the event. |
| The timer cannot find a CLI | Set the absolute `codex_bin`, `agy_bin`, or `claude_bin` path under `[general]`. On Linux check `journalctl --user -u qcal.service`; on macOS check your `launchd` plist `PATH` and logs; also check `~/.local/state/quota-calendar/qcal.log`. |
