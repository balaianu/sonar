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

def _xdg(direct: str, xdg_var: str, fallback: str) -> Path:
    if os.environ.get(direct):
        return Path(os.environ[direct])
    xdg = os.environ.get(xdg_var)
    if xdg:  # empty counts as unset per the spec
        return Path(xdg) / "sonar"
    return Path.home() / fallback / "sonar"


STATE_DIR = _xdg("SONAR_STATE_DIR", "XDG_STATE_HOME", ".local/state")
CONFIG_DIR = _xdg("SONAR_CONFIG_DIR", "XDG_CONFIG_HOME", ".config")
BASELINE_FILE = CONFIG_DIR / "baseline.toml"
MACHINE_STATE = STATE_DIR / "machine-state.json"


def _env_int(name: str, default: int) -> int:
    # a typo'd env var must degrade to the default, not kill the watchdog at import
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


CACHE_TTL = _env_int("SONAR_CACHE_TTL", 300)
# one total time budget across BOTH systemctl passes — the Devin hook fires
# with a 5s timeout, and a sense that eats it dies taking the injection with it
SYSTEMCTL_BUDGET = _env_float("SONAR_SYSTEMCTL_BUDGET", 3.5)
# a failed read is negatively cached this long — a hanging systemctl must cost
# the prompt channel once, not once per prompt
READ_FAILURE_TTL = _env_int("SONAR_READ_FAILURE_TTL", 30)
BOOT_GRACE = _env_int("SONAR_BOOT_GRACE", 600)
TOLD_TTL_DAYS = _env_int("SONAR_TOLD_TTL_DAYS", 14)
DEFAULT_TIMER_GRACE = _env_int("SONAR_TIMER_GRACE", 3600)
RESEND_INTERVAL = _env_int("SONAR_RESEND_INTERVAL", 4 * 3600)
RECOVERY_KEEP = _env_int("SONAR_RECOVERY_KEEP", 24 * 3600)
RESTART_BUDGET = _env_int("SONAR_RESTART_BUDGET", 3)
RESTART_WINDOW = _env_int("SONAR_RESTART_WINDOW", 3600)
DEFAULT_MAX_RUN = _env_int("SONAR_MAX_RUN", 24 * 3600)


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
    deadline = time.time() + SYSTEMCTL_BUDGET
    try:
        out = subprocess.run(
            ["systemctl", "--user", "--no-pager", "show",
             "-p", "Id,LoadState,ActiveState,SubState,NextElapseUSecRealtime,LastTriggerUSec,NRestarts,UnitFileState,Unit",
             "--", *names],
            capture_output=True, text=True, timeout=max(0.5, deadline - time.time()),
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
                "sub": props.get("SubState", ""),
                "unitfile": props.get("UnitFileState", ""),
                "job_name": props.get("Unit", ""),
                "next": _parse_show_timestamp(props.get("NextElapseUSecRealtime", "")),
                "last": _parse_show_timestamp(props.get("LastTriggerUSec", "")),
            }
    # pass 2: the jobs the timers trigger. exact names from Unit= — no
    # naming-convention guessing. a failed pass degrades to timer-ladder-only
    # (job data simply absent), never blinds the rest.
    jobnames = sorted({t["job_name"] for t in timers.values() if t.get("job_name")})
    if jobnames:
        try:
            jout = subprocess.run(
                ["systemctl", "--user", "--no-pager", "show",
                 "-p", "Id,LoadState,ActiveState,SubState,Result,InactiveExitTimestamp",
                 "--", *jobnames],
                capture_output=True, text=True, timeout=max(0.5, deadline - time.time()),
            )
        except Exception:
            jout = None
        if jout is not None and "Id=" in jout.stdout:
            jobs: dict[str, dict] = {}
            for block in jout.stdout.split("\n\n"):
                props = {}
                for line in block.strip().splitlines():
                    if "=" in line:
                        k, _, v = line.partition("=")
                        props[k.strip()] = v.strip()
                uid = props.get("Id")
                if not uid:
                    continue
                jobs[uid] = {
                    "load": props.get("LoadState", ""),
                    "active": props.get("ActiveState", ""),
                    "sub": props.get("SubState", ""),
                    "result": props.get("Result", ""),
                    # InactiveExitTimestamp is when the unit LEFT inactive —
                    # for a oneshot mid-run that is the run start; the
                    # natural ActiveEnterTimestamp is empty there.
                    "run_start": _parse_show_timestamp(props.get("InactiveExitTimestamp", "")),
                }
            for t in timers.values():
                if t.get("job_name") in jobs:
                    t["job"] = jobs[t["job_name"]]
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


