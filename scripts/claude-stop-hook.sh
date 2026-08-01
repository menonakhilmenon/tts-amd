#!/usr/bin/env bash
# Claude Code Stop hook: speak a summarized version of the assistant's reply,
# record it in the agent registry, and deliver any Ignis inbox message for
# this session by BLOCKING the stop (the reason text is fed back to the
# session, which continues working on it — the only injection point a hook
# gets). Must be registered SYNCHRONOUSLY (not async) or the block JSON is
# ignored. Fast path only: speech is detached, everything else is jq.
# Gated by `voicemode on|off` (checked inside agentspeak).
set -uo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
# Rotate by rename, never truncate (ntfs3); one previous generation.
[ "$(stat -c%s "${REPO_DIR}/.voice/claude-hook.log" 2>/dev/null || echo 0)" -gt 2000000 ] && mv -f "${REPO_DIR}/.voice/claude-hook.log" "${REPO_DIR}/.voice/claude-hook.log.1" 2>/dev/null || true
INBOX_DIR="${REPO_DIR}/.voice/agents/inbox"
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
# last_reply is the durable copy of the actual reply — last_message gets
# clobbered by the Notification hook ("waiting for your input").
SID="$(jq -r '.session_id // ""' <<<"$INPUT" 2>/dev/null)"
CWD="$(jq -r '.cwd // ""' <<<"$INPUT" 2>/dev/null)"
if [ -n "$SID" ]; then
    "${REPO_DIR}/scripts/agent-registry.sh" upsert claude "$SID" \
        "dir=$CWD" "status=idle" "last_message=${TEXT:0:400}" \
        "last_reply=${TEXT:0:1500}" >/dev/null 2>&1 || true
fi

if [ -n "$TEXT" ]; then
    # setsid -f guarantees the child is detached into its own session before
    # this hook exits — speech must survive the claude process exiting (-p mode),
    # and claude kills the hook's process group as soon as it stops.
    setsid -f "${REPO_DIR}/agentspeak" --source "claude code" -- "$TEXT" \
        >/dev/null 2>&1 </dev/null
fi

# Ignis inbox: a queued relay for this session is delivered exactly once —
# consume the file FIRST (no re-delivery loop even via stop_hook_active),
# then block the stop with the message as the reason.
MSG_FILE="${INBOX_DIR}/claude-${SID//\//_}.json"
if [ -n "$SID" ] && [ -s "$MSG_FILE" ]; then
    MSG="$(jq -r '.text // ""' "$MSG_FILE" 2>/dev/null)"
    rm -f "$MSG_FILE"
    if [ -n "$MSG" ]; then
        printf '[%s] inbox delivered to %s: %s\n' "$(date '+%F %T')" "$SID" "${MSG:0:120}" >> "${REPO_DIR}/.voice/claude-hook.log"
        "${REPO_DIR}/scripts/agent-registry.sh" upsert claude "$SID" \
            "status=running" "last_message=(acting on a relayed instruction)" \
            >/dev/null 2>&1 || true
        jq -n --arg reason "The user (akhil) sends this instruction via the Ignis voice controller: ${MSG}
Act on it now as part of this session's work, then finish your turn as usual." \
            '{decision: "block", reason: $reason}'
        exit 0
    fi
fi

exit 0
