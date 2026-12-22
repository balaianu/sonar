# Sonar

[![CI](https://github.com/balaianu/sonar/actions/workflows/ci.yml/badge.svg)](https://github.com/balaianu/sonar/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Version](https://img.shields.io/github/v/release/balaianu/sonar?color=green)](https://github.com/balaianu/sonar/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![Buy Me A Coffee](https://img.shields.io/badge/☕-Buy%20Me%20A%20Coffee-yellow)](https://buymeacoffee.com/balaianu)

Service-state awareness for agents. It senses, it never acts.

Sonar is a smoke detector for the systemd user-service layer: a curated baseline of the services and timers a machine is expected to run, plus a hook that speaks when reality diverges from it — and otherwise not at all. A healthy machine produces zero output. Silence is the product.

```
[service-state] nightly-backup.service FAILED (exit-code, job of backup.timer) · syncthing.service DOWN (inactive)
```

## Who this is for — and the honest limitation

Sonar is for people who work inside an agent CLI (Devin, Claude Code, or similar) on a Linux machine that runs user-level services and timers they care about — backup jobs, sync timers, bridges, bots. **Alerts surface inside agent sessions only.** The line above is injected into the agent's context when you submit a prompt; it does not send email, push notifications, or reach you while you're away from the keyboard. If your backup timer starves during a week you never open the CLI, Sonar detected it — but you hear about it when you come back. That is the architecture, and it is stated plainly because it decides whether this tool is for you.

Why the agent as consumer at all, when a five-line cron job with `notify-send` exists? Because the agent doesn't just display the line — it can investigate, check logs, restart the unit, or tell you what the failure means in the context of what you were already doing. The sense is dumb on purpose; the consumer is smart. If you don't live in an agent CLI, a cron job is the right tool and this one isn't.

## Quick start

```
make install                                    # CLI + hook core + adapters under ~/.local
sonar baseline snapshot --write                 # capture what is active now
$EDITOR ~/.config/sonar/baseline.toml           # curate: prune debris, keep only what you expect
```

Then wire the hook for your agent ([below](#wire-the-hook--the-step-that-makes-it-real)) — without it, everything above is inert. After wiring, `sonar doctor` runs the full self-check: all six checks should pass. To see it work end to end, follow [Verify it works](#verify-it-works--expect-the-hold): expect a 5–10 minute hold before a fresh failure announces, that is the design.

## What it detects

- **Failed units** — a baseline service enters `failed` state
- **Down units** — a baseline service is installed but not running
- **Missing units** — a baseline service no longer exists at all
- **Crash-loops** — a baseline service that systemd keeps restarting: `NRestarts` gains more than the budget (default 3) inside the window (default 1h). Reported as `RESTLESS` — the unit reads active/activating the whole time, so no state diff can see it; only the counter tells the truth
- **Timer starvation** — a baseline timer that is stopped (`STOPPED`, with its enabled/disabled state as context), failed, or missing. The baseline is the stated intent, so even a deliberately disabled timer is reported — if you meant to stop it, it does not belong in the baseline
- **Timer job failures** — the service a timer triggers ending in failure: `exit-code`, `signal`, `timeout`. This is the backup-job case: the timer keeps firing on schedule and looks perfectly healthy while the job fails every night. A failure survives the evidence reset at the start of the next run and clears only when a run ends in success — or when the operator acknowledges it with `systemctl reset-failed`
- **Timer job overruns** — a job still starting after its `max_run` (default 24h). The default applies to one-shot jobs only, because a timer may start a long-lived daemon that legitimately runs for days — note the dual: a *hung* `Type=simple` job also reads as a running daemon, so jobs that must finish need an explicit `max_run`
- **Recovery** — a previously announced condition clears
- **Its own misconfiguration** — a broken baseline (invalid TOML, wrong-typed keys, sections in the wrong shape) produces `CONFIG ERROR` lines instead of silence. A watchdog that cannot see must say so in the channel it owns; `sonar doctor` runs the full self-check

One deliberate asymmetry: bad news waits, good news doesn't. A new condition must persist for at least five minutes before it is announced — boot flicker and one-shot restarts never reach you. A *sustained* crash-loop is not noise, though: it is exactly what the restlessness detector reports. Because detection rides a five-minute cache cycle, a failure can take up to ten minutes to surface. Recovery announces immediately.

What it does not detect, honestly: a service that is running but deadlocked internally is invisible to systemd, and therefore to Sonar — hung-but-alive detection is out of scope. Two restlessness edges, stated plainly: a counter reset that re-climbs past the last observation before the next read is undetectable (the gain undercounts — the conservative direction), and detection needs at least two fresh reads inside the window, so windows shorter than roughly twice the cache TTL can never fire. A slow crash-loop below the budget rate (one crash an hour, say) stays under the restlessness threshold by design: a service up 59 minutes in 60 is degraded, not deaf, and per-unit `budget`/`window` keys exist for services where the slow shape matters. Operator intervention never accumulates — a manual restart resets the counter, so hands-on debugging cannot false-fire.

## What it never does

- Notify on a schedule — output is transitions-only
- Nag — a condition is announced once per session, then re-surfaced at most every 4 hours while it persists (same-day reminders for long-lived sessions whose memory of the first line may have scrolled away); recovery silences it completely
- Cry wolf at boot — nothing is reportable within the boot grace window, and timer misses are only counted when the machine's uptime covers the whole miss window
- Block on systemctl — systemd state is cached (TTL 5 minutes). The hook runs on every prompt submit and costs the Python interpreter startup (~15–40ms) plus, cache-warm, under a millisecond of reading; once per TTL the refresh happens inline and adds one batched `systemctl show` (tens of milliseconds). If systemctl itself hangs or fails, the cache serves stale and the watchdog degrades to silence — never to false alarms. The cost ceiling is bounded and stated: both systemctl passes together are capped at `SONAR_SYSTEMCTL_BUDGET` (default 3.5s, under the 5s hook timeout), and a failed read is negatively cached for 30s, so a broken systemd cannot cost even that on every prompt
- Leak — everything Sonar writes lives in two XDG directories and either expires or is rewritten whole. The state dir is safe to delete wholesale at any time

## Install

Requires: Linux with systemd (user units), Python 3.11+.

```
make install
sonar baseline snapshot --write
```

Two environment caveats that decide whether anything works at all:

- `make install` puts the CLI in `~/.local/bin` — if that directory is not on your `PATH` (common on minimal setups), add it first.
- `systemctl --user` requires an active user session. On headless machines where you log in only occasionally, run `loginctl enable-linger` — without it the user service manager itself may not be running, and there is nothing to sense.

The snapshot captures what is active **right now** — a point-in-time picture of a moving target — minus desktop-session plumbing and per-boot transients (`gnome-*`, `gvfs-*`, `xdg-*`, `run-*` and the like), which are filtered and printed so nothing is dropped silently. Anything filtered can be re-added by hand; the filter is only the default. Before writing it, glance at `systemctl --user list-units` and make sure the machine is in a representative state. Then curate `~/.config/sonar/baseline.toml`: prune experiment debris, trim timers you don't care about, adjust grace periods. The baseline is yours — Sonar only knows what you tell it to expect.

### Wire the hook — the step that makes it real

Without this step, everything above is inert. The hook core (`sonar-state.py`) reads a JSON hook payload on stdin and writes one plain-text line on stdout — or nothing. That line is the entire contract; per-agent adapters translate it into whatever envelope the host agent expects.

For the Devin CLI, register `adapters/devin/sonar-state.sh` as a `UserPromptSubmit` hook in `~/.config/devin/config.json`:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "command": "bash /home/YOU/.local/share/sonar/adapters/devin/sonar-state.sh",
            "timeout": 5,
            "type": "command"
          }
        ],
        "matcher": ""
      }
    ]
  }
}
```

with `/home/YOU` replaced by your actual home directory (JSON knows no `~`), and merged with any hooks already configured — the array appends, it does not replace. The adapter path above is where `make install` puts it. For other agents, the adapter is one thin shell wrapper: read stdin, call `sonar-state.py`, translate the stdout line into the agent's context-injection format.

For Claude Code, register `adapters/claude-code/sonar-state.sh` as a `UserPromptSubmit` hook in `~/.claude/settings.json` — Claude Code adds a hook's plain stdout to context, so no envelope translation is needed:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "bash ~/.local/share/sonar/adapters/claude-code/sonar-state.sh",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

merged with any hooks already configured — the array appends, it does not replace. (`~` works in this command.) **Verified in a live Claude Code session**: the hook fired with the real session id, the line reached the model, and the model quoted it.

### Verify it works — expect the hold

The trap in testing Sonar: a failure you create right now will **not** produce output for five to ten minutes. That silence is correct behavior — the confirmation hold. Verify end to end:

1. Create a scratch failure: copy any service file to `~/.config/systemd/user/sonar-test.service`, run `systemctl --user daemon-reload`, add it to your baseline `[units]`, then make it fail (`systemctl --user start` a unit with a bogus ExecStart).
2. `sonar status` shows the condition in the pre-hold diff — use this to confirm detection is wired correctly, without waiting. Note the state cache: systemd is re-read at most once per `SONAR_CACHE_TTL` (default 5 minutes), so a brand-new condition can be invisible to status until the next refresh — for live tests, point `SONAR_CACHE_TTL=5` and a scratch `SONAR_STATE_DIR` at it.
3. Within ten minutes of the condition first being seen, submit any prompt in a hooked agent session. The `[service-state]` line appears attached to your prompt's response.
4. Fix the unit. A prompt after the next cache refresh produces `[service-state] sonar-test.service recovered`.
5. Remove the scratch service and its baseline entry.

If step 3 produces nothing after ten minutes: check that the hook fires at all (your agent's hook debug facilities), that the adapter path is correct, and that `sonar status` still shows the condition — the adapter only repeats what the library sees.

### Keep the baseline honest

After any intentional change to the machine's services:

```
sonar baseline reanchor
```

Reanchor edits the file **in place**, it does not regenerate it: your comments, ordering, per-unit keys, ignore patterns and settings survive byte-for-byte — even values the validator disagrees with (it complains loudly instead of laundering them away). Units that are merely down or failed stay watched; only units whose files are actually gone drop out, and every drop is printed. Nothing is written at all when nothing changes. New services appear as *candidates* — never added implicitly, because the baseline is hand-curated and auto-adding would undo your pruning in one command. Add them by name (`--add=x.service`, repeatable) or all at once (`--add-all`). The old file is backed up first, and the whole operation refuses to run over a corrupt baseline or an unreadable systemctl.

This is a permanent chore, stated honestly: forget it once after intentionally stopping a service, and Sonar cries wolf about a change you made yourself. The tool's credibility with you depends on the baseline tracking your intent.

## Usage

```
sonar status              # current diff state, cache age, confirmed conditions
sonar doctor              # full self-check: config valid, systemctl reachable, state writable, hook present
sonar baseline snapshot   # print a fresh baseline candidate to stdout
sonar baseline snapshot --write   # write it (refuses overwrite without --force)
sonar baseline reanchor   # merge current state into the curated baseline (backup first)
sonar --version
```

Example `sonar status` output, machine healthy:

```
cache age: 90s (ttl 300s) · units 20 · timers 7
baseline: 20 units, 7 timers expected
service layer matches baseline — quiet
```

### Baseline format

```toml
[settings]
ignore = ["tmp-experiment"]   # substrings; matching units are never reported
# boot_grace = 600            # overrides SONAR_BOOT_GRACE for this machine
# timer_grace = 3600          # default slack for timers without explicit grace

