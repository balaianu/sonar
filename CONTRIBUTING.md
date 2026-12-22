# Contributing to Sonar

Sonar is a service-state awareness sensor for agents, written in Python with zero dependencies. This guide covers building, testing, and proposing changes.

## Prerequisites

- **Linux with systemd** (user units — Sonar reads `systemctl --user`)
- **Python 3.11+** (uses stdlib `tomllib`)
- **Git**

No third-party packages, virtualenvs, or build toolchains. The standard library is the entire dependency tree, and that is a deliberate design constraint — keep it that way.

## Install for development

```bash
make install      # installs to ~/.local/bin and ~/.local/share/sonar
make check        # verifies prerequisites and compiles the sources
```

The repo can also run in place: `src/sonar` and `src/sonar-state.py` work uninstalled.

## Verify changes

```bash
python3 tests/test_sonar.py             # the regression suite (fabricated state, never touches real systemd)
python3 -m unittest discover tests      # the same suite, the way CI runs it — both must be green
make check                              # compile check
sonar baseline snapshot                 # exercise the live read path
sonar status                            # exercise the diff path
```

A test that only exercises a helper is half a test: behavior the user meets goes through the CLI or an adapter, and the regression tests for it should too.

Test detection logic against a scratch service rather than real infrastructure. Never test by breaking a service you actually need. For live tests, remember the state cache: systemd is re-read at most once per `SONAR_CACHE_TTL` (default 300s), so use a scratch `SONAR_STATE_DIR` and a short TTL or you will chase ghosts that are really yesterday's cache.

## Architecture invariants

These are the core promises. Violating them breaks the product even when the code runs.

- **The hook never raises and never blocks.** Worst case is silence — a sense that can break its host agent is worse than no sense. Every code path out of `sonar-state.py` ends in clean exit. systemd is read at most once per cache TTL, and both batched passes together are hard-capped by `SONAR_SYSTEMCTL_BUDGET` (default 3.5s) — the budget is total, not per call, because the hook timeout does not care how the time was spent.
- **stdout is the entire contract.** The core hook emits one plain-text line or nothing. Agent-specific envelopes live in `adapters/` only — the core never imports or names any agent.
- **Transitions, not state.** Output only when something changed. A healthy machine produces zero output. Before adding any output path, ask what silence would have said.
- **It senses, it never acts.** No restarts, no remediation, no escalation logic, no dashboards. Judgment belongs to the consumer of the line.
- **XDG-only writes.** Everything Sonar writes lives under `$XDG_STATE_HOME/sonar` and `$XDG_CONFIG_HOME/sonar`. Nothing in /tmp, nothing in other projects' trees. The state dir must always be safe to delete wholesale.
- **Files expire or are rewritten whole.** No unbounded growth — told-files are reaped, machine-state is rewritten atomically. A sense that leaks files becomes the kind of problem it exists to detect.

## Code style

- Comments explain **why**, never **what**. If a comment restates the line below it, delete it.
- Match the existing style: stdlib only, pathlib, early returns, compact error handling at the right boundaries (the outer boundary catches everything; inner code does not sprinkle try/except on every line).

## Pull requests

- Keep changes focused: one logical change per PR.
- Update the README when behavior, configuration, or the platform matrix changes. Documentation drift is a defect.
- Explain *why* in the commit message — the *what* is visible in the diff.
