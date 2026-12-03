# Sonar

Service-state awareness for agents. It senses, it never acts.

Sonar is a smoke detector for the systemd user-service layer: a curated baseline of the services and timers a machine is expected to run, plus a hook that speaks when reality diverges from it — and otherwise not at all. A healthy machine produces zero output. Silence is the product.

```
[service-state] backup-agent.service FAILED · weekly-sync.timer missed beat (last 2d04h ago)
```

## Why

Services fail silently and timers stop firing without telling anyone — on workstations, headless boxes, homelabs, and servers alike: units sit in `failed` state for weeks, and the weekly sync you rely on simply never runs. Monitoring systems exist, but they are built for fleets and dashboards. Sonar is built for a different consumer: an agent (or a human) that lives on the machine and only needs to know *what changed*, in plain language, at a cost of nothing when nothing is wrong.

## What it detects

- **Failed units** — a baseline service enters `failed` state
- **Down units** — a baseline service is installed but not running
- **Missing units** — a baseline service no longer exists at all
- **Timer starvation** — a baseline timer stopped firing: its last trigger plus its interval (plus grace) is in the past, and the machine was up long enough that it should have fired
- **Recovery** — a previously announced condition clears

One deliberate asymmetry: bad news waits, good news doesn't. A new condition must persist across two cache generations (roughly five minutes) before it is announced — crash-loops and boot flicker never reach you. Recovery announces immediately.

What it does not detect, honestly: a service that is running but deadlocked internally is invisible to systemd, and therefore to Sonar. Hung-but-alive detection is out of scope.

## What it never does

- Notify on a schedule — output is transitions-only
- Nag — a condition is announced once per session, then re-surfaced at most every 4 hours while it persists (same-day reminders for long-lived sessions whose memory of the first line may have scrolled away); recovery silences it completely
- Cry wolf at boot — nothing is reportable within the boot grace window, and timer misses are only counted when the machine's uptime covers the whole miss window
- Block on systemctl — systemd state is cached (TTL 5 minutes). A cache-warm hook run costs under a millisecond of reading; once per TTL the refresh happens inline and costs one batched `systemctl show` (tens of milliseconds). If systemctl itself hangs or fails, the cache serves stale and the watchdog degrades to silence — never to cost, never to false alarms
- Leak — everything Sonar writes lives in two XDG directories and either expires or is rewritten whole. The state dir is safe to delete wholesale at any time

## Install

Requires: Linux with systemd (user units), Python 3.11+.

```
make install
sonar baseline snapshot --write
```

Then curate `~/.config/sonar/baseline.toml`: prune experiment debris, trim timers you don't care about, adjust grace periods. The baseline is yours — Sonar only knows what you tell it to expect.

After any intentional change to the machine's services:

```
sonar baseline reanchor
```

## Usage

```
sonar status              # current diff state, cache age, confirmed conditions
sonar baseline snapshot   # print a fresh baseline candidate to stdout
sonar baseline snapshot --write   # write it (refuses overwrite without --force)
sonar baseline reanchor   # force re-snapshot after intentional changes
```

The hook core (`sonar-state.py`) reads a JSON hook payload on stdin and writes one plain-text line on stdout — or nothing. That line is the entire contract; per-agent adapters translate it into whatever envelope the host agent expects. Ships with a Devin CLI adapter (`adapters/devin/sonar-state.sh`); adding a new agent means writing one thin shell wrapper, nothing more.

### Baseline format

```toml
[settings]
ignore = ["tmp-experiment"]   # substrings; matching units are never reported
# boot_grace = 600            # overrides SONAR_BOOT_GRACE for this machine
# timer_grace = 3600          # default slack for timers without explicit grace

[units]
"backup-agent.service" = {}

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
| `SONAR_RESEND_INTERVAL` | `14400` | seconds before a persistent condition is re-announced within a session (4h — same-day reminders) |
| `SONAR_TOLD_TTL_DAYS` | `14` | days before an untouched per-session told-file is reaped |
| `SONAR_STATE_DIR` | `~/.local/state/sonar` | evidence: cache, confirmations, told-state |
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

## License

MIT — see [LICENSE](LICENSE).
