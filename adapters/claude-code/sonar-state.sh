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

# Resolve the core: repo layout when running from a checkout, installed
# location otherwise. SONAR_HOME overrides both.
if [ -f "$(dirname "$0")/../../src/sonar-state.py" ]; then
  SONAR_SRC="$(cd "$(dirname "$0")/../../src" && pwd)"
else
  SONAR_SRC="${SONAR_HOME:-$HOME/.local/share/sonar}"
fi

line=$(printf '%s' "$input" | python3 "$SONAR_SRC/sonar-state.py" 2>/dev/null)

if [ -n "$line" ]; then
  printf '%s\n' "$line"
fi
exit 0
