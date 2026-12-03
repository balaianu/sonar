"""Sonar core logic — service-state awareness for agents.

It senses, it never acts. Never raises: worst case is silence.
See spec: ~/Documents/projects/personal/sonar/spec.md
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import tomllib
from pathlib import Path

STATE_DIR = Path(os.environ.get("SONAR_STATE_DIR", Path.home() / ".local/state/sonar"))
CONFIG_DIR = Path(os.environ.get("SONAR_CONFIG_DIR", Path.home() / ".config/sonar"))
BASELINE_FILE = CONFIG_DIR / "baseline.toml"
MACHINE_STATE = STATE_DIR / "machine-state.json"

CACHE_TTL = int(os.environ.get("SONAR_CACHE_TTL", "300"))
BOOT_GRACE = int(os.environ.get("SONAR_BOOT_GRACE", "600"))
TOLD_TTL_DAYS = int(os.environ.get("SONAR_TOLD_TTL_DAYS", "14"))
DEFAULT_TIMER_GRACE = int(os.environ.get("SONAR_TIMER_GRACE", "3600"))
RESEND_INTERVAL = int(os.environ.get("SONAR_RESEND_INTERVAL", str(4 * 3600)))

CFG_DEFAULTS = """# Sonar baseline — curated expectation of this machine's service layer.
# Reanchor after intentional changes: `sonar baseline snapshot --write`

[settings]
# minutes of uptime before anything is reportable (boot noise)
# boot_grace = 600
# default seconds of slack beyond a timer's interval before a miss counts
# timer_grace = 3600

# [units]
# "backup-agent.service" = {}

# [timers]
# "weekly-sync.timer" = { grace = 7200 }

