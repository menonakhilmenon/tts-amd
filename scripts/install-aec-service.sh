#!/usr/bin/env bash
# Install system echo cancellation (scripts/ignis-aec.py) as a systemd user
# service: every app plays through ignis_aec_sink and records from
# ignis_aec_source, so the mic hears the room minus what this PC plays
# (games, videos, Ignis himself). Idempotent.
#
# Stop with:    systemctl --user stop ignis-aec      (unloads; real devices default)
# Disable with: systemctl --user disable --now ignis-aec
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

mkdir -p "${HOME}/.config/systemd/user"
cat > "${HOME}/.config/systemd/user/ignis-aec.service" <<UNIT
[Unit]
Description=Ignis system echo cancellation (mic minus what the PC plays)
After=pipewire-pulse.service wireplumber.service
Wants=pipewire-pulse.service
# A pipewire-pulse restart drops the module and ends 'pactl subscribe':
# restart with it.
PartOf=pipewire-pulse.service

[Service]
ExecStart=/usr/bin/python3 ${REPO_DIR}/scripts/ignis-aec.py serve
ExecStopPost=/usr/bin/python3 ${REPO_DIR}/scripts/ignis-aec.py off
Restart=always
RestartSec=3

[Install]
WantedBy=default.target pipewire-pulse.service
UNIT
systemctl --user daemon-reload
systemctl --user enable --now ignis-aec.service
echo "ignis-aec: $(systemctl --user is-active ignis-aec.service)"
