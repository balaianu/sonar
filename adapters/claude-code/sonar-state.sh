#!/usr/bin/env bash
# Claude Code UserPromptSubmit adapter for sonar.
# Claude Code adds a hook's plain stdout to the session context on exit 0,
# so this adapter is the thinnest possible shell: the core's line IS the
# envelope. stdin (the hook payload) passes through — it carries the
# session id the told-tracking keys on.
#
# STATUS: command path mechanically tested (payload in, line out). Not yet
# verified inside a live Claude Code session — see README before relying on it.

set -uo pipefail

input=$(cat)

# Resolve the core. Order: installed layout relative to this adapter (the
# adapter always travels inside the share tree, so this survives any
# PREFIX), then repo layout for checkouts, then SONAR_HOME, then the
# default path. A wrong guess here is silent blindness — the hook fires,
# finds nothing, says nothing.
_self="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$_self/../../sonar-state.py" ]; then
  SONAR_SRC="$(cd "$_self/../.." && pwd)"
elif [ -f "$_self/../../src/sonar-state.py" ]; then
  SONAR_SRC="$(cd "$_self/../../src" && pwd)"
elif [ -n "${SONAR_HOME:-}" ] && [ -f "$SONAR_HOME/sonar-state.py" ]; then
  SONAR_SRC="$SONAR_HOME"
else
  SONAR_SRC="$HOME/.local/share/sonar"
fi

line=$(printf '%s' "$input" | python3 "$SONAR_SRC/sonar-state.py" 2>/dev/null)

if [ -n "$line" ]; then
  printf '%s\n' "$line"
fi
exit 0
