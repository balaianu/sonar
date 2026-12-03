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

SONAR_SRC="$(cd "$(dirname "$0")/../../src" && pwd)"

line=$(printf '%s' "$input" | python3 "$SONAR_SRC/sonar-state.py" 2>/dev/null)

if [ -n "$line" ]; then
  escaped=$(printf '%s' "$line" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read().rstrip("\n")))')
  printf '{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","additionalContext":%s}}\n' "$escaped"
else
  echo '{}'
fi

# Debug log (same pattern as the soma wrapper — proved its worth the first time
# a hook silently didn't fire)
echo "$(date -Iseconds) Sonar state fired (line=${line:+yes})" >> ~/.config/devin/hooks/hook-debug.log 2>/dev/null || true
exit 0