def _update_job_outcomes(machine_state: dict, live: dict, baseline: dict) -> None:
    """Last terminal outcome per baseline timer's job. Append-on-terminal,
    never on transient: Result resets to success the moment a new run starts,
    so a run in progress erases the very evidence the memory exists to keep.
    `systemctl reset-failed` lands here as inactive+success WITH its run
    timestamp — recorded as success deliberately: the operator acknowledged
    the failure."""
    try:
        timers_live = live.get("timers", {})
        now = live.get("ts", time.time())
        outcomes = machine_state.setdefault("job_outcomes", {})
        if not isinstance(outcomes, dict):
            outcomes = {}
            machine_state["job_outcomes"] = outcomes
        grace_default = _num(baseline.get("settings", {}).get("timer_grace", DEFAULT_TIMER_GRACE), DEFAULT_TIMER_GRACE)
        for timer, cfg in baseline.get("timers", {}).items():
            t = timers_live.get(timer)
            job = t.get("job") if isinstance(t, dict) else None
            if not isinstance(job, dict):
                continue
            # a job active/running past the timer grace is a healthy
            # long-runner, not last night's failure — the memory must be
            # corrected HERE at the write path: compute-time-only aging would
            # leave the stale result in memory, and a reboot (no run evidence,
            # memory answers) would resurrect a failure already recovered from
            if job.get("active") in ("activating", "active") and job.get("sub") != "exited":
                oc = outcomes.get(timer)
                run_start = job.get("run_start")
                if (job.get("active") == "active" and run_start
                        and isinstance(oc, dict) and oc.get("result") not in (None, "", "success")):
                    grace = _num(cfg.get("grace", grace_default), grace_default) if isinstance(cfg, dict) else grace_default
                    if now - run_start > grace:
                        outcomes[timer] = {"result": "success", "ts": now, "job": t.get("job_name", "")}
                continue  # transient otherwise — never overwrite terminal truth
            result = job.get("result") or ""
            if not result:
                continue  # never ran — nothing to remember
            if result == "success" and not job.get("run_start"):
                # a fresh boot reports Result=success for a job that never ran
                # this boot, with no InactiveExitTimestamp. success without run
                # evidence is not a success — recording it would erase last
                # night's failure. reset-failed keeps the timestamp (verified
                # live on systemd 259), so the operator-ack still clears.
                continue
            outcomes[timer] = {"result": result, "ts": now, "job": t.get("job_name", "")}
        for timer in list(outcomes):
            if timer not in baseline.get("timers", {}):
                del outcomes[timer]
    except Exception:
        pass


def _baseline_fp(baseline: dict) -> str:
    return hashlib.sha1(json.dumps(baseline, sort_keys=True, default=str).encode()).hexdigest()[:16]


