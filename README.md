# quota-calendar

把 **Codex**、**Antigravity (agy)** 和 **Claude Code** 的每周和五小时额度刷新时间同步到 Google Calendar。每个额度只对应**一个**日历事件：刷新时间变了就把原事件挪过去；如果原事件被你手动删了，就在下次推送时重新建一个。

```
本机 qcal (Python 标准库)                Google Apps Script Web App
 ├─ codex app-server  ──┐                 (以你的身份运行，写你的日历)
 ├─ agy usage --json  ──┼─ POST JSON ──▶  doPost → 找到/移动/重建事件
 ├─ Claude 状态栏缓存 ──┤
 └─ qcal set …        ──┘   + secret
```

- **推荐 Python 3.11 或更高版本**，只用标准库即可读取 TOML。Python 3.8–3.10 需要 `tomli`，通过 pip 安装本项目时会自动安装。使用命名时区还需要 Python 3.9+ 和系统时区数据。
- **数据来源**（全部用官方本地客户端或本地状态，不用社区额度工具）：

| 目标 | 来源 | 说明 |
|---|---|---|
| `codex` | `codex app-server` 的 JSON-RPC `account/rateLimits/read`；失败时回退到 `~/.codex/sessions/**/rollout-*.jsonl` 里最新的 rate-limit 快照 | 取 7 天窗口（10080 分钟）的 `resetsAt` |
| `codex-expiry` | 同一次查询返回的 `rateLimitResetCredits` | 跟踪可用重置中最早的已知到期时间 |
| `agy-claude` | `agy usage --json` 中的 bucket `3p-weekly` | Claude/GPT 模型组的每周额度 |
| `agy-gemini` | `agy usage --json` 中的 bucket `gemini-weekly` | Gemini 模型组的每周额度 |
| `claude` | 可接入 Claude Code 状态栏的 `rate_limits.seven_day`，默认手动 | 独立于 `agy-claude`，可配置无数据时的每周固定时间 |

> Antigravity 是通过官方 CLI 子命令 `agy usage` 获取数据的，没有去扫本地端口或提取内部凭证。这条路是官方支持的，接口也更稳定。如果 agy 没装、没登录或调用失败，这一项会静默跳过并写入日志，不影响 Codex 的同步。

---

## 1. 一次性配置

### 1.1 生成本地配置和密钥

```bash
cd ~/projects/quota-calendar
./qcal init            # 生成 ~/.config/quota-calendar/config.toml (chmod 600)，并打印随机 QCAL_SECRET
```

配置文件放在仓库**之外**（`~/.config/quota-calendar/config.toml`）。`.gitignore` 也会忽略 `config.toml` 和 `.env`。另外，环境变量 `QCAL_WEBHOOK_URL` / `QCAL_SECRET` 可以覆盖文件里的值。

### 1.2 部署 Google Apps Script（服务端）

1. 打开 https://script.google.com，点 **新建项目**，命名为 `quota-calendar`。
2. 把 [`apps_script/Code.gs`](apps_script/Code.gs) 的内容粘贴进 `Code.gs`。
   - 可选：在 *项目设置* 里勾选“在编辑器中显示 appsscript.json”，然后用 [`apps_script/appsscript.json`](apps_script/appsscript.json) 覆盖它。
3. *项目设置 → 脚本属性 → 添加*：`QCAL_SECRET` = 上一步打印出来的密钥。
4. 在编辑器里选中函数 `selfTest` 并 **运行**，按提示授权日历权限。
5. *部署 → 新建部署 → 类型：Web 应用*：
   - 执行身份：**我**
   - 有权访问的人员：**任何人**（请求必须带正确的 secret 才会生效；GET 请求不返回任何数据）
6. 复制 Web App URL（`https://script.google.com/macros/s/…/exec`），填到 `config.toml` 的 `[google]` 区段下的 `webhook_url`。

> 以后修改 `Code.gs` 时，要用 *部署 → 管理部署 → 编辑 → 新版本* 发布。这样 URL 不变。

### 1.3 验证

```bash
./qcal ping            # ✓ webhook OK — 日历：…
```

## 2. 安装 `qcal` 命令

任选一种：

```bash
# A. 软链接（推荐，零安装）
ln -sf ~/projects/quota-calendar/qcal ~/.local/bin/qcal    # 确保 ~/.local/bin 在 PATH 中

# B. alias
echo "alias qcal='python3 ~/projects/quota-calendar/qcal'" >> ~/.bashrc

# C. pipx / pip
pipx install ~/projects/quota-calendar
```

## 3. 使用与测试