[units]
"backup-agent.service" = {}
# "flaky-but-fine.service" = { budget = 10, window = 1800 }   # tolerate churn, or tighten for critical units

[timers]
"weekly-sync.timer" = { grace = 7200 }   # seconds of slack beyond interval
# "slow-backup.timer" = { max_run = 7200 }   # a job still starting after this is OVERRUN (default 24h, one-shots only — see What it detects)
```

**What belongs where:** `[units]` is for services expected to be *running* continuously — daemons, bridges, agents. A baseline unit that is stopped (`DOWN`), failed (`FAILED`), or uninstalled (`MISSING`) is reported. One-shot services do **not** belong here — they are inactive by nature; what matters is whether their timer keeps firing **and whether the job it triggers ends in success**, both of which are what `[timers]` watches. The bootstrap snapshot gets this right automatically: it captures only services that were active at snapshot time.

## Configuration

Environment variables, all optional:

| var | default | meaning |
|---|---|---|
| `SONAR_MODE` | `transitions` | `transitions` or `off` |
| `SONAR_CACHE_TTL` | `300` | seconds before systemd state is re-read |
| `SONAR_SYSTEMCTL_BUDGET` | `3.5` | total seconds both systemctl passes may take — kept under the 5s hook timeout |
| `SONAR_READ_FAILURE_TTL` | `30` | seconds a failed systemctl read is negatively cached |
| `SONAR_MAX_RUN` | `86400` | default seconds a timer's one-shot job may run before OVERRUN |
| `SONAR_BOOT_GRACE` | `600` | seconds of uptime before anything is reportable |
| `SONAR_TIMER_GRACE` | `3600` | default slack for timers without explicit grace |
| `SONAR_RESTART_BUDGET` | `3` | automatic restarts inside the window before a unit reads RESTLESS |
| `SONAR_RESTART_WINDOW` | `3600` | seconds over which restarts are counted |
| `SONAR_RESEND_INTERVAL` | `14400` | seconds before a persistent condition is re-announced within a session (4h — same-day reminders) |
| `SONAR_TOLD_TTL_DAYS` | `14` | days before an untouched per-session told-file is reaped |
| `SONAR_STATE_DIR` | `~/.local/state/sonar` | evidence: cache, confirmations, told-state |
| `SONAR_CONFIG_DIR` | `~/.config/sonar` | intent: the baseline |
| `SONAR_RECOVERY_KEEP` | `86400` | seconds a cleared condition is retained so every session gets its all-clear |

Machine-level defaults can also live in the baseline's `[settings]` table as `restart_budget` / `restart_window` (and `boot_grace` / `timer_grace`); per-unit `budget` / `window` keys override them for individual units.

**Trust assumptions, stated once:** the baseline file is operator-curated input and its unit names are passed to `systemctl` as argv (after a `--` separator, so they can never read as options). All sessions on the machine share one machine-state file and one prompt channel — a same-user process that can write the state file can influence what sessions read. Requires systemd v235+ for restlessness detection (the `NRestarts` property); on older systemd the feature is silently absent, everything else works. `XDG_STATE_HOME` and `XDG_CONFIG_HOME` are honored when set; the `SONAR_*` variables override them.

## Platform support

- **Supported (MVP):** Ubuntu, systemd user units
- **Expected to work:** Debian, Fedora — same mechanism, untested
- **Never:** macOS, Windows, non-systemd Linux. A sonar for launchd or openrc would be a different product sharing a name.

## Uninstall

```
make uninstall
```

State and baseline are left in place; delete `~/.local/state/sonar` and `~/.config/sonar` for full removal.

## Design

It senses, it never acts. The sense is deliberately dumb — no escalation logic, no history, no dashboards. Judgment about what a failure *means* belongs to the consumer of the line, not the emitter. A sense that leaks files becomes the kind of problem it exists to detect.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) — the short version: stdlib only, the hook never raises, and silence is the feature.

## Support

If you find this tool useful, consider buying me a coffee:

[![Buy Me A Coffee](https://img.shields.io/badge/☕-Buy%20Me%20A%20Coffee-yellow)](https://buymeacoffee.com/balaianu)

## License

MIT — see [LICENSE](LICENSE).
