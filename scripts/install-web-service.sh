#!/usr/bin/env bash
# Install the browser front-end server (scripts/ignis-web.py) as a systemd
# user service. Idempotent. This is additive: it does NOT touch or disable
# ignis-handsfree.service — retiring the desktop listener is a separate,
# deliberate step the user takes after acoustic validation of the web path
# (docs/web-migration.md phase 6).
#
# Stop with:    systemctl --user stop ignis-web
# Disable with: systemctl --user disable --now ignis-web
set -euo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
PYTHON="${REPO_DIR}/.venv/bin/python"
SERVER="${REPO_DIR}/scripts/ignis-web.py"

mkdir -p "${HOME}/.config/systemd/user"
cat > "${HOME}/.config/systemd/user/ignis-web.service" <<EOF
[Unit]
Description=Ignis web front-end server (browser mic/speaker bridge)
After=pipewire.service ignis-voicestack.service
Wants=ignis-voicestack.service

[Service]
ExecStart=${PYTHON} ${SERVER}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now ignis-web.service
echo "ignis-web: $(systemctl --user is-active ignis-web.service)"
