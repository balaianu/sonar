#!/usr/bin/env bash
# Devin UserPromptSubmit adapter for sonar.
# Translates sonar's plain-text stdout into devin's hookSpecificOutput
# envelope. stdin (the hook payload) passes through — it carries the
# session id the told-tracking keys on.

set -uo pipefail

input=$(cat)

# Skip task notifications (same pattern as the other hooks)
if echo "$input" | grep -q "<task-notification>"; then
  echo '{}'
  exit 0
fi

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
  escaped=$(printf '%s' "$line" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read().rstrip("\n")))')
  printf '{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","additionalContext":%s}}\n' "$escaped"
else
  echo '{}'
fi

# Debug log inside sonar's own state dir — the XDG invariant covers adapters
# too. Proved its worth the first time a hook silently didn't fire.
DBG="${SONAR_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/sonar}/hook-debug.log"
mkdir -p "$(dirname "$DBG")" 2>/dev/null
if [ -f "$DBG" ] && [ "$(stat -c%s "$DBG" 2>/dev/null || echo 0)" -gt 65536 ]; then
  tail -c 32768 "$DBG" > "$DBG.sonarcap" 2>/dev/null && mv "$DBG.sonarcap" "$DBG" 2>/dev/null
fi
echo "$(date -Iseconds) Sonar state fired (line=${line:+yes})" >> "$DBG" 2>/dev/null || true
exit 0
