#!/usr/bin/env bash
# Fires a scheduled reminder (spawned by do_reminder via a transient
# systemd-run timer): speaks it (--force: a reminder outranks the
# voicemode toggle) and pushes to the phone in case he's away.
set -uo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
TEXT="${1:-this is the reminder you asked for.}"

"${REPO_DIR}/agentspeak" --force --raw --source ignis -- \
    "Sir — a reminder: ${TEXT}" || true
bash "${REPO_DIR}/scripts/notify-phone.sh" "Ignis reminder" "${TEXT}" || true
