#!/usr/bin/env bash
# Install the systemd user timer that runs Ignis's nightly dream — the
# end-of-day memory consolidation (scripts/ignis_memory.py dream) — at
# 03:30 local time. Persistent=true catches up after a night the machine
# was off.
#
#   scripts/install-dream-timer.sh              install + enable
#   scripts/install-dream-timer.sh --uninstall  disable + remove
set -euo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
UNIT_DIR="${HOME}/.config/systemd/user"

if [ "${1:-}" = "--uninstall" ]; then
    systemctl --user disable --now ignis-dream.timer 2>/dev/null || true
    rm -f "${UNIT_DIR}/ignis-dream.service" "${UNIT_DIR}/ignis-dream.timer"
    systemctl --user daemon-reload
    echo "ignis-dream timer removed."
    exit 0
fi

mkdir -p "$UNIT_DIR"

cat > "${UNIT_DIR}/ignis-dream.service" <<EOF
[Unit]
Description=Ignis nightly memory consolidation (dream)

[Service]
Type=oneshot
# The dream reaches the cloud model through scripts/llm.sh, which needs
# the opencode binary — user services get a bare PATH.
Environment="PATH=/usr/local/bin:/usr/bin:/bin:%h/.local/bin:%h/.opencode/bin:/home/linuxbrew/.linuxbrew/bin"
ExecStart=/usr/bin/python3 ${REPO_DIR}/scripts/ignis_memory.py dream
EOF

cat > "${UNIT_DIR}/ignis-dream.timer" <<EOF
[Unit]
Description=Run Ignis's dream nightly at 03:30

[Timer]
OnCalendar=*-*-* 03:30:00
Persistent=true
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now ignis-dream.timer
echo "Installed. Next run:"
systemctl --user list-timers ignis-dream.timer --no-pager || true