# ignore unit names matching any substring in this list
ignore = []
"""


def _read_uptime() -> float:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except Exception:
        return 0.0


def _run_systemctl(args: list[str]) -> list | str | None:
    try:
        out = subprocess.run(
            ["systemctl", "--user", "--no-pager", *args],
            capture_output=True, text=True, timeout=15,
        )
        if args[0] == "list-units":
            return json.loads(out.stdout) if out.stdout.strip() else []
        return out.stdout
    except Exception:
        return None


def _parse_timers(text: str) -> dict[str, dict]:
    """Parse list-timers plain output. Lines: NEXT date time  left  LAST date time  passed  UNIT  ACTIVATES"""
    timers = {}
    for line in text.splitlines():
        parts = line.split()
        # find unit names ending in .timer; the unit column is second-to-last
        timer_units = [p for p in parts if p.endswith(".timer")]
        if not timer_units:
            continue
        unit = timer_units[0]
        try:
            idx = parts.index(unit)
        except ValueError:
            continue
        # columns before idx: NEXT(3 tokens: dow date time) left(2) LAST(3) passed(2) — layout varies;
        # use dateutil-free approach: reconstruct from both ends
        try:
            # LAST timestamp is tokens idx-5, idx-4, idx-3 (e.g. "Thu" "2026-12-03" "04:00:36") — no wait,
            # actual layout: NEXT dow date time | left | LAST dow date time | passed | unit activates
            # We parse: first 4 tokens after split are NEXT dow? Actually simpler: regex-like scan
            pass
        except Exception:
            pass
        timers[unit] = {"raw": line, "parts": parts, "idx": idx}
    return timers


def _parse_timer_line(parts: list[str], idx: int) -> dict | None:
    """Extract next/last unix timestamps from a list-timers line's tokens.

    Layout (no-legend): NEXT_DOW NEXT_DATE NEXT_TIME LEFT LAST_DOW LAST_DATE LAST_TIME PASSED UNIT ACTIVATES
    Dates are locale-ish but systemd uses ISO-ish 'YYYY-MM-DD HH:MM:SS' in modern versions."""
    try:
        # find tokens matching YYYY-MM-DD
        date_idx = [i for i, p in enumerate(parts) if len(p) == 10 and p[4] == "-" and p[7] == "-" and p[:4].isdigit()]
        if len(date_idx) < 1:
            return None
        out = {}
        import datetime as _dt
        if len(date_idx) >= 1:
            i = date_idx[0]
            nxt = _dt.datetime.strptime(f"{parts[i]} {parts[i+1]}", "%Y-%m-%d %H:%M:%S")
            out["next"] = nxt.timestamp()
        if len(date_idx) >= 2:
            j = date_idx[1]
            last = _dt.datetime.strptime(f"{parts[j]} {parts[j+1]}", "%Y-%m-%d %H:%M:%S")
            out["last"] = last.timestamp()
        else:
            out["last"] = None  # never fired
        return out
    except Exception:
        return None


def read_systemd_live() -> dict | None:
    """Fresh read of the service layer. None on failure."""
    units = _run_systemctl(["list-units", "--type=service", "--output=json", "--all"])
    if units is None:
        return None
    timers_text = _run_systemctl(["list-timers", "--all", "--no-legend"])
    timers = {}
    if isinstance(timers_text, str):
        for line in timers_text.splitlines():
            parts = line.split()
            timer_units = [p for p in parts if p.endswith(".timer")]
            if not timer_units:
                continue
            unit = timer_units[0]
            try:
                idx = parts.index(unit)
            except ValueError:
                continue
            parsed = _parse_timer_line(parts, idx)
            if parsed:
                timers[unit] = parsed
    return {
        "ts": time.time(),
        "units": {u["unit"]: {"active": u.get("active"), "sub": u.get("sub"), "load": u.get("load")}
                  for u in units if isinstance(u, dict) and "unit" in u},
        "timers": timers,
    }


def load_machine_state() -> dict:
    try:
        return json.loads(MACHINE_STATE.read_text())
    except Exception:
        return {}


def save_machine_state(state: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = MACHINE_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1))
        tmp.replace(MACHINE_STATE)
    except Exception:
        pass


def gc_told() -> None:
    """Reap told files older than TOLD_TTL_DAYS. Amortized, cheap, never fatal."""
    told_dir = STATE_DIR / "told"
    if not told_dir.is_dir():
        return
    cutoff = time.time() - TOLD_TTL_DAYS * 86400
    try:
        for f in told_dir.iterdir():
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except Exception:
                pass
    except Exception:
        pass


def current_state() -> dict | None:
    """TTL-cached systemd state. Refreshes cache when stale; runs GC amortized."""
    state = load_machine_state()
    cache = state.get("cache")
    now = time.time()
    if cache and now - cache.get("ts", 0) < CACHE_TTL:
        return cache
    live = read_systemd_live()
    if live is None:
        return cache  # stale beats nothing
    state["cache"] = live
    save_machine_state(state)
    gc_told()
    return live


def load_baseline() -> dict:
    if not BASELINE_FILE.exists():
        return {"units": {}, "timers": {}, "ignore": []}
    try:
        data = tomllib.loads(BASELINE_FILE.read_text())
        return {
            "units": data.get("units", {}),
            "timers": data.get("timers", {}),
            "ignore": data.get("settings", {}).get("ignore", []),
        }
    except Exception:
        return {"units": {}, "timers": {}, "ignore": []}


def compute_events(state: dict, baseline: dict) -> list[dict]:
    """Diff current cache against baseline. Returns candidate events (pre-hold)."""
    events = []
    now = time.time()
    uptime = _read_uptime()
    if uptime < BOOT_GRACE:
        return []
    units = state.get("units", {})
    timers = state.get("timers", {})
    ignore = baseline.get("ignore", [])

    def ignored(name: str) -> bool:
        return any(pat in name for pat in ignore)

    for unit in baseline.get("units", {}):
        if ignored(unit):
            continue
        cur = units.get(unit)
        if cur is None or cur.get("load") not in ("loaded",):
            events.append({"kind": "unit_missing", "unit": unit})
        elif cur.get("active") == "failed" or cur.get("sub") == "failed":
            events.append({"kind": "unit_failed", "unit": unit})
        elif cur.get("active") not in ("active", "activating", "reloading"):
            # present but not running — a baseline unit is expected-running.
            # (oneshot services are inactive by nature; they belong in [timers])
            events.append({"kind": "unit_inactive", "unit": unit, "state": cur.get("active")})

    # also surface ANY failed unit in baseline-adjacent reality (failed units not in baseline
    # are noise — experiments fail; only baseline matters per spec)
    for timer, cfg in baseline.get("timers", {}).items():
        if ignored(timer):
            continue
        t = timers.get(timer)
        if t is None:
            events.append({"kind": "timer_missing", "unit": timer})
            continue
        last = t.get("last")
        nxt = t.get("next")
        if last is None:
            continue  # never fired — nothing to miss yet
        interval = (nxt - last) if nxt and nxt > last else None
        grace = cfg.get("grace", DEFAULT_TIMER_GRACE) if isinstance(cfg, dict) else DEFAULT_TIMER_GRACE
        if interval:
            deadline = last + interval + grace
        else:
            deadline = last + grace
        # uptime must cover the whole window (machine was up to fire it)
        if now > deadline and uptime > (now - last):
            events.append({"kind": "timer_missed", "unit": timer, "last": last})

    return events


def _told_file(session_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id)[:64] or "unknown"
    return STATE_DIR / "told" / f"{safe}.json"


def _load_told(session_id: str) -> dict:
    try:
        return json.loads(_told_file(session_id).read_text())
    except Exception:
        return {}


def _save_told(session_id: str, told: dict) -> None:
    try:
        d = STATE_DIR / "told"
        d.mkdir(parents=True, exist_ok=True)
        f = _told_file(session_id)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(told))
        tmp.replace(f)
    except Exception:
        pass


def filter_for_session(events: list[dict], session_id: str) -> list[dict]:
    """Per-session told-state with hold: a condition is announced once, when confirmed
    (seen in the persistent machine diff), and recovery is announced when it clears.

    Hold model: events must persist across two cache generations before first
    announcement — tracked in machine-state 'confirmed' map shared across sessions,
    while told/ tracks what THIS session has heard."""
    state = load_machine_state()
    confirmed = state.get("confirmed", {})
    now = time.time()
    changed = False

    # update confirmations: event kinds+units currently observed
    current_keys = {f"{e['kind']}:{e['unit']}" for e in events}
    for key in sorted(current_keys):
        if key not in confirmed:
            confirmed[key] = {"first": now}
            changed = True
    # drop confirmations that cleared → these are recovery events
    recoveries = []
    for key in list(confirmed):
        if key not in current_keys:
            kind, unit = key.split(":", 1)
            # only announce recovery if it was ever announced (confirm-age passed)
            recoveries.append({"kind": "recovered", "unit": unit, "was": kind})
            del confirmed[key]
            changed = True

    if changed:
        state["confirmed"] = confirmed
        save_machine_state(state)

    # events eligible for telling: confirmed older than one cache TTL (persisted)
    eligible = []
    for e in events:
        key = f"{e['kind']}:{e['unit']}"
        c = confirmed.get(key)
        if c and now - c["first"] >= min(CACHE_TTL, 300):
            eligible.append(e)

    told = _load_told(session_id)
    told_changed = False
    out = []
    for e in eligible:
        key = f"{e['kind']}:{e['unit']}"
        last_told = told.get("announced", {}).get(key)
        if last_told is None or now - last_told > RESEND_INTERVAL:
            out.append(e)
            told.setdefault("announced", {})[key] = now
            told_changed = True
    for r in recoveries:
        key = f"{r['was']}:{r['unit']}"
        if key in told.get("announced", {}):
            out.append(r)
            del told["announced"][key]
            told_changed = True
    if told_changed:
        _save_told(session_id, told)
    return out


def _fmt_age(ts: float) -> str:
    mins = int((time.time() - ts) / 60)
    if mins < 60:
        return f"{mins}m"
    if mins < 1440:
        return f"{mins // 60}h{mins % 60:02d}m"
    return f"{mins // 1440}d"


def render_line(events: list[dict]) -> str:
    parts = []
    for e in events:
        unit = e["unit"]
        if e["kind"] == "unit_failed":
            parts.append(f"{unit} FAILED")
        elif e["kind"] == "unit_missing":
            parts.append(f"{unit} MISSING")
        elif e["kind"] == "unit_inactive":
            parts.append(f"{unit} DOWN ({e.get('state', 'inactive')})")
        elif e["kind"] == "timer_missing":
            parts.append(f"{unit} MISSING")
        elif e["kind"] == "timer_missed":
            parts.append(f"{unit} missed beat (last {_fmt_age(e['last'])} ago)")
        elif e["kind"] == "recovered":
            parts.append(f"{unit} recovered")
    if not parts:
        return ""
    return "[service-state] " + " · ".join(parts)


def sense(session_id: str, mode: str = "transitions") -> str:
    """The whole sense: cache-aware read, diff, session filtering, render.
    Never raises."""
    try:
        if mode == "off":
            return ""
        state = current_state()
        if state is None:
            return ""
        baseline = load_baseline()
        events = compute_events(state, baseline)
        filtered = filter_for_session(events, session_id)
        return render_line(filtered)
    except Exception:
        return ""


def snapshot_baseline() -> dict:
    """Capture current healthy state as a baseline candidate."""
    live = read_systemd_live() or {"units": {}, "timers": {}}
    units = {name: {} for name, u in live["units"].items()
             if u.get("active") == "active"}
    timers = {}
    for name, t in live["timers"].items():
        last, nxt = t.get("last"), t.get("next")
        if last and nxt and nxt > last:
            interval = nxt - last
            timers[name] = {"grace": int(max(interval * 0.25, 1800))}
        else:
            timers[name] = {}
    return {"units": units, "timers": timers, "ignore": []}


def baseline_to_toml(base: dict) -> str:
    lines = ["# Sonar baseline — curated expectation of this machine's service layer.",
             "# Reanchor after intentional changes: `sonar baseline snapshot --write`",
             "", "[settings]", "# boot_grace = 600", "# timer_grace = 3600"]
    ignore = base.get("ignore", [])
    lines.append("ignore = [" + ", ".join(f'"{p}"' for p in ignore) + "]")
    lines.append("")
    lines.append("[units]")
    for u in sorted(base.get("units", {})):
        lines.append(f'"{u}" = {{}}')
    lines.append("")
    lines.append("[timers]")
    for t in sorted(base.get("timers", {})):
        grace = base["timers"][t].get("grace")
        if grace:
            lines.append(f'"{t}" = {{ grace = {grace} }}')
        else:
            lines.append(f'"{t}" = {{}}')
    return "\n".join(lines) + "\n"
