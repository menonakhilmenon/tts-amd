#!/usr/bin/env bash
# Claude Code Notification hook: announce attention-needed events aloud.
# Purely observational — always exits 0. Gated by voicemode (in agentspeak).
set -uo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
INPUT="$(cat)"

MSG="$(jq -r '.message // ""' <<<"$INPUT" 2>/dev/null)"

if [ -n "$MSG" ]; then
    # Short status line — speak as-is, no LLM round-trip. setsid -f detaches
    # before this hook exits, so speech survives the claude process exiting.
    setsid -f "${REPO_DIR}/agentspeak" --raw -- "$MSG" \
        >/dev/null 2>&1 </dev/null
fi

exit 0
