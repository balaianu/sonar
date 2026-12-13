# Sonar

[![CI](https://github.com/balaianu/sonar/actions/workflows/ci.yml/badge.svg)](https://github.com/balaianu/sonar/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Version](https://img.shields.io/github/v/release/balaianu/sonar?color=green)](https://github.com/balaianu/sonar/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![Buy Me A Coffee](https://img.shields.io/badge/☕-Buy%20Me%20A%20Coffee-yellow)](https://buymeacoffee.com/balaianu)

Service-state awareness for agents. It senses, it never acts.

Sonar is a smoke detector for the systemd user-service layer: a curated baseline of the services and timers a machine is expected to run, plus a hook that speaks when reality diverges from it — and otherwise not at all. A healthy machine produces zero output. Silence is the product.

```
[service-state] backup-agent.service FAILED · weekly-sync.timer missed beat (last 2d04h ago)
```

## Who this is for — and the honest limitation

Sonar is for people who work inside an agent CLI (Devin, Claude Code, or similar) on a Linux machine that runs user-level services and timers they care about — backup jobs, sync timers, bridges, bots. **Alerts surface inside agent sessions only.** The line above is injected into the agent's context when you submit a prompt; it does not send email, push notifications, or reach you while you're away from the keyboard. If your backup timer starves during a week you never open the CLI, Sonar detected it — but you hear about it when you come back. That is the architecture, and it is stated plainly because it decides whether this tool is for you.

Why the agent as consumer at all, when a five-line cron job with `notify-send` exists? Because the agent doesn't just display the line — it can investigate, check logs, restart the unit, or tell you what the failure means in the context of what you were already doing. The sense is dumb on purpose; the consumer is smart. If you don't live in an agent CLI, a cron job is the right tool and this one isn't.

## What it detects

- **Failed units** — a baseline service enters `failed` state
- **Down units** — a baseline service is installed but not running
- **Missing units** — a baseline service no longer exists at all
- **Crash-loops** — a baseline service that systemd keeps restarting: `NRestarts` gains more than the budget (default 3) inside the window (default 1h). Reported as `RESTLESS` — the unit reads active/activating the whole time, so no state diff can see it; only the counter tells the truth
- **Timer starvation** — a baseline timer stopped firing: its last trigger plus its interval (plus grace) is in the past, and the machine was up long enough that it should have fired
- **Recovery** — a previously announced condition clears

One deliberate asymmetry: bad news waits, good news doesn't. A new condition must persist for at least five minutes before it is announced — boot flicker and one-shot restarts never reach you. A *sustained* crash-loop is not noise, though: it is exactly what the restlessness detector reports. Because detection rides a five-minute cache cycle, a failure can take up to ten minutes to surface. Recovery announces immediately.

What it does not detect, honestly: a service that is running but deadlocked internally is invisible to systemd, and therefore to Sonar — hung-but-alive detection is out of scope. Two restlessness edges, stated plainly: a counter reset that re-climbs past the last observation before the next read is undetectable (the gain undercounts — the conservative direction), and detection needs at least two fresh reads inside the window, so windows shorter than roughly twice the cache TTL can never fire. A slow crash-loop below the budget rate (one crash an hour, say) stays under the restlessness threshold by design: a service up 59 minutes in 60 is degraded, not deaf, and per-unit `budget`/`window` keys exist for services where the slow shape matters. Operator intervention never accumulates — a manual restart resets the counter, so hands-on debugging cannot false-fire.

## What it never does

- Notify on a schedule — output is transitions-only
- Nag — a condition is announced once per session, then re-surfaced at most every 4 hours while it persists (same-day reminders for long-lived sessions whose memory of the first line may have scrolled away); recovery silences it completely
- Cry wolf at boot — nothing is reportable within the boot grace window, and timer misses are only counted when the machine's uptime covers the whole miss window
- Block on systemctl — systemd state is cached (TTL 5 minutes). The hook runs on every prompt submit and costs the Python interpreter startup (~15–40ms) plus, cache-warm, under a millisecond of reading; once per TTL the refresh happens inline and adds one batched `systemctl show` (tens of milliseconds). If systemctl itself hangs or fails, the cache serves stale and the watchdog degrades to silence — never to cost, never to false alarms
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

The snapshot captures what is active **right now** — a point-in-time picture of a moving target. Before writing it, glance at `systemctl --user list-units` and make sure the machine is in a representative state. Then curate `~/.config/sonar/baseline.toml`: prune experiment debris, trim timers you don't care about, adjust grace periods. The baseline is yours — Sonar only knows what you tell it to expect.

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

### Verify it works — expect the hold

The trap in testing Sonar: a failure you create right now will **not** produce output for five to ten minutes. That silence is correct behavior — the confirmation hold. Verify end to end:

1. Create a scratch failure: copy any service file to `~/.config/systemd/user/sonar-test.service`, add it to your baseline `[units]`, then make it fail (`systemctl --user start` a unit with a bogus ExecStart).
2. `sonar status` shows the condition immediately in the pre-hold diff — use this to confirm detection is wired correctly, without waiting.
3. Within ten minutes, submit any prompt in a hooked agent session. The `[service-state]` line appears attached to your prompt's response.
4. Fix the unit. The next prompt produces `[service-state] sonar-test.service recovered`.
5. Remove the scratch service and its baseline entry.

If step 3 produces nothing after ten minutes: check that the hook fires at all (your agent's hook debug facilities), that the adapter path is correct, and that `sonar status` still shows the condition — the adapter only repeats what the library sees.

### Keep the baseline honest

After any intentional change to the machine's services:

```
sonar baseline reanchor
```

This is a permanent chore, stated honestly: forget it once after intentionally stopping a service, and Sonar cries wolf about a change you made yourself. The tool's credibility with you depends on the baseline tracking your intent.

## Usage

```
sonar status              # current diff state, cache age, confirmed conditions
sonar baseline snapshot   # print a fresh baseline candidate to stdout
sonar baseline snapshot --write   # write it (refuses overwrite without --force)
sonar baseline reanchor   # force re-snapshot after intentional changes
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
```

**What belongs where:** `[units]` is for services expected to be *running* continuously — daemons, bridges, agents. A baseline unit that is stopped (`DOWN`), failed (`FAILED`), or uninstalled (`MISSING`) is reported. One-shot services do **not** belong here — they are inactive by nature; what matters is whether their timer keeps firing, and that is what `[timers]` is for. The bootstrap snapshot gets this right automatically: it captures only services that were active at snapshot time.

## Configuration

Environment variables, all optional:

| var | default | meaning |
|---|---|---|
| `SONAR_MODE` | `transitions` | `transitions` or `off` |
| `SONAR_CACHE_TTL` | `300` | seconds before systemd state is re-read |
| `SONAR_BOOT_GRACE` | `600` | seconds of uptime before anything is reportable |
| `SONAR_TIMER_GRACE` | `3600` | default slack for timers without explicit grace |
| `SONAR_RESTART_BUDGET` | `3` | automatic restarts inside the window before a unit reads RESTLESS |
| `SONAR_RESTART_WINDOW` | `3600` | seconds over which restarts are counted |
| `SONAR_RESEND_INTERVAL` | `14400` | seconds before a persistent condition is re-announced within a session (4h — same-day reminders) |
| `SONAR_TOLD_TTL_DAYS` | `14` | days before an untouched per-session told-file is reaped |
| `SONAR_STATE_DIR` | `~/.local/state/sonar` | evidence: cache, confirmations, told-state |
| `SONAR_RECOVERY_KEEP` | `86400` | seconds a cleared condition is retained so every session gets its all-clear |

Machine-level defaults can also live in the baseline's `[settings]` table as `restart_budget` / `restart_window` (and `boot_grace` / `timer_grace`); per-unit `budget` / `window` keys override them for individual units.

**Trust assumptions, stated once:** the baseline file is operator-curated input and its unit names are passed to `systemctl` as argv (after a `--` separator, so they can never read as options). All sessions on the machine share one machine-state file and one prompt channel — a same-user process that can write the state file can influence what sessions read. Requires systemd v235+ for restlessness detection (the `NRestarts` property); on older systemd the feature is silently absent, everything else works.
| `SONAR_CONFIG_DIR` | `~/.config/sonar` | intent: the baseline |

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
