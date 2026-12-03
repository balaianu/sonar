#!/usr/bin/env python3
"""Sonar prompt hook — agent-neutral core.

Reads the agent's hook payload from stdin (best-effort JSON), emits one
plain-text service-state line on stdout — or nothing. Never raises,
never blocks: worst case is silence.

Contract: stdout IS the interface. Adapters translate envelopes.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
import sonar_lib


def main() -> None:
    try:
        raw = sys.stdin.read(65536)
    except Exception:
        raw = ""
    session_id = "unknown"
    try:
        payload = json.loads(raw) if raw.strip() else {}
        session_id = (payload.get("session_id") or payload.get("sessionId")
                      or payload.get("conversation_id") or "unknown")
    except Exception:
        pass
    mode = os.environ.get("SONAR_MODE", "transitions")
    try:
        line = sonar_lib.sense(session_id, mode)
    except Exception:
        line = ""
    if line:
        sys.stdout.write(line + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
