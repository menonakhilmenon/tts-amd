#!/usr/bin/env bash
# Claude Code Stop hook: speak a summarized version of the assistant's reply.
# Purely observational — always exits 0, never blocks the session.
# Gated by `voicemode on|off` (checked inside agentspeak).
set -uo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
INPUT="$(cat)"

printf '[%s] stop-hook fired: %s\n' "$(date '+%F %T')" "$(jq -c '{session_id, has_msg: (.last_assistant_message != null)}' <<<"$INPUT" 2>/dev/null)" >> "${REPO_DIR}/.voice/claude-hook.log"

TEXT="$(jq -r '.last_assistant_message // ""' <<<"$INPUT" 2>/dev/null)"

# Fallback for older payloads: pull last assistant text from the transcript.
if [ -z "$TEXT" ]; then
    TRANSCRIPT="$(jq -r '.transcript_path // ""' <<<"$INPUT" 2>/dev/null)"
    if [ -n "$TRANSCRIPT" ] && [ -f "$TRANSCRIPT" ]; then
        TEXT="$(jq -rs '[.[] | select(.type == "assistant") | .message.content[]? | select(.type == "text") | .text] | last // ""' "$TRANSCRIPT" 2>/dev/null)"
    fi
fi

# Record the session in the machine-wide agent registry (read by Ignis).
SID="$(jq -r '.session_id // ""' <<<"$INPUT" 2>/dev/null)"
CWD="$(jq -r '.cwd // ""' <<<"$INPUT" 2>/dev/null)"
if [ -n "$SID" ]; then
    "${REPO_DIR}/scripts/agent-registry.sh" upsert claude "$SID" \
        "dir=$CWD" "status=idle" "last_message=${TEXT:0:400}" >/dev/null 2>&1 || true
fi

if [ -n "$TEXT" ]; then
    # setsid -f guarantees the child is detached into its own session before
    # this hook exits — speech must survive the claude process exiting (-p mode),
    # and claude kills the hook's process group as soon as it stops.
    setsid -f "${REPO_DIR}/agentspeak" --source "claude code" -- "$TEXT" \
        >/dev/null 2>&1 </dev/null
fi

exit 0
