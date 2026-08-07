#!/usr/bin/env bash
# Claude Code Notification hook: announce attention-needed events aloud.
# Purely observational — always exits 0. Gated by voicemode (in agentspeak).
set -uo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
INPUT="$(cat)"

MSG="$(jq -r '.message // ""' <<<"$INPUT" 2>/dev/null)"

# Mark the session as waiting for input in the agent registry (read by Ignis).
SID="$(jq -r '.session_id // ""' <<<"$INPUT" 2>/dev/null)"
CWD="$(jq -r '.cwd // ""' <<<"$INPUT" 2>/dev/null)"

# Privacy mark — see scripts/agent-registry.sh. A private session still
# reports that it is BLOCKED (the panel is the user's own board and should
# say so), but not what it is blocked on, and never aloud.
PRIV_FILE="${REPO_DIR}/.voice/agents/private/claude-${SID//\//_}"
PRIVATE=0
[ -n "$SID" ] && [ -e "$PRIV_FILE" ] && PRIVATE=1

if [ -n "$SID" ] && [ "$PRIVATE" -eq 1 ]; then
    "${REPO_DIR}/scripts/agent-registry.sh" upsert claude "$SID" \
        "dir=$CWD" "status=needs_input" >/dev/null 2>&1 || true
elif [ -n "$SID" ]; then
    "${REPO_DIR}/scripts/agent-registry.sh" upsert claude "$SID" \
        "dir=$CWD" "status=needs_input" "last_message=${MSG:0:400}" >/dev/null 2>&1 || true
fi

if [ -n "$MSG" ] && [ "$PRIVATE" -eq 0 ]; then
    # Short status line — speak as-is, no LLM round-trip. setsid -f detaches
    # before this hook exits, so speech survives the claude process exiting.
    setsid -f "${REPO_DIR}/agentspeak" --raw -- "$MSG" \
        >/dev/null 2>&1 </dev/null
fi

exit 0