```bash
qcal probe                 # 只探测并打印（不需要 webhook）；加 --json 输出原始数据
qcal sync --dry-run        # 演练：输出探测结果、解析后的时间和待发送的 payload（secret 已隐藏）
qcal sync                  # 自动探测并同步全部自动目标
qcal sync codex            # 同步 Codex 周额度和重置到期日程
qcal sync codex-expiry     # 只同步重置到期日程
qcal sync --force          # 时间没变也强制推送（例如手动改乱了日历事件之后）

# 手动兜底：支持绝对时间（本地时区）或相对倒计时
qcal set agy +6d12h
qcal set codex 2026-12-21 15:00
qcal set agy-gemini 12-21 15:00    # 省略年份：取今年，已过去则取明年
qcal set claude +3d --dry-run
#  其他格式：+90m、1w、2026-12-21T15:00:00Z、@1797721596

qcal status                # 配置路径、上次同步的时间、别名
qcal delete codex          # 删除某个目标的日历事件
```

**目标和别名**：`codex`、`codex-expiry`、`agy-claude`、`agy-gemini`、`claude`。默认别名有 `agy`/`antigravity`/`gemini` → `agy-gemini`、`cx` → `codex`。在 `config.toml` 的 `[aliases]` 中可写 `agy = "agy-claude"`，也可映射成列表。

日程备注的前三行依次为额度分组（`Quota`）、同步时已用比例（`Usage at Sync`）和最近写入时间（`Last Synced`）。第四行固定为 `By quota-calendar / qcal`。跳过同步时，备注保留上次写入的数值。手动设置或无法读取使用率时显示 `N/A`。

### 配置与日程更新

只需维护 `~/.config/quota-calendar/config.toml`。通过 `QCAL_CONFIG` 可指定其他 TOML 文件。每次执行重新读取，无需重启定时器。Webhook 和密钥也在这份文件里，请保留权限 `600`，分享配置前先移除敏感值。运行状态和 Claude 状态栏缓存继续使用 JSON。

[完整配置示例](quota_calendar/config.example.toml) 中的 `[sync.<工具>]` 控制日程开关，`[reminders]` 按周期设置提前提醒分钟数，`[targets.<日程>]` 可单独覆盖标题、提醒、时长和颜色。优先级从高到低为单个日程、周期、全局配置。以下示例打开 AGY Gemini 五小时日程，提前 15 分钟提醒。修改已有区段时直接编辑其中的键，避免重复声明表名。

```toml
[sync.agy-gemini]
weekly = true
five_hour = true

[targets.agy-gemini-5h]
reminder_minutes = [15]
```

| 工具 | 周日程 | 五小时日程 | 五小时目标 |
|---|---|---|---|
| Codex | Codex Weekly Reset | Codex 5h Reset | `codex-5h` |
| AGY Claude | AGY Claude Weekly Reset | AGY Claude 5h Reset | `agy-claude-5h` |
| AGY Gemini | AGY Gemini Weekly Reset | AGY Gemini 5h Reset | `agy-gemini-5h` |
| Claude | Claude Weekly Reset | Claude 5h Reset | `claude-5h` |

- 五小时同步默认关闭，打开后默认无提醒。数据分别来自 Codex 的 300 分钟窗口、AGY 的 `3p-5h` 和 `gemini-5h`、Claude 状态栏的 `rate_limits.five_hour`。窗口缺失或停用时跳过。可先用 `qcal probe codex-5h agy-claude-5h agy-gemini-5h claude-5h` 检查。
- `qcal sync` 的首次升级同步会为已有日程记录配置指纹，沿用原来的事件标识更新标题。以后仅相关设置变化时重新推送，普通使用率变化不会产生重复写入。指定工具时会带上已开启的五小时日程，Codex 还会带上已开启的到期日程。
- 在 `[sync.<工具>]` 中明确写 `false`，下次**完整同步**会删除该目标在本地有自动同步记录的日程。手动设置的记录、缺数据和仅删除配置项不会触发这项清理。先用 `qcal sync --dry-run` 检查。切换日历 ID 前请在原日历执行 `qcal delete <目标>`，事件标识按日历独立保存。

### 自动唤醒

`qcal init` 生成的配置默认关闭全部工具的唤醒。**开启后会通过本机 CLI 发送真实模型请求，消耗额度，也可能产生费用。** 建议先确认 CLI 使用的账户和计费方式。唤醒和日历开关相互独立，关闭五小时日程仍可唤醒。使用命名时区需要 Python 3.9+ 和系统时区数据。

```bash
qcal wake --dry-run                    # 检查已开启工具
qcal wake agy-gemini --dry-run         # 指定工具可以预览关闭中的规则
qcal wake                              # 只执行已开启且满足条件的规则
qcal run --dry-run                     # 一次演练唤醒和完整同步
qcal run                               # 检查唤醒后完整同步
```

