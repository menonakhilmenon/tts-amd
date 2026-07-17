#!/usr/bin/env bash
# Install the hands-free listener as a systemd user service. Idempotent.
# Stop with:    systemctl --user stop ignis-handsfree
# Disable with: systemctl --user disable --now ignis-handsfree
set -euo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"

mkdir -p "${HOME}/.config/systemd/user"
cat > "${HOME}/.config/systemd/user/ignis-handsfree.service" <<EOF
[Unit]
Description=Ignis hands-free listener (wake word + VAD conversation loop)
After=pipewire.service ignis-voicestack.service
Wants=ignis-voicestack.service

[Service]
ExecStart=${REPO_DIR}/ignis --handsfree
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now ignis-handsfree.service
echo "ignis-handsfree: $(systemctl --user is-active ignis-handsfree.service)"
