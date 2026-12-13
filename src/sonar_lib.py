"""Sonar core logic — service-state awareness for agents.

It senses, it never acts. Never raises: worst case is silence.
"""
from __future__ import annotations

import hashlib
import json
import re
import os
import subprocess
import time
import tomllib
from pathlib import Path

STATE_DIR = Path(os.environ.get("SONAR_STATE_DIR", Path.home() / ".local/state/sonar"))
CONFIG_DIR = Path(os.environ.get("SONAR_CONFIG_DIR", Path.home() / ".config/sonar"))
BASELINE_FILE = CONFIG_DIR / "baseline.toml"
MACHINE_STATE = STATE_DIR / "machine-state.json"


def _env_int(name: str, default: int) -> int:
    # a typo'd env var must degrade to the default, not kill the watchdog at import
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


CACHE_TTL = _env_int("SONAR_CACHE_TTL", 300)
BOOT_GRACE = _env_int("SONAR_BOOT_GRACE", 600)
TOLD_TTL_DAYS = _env_int("SONAR_TOLD_TTL_DAYS", 14)
DEFAULT_TIMER_GRACE = _env_int("SONAR_TIMER_GRACE", 3600)
RESEND_INTERVAL = _env_int("SONAR_RESEND_INTERVAL", 4 * 3600)
RECOVERY_KEEP = _env_int("SONAR_RECOVERY_KEEP", 24 * 3600)
RESTART_BUDGET = _env_int("SONAR_RESTART_BUDGET", 3)
RESTART_WINDOW = _env_int("SONAR_RESTART_WINDOW", 3600)


def _num(value, default):
    """Coerce a baseline numeric key. A wrong-typed hand-edit degrades to the
    default for that unit — it must never raise into the sense. bool is
    excluded explicitly (isinstance(True, int) is True in python), and
    non-finite floats are excluded because inf/nan poison every comparison
    and int() conversion downstream."""
    import math
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return value
    return default


def _read_uptime() -> float:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except Exception:
        return 0.0


def _chmod_private(path: Path, is_dir: bool = False) -> None:
    try:
        path.chmod(0o700 if is_dir else 0o600)
    except Exception:
        pass


