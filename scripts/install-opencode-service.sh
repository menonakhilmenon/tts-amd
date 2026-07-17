#!/usr/bin/env bash
# Supervise the shared opencode server (port 4096) as a systemd user
# service with a health/latency watchdog timer. Idempotent. Replaces the
# lazily-nohup'd server llm.sh used to spawn (that one degraded over days
# with no supervision — event-listener leak).
#
# Stop:    systemctl --user stop opencode-server
# Disable: systemctl --user disable --now opencode-server opencode-health.timer
set -euo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
PORT="${OPENCODE_PORT:-4096}"
OPENCODE_BIN="$(command -v opencode)"
[ -n "$OPENCODE_BIN" ] || { echo "opencode binary not found in PATH" >&2; exit 1; }

mkdir -p "${HOME}/.config/systemd/user"

cat > "${HOME}/.config/systemd/user/opencode-server.service" <<EOF
[Unit]
Description=Shared OpenCode server for the voice pipeline (port ${PORT})

[Service]
# OPENCODE_TTS_DISABLE: this server handles our own summarize/ignisify
# calls — the voice plugin must not speak those (infinite loop otherwise).
# WorkingDirectory is LOAD-BEARING: opencode is project-scoped, and served
# from \$HOME (systemd's default cwd) it silently returns EMPTY turns for
# every request — no error anywhere. Serve from the repo, like every
# shell invocation always has. bash -l for the login-shell PATH.
Environment=OPENCODE_TTS_DISABLE=1
WorkingDirectory=${REPO_DIR}
ExecStart=/usr/bin/bash -lc 'exec ${OPENCODE_BIN} serve --port ${PORT}'
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

cat > "${HOME}/.config/systemd/user/opencode-health.service" <<EOF
[Unit]
Description=OpenCode server health/latency watchdog

[Service]
Type=oneshot
ExecStart=${REPO_DIR}/scripts/opencode-health.sh
EOF

cat > "${HOME}/.config/systemd/user/opencode-health.timer" <<EOF
[Unit]
Description=Run the OpenCode health watchdog every 10 minutes

[Timer]
OnCalendar=*:0/10
Persistent=false

[Install]
WantedBy=timers.target
EOF

# Take over from any unsupervised nohup'd server holding the port.
pkill -f "opencode serv[e] --port ${PORT}" 2>/dev/null || true
sleep 1

systemctl --user daemon-reload
systemctl --user enable --now opencode-server.service
systemctl --user enable --now opencode-health.timer
sleep 2
echo "opencode-server:  $(systemctl --user is-active opencode-server.service)"
echo "health timer:     $(systemctl --user is-active opencode-health.timer)"
curl -sf --max-time 10 "http://localhost:${PORT}/global/health" >/dev/null \
    && echo "health endpoint: ok" || echo "health endpoint: NOT RESPONDING YET (server may still be starting)"