要启用某个工具，在 `[wake.targets.<工具>]` 中将 `enabled` 改为 `true`。共享策略放在 `[wake]`、`[wake.weekly]` 和 `[wake.five_hour]` 中。示例为 AGY Gemini 单独指定 08:00 和 13:00 的五小时检查时间，其余设置沿用共享策略。

```toml
[wake.targets.agy-gemini]
enabled = true
model = "gemini-4-hydrogen-low"

[wake.targets.agy-gemini.five_hour]
times = ["08:00", "13:00"]
```

- `continuous` 在已知刷新时间加缓冲期后复查额度。`[wake]` 中的 `reset_lag_seconds` 默认为 180 秒（3 分钟），可按工具覆盖，例如 `wake.targets.agy-gemini.reset_lag_seconds`。范围为 0 至 86400 的整数秒，0 表示到点就检查。例如巴黎时间 15:02:27 刷新，默认 15:05:27 复查。若发现已经开始新周期，会更新下次检查时间并跳过请求。首次启用且没有历史时间时，如探测到满额也可能立即触发。
- `scheduled` 按配置的当地时间执行，不额外加刷新缓冲期。默认每天巴黎时间 08:00 执行，允许延迟至 08:10（`grace_minutes`）。支持多个时间点，星期一为 1。两个周期均支持这两种模式。已有活跃周期时跳过该周期。
- 同一工具同时满足两条规则只发一条请求。例如 05:00 周唤醒同时启动五小时窗口，08:00 跳过。不同平台的重置行为可能不同。请求成功后会复查额度，并按 `[sync.<工具>]` 设置更新已开启的日程。实际时间优先，暂未取得新时间时用本地周期估计防重，估计值不写入日历。
- 默认 `min_weekly_remaining` 为 10%，`cooldown_minutes` 为 30 分钟。任一额度已用尽、窗口缺失或数据无效时跳过。每个计划点最多尝试一次，连续模式失败后等待冷却。进程锁和 `wake-state.json` 避免重复触发。
- 唤醒请求固定使用 `low` 思考等级，参数仅对本次 CLI 调用生效。示例配置选用 [Codex](https://developers.openai.com/codex/config-basic/) 的 `gpt-6-luna`、[Claude Code](https://code.claude.com/docs/en/model-config) 的 `haiku`、[AGY](https://antigravity.google/docs/models/) 的 `gemini-4-hydrogen-low` 和 `claude-sonnet-5-5-low`。可通过 `qcal wake codex claude agy-gemini agy-claude --dry-run` 检查配置。
- `model` 省略或设为 `auto` 时，Codex 和独立 Claude 仍使用上述基础模型。AGY 从 `agy models` 的同组 `-low` 版本中选择，Gemini 依次尝试 Flash Lite、Hydrogen、Flash，Claude 依次尝试 Haiku、Sonnet。找不到合适的版本时跳过，qcal 不自动升级模型。手动指定模型会覆盖自动选择。
- Codex 使用 `codex exec`，仅实时查询可触发唤醒。独立 Claude 使用 `claude --print`，仅依据状态栏缓存推断窗口到期，无法主动确认实时余额。只接受最近一个周期内到期的记录，缓存不全时跳过。固定周五时间仅供日历兜底。若未持续采集状态栏，建议关闭独立 Claude 唤醒。
- 请求在临时空目录中执行，要求模型仅回复数字 2。命令成功也无法保证服务端开启新周期。日志不保存模型回复。开启前可先查看 `qcal status` 确认文件路径。

### Codex 可用重置与到期提醒

`qcal sync` 和 `qcal sync codex` 会把官方返回的可用次数（`availableCount`）写到 `Codex Weekly Reset` 备注首行。次数变化时，即使每周刷新时间没变，也会更新备注。程序只查询，不会兑换重置。

另有一条 `Codex Reset Expiry` 日程，精确到秒，默认提前 3 天和 1 天弹窗提醒（`[reminders]` 中的 `reset_expiry = [4320, 1440]`）。有多次可用重置时，只跟踪最近一笔已知到期时间。使用或到期后，下次同步会把原日程移到下一笔到期时间。确认没有可用次数或全部永久有效时，自动移除到期日程。只有次数而没有明细、查询失败或读取会话缓存时，保留已有到期日程。

### Claude Code 周额度（可选）

在使用 Claude Code 的同一台机器、同一用户下接入。将下面的 `statusLine` 字段合并进 `~/.claude/settings.json`，保留其他设置。示例使用本项目的软链接安装方式。已有自定义状态栏时，可在原脚本中把同一份标准输入额外传给 `qcal claude-statusline`，保留原脚本的显示逻辑。

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 -I -B ~/.local/bin/qcal claude-statusline"
  }
}
```

在 `config.toml` 中编辑 `[sync.claude]`。示例中的巴黎时间周五 02:00 仅用于兜底。

```toml
[sync.claude]
weekly = true
five_hour = false
source = "claude"
schedule = "Fri 02:00 Europe/Paris"
```

在服务器终端运行 `claude`，进入交互界面并收到一次模型回复后，在另一个终端运行 `qcal probe claude`。当[官方状态栏](https://code.claude.com/docs/en/statusline)提供周额度时，输出包含 `via claude statusline`。采集命令静默运行，按窗口只把 `resets_at` 和 `used_percentage` 分别写入 `~/.local/state/quota-calendar/` 下的 `claude-weekly.json` 和 `claude-5h.json`（权限 600），不保存会话内容、不发请求。状态栏未提供周数据时保留仍有效的缓存。

通过 `claude -p`、SDK 或 `claude remote-control` 服务端模式运行的无终端会话不会显示本地状态栏。需要从手机操作时，可以先在服务器终端运行 `claude --remote-control`，再从手机连接到这个交互会话。已有的无终端会话可以继续使用。

`qcal sync claude` 或已有定时任务会优先使用未过期的官方时间戳。缓存缺失、无效或过期时按 `schedule` 计算，输出包含 `via weekly`。省略 `schedule` 则无数据时跳过。改成 `source = "weekly"` 可只用固定时间，改成 `source = "manual"` 可只手动设置。停用采集时移除上面添加的 `statusLine` 设置。

#### Claude Limit Resets 查询备忘（2026-12-14，未接入）

社区项目通过 `GET https://api.anthropic.com/api/oauth/usage?cedar_ember=1` 查询额外获赠的重置权益。[CodexBar](https://github.com/steipete/CodexBar/blob/db3513ebf7ee7a14311473bb6ce2b61b8dd6dfb7/docs/claude.md#L422-L442) 和 [OpenChamber](https://github.com/openchamber/openchamber/blob/1232eeb7bb6fdd94586e4e48bf7f669e33e10e0e/packages/web/server/lib/quota/providers/claude/limit-resets.ts#L67-L121) 从 `cedar_ember.grants` 中读取有效权益的剩余次数（`resets_left`）和到期时间（`ends_at`）。这里的到期时间与每周额度的常规刷新时间（`seven_day.resets_at`）含义不同。