def current_state(baseline: dict) -> dict | None:
    """TTL-cached systemd state, keyed to the baseline it was read for.
    Refreshes when stale OR when the baseline changed — a stale cache diffed
    against a fresh baseline reports false MISSING for every new entry.
    Refreshes cache when stale; runs GC amortized."""
    state = load_machine_state()
    cache = state.get("cache")
    now = time.time()
    fp = _baseline_fp(baseline)
    fp_changed = isinstance(cache, dict) and cache.get("fp") != fp
    if cache and not fp_changed and 0 <= now - cache.get("ts", 0) < CACHE_TTL:
        return cache
    # negative caching: a hanging or broken systemctl costs the channel once
    # per READ_FAILURE_TTL, not once per prompt
    last_fail = state.get("read_failure_ts", 0)
    if last_fail and now - last_fail < READ_FAILURE_TTL:
        return cache if not fp_changed else None
    live = read_systemd_live(baseline)
    if live is None:
        state["read_failure_ts"] = now
        save_machine_state(state)
        # diffing the old cache against a CHANGED baseline is worse than
        # silence — every new entry would report MISSING for units that may
        # be perfectly healthy
        return cache if not fp_changed else None
    state.pop("read_failure_ts", None)
    live["fp"] = fp
    # pass-2 degradation must not read as recovery: when the job read fails,
    # job data is simply absent, and an absent event reads as cleared to the
    # session filter. carry the last known job record forward — stale truth
    # beats blindness here exactly as it does for the whole cache.
    if isinstance(cache, dict):
        for timer in baseline.get("timers", {}):
            lt = live.get("timers", {}).get(timer)
            ct = cache.get("timers", {}).get(timer)
            if (isinstance(lt, dict) and lt.get("job") is None
                    and isinstance(ct, dict) and isinstance(ct.get("job"), dict)
                    and lt.get("job_name") == ct.get("job_name")):
                lt["job"] = ct["job"]
    _update_restart_series(state, live, baseline)
    _update_job_outcomes(state, live, baseline)
    state["cache"] = live
    save_machine_state(state)
    gc_told()
    return live


NUMERIC_SETTINGS = ("boot_grace", "timer_grace", "restart_budget", "restart_window", "max_run")
NUMERIC_UNIT_KEYS = ("budget", "window")
NUMERIC_TIMER_KEYS = ("grace", "max_run")


def validate_baseline_data(data: dict) -> tuple[dict, list[dict]]:
    """Per-entry sanitization of parsed baseline TOML. One bad entry disables
    only that entry — a hand-edit typo must never blind the whole file, and
    every problem is reported because silence-as-health cannot extend to
    sonar's own configuration."""
    problems = []
    clean = {"units": {}, "timers": {}, "ignore": [], "settings": {}}

    raw_settings = data.get("settings", {})
    if isinstance(raw_settings, dict):
        for k, v in raw_settings.items():
            if k == "ignore":
                continue
            if k not in NUMERIC_SETTINGS:
                problems.append({"fatal": False, "msg": f'settings.{k} is not a known key — a typo here silently does nothing'})
                continue
            if _num(v, None) is None:
                problems.append({"fatal": False, "msg": f"settings.{k} must be a positive number — key ignored"})
                continue
            clean["settings"][k] = v
    elif raw_settings:
        problems.append({"fatal": False, "msg": "[settings] is not a table — ignored"})

    raw_ignore = raw_settings.get("ignore", []) if isinstance(raw_settings, dict) else []
    if isinstance(raw_ignore, str):
        problems.append({"fatal": False, "msg": "ignore must be a list, not a string — as written it matched nearly EVERYTHING"})
    elif isinstance(raw_ignore, list):
        for pat in raw_ignore:
            if not isinstance(pat, str):
                problems.append({"fatal": False, "msg": f"ignore entry {pat!r} is not a string — dropped"})
                continue
            if len(pat) < 3 and pat:
                problems.append({"fatal": False, "msg": f'ignore pattern "{pat}" is dangerously broad — substring matching means it hits almost everything'})
            clean["ignore"].append(pat)
    elif raw_ignore:
        problems.append({"fatal": False, "msg": "ignore must be a list of strings — ignored"})

    def _entries(section, numeric_keys):
        out = {}
        raw = data.get(section, {})
        if not isinstance(raw, dict):
            if raw:
                problems.append({"fatal": False, "msg": f"[{section}] is not a table — every entry in it dropped"})
            return out
        for name, cfg in raw.items():
            if not isinstance(name, str) or not name.strip():
                problems.append({"fatal": False, "msg": f"[{section}] has an empty or non-string unit name — dropped"})
                continue
            if not isinstance(cfg, dict):
                problems.append({"fatal": False, "msg": f'{section} entry "{name}" is not a table — dropped'})
                continue
            good = {}
            for k, v in cfg.items():
                if k not in numeric_keys:
                    problems.append({"fatal": False, "msg": f'{section} entry "{name}": unknown key "{k}" — a typo here silently does nothing'})
                    continue
                if _num(v, None) is None:
                    problems.append({"fatal": False, "msg": f'{section} entry "{name}": {k} must be a positive number — key ignored'})
                    continue
                good[k] = v
            out[name] = good
        return out

    clean["units"] = _entries("units", NUMERIC_UNIT_KEYS)
    clean["timers"] = _entries("timers", NUMERIC_TIMER_KEYS)
    return clean, problems


