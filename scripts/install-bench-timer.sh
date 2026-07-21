#!/usr/bin/env bash
# Hourly latency bench (bench-voice.sh) as a systemd user timer.
# The bench is the only latency-regression tripwire — it silently died
# on 2026-07-18 07:40 (it was an overnight-session loop, never a unit)
# and three days of tuning went unmeasured. Fully silent (renders TTS
# to a file), but it DOES warm ollama models, so it must never fire
# during game mode: ExecCondition skips while gamemode.state exists.
set -euo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
UNIT_DIR="${HOME}/.config/systemd/user"
mkdir -p "$UNIT_DIR"

cat > "${UNIT_DIR}/ignis-bench.service" <<EOF
[Unit]
Description=Voice-pipeline latency bench (skipped during game mode)

[Service]
Type=oneshot
ExecCondition=/bin/sh -c '! test -f ${REPO_DIR}/.voice/gamemode.state'
ExecStart=/usr/bin/bash ${REPO_DIR}/scripts/bench-voice.sh
EOF

cat > "${UNIT_DIR}/ignis-bench.timer" <<EOF
[Unit]
Description=Hourly voice-pipeline latency bench

[Timer]
OnCalendar=*-*-* *:20:00
Persistent=false

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now ignis-bench.timer
systemctl --user list-timers ignis-bench.timer --no-pager
