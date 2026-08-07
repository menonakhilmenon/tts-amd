#!/usr/bin/env bash
# Install the browser front-end server (scripts/ignis-web.py) as a systemd
# user service. Idempotent. Run by install.sh's service stage since the
# browser became the primary listen path (2026-08-07); before that it was a
# manual, additive step taken after acoustic validation of the web path
# (docs/web-migration.md phase 6).
#
# It does NOT touch ignis-handsfree.service either way: the desktop listener
# was retired separately and deliberately, and install.sh no longer installs
# it. Rolling back is a manual `scripts/install-handsfree.sh`.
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
# The presence flag (~/.config/voicemode/enabled) says "a browser page is
# open, speak freely" and the server owns it. lifespan() clears it on a
# clean exit, but not when the process is SIGKILLed — and a flag that
# outlives its server tells every hook on the machine to keep talking to an
# empty room, indefinitely, with nothing to say why. systemd runs
# ExecStopPost even after a kill, so this is the backstop the server itself
# cannot be. (The server also reclaims a stale flag at startup by checking
# the pid it writes inside; belt and braces, because neither alone covers a
# hard power loss followed by a boot with no page open.)
ExecStopPost=/bin/rm -f %h/.config/voicemode/enabled
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now ignis-web.service
echo "ignis-web: $(systemctl --user is-active ignis-web.service)"
