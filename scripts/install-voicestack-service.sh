#!/usr/bin/env bash
# Install ignis-voicestack.service: brings up ollama (port 8000, on the
# HOST -- ollama.sh nohups $HOME/.local/bin/ollama, there is no distrobox
# wrapper on that path) at login/boot, with retries while the network and
# the container settle. Idempotent.
#
# Before this unit existed the stack needed a manual `ollama.sh start`
# after every reboot (discovered 2026-07-17), leaving hands-free up but
# brainless. ignis-handsfree orders itself after this unit.
set -euo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"

mkdir -p "${HOME}/.config/systemd/user"
cat > "${HOME}/.config/systemd/user/ignis-voicestack.service" <<EOF
[Unit]
Description=Ignis voice stack (Ollama)

[Service]
Type=oneshot
RemainAfterExit=yes
# Retry while podman/network come up early in the session.
ExecStart=/usr/bin/bash -c 'for i in \$(seq 1 12); do \\
    "${REPO_DIR}/scripts/ollama.sh" start && \\
    curl -sf --max-time 5 http://localhost:8000/api/version >/dev/null && exit 0; \\
    sleep 10; done; exit 1'
TimeoutStartSec=300

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable ignis-voicestack.service
# Start it now only if ollama isn't already up (avoid a redundant cycle).
if ! curl -sf --max-time 3 http://localhost:8000/api/version >/dev/null 2>&1; then
    systemctl --user start ignis-voicestack.service
fi
echo "ignis-voicestack: $(systemctl --user is-enabled ignis-voicestack.service), ollama: $(curl -sf --max-time 5 http://localhost:8000/api/version >/dev/null 2>&1 && echo up || echo down)"
