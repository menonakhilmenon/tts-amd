#!/usr/bin/env bash
# Claude Code SessionStart/SessionEnd hook: track session lifecycle in the
# machine-wide agent registry (read by Ignis). Always exits 0.
set -uo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
INPUT="$(cat)"

EVT="$(jq -r '.hook_event_name // ""' <<<"$INPUT" 2>/dev/null)"
SID="$(jq -r '.session_id // ""' <<<"$INPUT" 2>/dev/null)"
CWD="$(jq -r '.cwd // ""' <<<"$INPUT" 2>/dev/null)"

STATUS=""
case "$EVT" in
    SessionStart) STATUS="running" ;;
    SessionEnd)   STATUS="ended" ;;
esac

# Launching with IGNIS_PRIVATE=1 marks the session hands-off from its first
# breath — hooks inherit the session's environment, so this is the one place
# that can catch the flag before anything has been spoken or recorded. The
# mark itself is durable and outlives the variable; `ignis private off`
# (or from another shell, agent-registry.sh private claude <sid> off) is the
# only thing that clears it.
if [ -n "$SID" ] && [ "$EVT" = "SessionStart" ] && [ "${IGNIS_PRIVATE:-}" = "1" ]; then
    "${REPO_DIR}/scripts/agent-registry.sh" private claude "$SID" on \
        >/dev/null 2>&1 || true
fi

if [ -n "$SID" ] && [ -n "$STATUS" ]; then
    "${REPO_DIR}/scripts/agent-registry.sh" upsert claude "$SID" \
        "dir=$CWD" "status=$STATUS" >/dev/null 2>&1 || true
fi

exit 0