def _parse_show_timestamp(value: str) -> float | None:
    """Parse systemctl show timestamps: 'Mon 2026-12-07 09:30:00 EET' or empty.
    Format is fixed-structure, not humanized. Naive local time — matches how
    systemd itself relates these to wall-clock."""
    if not value:
        return None
    parts = value.split()
    if len(parts) < 3:
        return None
    try:
        import datetime as _dt
        return _dt.datetime.strptime(f"{parts[1]} {parts[2]}", "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:
        return None


def read_systemd_live(baseline: dict) -> dict | None:
    """Fresh read of exactly the baseline's units and timers, via one batched
    `systemctl show` (machine-parseable key=value, immune to list-output formats,
    locale, and garbage-collected inactive units). None on failure — a failed
    read must never masquerade as an empty system."""
    units_wanted = sorted(baseline.get("units", {}))
    timers_wanted = sorted(baseline.get("timers", {}))
    # empty/whitespace names can never be units; filtering them keeps one
    # hand-edit typo from poisoning the batched call for everything else
    names = [n for n in units_wanted + timers_wanted if n and n.strip()]
    if not names:
        return {"ts": time.time(), "units": {}, "timers": {}}
    try:
        out = subprocess.run(
            ["systemctl", "--user", "--no-pager", "show",
             "-p", "Id,LoadState,ActiveState,SubState,NextElapseUSecRealtime,LastTriggerUSec,NRestarts",
             "--", *names],
            capture_output=True, text=True, timeout=15,
        )
    except Exception:
        return None
    # rc!=0 with empty output means the read itself failed (no manager, no
    # systemctl) — never masquerade that as an empty system. but rc!=0 WITH
    # parseable output is the invalid-unit-name case: systemctl prints the
    # valid units fine and errors on the bad one. partial truth beats total
    # blindness — the typo'd entry surfaces as MISSING instead of taking
    # every healthy unit down with it.
    if out.returncode != 0 and "Id=" not in out.stdout:
        return None

    units: dict[str, dict] = {}
    timers: dict[str, dict] = {}
    for block in out.stdout.split("\n\n"):
        props = {}
        for line in block.strip().splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                props[k.strip()] = v.strip()
        uid = props.get("Id")
        if not uid:
            continue
        if uid in units_wanted:
            raw_nr = props.get("NRestarts")
            try:
                nrestarts = int(raw_nr) if raw_nr not in (None, "") else None
            except (TypeError, ValueError):
                nrestarts = None
            units[uid] = {
                "load": props.get("LoadState", ""),
                "active": props.get("ActiveState", ""),
                "sub": props.get("SubState", ""),
                "nrestarts": nrestarts,
            }
        elif uid in timers_wanted:
            timers[uid] = {
                "load": props.get("LoadState", ""),
                "active": props.get("ActiveState", ""),
                "next": _parse_show_timestamp(props.get("NextElapseUSecRealtime", "")),
                "last": _parse_show_timestamp(props.get("LastTriggerUSec", "")),
            }
    return {"ts": time.time(), "units": units, "timers": timers}


def load_machine_state() -> dict:
    try:
        return json.loads(MACHINE_STATE.read_text())
    except Exception:
        return {}


def _atomic_write(path: Path, content: str) -> None:
    """tmp+replace with a unique tmp name — a fixed tmp path races when two
    hooks fire simultaneously."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(content)
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def save_machine_state(state: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        _chmod_private(STATE_DIR, is_dir=True)
        _atomic_write(MACHINE_STATE, json.dumps(state, indent=1))
        _chmod_private(MACHINE_STATE)
    except Exception:
        pass


def gc_told() -> None:
    """Reap told files older than TOLD_TTL_DAYS, plus orphaned atomic-write
    tmp files (a hook killed between write and replace leaves one behind).
    Amortized, cheap, never fatal."""
    cutoff = time.time() - TOLD_TTL_DAYS * 86400
    told_dir = STATE_DIR / "told"
    try:
        if told_dir.is_dir():
            for f in told_dir.iterdir():
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink()
                except Exception:
                    pass
    except Exception:
        pass
    try:
        tmp_cutoff = time.time() - 3600
        for f in STATE_DIR.glob("*.tmp"):
            try:
                if f.stat().st_mtime < tmp_cutoff:
                    f.unlink()
            except Exception:
                pass
    except Exception:
        pass


def _update_restart_series(machine_state: dict, live: dict, baseline: dict) -> None:
    """One observation per fresh read per baseline unit. Fail-soft throughout:
    a corrupt series must never break the sense that carries it.

    Counter semantics verified live (2026-12-13): NRestarts counts automatic
    restarts only, reads 0 in every unit state, and RESETS to zero on manual
    restart, clean stop, and reboot. A decrease therefore means operator
    intervention or reboot — the series is discarded and restarted, never
    reported. Pruning to the window slightly undercounts gain at the boundary
    (oldest kept point sits inside the window); the direction is conservative,
    which is the fail-soft side for an alarm."""
    try:
        units_live = live.get("units", {})
        now = live.get("ts", time.time())
        win_default = baseline.get("settings", {}).get("restart_window", RESTART_WINDOW)
        series_all = machine_state.setdefault("restart_series", {})
        # container-level poison (a list, a string, anything not a dict) must
        # not disable the feature forever — replace it wholesale and heal
        if not isinstance(series_all, dict):
            series_all = {}
            machine_state["restart_series"] = series_all
        for unit, cfg in baseline.get("units", {}).items():
            cur = units_live.get(unit)
            if not cur:
                continue
            count = cur.get("nrestarts")
            if count is None:
                continue
            window = _num(cfg.get("window", win_default), win_default) if isinstance(cfg, dict) else win_default
            series = series_all.get(unit, [])
            # a corrupt/poisoned series must never break the sense: wrong-shaped
            # data is discarded wholesale and the series self-heals from scratch
            import math as _math
            if not isinstance(series, list) or any(
                    not isinstance(p, list) or len(p) != 2
                    or isinstance(p[0], bool) or isinstance(p[1], bool)
                    or not isinstance(p[0], (int, float)) or not isinstance(p[1], (int, float))
                    or not _math.isfinite(p[0]) or not _math.isfinite(p[1])
                    for p in series):
                series = []
            if series and count < series[-1][1]:
                series = []
            series.append([now, count])
            cutoff = now - window
            series = [p for p in series if p[0] >= cutoff]
            # structural count cap — pruning is time-based, but a huge
            # baseline-controlled window must not mean unbounded growth
            series = series[-1024:]
            series_all[unit] = series
        for unit in list(series_all):
            if unit not in baseline.get("units", {}):
                del series_all[unit]
    except Exception:
        pass


def current_state(baseline: dict) -> dict | None:
    """TTL-cached systemd state. Refreshes cache when stale; runs GC amortized."""
    state = load_machine_state()
    cache = state.get("cache")
    now = time.time()
    if cache and 0 <= now - cache.get("ts", 0) < CACHE_TTL:
        return cache
    live = read_systemd_live(baseline)
    if live is None:
        return cache  # stale beats nothing — never cache a failure as reality
    _update_restart_series(state, live, baseline)
    state["cache"] = live
    save_machine_state(state)
    gc_told()
    return live


def load_baseline() -> dict:
    """Missing or unreadable baseline = empty expectation = silence, by design.
    A corrupt baseline producing blindness is a documented hazard: keep the file valid."""
    empty = {"units": {}, "timers": {}, "ignore": [], "settings": {}}
    if not BASELINE_FILE.exists():
        return empty
    try:
        data = tomllib.loads(BASELINE_FILE.read_text())
        settings = data.get("settings", {})
        return {
            "units": data.get("units", {}),
            "timers": data.get("timers", {}),
            "ignore": settings.get("ignore", []) if isinstance(settings, dict) else [],
            "settings": settings if isinstance(settings, dict) else {},
        }
    except Exception:
        return empty


def compute_events(state: dict, baseline: dict, series: dict | None = None) -> list[dict]:
    """Diff current state against baseline. Returns candidate events (pre-hold).
    `series` is the restart observation history from machine state — optional
    so the pure state-diff callers and older tests are unaffected."""
    events = []
    now = time.time()
    uptime = _read_uptime()
    if uptime < baseline.get("settings", {}).get("boot_grace", BOOT_GRACE):
        return []
    units = state.get("units", {})
    timers = state.get("timers", {})
    ignore = baseline.get("ignore", [])

    def ignored(name: str) -> bool:
        return any(pat in name for pat in ignore)

    budget_default = _num(baseline.get("settings", {}).get("restart_budget", RESTART_BUDGET), RESTART_BUDGET)
    win_default = _num(baseline.get("settings", {}).get("restart_window", RESTART_WINDOW), RESTART_WINDOW)
    for unit, cfg in baseline.get("units", {}).items():
        if ignored(unit):
            continue
        cur = units.get(unit)
        if cur is None or cur.get("load") == "not-found":
            events.append({"kind": "unit_missing", "unit": unit})
        elif cur.get("load") not in ("loaded",):
            events.append({"kind": "unit_missing", "unit": unit})
        elif cur.get("active") == "failed" or cur.get("sub") == "failed":
            events.append({"kind": "unit_failed", "unit": unit})
        elif cur.get("active") not in ("active", "activating", "reloading"):
            # present but not running — a baseline unit is expected-running.
            # (oneshot services are inactive by nature; they belong in [timers])
            events.append({"kind": "unit_inactive", "unit": unit, "state": cur.get("active")})

        # restlessness: restart-churn detection, independent of the state
        # ladder above — a crash-loop reads active/activating forever and
        # only the counter tells the truth. Count-over-window, never a
        # rate division: a young series inflates a quotient, never a count.
        if series and isinstance(series, dict):
            obs = series.get(unit)
            # defensive: state-file content is trusted-ish, never verified.
            # a malformed entry skips this unit — it must never raise into
            # the sense and blind every other condition with it
            if isinstance(obs, list) and len(obs) >= 2:
                import math as _math
                try:
                    pts_all = [[float(p[0]), int(p[1])] for p in obs
                               if isinstance(p, list) and len(p) == 2
                               and _math.isfinite(float(p[0])) and _math.isfinite(float(p[1]))]
                except (TypeError, ValueError, OverflowError):
                    pts_all = []
                budget = _num(cfg.get("budget", budget_default), budget_default) if isinstance(cfg, dict) else budget_default
                window = _num(cfg.get("window", win_default), win_default) if isinstance(cfg, dict) else win_default
                # the window anchors at the LATEST OBSERVATION, not at now —
                # between fresh reads the series is frozen, and a sliding
                # wall-clock cutoff saws the gain down below budget and back
                # (flapping at marginal rates), then ages everything out
                # under sustained read failure (false recovery). anchoring
                # makes restlessness freeze exactly like the state ladder.
                if len(pts_all) >= 2:
                    anchor = pts_all[-1][0]
                    # nothing may claim to be observed after the series' own
                    # end: points beyond the last append (plus TTL slack for
                    # clock disorder) are inconsistent by definition — without
                    # this drop a crafted future point pins a phantom RESTLESS
                    # forever, because it can never age out of the window
                    pts_all = [p for p in pts_all if p[0] <= anchor + CACHE_TTL]
                if len(pts_all) >= 2:
                    cutoff = anchor - window
                    pts = [p for p in pts_all if p[0] >= cutoff]
                    if len(pts) >= 2:
                        gain = pts[-1][1] - pts[0][1]
                        if gain > budget:
                            events.append({
                                "kind": "unit_restless", "unit": unit, "count": gain,
                                "window_min": max(1, int(window / 60)),
                                "auto_restart": bool(cur and cur.get("sub") == "auto-restart"),
                            })

    timer_grace_default = _num(baseline.get("settings", {}).get("timer_grace", DEFAULT_TIMER_GRACE), DEFAULT_TIMER_GRACE)
    for timer, cfg in baseline.get("timers", {}).items():
        if ignored(timer):
            continue
        t = timers.get(timer)
        if t is None or t.get("load") == "not-found":
            events.append({"kind": "timer_missing", "unit": timer})
            continue
        last, nxt = t.get("last"), t.get("next")
        if last is None or nxt is None:
            # never fired, or no future elapse — no interval is computable,
            # so no beat can be defined as missed. dead/expired timers are a
            # config fact, not a starvation signal.
            continue
        interval = nxt - last
        if interval <= 0:
            continue
        grace = _num(cfg.get("grace", timer_grace_default), timer_grace_default) if isinstance(cfg, dict) else timer_grace_default
        deadline = last + interval + grace
        # uptime must cover the whole window (machine was up to fire it).
        # note: /proc/uptime includes suspend time on modern kernels; realtime
        # timers catch up on wake and refresh last, so the approximation is
        # benign in practice.
        if now > deadline and uptime > (now - last):
            events.append({"kind": "timer_missed", "unit": timer, "last": last})

    return events


def _told_file(session_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id)[:48] or "unknown"
    digest = hashlib.sha1(session_id.encode()).hexdigest()[:8]
    return STATE_DIR / "told" / f"{safe}-{digest}.json"


def _load_told(session_id: str) -> dict:
    try:
        return json.loads(_told_file(session_id).read_text())
    except Exception:
        return {}


def _save_told(session_id: str, told: dict) -> None:
    try:
        d = STATE_DIR / "told"
        d.mkdir(parents=True, exist_ok=True)
        _chmod_private(d, is_dir=True)
        f = _told_file(session_id)
        _atomic_write(f, json.dumps(told))
        _chmod_private(f)
    except Exception:
        pass


def filter_for_session(events: list[dict], session_id: str) -> list[dict]:
    """Per-session told-state with confirmation hold and per-session recovery.

    Lifecycle: a condition confirms after persisting min(CACHE_TTL, 300)s, is
    announced once per session, resends after RESEND_INTERVAL while it persists.
    When it clears, the confirmed entry is NOT deleted — it is marked cleared
    and each session consumes its own recovery independently; cleared entries
    are purged after RECOVERY_KEEP. Wall-clock based: multi-generational
    persistence is approximated, not counted."""
    state = load_machine_state()
    confirmed = state.get("confirmed", {})
    now = time.time()
    changed = False

    current_keys = {f"{e['kind']}:{e['unit']}" for e in events}

    # newly observed conditions start their confirmation clock;
    # a condition returning after clearing re-arms from scratch
    for key in sorted(current_keys):
        entry = confirmed.get(key)
        if entry is None:
            confirmed[key] = {"first": now}
            changed = True
        elif "cleared" in entry:
            del entry["cleared"]
            entry["first"] = now
            changed = True

    # cleared conditions: mark (do NOT delete — every session deserves its all-clear)
    for key in list(confirmed):
        entry = confirmed[key]
        if key not in current_keys and "cleared" not in entry:
            entry["cleared"] = now
            changed = True

    # purge cleared entries past the keep window
    for key in list(confirmed):
        entry = confirmed[key]
        if "cleared" in entry and now - entry["cleared"] > RECOVERY_KEEP:
            del confirmed[key]
            changed = True

    if changed:
        state["confirmed"] = confirmed
        save_machine_state(state)

    # units with an active condition — used to suppress misleading recoveries
    # when the unit merely changed failure kind (failed -> inactive is not recovery)
    units_with_active = {key.split(":", 1)[1] for key in current_keys}

    eligible = []
    for e in events:
        key = f"{e['kind']}:{e['unit']}"
        c = confirmed.get(key)
        if c and "cleared" not in c and now - c["first"] >= min(CACHE_TTL, 300):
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

    # recoveries: cleared entries this session was told about
    for key, entry in confirmed.items():
        if "cleared" not in entry:
            continue
        kind, unit = key.split(":", 1)
        if key in told.get("announced", {}):
            if unit not in units_with_active:
                out.append({"kind": "recovered", "unit": unit, "was": kind})
            del told["announced"][key]
            told_changed = True

    if told_changed:
        _save_told(session_id, told)
    return out


def _fmt_age(ts: float) -> str:
    mins = max(0, int((time.time() - ts) / 60))
    if mins < 60:
        return f"{mins}m"
    if mins < 1440:
        return f"{mins // 60}h{mins % 60:02d}m"
    return f"{mins // 1440}d"


def _clean(text) -> str:
    """State-derived and baseline-derived strings render into agent sessions.
    Control characters (newlines especially) must never survive into the
    prompt channel — they are stripped, not escaped, because these fields
    are systemd enums and unit names: printable-or-nothing."""
    return "".join(c for c in str(text) if c.isprintable() and c not in "·")[:200]


def render_line(events: list[dict]) -> str:
    parts = []
    seen_recoveries = set()
    for e in events:
        unit = _clean(e["unit"])
        if e["kind"] == "unit_failed":
            parts.append(f"{unit} FAILED")
        elif e["kind"] == "unit_missing":
            parts.append(f"{unit} MISSING")
        elif e["kind"] == "unit_inactive":
            raw_state = str(e.get("state", "inactive"))
            state_txt = raw_state if re.fullmatch(r"[a-z-]+", raw_state) else "invalid-state"
            parts.append(f"{unit} DOWN ({state_txt})")
        elif e["kind"] == "timer_missing":
            parts.append(f"{unit} MISSING")
        elif e["kind"] == "unit_restless":
            line = f"{unit} RESTLESS ({e['count']} restarts in {e['window_min']}m"
            if e.get("auto_restart"):
                line += ", currently auto-restart"
            parts.append(line + ")")
        elif e["kind"] == "timer_missed":
            parts.append(f"{unit} missed beat (last {_fmt_age(e['last'])} ago)")
        elif e["kind"] == "recovered":
            # two kinds clearing in the same cycle must not print the same
            # token twice — one recovery per unit per line is the truth
            if unit not in seen_recoveries:
                parts.append(f"{unit} recovered")
                seen_recoveries.add(unit)
    if not parts:
        return ""
    return "[service-state] " + " · ".join(parts)


def sense(session_id: str, mode: str = "transitions") -> str:
    """The whole sense: cache-aware read, diff, session filtering, render.
    Never raises. Boot grace short-circuits before ANY state mutation —
    an empty event list during grace must never read as 'everything cleared'."""
    try:
        if mode == "off":
            return ""
        baseline = load_baseline()
        grace = baseline.get("settings", {}).get("boot_grace", BOOT_GRACE)
        if _read_uptime() < grace:
            return ""
        state = current_state(baseline)
        if state is None:
            return ""
        series = load_machine_state().get("restart_series", {})
        events = compute_events(state, baseline, series)
        filtered = filter_for_session(events, session_id)
        return render_line(filtered)
    except Exception:
        return ""


def snapshot_baseline() -> dict:
    """Capture current healthy state as a baseline candidate. Uses list-units
    here (not show) because discovery is the point — only active services and
    all timers are candidates."""
    try:
        out = subprocess.run(
            ["systemctl", "--user", "--no-pager", "list-units", "--type=service", "--output=json"],
            capture_output=True, text=True, timeout=15,
        )
        units_raw = json.loads(out.stdout) if out.returncode == 0 and out.stdout.strip() else []
    except Exception:
        units_raw = []
    try:
        tout = subprocess.run(
            ["systemctl", "--user", "--no-pager", "list-timers", "--all", "--no-legend"],
            capture_output=True, text=True, timeout=15,
        )
        lines = tout.stdout.splitlines() if tout.returncode == 0 else []
    except Exception:
        lines = []
    units = {u["unit"]: {} for u in units_raw
             if isinstance(u, dict) and u.get("active") == "active"}
    timers = {}
    for line in lines:
        for tok in line.split():
            if tok.endswith(".timer"):
                timers[tok] = {}
                break
    return {"units": units, "timers": timers, "ignore": []}


def _toml_str(s: str) -> str:
    return json.dumps(s)


def baseline_to_toml(base: dict) -> str:
    lines = ["# Sonar baseline — curated expectation of this machine's service layer.",
             "# Reanchor after intentional changes: `sonar baseline reanchor`",
             "", "[settings]", "# boot_grace = 600", "# timer_grace = 3600"]
    ignore = base.get("ignore", [])
    lines.append("ignore = [" + ", ".join(_toml_str(p) for p in ignore) + "]")
    lines.append("")
    lines.append("[units]")
    for u in sorted(base.get("units", {})):
        lines.append(f'{_toml_str(u)} = {{}}')
    lines.append("")
    lines.append("[timers]")
    for t in sorted(base.get("timers", {})):
        grace = base["timers"][t].get("grace")
        if grace is not None:
            lines.append(f'{_toml_str(t)} = {{ grace = {int(grace)} }}')
        else:
            lines.append(f'{_toml_str(t)} = {{}}')
    return "\n".join(lines) + "\n"
