#!/usr/bin/env python3
"""token-budget: pace weekly Claude Code usage and switch to cheaper models.

Subcommands
  statusline        read the statusLine JSON on stdin, update state, print a line
  hook-prompt       UserPromptSubmit hook: inject budget guidance + one-time alerts
  hook-session      SessionStart hook: same, at session start
  status            print a detailed report (Thai)
  override <dur>    force the green tier for a while, e.g. 2h, 90m, off
  install           register statusLine + hooks in ~/.claude/settings.json
  uninstall         remove them again

Data source: `rate_limits.seven_day` in the statusLine input (claude.ai Pro/Max/
Ultra only, present after the first API response of a session). Hooks never see
it, so the statusline writes state.json and the hooks read it.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = SKILL_DIR / "config.json"
STATE_PATH = Path(os.environ.get("TOKEN_BUDGET_STATE", SKILL_DIR / "state.json"))
SETTINGS_PATH = Path(
    os.environ.get("TOKEN_BUDGET_SETTINGS", Path.home() / ".claude" / "settings.json")
)
SCRIPT_CMD = f'python3 "{Path(__file__).resolve()}"'

TIERS = ["green", "yellow", "orange", "red"]
ICON = {"green": "🟢", "yellow": "🟡", "orange": "🟠", "red": "🔴"}
TIER_TH = {"green": "ปกติ", "yellow": "ประหยัด", "orange": "เข้มงวด", "red": "วิกฤต"}
RANK = {"haiku": 0, "sonnet": 1, "opus": 2}
STALE_SECONDS = 6 * 3600

GUIDANCE = {
    "green": "Normal budget. Use the configured models as usual.",
    "yellow": (
        "Weekly usage has reached the economy tier. Prefer concise answers. "
        "When spawning subagents pass model 'haiku' unless the task needs deep "
        "reasoning. Read only the parts of files you need; avoid long command output."
    ),
    "orange": (
        "Strict budget tier. Use model 'haiku' for every subagent and do not run "
        "subagents in parallel. Use Opus only if the user explicitly asks. Keep "
        "answers short, read files by range, and suggest /compact when context is long."
    ),
    "red": (
        "Critical budget tier: the weekly quota (or the Thursday reserve) is nearly "
        "spent. Do only what the user asked, as briefly as possible. Use 'haiku' for "
        "any subagent, avoid exploratory searches, and confirm before large tasks."
    ),
}


# ---------------------------------------------------------------- helpers
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def load_config() -> dict:
    return load_json(CONFIG_PATH, {})


def tzinfo(cfg: dict):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(cfg.get("timezone", "Asia/Bangkok"))
    except Exception:  # no tzdata (e.g. Windows): fall back to a fixed offset
        return dt.timezone(dt.timedelta(hours=cfg.get("utc_offset_hours", 7)))


def next_reset(now: dt.datetime, cfg: dict) -> dt.datetime:
    """Next configured reset (used only when rate_limits has no resets_at)."""
    hh, mm = (int(x) for x in cfg.get("reset_time", "15:59").split(":"))
    wd = cfg.get("reset_weekday", 3)
    cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    cand += dt.timedelta(days=(wd - now.weekday()) % 7)
    if cand <= now:
        cand += dt.timedelta(days=7)
    return cand


def model_family(model_id: str | None) -> str | None:
    m = (model_id or "").lower()
    for fam in ("opus", "sonnet", "haiku"):
        if fam in m:
            return fam
    return None


# ---------------------------------------------------------------- policy
def compute(now_ts: float, used: float, resets_at: float | None,
            day_start_pct: float, cfg: dict) -> dict:
    """Pure policy: decide the tier and the pacing numbers."""
    tz = tzinfo(cfg)
    now = dt.datetime.fromtimestamp(now_ts, tz)
    reset = dt.datetime.fromtimestamp(resets_at, tz) if resets_at else next_reset(now, cfg)
    week_start = reset - dt.timedelta(days=7)
    final_day = reset.replace(hour=0, minute=0, second=0, microsecond=0)
    reserve = float(cfg.get("thursday_reserve_pct", 15))
    th = cfg.get("thresholds_pct", {"yellow": 50, "orange": 75, "red": 90})
    remaining = max(0.0, 100.0 - used)
    used_today = max(0.0, used - day_start_pct)
    reasons: list[str] = []

    in_final_day = now >= final_day
    if not in_final_day:
        days_left = max(1, (final_day.date() - now.date()).days)
        daily_quota = max(0.0, (100.0 - reserve - day_start_pct) / days_left)
        span = (final_day - week_start).total_seconds()
        frac = min(1.0, max(0.0, (now - week_start).total_seconds() / span))
        expected = (100.0 - reserve) * frac
    else:
        days_left = 0
        daily_quota = max(0.0, 100.0 - day_start_pct)
        span = (reset - final_day).total_seconds()
        frac = min(1.0, max(0.0, (now - final_day).total_seconds() / span))
        expected = (100.0 - reserve) + reserve * frac

    tier = 0
    if used >= th["red"]:
        tier = 3
    elif used >= th["orange"]:
        tier = 2
    elif used >= th["yellow"]:
        tier = 1
    if tier:
        reasons.append(f"ใช้รายสัปดาห์ถึง {used:.0f}%")

    margin = float(cfg.get("ahead_of_pace_margin_pct", 10))
    ahead = used - expected
    if ahead > 2 * margin and tier < 2:
        tier = 2
        reasons.append(f"ใช้เร็วกว่าแผน {ahead:.0f} จุด")
    elif ahead > margin and tier < 1:
        tier = 1
        reasons.append(f"ใช้เร็วกว่าแผน {ahead:.0f} จุด")

    if not in_final_day and used_today > daily_quota and tier < 2:
        tier = 2
        reasons.append("เกินโควต้าวันนี้")

    reserve_breached = not in_final_day and remaining < reserve
    if reserve_breached:
        tier = 3
        reasons.append("กินโควต้าสำรองวันพฤหัส")

    return {
        "tier": TIERS[tier],
        "reasons": reasons,
        "used": used,
        "remaining": remaining,
        "used_today": used_today,
        "daily_quota": daily_quota,
        "expected": expected,
        "in_final_day": in_final_day,
        "days_left": days_left,
        "reserve": reserve,
        "reset_local": reset.strftime("%a %d %b %H:%M"),
        "hours_to_reset": max(0.0, (reset - now).total_seconds() / 3600),
        "local_date": now.date().isoformat(),
    }


def pending_alerts(res: dict, state: dict, cfg: dict) -> list[tuple[str, str]]:
    """Alerts not yet shown this week: (key, Thai message)."""
    th = cfg.get("thresholds_pct", {"yellow": 50, "orange": 75, "red": 90})
    out: list[tuple[str, str]] = []
    used = res["used"]
    models = cfg.get("models", {})
    for name in ("yellow", "orange", "red"):
        if used >= th[name]:
            m = models.get(name, {})
            out.append((f"pct{th[name]}",
                        f"ใช้ token รายสัปดาห์ถึง {used:.0f}% แล้ว → ระดับ{TIER_TH[name]}: "
                        f"model หลัก {m.get('main')} / subagent {m.get('subagent')}"))
    if res["daily_quota"] > 0 and not res["in_final_day"]:
        ratio = res["used_today"] / res["daily_quota"]
        if ratio >= 1:
            out.append((f"daily-over-{res['local_date']}",
                        f"ใช้เกินโควต้าวันนี้แล้ว ({res['used_today']:.1f}/{res['daily_quota']:.1f}%)"))
        elif ratio >= cfg.get("daily_quota_warn_ratio", 0.8):
            out.append((f"daily-warn-{res['local_date']}",
                        f"ใช้โควต้าวันนี้ไป {ratio*100:.0f}% แล้ว ({res['used_today']:.1f}/{res['daily_quota']:.1f}%)"))
    if "กินโควต้าสำรองวันพฤหัส" in res["reasons"]:
        out.append(("reserve", f"เหลือน้อยกว่าโควต้าสำรองวันพฤหัส ({res['remaining']:.0f}% < "
                               f"{res['reserve']:.0f}%) → บังคับใช้ haiku จนถึงวันพฤหัส"))
    if res["in_final_day"]:
        out.append(("final-day", f"วันพฤหัสแล้ว: ปลดโควต้าสำรอง เหลือใช้ได้ {res['remaining']:.0f}% "
                                 f"อีก {res['hours_to_reset']:.1f} ชม. ก่อน reset"))
    return [a for a in out if a[0] not in state.get("alerted", [])]


# ---------------------------------------------------------------- state
def effective_tier(res: dict, state: dict) -> str:
    if state.get("override_until", 0) > time.time():
        return "green"
    return res["tier"]


def refresh(payload: dict, cfg: dict, now_ts: float | None = None) -> tuple[dict, dict]:
    """Update state.json from a statusLine payload; return (state, result)."""
    now_ts = now_ts or time.time()
    state = load_json(STATE_PATH, {})
    sev = ((payload.get("rate_limits") or {}).get("seven_day")) or {}
    used = sev.get("used_percentage")
    resets_at = sev.get("resets_at")

    if used is None:  # no data in this payload: keep the last known numbers
        used, resets_at = state.get("used"), state.get("resets_at")
        if used is None:
            return state, {}
        if resets_at and resets_at <= now_ts:  # week already reset
            used, resets_at = 0.0, None
    used = float(used)

    # New week: forget the alerts and the day baseline.
    if (resets_at and state.get("resets_at") and abs(resets_at - state["resets_at"]) > 3600) \
            or used + 5 < state.get("used", 0):
        state["alerted"] = []
        state.pop("day", None)

    probe = compute(now_ts, used, resets_at, used, cfg)
    if state.get("day") != probe["local_date"]:
        state["day"] = probe["local_date"]
        state["day_start_pct"] = used
    res = compute(now_ts, used, resets_at, state.get("day_start_pct", used), cfg)

    state.update(used=used, resets_at=resets_at, updated_at=now_ts, tier=res["tier"])
    fh = ((payload.get("rate_limits") or {}).get("five_hour")) or {}
    if fh.get("used_percentage") is not None:
        state["five_hour"] = fh["used_percentage"]
    sid = payload.get("session_id")
    fam = model_family((payload.get("model") or {}).get("id"))
    if sid and fam:
        sessions = state.setdefault("session_models", {})
        sessions[sid] = fam
        if len(sessions) > 20:
            for k in list(sessions)[:-20]:
                sessions.pop(k)

    if cfg.get("auto_apply_settings", True):
        apply_settings(effective_tier(res, state), state, cfg)
    write_json_atomic(STATE_PATH, state)
    return state, res


def current(cfg: dict) -> tuple[dict, dict]:
    """State and policy result from the last statusline refresh (for hooks)."""
    state = load_json(STATE_PATH, {})
    if state.get("used") is None or time.time() - state.get("updated_at", 0) > STALE_SECONDS:
        return state, {}
    used, resets_at = state["used"], state.get("resets_at")
    if resets_at and resets_at <= time.time():
        return state, {}
    day_start = state.get("day_start_pct", used)
    res = compute(time.time(), used, resets_at, day_start, cfg)
    if res["local_date"] != state.get("day"):
        res = compute(time.time(), used, resets_at, used, cfg)
    return state, res


# ---------------------------------------------------------------- settings
def apply_settings(tier: str, state: dict, cfg: dict) -> None:
    """Point the *next* session's default model at the tier's models."""
    if state.get("applied_tier") == tier:
        return
    m = cfg.get("models", {}).get(tier)
    if not m or not SETTINGS_PATH.exists():
        return
    settings = load_json(SETTINGS_PATH, None)
    if not isinstance(settings, dict):
        return  # unreadable settings: never overwrite
    settings["model"] = m["main"]
    settings.setdefault("env", {})["CLAUDE_CODE_SUBAGENT_MODEL"] = m["subagent"]
    write_json_atomic(SETTINGS_PATH, settings)
    prev = state.get("applied_tier")
    state["applied_tier"] = tier
    if prev is not None and cfg.get("desktop_notify", True):
        notify(f"token-budget: {ICON[tier]} {TIER_TH[tier]} → {m['main']} / {m['subagent']}")


def notify(msg: str) -> None:
    try:
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e", f'display notification {json.dumps(msg)} with title "Claude Code"'],
                           timeout=3, capture_output=True)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", "Claude Code", msg], timeout=3, capture_output=True)
    except Exception:
        pass


# ---------------------------------------------------------------- commands
def cmd_statusline() -> None:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw or "{}")
    except ValueError:
        payload = {}
    cfg = load_config()
    try:
        state, res = refresh(payload, cfg)
    except Exception as e:  # the status line must never break
        state, res = {}, {}
        print(f"token-budget error: {e}", file=sys.stderr)
    parts = []
    if res:
        tier = effective_tier(res, state)
        m = cfg.get("models", {}).get(tier, {})
        cur = model_family((payload.get("model") or {}).get("id")) or "?"
        seg = f"{ICON[tier]} wk {res['used']:.0f}%"
        if res["in_final_day"]:
            seg += f" | พฤ เหลือ {res['remaining']:.0f}% ({res['hours_to_reset']:.0f}ชม.)"
        else:
            seg += f" | วันนี้ {res['used_today']:.1f}/{res['daily_quota']:.1f}%"
        if RANK.get(cur, 0) > RANK.get(m.get("main"), 9):
            seg += f" | {cur}→/model {m.get('main')}"
        if state.get("override_until", 0) > time.time():
            seg += " | override"
        parts.append(seg)
    else:
        parts.append("⚪ wk ?%")
    chain = cfg.get("chain_statusline")
    if chain:
        try:
            out = subprocess.run(chain, shell=True, input=raw, capture_output=True,
                                 text=True, timeout=5).stdout.strip()
            if out:
                parts.append(out)
        except Exception:
            pass
    print("  ".join(parts))


def build_context(hook_input: dict, cfg: dict) -> str:
    state, res = current(cfg)
    if not res:
        return ""
    tier = effective_tier(res, state)
    m = cfg.get("models", {}).get(tier, {})
    lines = [
        f"[token-budget] tier={tier} weekly_used={res['used']:.0f}% "
        f"today={res['used_today']:.1f}/{res['daily_quota']:.1f}% reset={res['reset_local']}",
        GUIDANCE[tier],
    ]
    sid = hook_input.get("session_id")
    cur = model_family((hook_input.get("model") or {}).get("id") if isinstance(hook_input.get("model"), dict)
                       else hook_input.get("model")) or state.get("session_models", {}).get(sid)
    nag_key = f"{sid}:{tier}"
    if cur and RANK.get(cur, 0) > RANK.get(m.get("main"), 9) and nag_key not in state.get("nagged", []):
        state["nagged"] = (state.get("nagged", []) + [nag_key])[-40:]
        write_json_atomic(STATE_PATH, state)
        lines.append(f"This session runs {cur}, above the tier's {m.get('main')}. In your reply, "
                     f"briefly suggest the user type `/model {m.get('main')}` (a hook cannot switch it).")
    alerts = pending_alerts(res, state, cfg)
    if alerts:
        lines.append("Tell the user these budget alerts (in Thai, as written) at the start of your reply:")
        lines += [f"- ⚠️ {msg}" for _, msg in alerts]
        state.setdefault("alerted", []).extend(k for k, _ in alerts)
        write_json_atomic(STATE_PATH, state)
    if tier == "green" and not alerts and len(lines) == 2:
        return ""  # nothing worth spending context on
    return "\n".join(lines)


def cmd_hook(event: str) -> None:
    try:
        hook_input = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        hook_input = {}
    try:
        ctx = build_context(hook_input, load_config())
    except Exception:
        ctx = ""
    if ctx:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": ctx}},
                         ensure_ascii=False))


def cmd_status() -> None:
    cfg = load_config()
    state, res = current(cfg)
    if not res:
        print("ยังไม่มีข้อมูลการใช้รายสัปดาห์ (statusline ต้องได้รับ rate_limits ก่อน: "
              "ใช้ได้กับแผน Pro/Max/Ultra และจะมีหลังได้คำตอบแรกของ session)")
        return
    tier = effective_tier(res, state)
    m = cfg.get("models", {}).get(tier, {})
    print(f"ระดับ: {ICON[tier]} {TIER_TH[tier]} ({tier})" + (" [override]" if tier != res["tier"] else ""))
    print(f"ใช้รายสัปดาห์: {res['used']:.1f}%  (ตามแผนควรอยู่ที่ {res['expected']:.1f}%)  เหลือ {res['remaining']:.1f}%")
    if res["in_final_day"]:
        print(f"วันพฤหัส: ใช้ได้ทั้งหมดที่เหลือ อีก {res['hours_to_reset']:.1f} ชม. ก่อน reset")
    else:
        print(f"วันนี้: ใช้ไป {res['used_today']:.1f}% จากโควต้า {res['daily_quota']:.1f}%  "
              f"(เหลืออีก {res['days_left']} วันก่อนวันพฤหัส, สำรองไว้ {res['reserve']:.0f}%)")
    if state.get("five_hour") is not None:
        print(f"หน้าต่าง 5 ชม.: {state['five_hour']:.0f}%")
    print(f"reset: {res['reset_local']}")
    print(f"model ที่ตั้งไว้: หลัก {m.get('main')} / subagent {m.get('subagent')}")
    if res["reasons"]:
        print("เหตุผล: " + ", ".join(res["reasons"]))


def cmd_override(arg: str) -> None:
    state = load_json(STATE_PATH, {})
    if arg in ("off", "0", ""):
        state["override_until"] = 0
        msg = "ยกเลิก override แล้ว"
    else:
        unit = arg[-1]
        n = float(arg[:-1]) if unit in "hm" else float(arg)
        secs = n * 60 if unit == "m" else n * 3600
        state["override_until"] = time.time() + secs
        msg = f"override เป็นระดับปกติ (opus) {arg} — การแจ้งเตือนยังทำงาน"
    state.pop("applied_tier", None)  # re-apply settings on next refresh
    write_json_atomic(STATE_PATH, state)
    print(msg)


def _is_ours(cmd: str | None) -> bool:
    return bool(cmd) and "token-budget" in cmd and "budget.py" in cmd


def cmd_install() -> None:
    cfg = load_config()
    settings = load_json(SETTINGS_PATH, {}) if SETTINGS_PATH.exists() else {}
    if not isinstance(settings, dict):
        sys.exit(f"อ่าน {SETTINGS_PATH} ไม่ได้ — ไม่แก้ไขอะไร")
    if SETTINGS_PATH.exists():
        backup = SETTINGS_PATH.with_name(f"settings.json.bak-token-budget-{int(time.time())}")
        shutil.copy2(SETTINGS_PATH, backup)
        print(f"สำรอง settings เดิมไว้ที่ {backup}")
    old = (settings.get("statusLine") or {}).get("command")
    if old and not _is_ours(old):
        cfg["chain_statusline"] = old
        write_json_atomic(CONFIG_PATH, cfg)
        print("พบ statusLine เดิม: จะต่อท้ายผลลัพธ์ของมันไว้หลังสถานะ token-budget")
    settings["statusLine"] = {"type": "command", "command": f"{SCRIPT_CMD} statusline", "padding": 0}
    hooks = settings.setdefault("hooks", {})
    for event, sub in (("SessionStart", "hook-session"), ("UserPromptSubmit", "hook-prompt")):
        groups = [g for g in hooks.get(event, [])
                  if not any(_is_ours(h.get("command")) for h in g.get("hooks", []))]
        groups.append({"hooks": [{"type": "command", "command": f"{SCRIPT_CMD} {sub}"}]})
        hooks[event] = groups
    state = load_json(STATE_PATH, {})
    state.setdefault("original_model", settings.get("model"))
    write_json_atomic(STATE_PATH, state)
    write_json_atomic(SETTINGS_PATH, settings)
    print(f"ติดตั้งแล้วใน {SETTINGS_PATH} — เปิด Claude Code ใหม่เพื่อเริ่มใช้")


def cmd_uninstall() -> None:
    cfg = load_config()
    settings = load_json(SETTINGS_PATH, None)
    if not isinstance(settings, dict):
        sys.exit(f"อ่าน {SETTINGS_PATH} ไม่ได้")
    if _is_ours((settings.get("statusLine") or {}).get("command")):
        if cfg.get("chain_statusline"):
            settings["statusLine"] = {"type": "command", "command": cfg["chain_statusline"]}
        else:
            settings.pop("statusLine", None)
    for event in ("SessionStart", "UserPromptSubmit"):
        groups = [g for g in settings.get("hooks", {}).get(event, [])
                  if not any(_is_ours(h.get("command")) for h in g.get("hooks", []))]
        if groups:
            settings["hooks"][event] = groups
        else:
            settings.get("hooks", {}).pop(event, None)
    state = load_json(STATE_PATH, {})
    if state.get("original_model"):
        settings["model"] = state["original_model"]
    else:
        settings.pop("model", None)
    settings.get("env", {}).pop("CLAUDE_CODE_SUBAGENT_MODEL", None)
    write_json_atomic(SETTINGS_PATH, settings)
    print("ถอนการติดตั้งแล้ว (คืนค่า model และ statusLine เดิม)")


def main(argv: list[str]) -> None:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "statusline":
        cmd_statusline()
    elif cmd == "hook-prompt":
        cmd_hook("UserPromptSubmit")
    elif cmd == "hook-session":
        cmd_hook("SessionStart")
    elif cmd == "status":
        cmd_status()
    elif cmd == "override":
        cmd_override(argv[2] if len(argv) > 2 else "2h")
    elif cmd == "install":
        cmd_install()
    elif cmd == "uninstall":
        cmd_uninstall()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