def load_baseline_checked() -> tuple[dict, list[dict]]:
    """Baseline plus problem list. Missing file is empty expectation by design
    — not an error. Unparseable TOML is fatal: nothing can be evaluated, and
    the caller must not conclude anything about the world."""
    empty = {"units": {}, "timers": {}, "ignore": [], "settings": {}}
    if not BASELINE_FILE.exists():
        return empty, []
    try:
        data = tomllib.loads(BASELINE_FILE.read_text())
    except Exception as e:
        return empty, [{"fatal": True, "msg": f"baseline is not valid TOML — sonar is blind: {e}"}]
    if not isinstance(data, dict):
        return empty, [{"fatal": True, "msg": "baseline did not parse to a table — sonar is blind"}]
    return validate_baseline_data(data)


def load_baseline() -> dict:
    """Missing or unreadable baseline = empty expectation = silence, by design.
    Callers that surface configuration health use load_baseline_checked."""
    return load_baseline_checked()[0]


def compute_events(state: dict, baseline: dict, series: dict | None = None, outcomes: dict | None = None) -> list[dict]:
    """Diff current state against baseline. Returns candidate events (pre-hold).
    `series` is the restart observation history from machine state — optional
    so the pure state-diff callers and older tests are unaffected. `outcomes`
    is the terminal-outcome memory for timer jobs — required for the failure
    to survive the Result reset at the start of the next run."""
    events = []
    now = time.time()
    uptime = _read_uptime()
    boot_grace = _num(baseline.get("settings", {}).get("boot_grace", BOOT_GRACE), BOOT_GRACE)
    if uptime < boot_grace:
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
    max_run_default = _num(baseline.get("settings", {}).get("max_run", DEFAULT_MAX_RUN), DEFAULT_MAX_RUN)
    for timer, cfg in baseline.get("timers", {}).items():
        if ignored(timer):
            continue
        t = timers.get(timer)
        if t is None or t.get("load") == "not-found" or t.get("load") != "loaded":
            events.append({"kind": "timer_missing", "unit": timer})
            continue
        active = t.get("active", "")
        sub = t.get("sub", "")
        # the state ladder does the real work: deadline arithmetic can never
        # fire on a healthy timer (next is always future-pinned) and the
        # realistic starvation modes — stopped, failed, monotonic — all carry
        # their evidence in the state, not the timestamps.
        if active == "failed":
            events.append({"kind": "timer_failed", "unit": timer})
            continue
        if active != "active" and sub != "elapsed":
            # stopped/paused — the baseline is the stated intent, so this is a
            # divergence even when disabled. unitfile labels the event, never
            # suppresses it: enabled/disabled tells the agent whether a reboot
            # would heal it, not whether it matters.
            events.append({"kind": "timer_inactive", "unit": timer, "unitfile": t.get("unitfile", "")})
            continue
        # timer is active — waiting, running, or elapsed (a fired one-time
        # timer reads active/elapsed, not inactive). the job result matters in
        # every one of these: a one-time backup that ran once and failed is
        # exactly the case this exists for.
        job = t.get("job")
        if isinstance(job, dict):
            jobname = t.get("job_name", "")
            if job.get("load") == "not-found":
                # a live timer pins its job loaded even after success, so
                # not-found means the unit file itself is missing
                events.append({"kind": "timer_job_missing", "unit": timer, "job": jobname})
            elif job.get("active") in ("activating", "active") and job.get("sub") != "exited":
                # run in progress — Result has reset to success, so the
                # terminal-outcome memory is the only truth available
                run_start = job.get("run_start")
                explicit = cfg.get("max_run") if isinstance(cfg, dict) else None
                if explicit is not None:
                    # an explicit max_run applies to starting and running alike
                    threshold = _num(explicit, max_run_default)
                    applies = True
                else:
                    # the default applies to activating jobs only — a timer may
                    # start a long-lived daemon that legitimately runs for
                    # days. note the dual: a HUNG Type=simple job also reads
                    # active/running, so the default cannot see it — set an
                    # explicit max_run for jobs that must finish.
                    threshold = max_run_default
                    applies = job.get("active") == "activating"
                if applies and run_start and now - run_start > threshold:
                    events.append({"kind": "timer_job_overrun", "unit": timer, "job": jobname,
                                   "elapsed_s": round(now - run_start)})
                oc = outcomes.get(timer) if isinstance(outcomes, dict) else None
                if isinstance(oc, dict) and oc.get("result") not in (None, "", "success"):
                    events.append({"kind": "timer_job_failed", "unit": timer,
                                   "job": oc.get("job") or jobname, "result": oc.get("result")})
            else:
                # terminal — live Result is authoritative when a run is in
                # evidence. success without any run evidence (the fresh-boot
                # shape: no InactiveExitTimestamp) is not a success — the
                # memory answers instead, or last night's failure would clear
                # at every morning reboot with no run at all.
                result = job.get("result") or ""
                if result not in ("", "success"):
                    events.append({"kind": "timer_job_failed", "unit": timer, "job": jobname, "result": result})
                elif not job.get("run_start"):
                    oc = outcomes.get(timer) if isinstance(outcomes, dict) else None
                    if isinstance(oc, dict) and oc.get("result") not in (None, "", "success"):
                        events.append({"kind": "timer_job_failed", "unit": timer,
                                       "job": oc.get("job") or jobname, "result": oc.get("result")})
        else:
            # no job data at all — a degraded pass-2 on any path that bypasses
            # the cache carry-forward. the memory is better than silence here:
            # an absent event reads as cleared to the session filter, and a
            # read failure must never announce recovery.
            oc = outcomes.get(timer) if isinstance(outcomes, dict) else None
            if isinstance(oc, dict) and oc.get("result") not in (None, "", "success"):
                events.append({"kind": "timer_job_failed", "unit": timer,
                               "job": oc.get("job") or t.get("job_name", ""), "result": oc.get("result")})
        # realtime deadline backstop, evaluated last: covers exactly the case
        # of systemd reporting active/waiting while never firing. realtime-only —
        # monotonic elapse is a duration string, unparseable as a timestamp.
        last, nxt = t.get("last"), t.get("next")
        if last is not None and nxt is not None:
            interval = nxt - last
            if interval > 0:
                grace = _num(cfg.get("grace", timer_grace_default), timer_grace_default) if isinstance(cfg, dict) else timer_grace_default
                deadline = last + interval + grace
                # uptime must cover the whole window (machine was up to fire it).
                # note: /proc/uptime includes suspend time on modern kernels;
                # realtime timers catch up on wake and refresh last, so the
                # approximation is benign in practice.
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


