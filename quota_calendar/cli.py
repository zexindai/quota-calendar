"""qcal — sync AI tool quota reset times to Google Calendar."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import logging.handlers
import os
import secrets
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from . import __version__, probes, scheduler, webhook
from .config import ConfigError, config_path, load_config, resolve_targets, state_dir, write_template
from .state import load_state, save_state, state_path, state_lock
from .timeparse import TimeParseError, fmt_delta, fmt_local, from_iso, local_tz, next_weekly, parse_when, round_minute, to_utc_iso

log = logging.getLogger("qcal")
CODEX_EXPIRY = "codex-expiry"


class UI:
    def __init__(self, quiet: bool = False):
        self.quiet = quiet

    def info(self, msg: str = "") -> None:
        if not self.quiet:
            print(msg)

    def error(self, msg: str) -> None:
        print(msg, file=sys.stderr)


def setup_logging(verbose: bool) -> None:
    log.setLevel(logging.DEBUG)
    log.propagate = False
    for h in list(log.handlers):
        log.removeHandler(h)
        h.close()
    try:
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(d / "qcal.log", maxBytes=512_000, backupCount=2, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        fh.setLevel(logging.INFO)
        log.addHandler(fh)
    except OSError:
        pass
    if verbose:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
        sh.setLevel(logging.DEBUG)
        log.addHandler(sh)


# --------------------------------------------------------------------------- core

def format_title(base: str, used: Optional[float], lang: str, mode: str) -> str:
    if mode == "off" or used is None:
        return base
    clamped = max(0.0, min(100.0, float(used)))
    if mode == "remaining":
        pct = round(100.0 - clamped)
        return f"{base}（剩余 {pct}%）" if lang == "zh" else f"{base} ({pct}% left)"
    pct = round(clamped)
    return f"{base}（已用 {pct}%）" if lang == "zh" else f"{base} ({pct}% used)"


def build_payload(cfg: Dict[str, Any], target: str, reset: datetime, info: Dict[str, Any]) -> Dict[str, Any]:
    spec = cfg["targets"][target]
    tz = local_tz(cfg.get("timezone") or None)
    duration = max(1, int(spec.get("event_duration_minutes", cfg.get("event_duration_minutes", 15))))
    lang = cfg.get("event_language", "en")
    mode = cfg.get("event_title_quota", "remaining")
    group = {"3p": "Claude/GPT", "gemini": "Gemini"}.get(spec.get("bucket", "").split("-")[0])
    used = info.get("used_percent")
    count = info.get("banked_resets")
    default_title = f"{target} 额度刷新" if lang == "zh" else f"{target} Reset"
    base_title = spec.get("title") or default_title
    title = format_title(base_title, None if target == CODEX_EXPIRY else used, lang, mode)
    if lang == "zh":
        if target == CODEX_EXPIRY:
            lines = ["额度：Codex", f"可用重置次数：{count if count is not None else '未知'}"]
        else:
            quota = "5小时" if target.endswith("-5h") else "每周"
            if group:
                quota += f"（{group}）"
            if target == "codex" and count is not None:
                quota += f" · 可用重置 {count} 次"
            if used is not None:
                clamped = max(0.0, min(100.0, float(used)))
                usage_line = f"同步时额度：剩余 {round(100.0 - clamped)}%（已用 {round(clamped)}%）"
            else:
                usage_line = "同步时额度：暂无"
            lines = [f"额度：{quota}", usage_line]
        lines += [
            f"上次同步：{datetime.now(tz):%Y-%m-%d %H:%M %Z}",
            "由 quota-calendar / qcal 同步",
        ]
    else:
        quota = "5h" if target.endswith("-5h") else "Weekly"
        if group:
            quota += f" ({group})"
        usage = f"{used:.0f}%" if used is not None else "N/A"
        if target == CODEX_EXPIRY:
            lines = ["Quota: Codex", f"Banked Resets: {count if count is not None else 'N/A'}"]
        else:
            if target == "codex" and count is not None:
                quota += f" · Banked Resets: {count}"
            lines = [f"Quota: {quota}", f"Usage at Sync: {usage}"]
        lines += [
            f"Last Synced: {datetime.now(tz):%Y-%m-%d %H:%M %Z}",
            "By quota-calendar / qcal",
        ]
    payload = {
        "action": "upsert",
        "key": target,
        "title": title,
        "start": to_utc_iso(reset),
        "end": to_utc_iso(reset + timedelta(minutes=duration)),
        "description": "\n".join(lines),
        "calendar_id": spec.get("calendar_id", cfg.get("calendar_id", "")),
        "reminders": spec.get("reminder_minutes", cfg.get("reminder_minutes")),
        "color": spec.get("color", cfg.get("color", "")),
    }
    return payload


def event_signature(cfg, target):
    spec = cfg["targets"][target]
    keys = ("title", "calendar_id", "color", "reminder_minutes", "event_duration_minutes", "bucket")
    settings = {k: spec.get(k, cfg.get(k)) for k in keys}
    settings["timezone"] = cfg.get("timezone")
    settings["event_language"] = cfg.get("event_language", "en")
    settings["event_title_quota"] = cfg.get("event_title_quota", "remaining")
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


def push(cfg, state, ui: UI, target: str, reset: datetime, info: Dict[str, Any],
         dry_run: bool, force: bool) -> str:
    """Sync one target. Returns: dry-run | unchanged | <webhook result> | error."""
    tz = local_tz(cfg.get("timezone") or None)
    if target != CODEX_EXPIRY:
        reset = round_minute(reset)
    prev = state.get(target, {})
    prev_reset = from_iso(prev["reset"]) if prev.get("reset") else None
    tol = 0 if target == CODEX_EXPIRY else float(cfg.get("dedupe_tolerance_seconds", 120))
    payload = build_payload(cfg, target, reset, info)
    same = prev_reset is not None and abs((reset - prev_reset).total_seconds()) <= tol
    signature = event_signature(cfg, target)
    same = same and prev.get("signature") == signature
    same = same and prev.get("title") == payload["title"]
    count = info.get("banked_resets")
    if count is not None and count != prev.get("banked_resets"):
        same = False
    # Replace the estimated time/usage once, even when the estimate was accurate.
    if info.get("via") == probes.CLAUDE_VIA:
        if prev.get("via") != probes.CLAUDE_VIA or (
            prev.get("used_percent") is None and info.get("used_percent") is not None
        ):
            same = False

    action = "最近到期" if target == CODEX_EXPIRY else "下次刷新"
    head = f"[{target}] {action} {fmt_local(reset, tz)}  ({fmt_delta(reset)})"
    if count is not None:
        head += f"  可用重置 {count} 次"
    if info.get("used_percent") is not None:
        head += f"  已用 {info['used_percent']:.0f}%"
    head += f"  via {info.get('via', 'manual')}"

    now = datetime.now(timezone.utc)
    if same and not force and not dry_run:
        verify_hours = int(cfg.get("verify_interval_hours", 24))
        last_check = prev.get("verified_at") or prev.get("synced_at")
        if verify_hours > 0 and last_check:
            try:
                elapsed = (now - from_iso(last_check)).total_seconds()
            except ValueError:
                elapsed = 0
            if elapsed >= verify_hours * 3600:
                try:
                    check = webhook.call(
                        cfg["webhook_url"], cfg["secret"],
                        {"action": "get", "key": target, "calendar_id": payload["calendar_id"]},
                        float(cfg.get("http_timeout_seconds", 30)),
                    )
                except webhook.WebhookError as exc:
                    log.warning("%s periodic verify failed: %s", target, exc)
                else:
                    if check.get("result") == "absent":
                        ui.info(f"[{target}] 检测到日历中原日程已被删除，将重新创建")
                        log.warning("%s remote event missing; recreating", target)
                        same = False
                    elif check.get("result") == "found":
                        prev["verified_at"] = to_utc_iso(now)
                        save_state(state)

    if same and not force:
        ui.info(f"{head}\n    = 与上次同步一致，跳过（--force 可强制覆盖）")
        log.info("%s unchanged (%s), skipped", target, to_utc_iso(reset))
        return "unchanged"

    old_cal = prev.get("calendar_id")
    new_cal = payload["calendar_id"]
    if dry_run:
        ui.info(head)
        if prev_reset:
            ui.info(f"    上次同步：{fmt_local(prev_reset, tz)}" + ("（相同，但 --force）" if same else ""))
        if old_cal is not None and old_cal != new_cal:
            ui.info(f"    [dry-run] 切换日历后将删除旧日历事件 (calendar_id={old_cal or 'default'})")
        ui.info("    [dry-run] 将发送到 webhook（secret 已隐藏）：")
        ui.info("    " + json.dumps(payload, ensure_ascii=False, indent=2).replace("\n", "\n    "))
        log.info("%s dry-run -> %s", target, payload["start"])
        return "dry-run"

    try:
        resp = webhook.call(cfg["webhook_url"], cfg["secret"], payload, float(cfg.get("http_timeout_seconds", 30)))
    except webhook.WebhookError as exc:
        ui.error(f"{head}\n    ✗ 同步失败：{exc}")
        log.error("%s webhook failed: %s", target, exc)
        return "error"

    now_iso = to_utc_iso(datetime.now(timezone.utc))
    result = resp.get("result", "ok")
    state[target] = {
        "reset": to_utc_iso(reset),
        "synced_at": now_iso,
        "verified_at": now_iso,
        "via": info.get("via", "manual"),
        "signature": signature,
        "title": payload["title"],
        "calendar_id": new_cal,
        "managed": bool(info.get("automatic")),
        "event_id": resp.get("event_id"),
        "result": result,
    }
    if info.get("via") == probes.CLAUDE_VIA:
        state[target]["used_percent"] = info.get("used_percent")
    if count is not None:
        state[target]["banked_resets"] = count
    save_state(state)
    if old_cal is not None and old_cal != new_cal:
        try:
            webhook.call(
                cfg["webhook_url"], cfg["secret"],
                {"action": "delete", "key": target, "calendar_id": old_cal},
                float(cfg.get("http_timeout_seconds", 30)),
            )
            log.info("%s deleted orphan event from previous calendar_id=%r", target, old_cal)
        except webhook.WebhookError as exc:
            log.warning("%s failed to clean up previous calendar_id=%r: %s", target, old_cal, exc)
    label = {"created": "已创建日程", "recreated": "原日程已被删除，已重新创建", "moved": "已移动原日程",
             "unchanged": "日历中已是该时间", "updated": "已更新日程内容"}.get(result, result)
    ui.info(f"{head}\n    ✓ {label}")
    log.info("%s synced -> %s (%s)", target, payload["start"], result)
    return result


def collect_auto(cfg, ui: UI, wanted: Optional[List[str]], snapshots=None) -> Dict[str, Any]:
    """Return (window, error) per target. (None, None) means confirmed no expiry."""
    targets = cfg["targets"]
    names = list(wanted) if wanted else [n for n, s in targets.items() if s.get("enabled", True)
                                        and s.get("source") in ("codex", "agy", "weekly", "claude", CODEX_EXPIRY)]
    for tool in list(names):
        short = tool + "-5h"
        if short not in names and targets.get(short, {}).get("enabled", False):
            names.append(short)
    if ("codex" in names and CODEX_EXPIRY not in names
            and targets.get(CODEX_EXPIRY, {}).get("enabled", False)):
        names.append(CODEX_EXPIRY)
    results: Dict[str, Any] = {}
    cache: Dict[str, Any] = snapshots if snapshots is not None else {}

    def source_data(src: str):
        if src not in cache:
            try:
                cache[src] = (probes.probe_codex(cfg, log) if src == "codex" else probes.probe_agy(cfg, log), None)
            except probes.ProbeError as exc:
                cache[src] = (None, str(exc))
        return cache[src]

    for n in names:
        spec = targets[n]
        src = spec.get("source")
        period = "five_hour" if n.endswith("-5h") else "weekly"
        if src == "claude":
            window = probes.probe_claude(period)
            if window:
                cache.setdefault("claude", ({}, None))[0][period] = window
                results[n] = (window, None)
                continue
            if period == "five_hour" or not spec.get("schedule"):
                results[n] = (None, "Claude Code 暂无有效额度数据")
                continue
            log.info("%s: no valid Claude Code weekly data, using fallback schedule", n)
        if src in ("weekly", "claude"):
            schedule = spec.get("schedule", "")
            try:
                reset = next_weekly(schedule)
            except TimeParseError as exc:
                results[n] = (None, str(exc))
            else:
                results[n] = (probes.Window(reset, label=schedule, detail={"via": "weekly " + schedule}), None)
            continue
        if src == CODEX_EXPIRY:
            windows, err = source_data("codex")
            data = (windows or {}).get("weekly")
            if err or not data or "next_expiry_utc" not in data.detail:
                results[n] = (None, err or "未获取重置到期明细，保留原日程")
            elif data.detail["next_expiry_utc"] is None:
                results[n] = (None, None)
            else:
                results[n] = (probes.Window(from_iso(data.detail["next_expiry_utc"]),
                                             label="Codex reset expiry", detail=data.detail), None)
            continue
        if src not in ("codex", "agy"):
            results[n] = (None, "manual-only target (use `qcal set`)")
            continue
        data, err = source_data(src)
        if err:
            results[n] = (None, err)
        elif src == "codex":
            results[n] = (data[period], None) if period in data else (None, f"Codex 暂无 {period} 数据")
        else:
            w = probes.pick_agy_bucket(data, spec.get("bucket", "3p-weekly"))
            results[n] = (w, None) if w else (None, f"bucket {spec.get('bucket')!r} not in agy usage "
                                                    f"(available: {', '.join(sorted(data))})")
    return results


def _info(w: probes.Window) -> Dict[str, Any]:
    return {"automatic": True, "via": w.detail.get("via", "probe"), "used_percent": w.used_percent,
            "banked_resets": w.detail.get("banked_resets")}


# --------------------------------------------------------------------------- commands

def cmd_sync(args, cfg, ui: UI) -> int:
    wanted = resolve_targets(cfg, args.targets) if args.targets else None
    state = load_state()
    failed = 0
    if not wanted:
        for name, spec in cfg["targets"].items():
            previous = state.get(name, {})
            managed = previous.get("managed", bool(previous.get("via")) and
                                   not previous["via"].startswith("manual"))
            if spec.get("remove_disabled") and managed:
                failed += delete_target(cfg, state, ui, name, args.dry_run)
    snapshots = getattr(args, "snapshots", {})
    woke = set(getattr(args, "woke", ()))
    started = datetime.now(timezone.utc)
    results = collect_auto(cfg, ui, wanted, snapshots)
    if not args.dry_run:
        from .wake import remember_sync
        try:
            remember_sync(snapshots, started)
        except (ConfigError, OSError) as exc:
            log.warning("cannot update reset deadlines: %s", exc)
            ui.error("无法保存唤醒时间，继续同步日历")
            failed += 1
    now = datetime.now(timezone.utc)
    for name, (w, err) in results.items():
        if cfg["targets"][name].get("remove_disabled") and not args.dry_run:
            ui.info(f"[{name}] 跳过：配置已关闭此日程")
            continue
        if err:
            ui.info(f"[{name}] 跳过：{err}")
            log.warning("%s probe skipped: %s", name, err)
            continue
        if name == CODEX_EXPIRY and w is None:
            if name in state or args.force:
                failed += delete_target(cfg, state, ui, name, args.dry_run)
            else:
                ui.info(f"[{name}] 无待到期的重置次数")
            continue
        if w.reset <= now:
            ui.info(f"[{name}] 跳过：探测到的刷新时间已过去 ({to_utc_iso(w.reset)})")
            log.warning("%s probe returned past reset %s", name, to_utc_iso(w.reset))
            continue
        reset = w.reset
        tool = name[:-3] if name.endswith("-5h") else name
        just_woke = tool in woke and name != CODEX_EXPIRY
        if (cfg.get("skip_when_unused", True) and w.used_percent is not None and w.used_percent <= 0
                and w.detail.get("via") != probes.CLAUDE_VIA and not args.force and not just_woke):
            previous = state.get(name, {})
            prev_reset = from_iso(previous["reset"]) if previous.get("reset") else None
            managed = previous.get("managed", bool(previous.get("via")) and
                                   not previous["via"].startswith("manual"))
            is_live = w.detail.get("via") not in ("codex session log", "agy usage (text)")
            early_tol = max(float(cfg.get("dedupe_tolerance_seconds", 120)), 120.0)
            if (managed and is_live and prev_reset and prev_reset > now
                    and w.reset > prev_reset + timedelta(seconds=early_tol)):
                ui.info(f"[{name}] 检测到提前重置，旧日程已失效")
                log.info("%s early reset detected (was %s, now unused); deleting stale event",
                         name, to_utc_iso(prev_reset))
                failed += delete_target(cfg, state, ui, name, args.dry_run)
                continue
            # A metadata/balance change while still on the same anchored deadline.
            count = w.detail.get("banked_resets")
            changed = previous.get("signature") != event_signature(cfg, name)
            balance_changed = name == "codex" and count is not None and count != previous.get("banked_resets")
            if (changed or balance_changed) and prev_reset and prev_reset > now:
                reset = prev_reset
            else:
                ui.info(f"[{name}] 跳过：当前额度尚未使用，刷新时间未锚定（--force 可强制）")
                log.info("%s unused quota, reset not anchored; skipped", name)
                continue
        if push(cfg, state, ui, name, reset, _info(w), args.dry_run, args.force) == "error":
            failed += 1
    return 1 if failed else 0


def cmd_wake(args, cfg, ui):
    from .wake import run_wake, refresh_after_wake

    combined = args.cmd == "run" and not getattr(args, "extra_tick", False)
    snapshots = {}
    woke = []
    try:
        with state_lock("wake"):
            woke, failed = run_wake(cfg, args.targets, ui, args.dry_run,
                                    snapshots=snapshots if combined else None)
            if woke:
                snapshots.update(refresh_after_wake(woke, cfg))
    except Exception as exc:
        # Keep the calendar job running even if the optional wake stage fails.
        if not combined:
            raise
        failed = 2 if isinstance(exc, ConfigError) else 1
        log.error("wake stage failed (%s), continuing sync", type(exc).__name__)
        detail = str(exc) if isinstance(exc, ConfigError) else type(exc).__name__
        ui.error(f"唤醒检查失败，继续同步日历：{detail}")
        snapshots.clear()

    if not combined and not woke:
        return failed
    sync_cfg = load_config()
    targets = []
    if not combined:
        related = set(woke) | {name + "-5h" for name in woke}
        if "codex" in woke:
            related.add(CODEX_EXPIRY)
        targets = [n for n, spec in sync_cfg["targets"].items()
                   if n in related and spec.get("enabled", True) and spec.get("source") != "manual"]
        if not targets:
            return failed
    with state_lock("sync"):
        options = argparse.Namespace(targets=targets, dry_run=args.dry_run, force=False,
                                     snapshots=snapshots, woke=woke)
        return max(failed, cmd_sync(options, sync_cfg, ui))


def cmd_set(args, cfg, ui: UI) -> int:
    names = resolve_targets(cfg, [args.target])
    when_text = " ".join(args.when)
    tz = local_tz(cfg.get("timezone") or None)
    try:
        reset = parse_when(when_text, tz=tz)
    except TimeParseError as exc:
        ui.error(str(exc))
        return 2
    if reset <= datetime.now(timezone.utc) and not args.force:
        ui.error(f"时间 {fmt_local(reset, tz)} 已经过去（--force 可强制写入）")
        return 2
    state = load_state()
    failed = 0
    for n in names:
        info = {"via": f"manual ({when_text})"}
        if push(cfg, state, ui, n, reset, info, args.dry_run, args.force) == "error":
            failed += 1
    return 1 if failed else 0


def cmd_probe(args, cfg, ui: UI) -> int:
    wanted = resolve_targets(cfg, args.targets) if args.targets else None
    results = collect_auto(cfg, ui, wanted)
    tz = local_tz(cfg.get("timezone") or None)
    out = {}
    for name, (w, err) in results.items():
        if err:
            out[name] = {"ok": False, "error": err}
            ui.info(f"[{name}] ✗ {err}")
        elif w is None:
            out[name] = {"ok": True, "next_expiry_utc": None}
            ui.info(f"[{name}] 无待到期的重置次数")
        else:
            out[name] = {"ok": True, "reset_utc": to_utc_iso(w.reset), "used_percent": w.used_percent,
                         "label": w.label, **{k: v for k, v in w.detail.items()}}
            used = "" if w.used_percent is None else f"  已用 {w.used_percent:.0f}%"
            if "banked_resets" in w.detail:
                used += f"  可用重置 {w.detail['banked_resets']} 次"
            ui.info(f"[{name}] {fmt_local(w.reset, tz)}  ({fmt_delta(w.reset)}){used}  via {w.detail.get('via')}")
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_status(args, cfg, ui: UI) -> int:
    state = load_state()
    tz = local_tz(cfg.get("timezone") or None)
    print(f"config : {cfg['_path']}{'' if config_path().exists() else '  (不存在，运行 qcal init)'}")
    if config_path().suffix.lower() != ".toml":
        for filename in ("sync.json", "wake.json"):
            path = config_path().with_name(filename)
            print(f"{path.stem:<7}: {path}" + ("" if path.exists() else " (默认)"))
    print(f"state  : {state_path()}")
    print(f"log    : {state_dir() / 'qcal.log'}")
    upcoming = scheduler.planned_wake(datetime.now(timezone.utc))
    if upcoming:
        ts, name, period = upcoming
        print(f"下次唤醒检查  {name} {period}  {datetime.fromtimestamp(ts, tz):%Y-%m-%d %H:%M:%S %Z}")
    print(f"webhook: {'已配置' if cfg.get('webhook_url') else '未配置'} / secret: {'已配置' if cfg.get('secret') else '未配置'}")
    print()
    for name, spec in cfg["targets"].items():
        st = state.get(name)
        flag = "" if spec.get("enabled", True) else " (disabled)"
        if st and st.get("reset"):
            r = from_iso(st["reset"])
            print(f"  {name:<12}{flag} {fmt_local(r, tz)}  ({fmt_delta(r)})  via {st.get('via')}  "
                  f"synced {fmt_local(from_iso(st['synced_at']), tz)}")
        else:
            print(f"  {name:<12}{flag} — 尚未同步  [{spec.get('source')}]")
    aliases = cfg.get("aliases") or {}
    if aliases:
        print("\n  aliases: " + ", ".join(f"{k}→{v}" for k, v in sorted(aliases.items())))
    return 0


def delete_target(cfg, state, ui: UI, n: str, dry_run: bool) -> int:
    spec = cfg["targets"][n]
    cal_id = state.get(n, {}).get("calendar_id", spec.get("calendar_id", cfg.get("calendar_id", "")))
    payload = {"action": "delete", "key": n, "calendar_id": cal_id}
    if dry_run:
        ui.info(f"[{n}] [dry-run] 将删除日历事件：{json.dumps(payload, ensure_ascii=False)}")
        return 0
    try:
        resp = webhook.call(cfg["webhook_url"], cfg["secret"], payload, float(cfg.get("http_timeout_seconds", 30)))
    except webhook.WebhookError as exc:
        ui.error(f"[{n}] 删除失败：{exc}")
        log.error("%s delete failed: %s", n, exc)
        return 1
    ui.info(f"[{n}] {'已删除' if resp.get('result') == 'deleted' else '日历中不存在'}")
    state.pop(n, None)
    save_state(state)
    log.info("%s deleted (%s)", n, resp.get("result"))
    return 0


def cmd_delete(args, cfg, ui: UI) -> int:
    names = resolve_targets(cfg, [args.target])
    state = load_state()
    return max((delete_target(cfg, state, ui, n, args.dry_run) for n in names), default=0)


def cmd_ping(args, cfg, ui: UI) -> int:
    try:
        resp = webhook.call(cfg["webhook_url"], cfg["secret"], {"action": "ping", "calendar_id": cfg.get("calendar_id", "")},
                            float(cfg.get("http_timeout_seconds", 30)))
    except webhook.WebhookError as exc:
        ui.error(f"✗ {exc}")
        return 1
    print(f"✓ webhook OK — 日历：{resp.get('calendar')}（{resp.get('timezone')}）")
    return 0


def cmd_doctor(args, cfg, ui: UI) -> int:
    from . import wake

    issues = 0
    cfg_file = config_path()
    if not cfg_file.exists():
        ui.error(f"✗ 配置文件不存在：{cfg_file}（运行 qcal init）")
        issues += 1
    else:
        if os.name == "posix":
            mode = cfg_file.stat().st_mode & 0o077
            if mode:
                ui.info(f"⚠ 配置文件权限过宽 ({oct(cfg_file.stat().st_mode & 0o777)})，建议 chmod 600 {cfg_file}")
        if not cfg.get("webhook_url") or not cfg.get("secret"):
            ui.error("✗ webhook_url 或 secret 未配置")
            issues += 1
        else:
            ui.info(f"✓ 配置：{cfg_file}")

    ping_ok = False
    if cfg.get("webhook_url") and cfg.get("secret"):
        try:
            resp = webhook.call(
                cfg["webhook_url"], cfg["secret"],
                {"action": "ping", "calendar_id": cfg.get("calendar_id", "")},
                float(cfg.get("http_timeout_seconds", 30)),
            )
        except webhook.WebhookError as exc:
            ui.error(f"✗ Webhook 连通性失败：{exc}")
            issues += 1
        else:
            ping_ok = True
            ui.info(f"✓ Webhook 正常 — 日历：{resp.get('calendar')}（{resp.get('timezone')}）")

    state = load_state()
    if ping_ok:
        missing = []
        verified_any = False
        now = datetime.now(timezone.utc)
        for name, st in state.items():
            spec = cfg["targets"].get(name)
            if not spec or not spec.get("enabled", True):
                continue
            cal_id = st.get("calendar_id", spec.get("calendar_id", cfg.get("calendar_id", "")))
            try:
                resp = webhook.call(
                    cfg["webhook_url"], cfg["secret"],
                    {"action": "get", "key": name, "calendar_id": cal_id},
                    float(cfg.get("http_timeout_seconds", 30)),
                )
            except webhook.WebhookError as exc:
                ui.error(f"✗ 远端日程检查失败 [{name}]：{exc}")
                issues += 1
                continue
            if resp.get("result") == "found":
                st["verified_at"] = to_utc_iso(now)
                verified_any = True
                ui.info(f"✓ 远端日程存在 [{name}]")
            else:
                ui.info(f"✗ 远端日程缺失 [{name}]")
                missing.append(name)
        if verified_any:
            save_state(state)
        if missing:
            if args.heal:
                auto_missing = [n for n in missing if cfg["targets"][n].get("source") != "manual"]
                manual_missing = [n for n in missing if cfg["targets"][n].get("source") == "manual"]
                with state_lock("sync"):
                    if auto_missing:
                        rc = cmd_sync(argparse.Namespace(targets=auto_missing, dry_run=False, force=True, snapshots={}),
                                      cfg, ui)
                        if rc != 0:
                            issues += 1
                    if manual_missing:
                        manual_state = load_state()
                        for name in manual_missing:
                            st = manual_state.get(name, {})
                            if st.get("reset") and from_iso(st["reset"]) > datetime.now(timezone.utc):
                                res = push(cfg, manual_state, ui, name, from_iso(st["reset"]),
                                           {"via": st.get("via", "manual")}, dry_run=False, force=True)
                                if res == "error":
                                    issues += 1
                            else:
                                ui.info(f"! 手动目标 [{name}] 上次记录时间已过期，跳过自动重建")
            else:
                issues += len(missing)
                ui.info("  提示：运行 `qcal doctor --heal` 可自动重建缺失的日程")

    try:
        rules = wake.policies()
        wake._load_history(state_dir() / "wake-state.json")
    except (ConfigError, OSError) as exc:
        ui.error(f"✗ 唤醒配置或状态异常：{exc}")
        issues += 1
    else:
        enabled_wake = [n for n, p in rules.items() if p.get("enabled")]
        ui.info(f"✓ 唤醒配置正常（已开启：{', '.join(enabled_wake) if enabled_wake else '无'}）")

    for tool in ("codex", "agy", "claude"):
        found = probes.find_bin(tool, cfg.get(tool + "_bin", ""))
        ui.info(f"  CLI {tool:<6}: {found or '未找到'}")

    if not args.no_probe:
        results = collect_auto(cfg, ui, None)
        for name, (w, err) in results.items():
            if err:
                ui.info(f"! 探测跳过 [{name}]：{err}")
            elif w is None:
                ui.info(f"✓ 探测正常 [{name}]（无待到期重置）")
            else:
                ui.info(f"✓ 探测正常 [{name}]：{w.detail.get('via')}")

    log_path = state_dir() / "qcal.log"
    if log_path.is_file():
        try:
            tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]
            errs = sum(1 for line in tail if " ERROR " in line)
            if errs:
                ui.info(f"⚠ 最近 50 条日志中有 {errs} 条 ERROR（查看 {log_path}）")
            else:
                ui.info("✓ 最近日志无 ERROR")
        except OSError:
            pass

    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        try:
            cp = subprocess.run(["systemctl", "--user", "is-active", "qcal.timer"],
                                capture_output=True, text=True, timeout=5)
            status = (cp.stdout or cp.stderr or "").strip() or "inactive"
            icon = "✓" if cp.returncode == 0 else "⚠"
            ui.info(f"{icon} systemd 定时器：{status}")
        except (subprocess.SubprocessError, OSError):
            pass

    return 1 if issues else 0


def cmd_init(args, cfg, ui: UI) -> int:
    path = config_path()
    if path.exists() and not args.overwrite:
        ui.error(f"{path} 已存在（--overwrite 覆盖）")
        return 2
    secret = args.secret or secrets.token_urlsafe(32)
    write_template(path, args.webhook_url or "", secret)
    print(f"已写入 {path}（权限 600）")
    print(f"\nQCAL_SECRET（填到 Apps Script 的脚本属性中）:\n  {secret}\n")
    if not args.webhook_url:
        print("下一步：部署 Apps Script 后，把 Web App URL 填入 webhook_url，然后运行 `qcal ping`。")
    return 0


# --------------------------------------------------------------------------- entry

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="qcal", description="把 AI 工具额度刷新时间同步到 Google Calendar")
    p.add_argument("--version", action="version", version=f"qcal {__version__}")
    p.add_argument("-v", "--verbose", action="store_true", help="输出调试日志到 stderr")
    p.add_argument("-q", "--quiet", action="store_true", help="只输出错误（适合定时任务）")
    sub = p.add_subparsers(dest="cmd", metavar="<command>")
    sub.add_parser("claude-statusline", help="从 Claude Code 状态栏标准输入缓存额度")

    s = sub.add_parser("wake", help="按配置中的 wake 规则检查并唤醒额度")
    s.add_argument("targets", nargs="*", help="限定已开启的工具")
    s.add_argument("-n", "--dry-run", action="store_true", help="只读检查，不调用模型、不写入状态或日历")
    s.set_defaults(func=cmd_wake)

    s = sub.add_parser("run", help="先检查唤醒，再完整同步日历")
    s.add_argument("-n", "--dry-run", action="store_true", help="仅演练")
    s.add_argument("--timer", action="store_true", help="由 systemd 定时器调用，额外触发时仅处理到期唤醒")
    s.set_defaults(func=cmd_wake, targets=[])

    s = sub.add_parser("sync", help="同步自动探测和每周固定时间的目标")
    s.add_argument("targets", nargs="*", help="只同步指定目标，例如 codex agy-gemini")
    s.add_argument("-n", "--dry-run", action="store_true", help="演练：只输出探测结果与待同步内容")
    s.add_argument("-f", "--force", action="store_true", help="即使时间未变化也强制推送")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("set", help="手动设置刷新时间，例如: qcal set agy +6d12h / qcal set codex 2026-12-21 15:00")
    s.add_argument("target")
    s.add_argument("when", nargs="+", help="绝对时间（本地时区）或相对倒计时 +6d12h")
    s.add_argument("-n", "--dry-run", action="store_true")
    s.add_argument("-f", "--force", action="store_true")
    s.set_defaults(func=cmd_set)

    s = sub.add_parser("probe", help="只探测并打印，不同步")
    s.add_argument("targets", nargs="*")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_probe)

    s = sub.add_parser("status", help="显示配置与上次同步状态")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("delete", help="删除某个目标的日历事件")
    s.add_argument("target")
    s.add_argument("-n", "--dry-run", action="store_true")
    s.set_defaults(func=cmd_delete)

    s = sub.add_parser("ping", help="测试 webhook 连通性与密钥")
    s.set_defaults(func=cmd_ping)

    s = sub.add_parser("doctor", help="检查配置、Webhook、远端日程和定时器状态")
    s.add_argument("--heal", action="store_true", help="自动重建在日历中缺失的已同步日程")
    s.add_argument("--no-probe", action="store_true", help="跳过探测各工具 CLI 额度")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("init", help="生成本地配置文件（含随机密钥）")
    s.add_argument("--webhook-url")
    s.add_argument("--secret", help="不提供则随机生成")
    s.add_argument("--overwrite", action="store_true")
    s.set_defaults(func=cmd_init)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "claude-statusline":
        try:
            probes.capture_claude_statusline(sys.stdin)
        except OSError:
            return 1
        return 0
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    setup_logging(args.verbose)
    ui = UI(quiet=args.quiet or getattr(args, "json", False))
    try:
        cfg = load_config(sync=args.cmd not in ("wake", "run"))
        started = datetime.now(timezone.utc)
        if getattr(args, "timer", False):
            args.extra_tick = scheduler.extra_tick(scheduler.timer_path(), started)
        if args.cmd in ("sync", "delete", "set"):
            with state_lock("sync"):
                result = args.func(args, cfg, ui)
        else:
            result = args.func(args, cfg, ui)
        if args.cmd in ("sync", "run", "wake") and not args.dry_run:
            try:
                scheduler.replan(started)
            except (subprocess.SubprocessError, OSError) as exc:
                ui.error(f"额外唤醒调度失败，半小时同步仍保留：{exc}")
                return max(result, 1)
        return result
    except OSError as exc:
        ui.error(f"本地操作失败：{exc}")
        return 1
    except ConfigError as exc:
        ui.error(f"配置错误：{exc}")
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
