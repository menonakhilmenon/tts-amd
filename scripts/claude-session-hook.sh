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

if [ -n "$SID" ] && [ -n "$STATUS" ]; then
    "${REPO_DIR}/scripts/agent-registry.sh" upsert claude "$SID" \
        "dir=$CWD" "status=$STATUS" >/dev/null 2>&1 || true
fi

exit 0