def filter_for_session(events: list[dict], session_id: str, watched: set[str] | None = None) -> list[dict]:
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
    msgs = {f"{e['kind']}:{e['unit']}": e.get("msg") for e in events if e.get("msg")}
    for key in sorted(current_keys):
        entry = confirmed.get(key)
        if entry is None:
            confirmed[key] = {"first": now}
            if msgs.get(key):
                confirmed[key]["msg"] = msgs[key]
            changed = True
        elif "cleared" in entry:
            del entry["cleared"]
            entry["first"] = now
            changed = True

    # cleared conditions: mark (do NOT delete — every session deserves its all-clear).
    # a fatal config error freezes this entirely: when sonar cannot see at all,
    # nothing may conclude that anything cleared — a broken edit must never
    # announce false recoveries for conditions it can no longer evaluate.
    fatal_blind = any(e.get("kind") == "config_error" and e.get("fatal") for e in events)
    if not fatal_blind:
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
        # config errors are sonar's own self-report, not a flaky external
        # condition — the confirmation hold exists for the world, not for the
        # instrument itself. they are eligible at first sight.
        if e.get("kind") == "config_error":
            if c and "cleared" not in c:
                eligible.append(e)
        elif c and "cleared" not in c and now - c["first"] >= min(CACHE_TTL, 300):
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

    # recoveries: cleared entries this session was told about. a unit no
    # longer in the baseline never announces — leaving the watch list is an
    # edit, not a healing; nothing recovered.
    for key, entry in confirmed.items():
        if "cleared" not in entry:
            continue
        kind, unit = key.split(":", 1)
        if key in told.get("announced", {}):
            if unit not in units_with_active and (watched is None or unit in watched or kind == "config_error"):
                rec = {"kind": "recovered", "unit": unit, "was": kind}
                if entry.get("msg"):
                    rec["msg"] = entry["msg"]
                out.append(rec)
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
        elif e["kind"] == "timer_failed":
            parts.append(f"{unit} FAILED")
        elif e["kind"] == "timer_inactive":
            unitfile = str(e.get("unitfile", ""))
            label = f" ({unitfile})" if re.fullmatch(r"[a-z-]+", unitfile) else ""
            parts.append(f"{unit} STOPPED{label}")
        elif e["kind"] == "timer_job_missing":
            parts.append(f"{_clean(e.get('job', ''))} MISSING (job of {unit})")
        elif e["kind"] == "timer_job_failed":
            result = str(e.get("result", ""))
            result_txt = result if re.fullmatch(r"[a-z-]+", result) else "failure"
            parts.append(f"{_clean(e.get('job', ''))} FAILED ({result_txt}, job of {unit})")
        elif e["kind"] == "timer_job_overrun":
            es = e.get("elapsed_s")
            age = f"{round(es / 3600, 1)}h" if isinstance(es, (int, float)) and es >= 3600 else (
                f"{max(1, round(es / 60))}m" if isinstance(es, (int, float)) else "?")
            parts.append(f"{_clean(e.get('job', ''))} OVERRUN (running {age}, job of {unit})")
        elif e["kind"] == "unit_restless":
            line = f"{unit} RESTLESS ({e['count']} restarts in {e['window_min']}m"
            if e.get("auto_restart"):
                line += ", currently auto-restart"
            parts.append(line + ")")
        elif e["kind"] == "timer_missed":
            parts.append(f"{unit} missed beat (last {_fmt_age(e['last'])} ago)")
        elif e["kind"] == "config_error":
            parts.append(f"CONFIG ERROR: {_clean(e.get('msg', 'baseline problem'))}")
        elif e["kind"] == "recovered":
            # two kinds clearing in the same cycle must not print the same
            # token twice — one recovery per unit per line is the truth
            if e.get("was") == "config_error" and e.get("msg"):
                parts.append(f"CONFIG FIXED: {_clean(e['msg'])}")
            elif unit not in seen_recoveries:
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
        baseline, problems = load_baseline_checked()
        grace = _num(baseline.get("settings", {}).get("boot_grace", BOOT_GRACE), BOOT_GRACE)
        if _read_uptime() < grace:
            return ""
        config_evs = [{"kind": "config_error",
                       "unit": f"baseline.{hashlib.sha1(p['msg'].encode()).hexdigest()[:8]}",
                       "fatal": p["fatal"], "msg": p["msg"]}
                      for p in problems]
        fatal = any(p["fatal"] for p in problems)
        if fatal:
            # blind: no evaluation, no conclusions — only the self-report
            filtered = filter_for_session(config_evs, session_id)
            return render_line(filtered)
        state = current_state(baseline)
        if state is None:
            return ""
        ms = load_machine_state()
        events = config_evs + compute_events(state, baseline, ms.get("restart_series", {}), ms.get("job_outcomes", {}))
        watched = set(baseline.get("units", {})) | set(baseline.get("timers", {}))
        watched |= {e.get("job") for e in events if e.get("job")}
        watched.discard(None)
        filtered = filter_for_session(events, session_id, watched)
        return render_line(filtered)
    except Exception:
        return ""