截至记录日，尚未确认 Anthropic 明确允许个人脚本使用订阅 OAuth 凭证轮询该接口。参见 [Anthropic 消费者条款](https://www.anthropic.com/legal/consumer-terms) 和 [第三方工具说明](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account)。本项目仅记录该路径，不调用接口、不读取 Claude OAuth 凭证。Claude 周额度继续通过 StatusLine 采集，缺少有效数据时按配置的每周时间兜底。

**去重规则**：
- 本地状态文件 `~/.local/state/quota-calendar/state.json` 记录每个目标上次同步的刷新时间（取整到分钟）。有效配置和可用重置次数不变时，新时间与它相差不超过 `dedupe_tolerance_seconds`（默认 120 秒）就跳过，不发请求。
- Claude 从估算时间切换到官方时间或首次补齐使用率时会更新一次备注，包括使用率为 0% 的情况。之后只有使用率变化时仍会跳过，需要刷新备注可运行 `qcal sync claude --force`。
- 服务端也会再比对一次：时间相同返回 `unchanged`。
- 当前额度一点都没用时，刷新时间还没锚定，可能每次查询都在变。这种情况默认跳过（`skip_when_unused`）。

**日志**：`~/.local/state/quota-calendar/qcal.log`，自动轮转。探测失败、跳过和同步结果都会记录。

**退出码**：`0` 表示成功（包括正常跳过）；`1` 表示唤醒请求或同步失败；`2` 表示参数或配置错误。

## 4. 定时任务

每小时整点和半点执行常规同步。推荐使用随项目提供的 systemd 用户定时器，以支持在两次同步之间按时唤醒。只需选择一种调度方式。`[wake]` 和 `[sync.<工具>]` 分别控制唤醒与同步，也可以单独运行 `qcal wake` 或 `qcal sync`。

- 唤醒全部关闭时只同步日历。已探测的 Codex 和 AGY 额度会在本轮复用，成功唤醒后用复查结果更新日历。唤醒请求失败或唤醒配置错误时仍会尝试同步，命令保留错误退出码。
- 每轮同步把已确认的刷新时间按秒保存在 `~/.local/state/quota-calendar/wake-state.json`，即使对应日程关闭、时间取整或去重跳过，探测到的原始窗口仍可用于调度。浮动的满额时间、手工日程和周五兜底时间不会覆盖已确认的时间。
- `qcal run --timer` 使用同一个 `qcal.timer`。若下一次检查早于下次常规同步，程序在 `$XDG_RUNTIME_DIR/systemd/user/qcal.timer.d/50-qcal-next.conf` 中临时添加一个 UTC 触发点。额外触发时仅检查到期工具，成功后复查并同步关联日程，再重新计算下一次时间。没有额外检查时移除该文件。机器休眠、离线或任务运行过久可能导致延迟。
- 用 `qcal status` 查看预期唤醒检查时间，用 `systemctl --user list-timers qcal.timer` 查看下次实际触发时间。修改配置后会在下一轮自动生效，运行 `qcal sync` 可以立即刷新计划且不发送唤醒请求。`--dry-run` 不写入计划。

### systemd 用户定时器（Linux）

从旧版双定时器升级时，先运行 `systemctl --user disable --now qcal-wake.timer`，再移除用户配置目录下旧的 `qcal-wake.timer` 和 `qcal-wake.service`。首次安装可直接运行以下命令。

```bash
mkdir -p ~/.config/systemd/user
cp contrib/qcal.service contrib/qcal.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable qcal.timer
systemctl --user restart qcal.timer
qcal sync                              # 记录精确时间并安排下次检查
systemctl --user list-timers 'qcal*'
journalctl --user -u qcal.service
```

### cron

cron 只在整点和半点检查，无法在两次检查之间追加触发点。连续模式会在缓冲期结束后的下一轮检查，定时模式应选择整点、半点或留足补执行时间。在 `crontab -e` 中只保留以下一条任务，替换旧的 `sync` 和 `wake` 两行。

```cron
*/30 * * * * PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin $HOME/.local/bin/qcal --quiet run
```

## 5. 配置项（`~/.config/quota-calendar/config.toml`）

完整示例见 [config.example.toml](quota_calendar/config.example.toml)。没写的项使用默认值。

| 区段 | 配置项 | 说明 |
|---|---|---|
| `[google]` | `webhook_url`、`secret`、`calendar_id` | 前两项必填，日历 ID 留空使用默认日历 |
| `[general]` | `timezone`、`event_duration_minutes`、`color` | 时区默认跟随系统，日程默认 15 分钟，颜色可填 `"PALE_BLUE"` 或 `"11"` |
| `[general]` | `dedupe_tolerance_seconds`、`skip_when_unused` | 去重容差默认 120 秒，默认跳过未使用的浮动额度 |
| `[general]` | `codex_bin`、`agy_bin`、`claude_bin` | 可选的 CLI 路径，默认自动查找 |
| `[aliases]` | `agy` 等 | 值为日程目标名或列表 |
| `[sync.<工具>]` | `weekly`、`five_hour` | Codex 另有 `reset_expiry`，Claude 另有 `source` 和 `schedule` |
| `[reminders]` | `weekly`、`five_hour`、`reset_expiry` | 提前提醒分钟数列表，`[]` 表示关闭提醒 |
| `[targets.<日程>]` | `title`、`reminder_minutes`、`event_duration_minutes`、`color`、`calendar_id`、`bucket` | 单个日程的覆盖值 |
| `[wake]` | `timezone`、`reset_lag_seconds`、`cooldown_minutes`、`min_weekly_remaining` | 共享唤醒规则 |
| `[wake.targets.<工具>]` | `enabled`、`model` 和单工具覆盖值 | 唤醒需要单独启用，与日历开关独立 |

旧版兼容：默认目录没有 `config.toml` 而存在 `config.json` 时，仍从旧的 `config.json`、`sync.json` 和 `wake.json` 加载。创建 `config.toml` 后只读取该文件，旧配置不会参与合并。TOML 解析失败会报告错误。运行 `qcal status` 可确认实际加载的文件。

## 6. 开发与测试

```bash
python3 -m unittest discover -s tests -v   # 时间解析、探测解析、去重/强制/演练/重建流程（本地假 webhook）
node tests/gas_harness.test.js             # 用模拟的 CalendarApp 离线测试 Code.gs
```

## 目录结构

```
qcal                     # 命令入口（软链接到 PATH）
quota_calendar/          # cli / probes / wake / scheduler / timeparse / webhook / config / state
apps_script/             # Code.gs + appsscript.json（服务端）
contrib/                 # systemd user service + timer
tests/
```
