#!/usr/bin/env bash
# notify-phone.sh "<title>" "<message>" — push a notification to akhil's
# phone. Tries KDE Connect first (if a device is paired and reachable),
# then ntfy (topic in ~/.config/voicemode/ntfy-topic; install the ntfy
# app and subscribe to the same topic). Silently a no-op when neither is
# configured — callers never need to care.
#
# One-time ntfy setup:
#   echo "ignis-$(openssl rand -hex 8)" > ~/.config/voicemode/ntfy-topic
#   # then subscribe to that topic in the ntfy phone app
# Topic names on the public ntfy.sh server are guessable-by-design: use a
# long random one, or point NTFY_SERVER at a self-hosted instance.
set -uo pipefail

TITLE="${1:-Ignis}"
MSG="${2:-}"
[ -n "$MSG" ] || exit 0

LOG="/var/mnt/hdd/tts-amd/.voice/notify-phone.log"
# Rotate by rename, never truncate (ntfs3); one previous generation.
[ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 2000000 ] && mv -f "$LOG" "$LOG.1" 2>/dev/null || true
NTFY_SERVER="${NTFY_SERVER:-https://ntfy.sh}"
TOPIC_FILE="${HOME}/.config/voicemode/ntfy-topic"

# KDE Connect: ping every reachable paired device.
if command -v kdeconnect-cli >/dev/null 2>&1; then
    ids="$(kdeconnect-cli --list-available --id-only 2>/dev/null)"
    if [ -n "$ids" ]; then
        ok=0
        while read -r id; do
            [ -n "$id" ] || continue
            kdeconnect-cli -d "$id" --ping-msg "${TITLE}: ${MSG}" \
                >/dev/null 2>&1 && ok=1
        done <<<"$ids"
        if [ "$ok" -eq 1 ]; then
            printf '[%s] kdeconnect: %s\n' "$(date '+%F %T')" "${MSG:0:80}" >> "$LOG"
            exit 0
        fi
    fi
fi

# ntfy fallback.
if [ -s "$TOPIC_FILE" ]; then
    TOPIC="$(head -1 "$TOPIC_FILE" | tr -d '[:space:]')"
    if [ -n "$TOPIC" ]; then
        curl -sf --max-time 10 -H "Title: ${TITLE}" -d "$MSG" \
            "${NTFY_SERVER}/${TOPIC}" >/dev/null 2>&1 \
            && printf '[%s] ntfy: %s\n' "$(date '+%F %T')" "${MSG:0:80}" >> "$LOG"
    fi
fi
exit 0