# Desktop-session plumbing and per-boot transients: visible when broken by
# other means, never service-layer intent. Snapshot filters them loudly.
SNAPSHOT_NOISE_PREFIXES = ("run-", "gnome-", "gvfs-", "gvfsd-", "xdg-", "evolution-", "geoclue-", "hc-",
                           "org.gnome.", "org.freedesktop.")


def is_noise_unit(name: str) -> bool:
    return name.startswith(SNAPSHOT_NOISE_PREFIXES)


def snapshot_baseline() -> dict:
    """Capture current healthy state as a baseline candidate. Uses list-units
    here (not show) because discovery is the point — only active services and
    all timers are candidates. read_failed distinguishes a broken systemctl
    from a genuinely empty system — writing the first as a baseline would be
    blindness written down as intent."""
    try:
        out = subprocess.run(
            ["systemctl", "--user", "--no-pager", "list-units", "--type=service", "--output=json"],
            capture_output=True, text=True, timeout=15,
        )
        units_raw = json.loads(out.stdout) if out.returncode == 0 and out.stdout.strip() else []
        units_failed = out.returncode != 0
    except Exception:
        units_raw, units_failed = [], True
    try:
        tout = subprocess.run(
            ["systemctl", "--user", "--no-pager", "list-timers", "--all", "--no-legend"],
            capture_output=True, text=True, timeout=15,
        )
        lines = tout.stdout.splitlines() if tout.returncode == 0 else []
        timers_failed = tout.returncode != 0
    except Exception:
        lines, timers_failed = [], True
    units = {u["unit"]: {} for u in units_raw
             if isinstance(u, dict) and u.get("active") == "active"}
    timers = {}
    for line in lines:
        for tok in line.split():
            if tok.endswith(".timer"):
                timers[tok] = {}
                break
    return {"units": units, "timers": timers, "ignore": [], "read_failed": units_failed or timers_failed}


