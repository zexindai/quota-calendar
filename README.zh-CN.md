# quota-calendar

[English](README.md) · **简体中文**

**quota-calendar** 是一款轻量级命令行工具，让你在 **Google 日历、Outlook 日历或 macOS Apple 日历**里查看 **Codex、Claude Code 和 Antigravity** 的下次额度刷新时间（支持单独或同时同步多个日历）。可以手动运行 `qcal sync`，也可以定时同步。每个额度窗口在每个已启用日历中只保留一条日程，刷新时间变化时会原地移动。

默认同步每周额度。你也可以开启五小时日程、设置 Codex 重置卡到期提醒，或[安排自动唤醒](#可选的自动唤醒)。

## 工作原理

`qcal` 在本机通过各工具自带的接口读取额度。

- **Codex** 通过 `codex app-server` 的 JSON-RPC 接口调用 `account/rateLimits/read`。查询失败时，从本地会话日志中读取额度记录。
- **Antigravity** 运行 `agy usage --json`，分别读取 Gemini 和 Claude/GPT 两个模型组的刷新时间。
- **Claude Code** 通过[状态栏](#claude-code)缓存最新的 `rate_limits` 数据（每个窗口仅保存刷新时间和已用百分比），并支持可选开启 `oauth_probe = true` 兜底：使用 Claude Code 本机已有 OAuth 令牌查询 Anthropic usage 接口（5 分钟缓存 + HTTP 429 冷却）。

**日历同步**时，`qcal` 会按日历后端分别比对本地同步记录，跳过没有变化的日程。支持以下后端（可单选，也可同时开启多个）：

- **Google 日历（`google`）**：通过 HTTPS POST 将日程发送到你部署的 Google Apps Script Webhook；只需在网页端授权一次，无需本机配置 Google OAuth。
- **Outlook 日历（`outlook`）**：直连 Microsoft Graph API，使用设备码登录（`qcal auth outlook`）一次授权后自动静默刷新令牌。
- **Apple 日历（`apple`，macOS）**：通过 `osascript` 写入本机「日历」App（开启 iCloud 后会自动同步到 iPhone/iPad）。

`qcal` 不会将任何 AI 工具的登录凭证或会话日志发送到日历后端。

## 快速上手

支持 Python 3.10+（3.11+ 零外部依赖，3.10 需安装 `tomli`），并至少准备一个受支持的日历（Google、Outlook 或 macOS Apple 日历）。在使用 AI 工具的机器上执行以下命令。需要自动探测哪些工具，就先登录对应的 CLI。也可以直接手动输入刷新时间。

### 1. 安装并预览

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

如果新终端找不到 `qcal`，将上面的 `export` 命令加入 Shell 启动文件。使用软链接时请保留仓库目录及其路径。也可以在仓库根目录运行 `pipx install .` 安装。

`qcal init` 会创建 `~/.config/quota-calendar/config.toml` 并打印随机密钥 **QCAL_SECRET**（若使用方案 A 的 Google 日历会在下一步用到）。连接日历前就能探测额度和预览变更。使用独立 Claude Code 时，请先[接入状态栏或开启 OAuth 探测](#claude-code)。

### 2. 连接日历后端

可在 `~/.config/quota-calendar/config.toml` 中开启一个或多个日历后端：

#### 方案 A：Google Calendar（默认）

1. 在 [Google Apps Script](https://script.google.com/) 新建项目，将 [Code.gs](apps_script/Code.gs) 的内容粘贴到编辑器中并保存。
2. 打开 **项目设置 → 脚本属性**，添加 `QCAL_SECRET`，值填入 `qcal init` 打印的密钥。
3. 在编辑器中选择 **selfTest**，点击 **运行** 并授予日历权限。确认执行日志中显示了日历名称和 `QCAL_SECRET configured: true`。
4. 选择 **部署 → 新建部署 → Web 应用**，执行身份选 **我**，访问权限选 **任何人**。菜单位置可参考 [Google 部署指南](https://developers.google.com/apps-script/guides/web)。
5. 复制以 `/exec` 结尾的网址，填入 `config.toml` 的 `[google]` 区段下的 `webhook_url`。`calendar_id` 留空时使用默认日历，也可以填入其他日历的 ID。

Webhook 使用你的日历权限。请妥善保管网址和密钥，配置文件权限保持为 `600`。修改脚本后，通过 **部署 → 管理部署** 发布新版本即可沿用原网址。

#### 方案 B：Outlook 日历（Microsoft Graph）

1. 在 Azure Portal（`https://portal.azure.com` → 应用注册）新建一个免费应用：在「身份验证」中开启 **允许公共客户端流**，添加委托权限 `Calendars.ReadWrite` 和 `offline_access`，复制 **应用程序(客户端) ID**。
2. 在 `config.toml` 中添加（如不用 Google 日历，可在 `[google]` 下设置 `enabled = false`）：
   ```toml
   [outlook]
   enabled = true
   client_id = "your-azure-app-client-id"
   tenant = "common"
   calendar_id = ""
   ```
3. 运行一次 `qcal auth outlook`，按终端提示去浏览器输入设备码完成登录。令牌保存在 `~/.local/state/quota-calendar/outlook-auth.json`（权限 `600`），之后自动刷新。

#### 方案 C：macOS Apple 日历

在 `config.toml` 中启用后，首次运行按 macOS 系统弹窗授予「日历」控制权限即可：
```toml
[apple]
enabled = true
calendar_name = ""   # 留空使用首个日历，也可填具体名称如 "AI Quota"
```

### 3. 同步第一条日程

```bash
qcal ping
qcal sync codex --dry-run
qcal sync codex
qcal status
```

先确认 `qcal ping` 返回的是目标日历，再执行实际同步。能读取 Codex 每周刷新时间时，日历里会出现或更新 **Codex Reset**。你可以把 `codex` 换成下表中的目标，也可以运行 `qcal sync` 同步所有已开启的工具。

## 选择同步内容

| 账号或模型组 | 每周目标 | 五小时目标 |
| --- | --- | --- |
| Codex | `codex` | `codex-5h` |
| Antigravity Claude/GPT | `agy-claude` | `agy-claude-5h` |
| Antigravity Gemini | `agy-gemini` | `agy-gemini-5h` |
| 独立 Claude Code | `claude` | `claude-5h` |

`agy` 默认指向 `agy-gemini`，可在 `[aliases]` 中修改。指定每周目标时，命令会一并同步该工具已开启的五小时日程。只想同步五小时额度时，使用以 `-5h` 结尾的目标名。

### 日历设置

参照[配置示例](quota_calendar/config.example.toml)修改本机的 `~/.config/quota-calendar/config.toml`。已有的区段直接修改，只添加缺少的区段。配置在下次运行时生效。

下面的设置会同时开启 Gemini 的每周和五小时日程，五小时日程提前 15 分钟提醒。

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

- 提醒时间以分钟为单位，`[]` 表示关闭提醒。每条日程都可以单独设置 `title`、`color`、`event_duration_minutes`、`calendar_id`、`outlook_calendar_id`、`apple_calendar_id` 和 `reminder_minutes`。
- 在 `[general]` 中将 `timezone` 设为 `Europe/Paris` 等时区名称，留空则使用系统时区。日程默认持续 15 分钟。
- 在 `[general]` 中设置 `event_language`（`"en"` 默认英文，或 `"zh"` 中文）可切换默认日程标题和备注语言（若 `[targets.<name>]` 单独写了 `title`，仍以手动标题为准）。
- 在 `[general]` 中设置 `event_title_quota`（`"remaining"` 默认显示剩余百分比、`"used"` 显示已用百分比、`"off"` 不显示）可控制是否在日程标题里附带额度百分比。
- 在 `[general]` 中设置 `verify_interval_hours`（默认 `24` 小时，`0` 关闭）可定期向远端核对已同步的日程是否被误删，缺失时自动重建。
- **关闭某个窗口**时，将对应开关设为 `false`。下次完整同步会删除本地有自动同步记录的对应日程。可先运行 `qcal sync --dry-run` 检查待删除项。
- 可通过 `QCAL_CONFIG` 指定其他 TOML 文件。`QCAL_WEBHOOK_URL`、`QCAL_SECRET` 和 `QCAL_OUTLOOK_CLIENT_ID` 可覆盖文件中的值。

### Codex 重置卡

如果 Codex 返回可用的重置次数，周日程备注会显示这个数字。**Codex Reset Expiry** 跟踪最近一张已知会到期的重置卡，默认**提前 3 天和 1 天**各提醒一次。运行 `qcal sync codex-expiry` 可单独更新这条日程。在 `[sync.codex]` 中设置 `reset_expiry = false` 可关闭跟踪。`qcal` 不会兑换重置卡。

### Claude Code

在运行 `qcal` 的同一用户下，将以下设置合并到 `~/.claude/settings.json`。如果已经有自定义状态栏，可以在原脚本中把收到的 JSON 输入复制一份传给 `qcal claude-statusline`，保留原来的状态栏显示。

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 -I -B ~/.local/bin/qcal claude-statusline"
  }
}
```

用 `claude` 或 `claude --remote-control` 启动交互式终端会话。收到一次回复后，在另一个终端运行 `qcal probe claude claude-5h`。出现 `via claude statusline` 表示已经读到数据。每个窗口只保存 [Claude Code 状态栏](https://code.claude.com/docs/en/statusline)提供的刷新时间戳和已用百分比。

如果需要固定的每周兜底时间，在 qcal 的 TOML 文件中编辑 `[sync.claude]`。请把示例时间改成自己的刷新时间。省略 `schedule` 时，状态栏数据缺失或过期就会跳过周日程。

```toml
[sync.claude]
weekly = true
five_hour = false
source = "claude"
# oauth_probe = true
schedule = "Fri 02:00 Europe/Paris"
```

设置 `source = "weekly"` 可只使用固定时间，设置 `source = "manual"` 可只保留手动输入。

如果你主要以无头方式使用 Claude Code（如 Agent SDK / 自动化宿主，或无头子命令 `claude rc` / `claude remote-control`），交互式状态栏不会触发。可在 `[sync.claude]` 下可选开启 `oauth_probe = true`，在状态栏缓存过期时直接读取本机已有的 Claude OAuth 令牌查询 `https://api.anthropic.com/api/oauth/usage`（不会自行续期或记录令牌，遇到 Bedrock/Vertex/自定义 `ANTHROPIC_BASE_URL` 自动跳过，内置 5 分钟缓存和 HTTP 429 `Retry-After` 冷却）。若刚有交互式状态栏数据，仍优先使用状态栏数据。

## 常用命令

| 操作 | 命令 |
| --- | --- |
| 以 JSON 查看额度窗口 | `qcal probe --json` |
| 预览全部日历变更 | `qcal sync --dry-run` |
| 同步所有已开启的日程 | `qcal sync` |
| 只同步指定日历后端（`google`/`outlook`/`apple`） | `qcal sync --backend outlook` |
| 授权登录 Outlook 日历（Microsoft Graph 设备码） | `qcal auth outlook` |
| 用倒计时设置刷新时间 | `qcal set agy +6d12h` |
| 预览指定的本地时间 | `qcal set claude "2030-12-21 15:00" --dry-run` |
| 刷新时间未变时恢复被误删的日程 | `qcal sync agy-claude --force` |
| 预览删除日程 | `qcal delete codex-5h --dry-run` |
| 查看配置路径和上次同步时间 | `qcal status` |
| 检查配置、已启用日历后端、远端日程与探测状态 | `qcal doctor` |
| 自动重建日历中被误删的已同步日程 | `qcal doctor --heal` |

去掉 `--dry-run` 即可执行预览的操作。如果目标仍开启自动同步，后续同步可能覆盖手动设置的时间，或重新创建已删除的日程。

## 定时运行

选择一种调度方式即可。Linux 用户可以在仓库根目录运行以下命令安装 **systemd 用户定时器**。服务使用 `~/.local/bin/qcal`。

```bash
mkdir -p ~/.config/systemd/user
cp contrib/qcal.service contrib/qcal.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now qcal.timer
qcal sync
systemctl --user list-timers qcal.timer
```

定时器在每小时整点和半点执行。使用默认配置路径时，还可以在两次同步之间按唤醒时间追加检查。运行 `systemctl --user disable --now qcal.timer` 可停止定时运行。

使用 **cron** 时，通过 `crontab -e` 添加以下一行。唤醒检查只在整点和半点执行，请选择对应的计划时间，或通过 `grace_minutes` 留出补执行时间。

```cron
*/30 * * * * PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin $HOME/.local/bin/qcal --quiet run
```

**macOS** 用户可替换 `contrib/com.quota-calendar.qcal.plist` 中的用户名路径后使用 `launchd` 定时运行（同样支持通过 `com.quota-calendar.qcal-next.plist` 做精确唤醒调度）：

```bash
cp contrib/com.quota-calendar.qcal.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.quota-calendar.qcal.plist
```

## 可选的自动唤醒

**自动唤醒默认关闭。开启后会发送真实模型请求，消耗额度，也可能产生费用。** 日历同步和唤醒开关相互独立。只想更新日历时，运行 `qcal sync` 即可。

即使工具处于关闭状态，也可以先用 `qcal wake agy-gemini --dry-run` 预览唤醒规则。要开启 Gemini，修改 `config.toml` 中的以下区段。定时器会在下次运行时读取新设置。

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

- **连续模式**在已知刷新时间加上缓冲期后复查额度。按上面的配置，15:02:27 刷新就会在 15:05:27 检查。首次启用时如果没有历史刷新时间且额度已满，可能立即发出请求。
- **定时模式**每天巴黎时间 08:00 检查，允许延迟 10 分钟。五小时窗口已经启动时会跳过。只想修改 Gemini 的时间，可以在 `[wake.targets.agy-gemini.five_hour]` 下设置 `times`。星期一为 1，星期日为 7。
- 同一工具同时满足两条规则时只发送一次低思考等级的请求。额度窗口缺失或耗尽时会跳过，发送前还会检查每周余额。实际周期起点由平台决定。独立 Claude 依赖状态栏缓存（除非已开启 `sync.claude.oauth_probe = true`），如果状态栏不常运行，建议保持该工具的唤醒关闭。

用 `qcal run --dry-run` 预览唤醒和同步，用 `qcal wake` 检查已开启的唤醒规则，用 `qcal run` 检查唤醒后同步所有日程。要停止某个工具的唤醒，在对应的 `[wake.targets.<工具>]` 中设置 `enabled = false`。

## 常见问题

| 现象 | 处理方式 |
| --- | --- |
| `qcal ping` 失败 | **Google**：核对 `/exec` 网址、Web 应用访问权限和脚本属性 `QCAL_SECRET`；**Outlook**：核对 `client_id`、`Calendars.ReadWrite` 与 `offline_access` 权限，必要时重新运行 `qcal auth outlook`；**Apple**：检查 macOS「日历」自动化授权与 `calendar_name`。 |
| 某个工具被跳过 | 运行 `qcal probe <目标>`，确认 CLI 已安装并登录。未使用且刷新时间仍在变化的额度默认跳过。 |
| 日程备注中的使用率没有更新 | 当 `event_title_quota` 为 `"remaining"` 或 `"used"` 时，每次同步会随用量变化更新；设为 `"off"` 时，**Usage at Sync** 仅为写入快照（直到下次刷新时间变化）。运行 `qcal probe` 查看实时数据，或用 `qcal sync <目标> --force` 刷新备注。 |
| 定时任务找不到 CLI | 在 `[general]` 中设置 `codex_bin`、`agy_bin` 或 `claude_bin` 的绝对路径。Linux 查看 `journalctl --user -u qcal.service`，macOS 检查 `launchd` plist 的 `PATH` 和日志，同时查看 `~/.local/state/quota-calendar/qcal.log`。 |
