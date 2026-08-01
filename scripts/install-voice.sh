#!/usr/bin/env bash
# Idempotent installer for the voice <-> coding-agent integrations that live
# OUTSIDE this repo: Claude Code hooks, the OpenCode plugin, the KDE global
# hotkey, and the ydotoold user service. Safe to re-run.
set -euo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"

# NOTE: the Stop hook is deliberately SYNCHRONOUS (no "async") — it can
# return {"decision":"block"} to deliver Ignis inbox relays into the
# session, and async hook output is discarded. It stays fast: speech is
# detached inside the script. Hooks are snapshotted at session start, so
# already-running sessions keep the old behavior until restarted.
echo "== Claude Code hooks (global ~/.claude/settings.json)"
SETTINGS="${HOME}/.claude/settings.json"
[ -f "$SETTINGS" ] || echo '{}' > "$SETTINGS"
cp "$SETTINGS" "${SETTINGS}.bak-voice"
jq --arg stop "${REPO_DIR}/scripts/claude-stop-hook.sh" \
   --arg notif "${REPO_DIR}/scripts/claude-notification-hook.sh" \
   --arg sess "${REPO_DIR}/scripts/claude-session-hook.sh" '
  .hooks = ((.hooks // {}) + {
    "Stop": [{"hooks": [{"type": "command", "command": $stop, "timeout": 20}]}],
    "Notification": [{"matcher": "permission_prompt|idle_prompt|agent_needs_input",
                      "hooks": [{"type": "command", "command": $notif, "async": true, "timeout": 120}]}],
    "SessionStart": [{"hooks": [{"type": "command", "command": $sess, "async": true, "timeout": 30}]}],
    "SessionEnd": [{"hooks": [{"type": "command", "command": $sess, "async": true, "timeout": 30}]}]
  })' "$SETTINGS" > "${SETTINGS}.tmp" && mv "${SETTINGS}.tmp" "$SETTINGS"
echo "   installed (backup at ${SETTINGS}.bak-voice)"

echo "== OpenCode plugin (global ~/.config/opencode/plugin/)"
mkdir -p "${HOME}/.config/opencode/plugin"
ln -sf "${REPO_DIR}/opencode-plugin/voice.js" "${HOME}/.config/opencode/plugin/voice.js"
echo "   symlinked voice.js"

echo "== ydotoold user service (keystroke injection for hotkey typing)"
mkdir -p "${HOME}/.config/systemd/user"
cat > "${HOME}/.config/systemd/user/ydotoold.service" <<'EOF'
[Unit]
Description=ydotool user daemon (virtual uinput keyboard)

[Service]
ExecStart=/usr/bin/ydotoold
Restart=on-failure

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now ydotoold.service
echo "   service active: $(systemctl --user is-active ydotoold.service)"

echo "== KDE global hotkey (Meta+Alt+V -> listen --toggle --type --notify)"
mkdir -p "${HOME}/.local/share/applications"
cat > "${HOME}/.local/share/applications/net.local.voice-listen.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Voice Input Toggle
Comment=Toggle mic recording; transcription is typed into the focused window
Exec=${REPO_DIR}/listen --toggle --type --notify
X-KDE-Shortcuts=Meta+Alt+V
NoDisplay=true
StartupNotify=false
Terminal=false
EOF
if command -v kbuildsycoca6 >/dev/null 2>&1; then
    kbuildsycoca6 2>/dev/null || true
    echo "   desktop file written; shortcut registers live via ksycoca"
else
    echo "   WARNING: kbuildsycoca6 not found -- this is not KDE, so X-KDE-Shortcuts"
    echo "            is ignored and NO hotkey was registered. Bind the Exec= line"
    echo "            above in your desktop's own shortcut settings."
    echo "            See docs/installation.md#hotkeys-on-non-kde-desktops"
fi

echo "== KDE global hotkey (Meta+Alt+I -> ignis --toggle)"
cat > "${HOME}/.local/share/applications/net.local.ignis.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Ignis Voice Controller
Comment=Toggle recording; the transcript is handled by the Ignis agent controller
Exec=${REPO_DIR}/ignis --toggle
X-KDE-Shortcuts=Meta+Alt+I
NoDisplay=true
StartupNotify=false
Terminal=false
EOF
if command -v kbuildsycoca6 >/dev/null 2>&1; then
    kbuildsycoca6 2>/dev/null || true
    echo "   desktop file written; shortcut registers live via ksycoca"
else
    echo "   WARNING: kbuildsycoca6 not found -- this is not KDE, so X-KDE-Shortcuts"
    echo "            is ignored and NO hotkey was registered. Bind the Exec= line"
    echo "            above in your desktop's own shortcut settings."
    echo "            See docs/installation.md#hotkeys-on-non-kde-desktops"
fi

echo "== Ignis controller state"
mkdir -p "${REPO_DIR}/.voice/agents/registry" "${REPO_DIR}/.voice/agents/jobs"
mkdir -p "${HOME}/.config/voicemode"
if [ ! -f "${HOME}/.config/voicemode/projects" ]; then
    printf 'tts-amd\t%s\n' "${REPO_DIR}" > "${HOME}/.config/voicemode/projects"
    echo "   seeded ~/.config/voicemode/projects (name<TAB>dir per line)"
fi

echo "== voicemode default"
"${REPO_DIR}/voicemode" on

echo
echo "Done. Validate with: scripts/validate-voice.sh"