def _toml_str(s: str) -> str:
    return json.dumps(s)


def _toml_val(v) -> str | None:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, str):
        return _toml_str(v)
    if isinstance(v, list):
        rendered = [_toml_val(x) for x in v]
        if all(x is not None for x in rendered):
            return "[" + ", ".join(rendered) + "]"
    return None


def _toml_inline(d: dict) -> str:
    if not isinstance(d, dict) or not d:
        return "{}"
    parts = []
    for k in sorted(d):
        v = _toml_val(d[k])
        if v is not None:
            parts.append(f"{k} = {v}")
    if not parts:
        return "{}"
    return "{ " + ", ".join(parts) + " }"


def baseline_to_toml(base: dict) -> str:
    # every key round-trips: the serializer is where curation either survives
    # a reanchor or dies silently. unknown-but-scalar keys are carried too —
    # forward-compatible with whatever the format grows next.
    lines = ["# Sonar baseline — curated expectation of this machine's service layer.",
             "# Reanchor after intentional changes: `sonar baseline reanchor`",
             "", "[settings]", "# boot_grace = 600", "# timer_grace = 3600"]
    settings = base.get("settings", {})
    for k in sorted(settings):
        if k == "ignore":
            continue
        v = _toml_val(settings[k])
        if v is not None:
            lines.append(f"{k} = {v}")
    ignore = base.get("ignore", [])
    lines.append("ignore = [" + ", ".join(_toml_str(p) for p in ignore) + "]")
    lines.append("")
    lines.append("[units]")
    for u in sorted(base.get("units", {})):
        lines.append(f'{_toml_str(u)} = {_toml_inline(base["units"][u])}')
    lines.append("")
    lines.append("[timers]")
    for t in sorted(base.get("timers", {})):
        lines.append(f'{_toml_str(t)} = {_toml_inline(base["timers"][t])}')
    return "\n".join(lines) + "\n"


def reanchor_text_edit(text: str, removed: list, added_units: list, added_timers: list) -> tuple:
    """Surgical reanchor: delete lines for units whose files are gone, append
    added entries to their sections, leave every other byte — comments,
    ordering, hand-tuned values — exactly as curated. Returns (new_text,
    changed). The alternative, regenerating the file from parsed data, erases
    the comments that record WHY units were kept or cut."""
    lines = text.splitlines(keepends=True)
    removed = set(removed)
    out, changed = [], False
    section = None
    entries = {"[units]": list(added_units), "[timers]": list(added_timers)}
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if section in entries and entries[section]:
                for name in entries.pop(section):
                    out.append(f'"{name}" = {{}}\n')
                    changed = True
            section = stripped
            out.append(line)
            i += 1
            continue
        if section in ("[units]", "[timers]") and stripped.startswith('"'):
            m = re.match(r'^"((?:[^"\\]|\\.)+)"', stripped)
            if m:
                name = m.group(1)
                if name in removed:
                    # entry may span lines if braces are unbalanced — consume them
                    depth = line.count("{") - line.count("}")
                    i += 1
                    while depth > 0 and i < len(lines):
                        depth += lines[i].count("{") - lines[i].count("}")
                        i += 1
                    changed = True
                    continue
        out.append(line)
        i += 1
    for sec in ("[units]", "[timers]"):
        if sec in entries and entries[sec]:
            if not out or not out[-1].endswith("\n"):
                out.append("\n")
            if sec not in text:
                out.append(f"\n{sec}\n")
            for name in entries[sec]:
                out.append(f'"{name}" = {{}}\n')
                changed = True
    return "".join(out), changed


def reanchor_verify(original_text: str, new_text: str, merged: dict) -> list:
    """Parse the surgically edited text and compare unit/timer name sets with
    the expected merge. Returns the names that differ — a non-empty list means
    the file uses a TOML form the surgery cannot see (dotted-section entries,
    inline tables), and writing anyway would silently mispresent reality."""
    try:
        parsed = tomllib.loads(new_text)
    except Exception:
        return ["<edited text no longer parses as TOML>"]
    differ = []
    for section in ("units", "timers"):
        in_text = set(parsed.get(section, {}).keys()) if isinstance(parsed.get(section), dict) else set()
        expected = set(merged.get(section, {}).keys())
        for name in sorted(in_text.symmetric_difference(expected)):
            differ.append(name)
    return differ


def merge_reanchor(old: dict, snap: dict, gone: set[str], add_names: list[str] | None = None,
                   add_all: bool = False) -> tuple[dict, dict]:
    """Merge a fresh snapshot into the existing baseline without destroying
    curation. Returns (merged, report).

    The covenant: existing entries keep their per-unit keys untouched; units
    that are merely down or failed are KEPT (a reanchor mid-flux must never
    silently unwatch); only units whose files are gone (not-found) drop out,
    and every drop is named in the report. New active units are candidates —
    never added implicitly, because the baseline is hand-curated by design
    and auto-adding undoes the curation in one command.
    """
    add_names = add_names or []
    merged = {
        "units": dict(old.get("units", {})),
        "timers": dict(old.get("timers", {})),
        "ignore": list(old.get("ignore", [])),
        "settings": dict(old.get("settings", {})),
    }
    removed = []
    for name in sorted(gone):
        if name in merged["units"]:
            del merged["units"][name]
            removed.append(name)
        if name in merged["timers"]:
            del merged["timers"][name]
            removed.append(name)
    candidates = sorted((set(snap.get("units", {})) | set(snap.get("timers", {})))
                        - set(old.get("units", {})) - set(old.get("timers", {})))
    added = []
    for name in candidates:
        if add_all or name in add_names:
            target = "timers" if name.endswith(".timer") else "units"
            merged[target][name] = dict(snap.get(target, {}).get(name, {}))
            added.append(name)
    report = {
        "kept_units": len(old.get("units", {})) - len([r for r in removed if r in old.get("units", {})]),
        "kept_timers": len(old.get("timers", {})) - len([r for r in removed if r in old.get("timers", {})]),
        "removed": removed,
        "candidates": [c for c in candidates if c not in added],
        "added": added,
    }
    return merged, report
