#!/usr/bin/env bash
# Automated end-to-end validation of the voice <-> coding-agent pipeline.
#
#   scripts/validate-voice.sh            run all checks
#   scripts/validate-voice.sh --quick    skip the slow agent round-trips
#
# Covers: TTS -> WAV, WAV -> STT round-trip, virtual-mic loopback through
# `listen`, agentspeak summarize+speak, Claude Code Stop hook (simulated +
# real), OpenCode plugin (real), plugin recursion guard, voice REPL
# once-mode, hotkey registration, and daemon health.
set -uo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
VOICE_DIR="${REPO_DIR}/.voice"
SCRATCH="$(mktemp -d)"
QUICK=0
[ "${1:-}" = "--quick" ] && QUICK=1

PASS=0
FAIL=0
declare -a FAILURES=()

ok()   { PASS=$((PASS+1)); printf '  \033[32mPASS\033[0m %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); FAILURES+=("$1: $2"); printf '  \033[31mFAIL\033[0m %s — %s\n' "$1" "$2"; }
section() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

wav_peak() {
    python3 - "$1" <<'EOF'
import sys, wave, struct
try:
    w = wave.open(sys.argv[1]); n = w.getnframes()
    s = struct.unpack(f"<{n}h", w.readframes(n)) if n else []
    print(max((abs(x) for x in s), default=0))
except Exception:
    print(-1)
EOF
}

# Fuzzy word-overlap between expected and actual transcription (0-100).
match_score() {
    python3 - "$1" "$2" <<'EOF'
import sys, re
norm = lambda t: set(re.sub(r"[^a-z ]", "", t.lower()).split())
a, b = norm(sys.argv[1]), norm(sys.argv[2])
print(int(100 * len(a & b) / max(len(a), 1)))
EOF
}

cleanup() {
    [ -n "${LOOP_MODULE:-}" ] && pactl unload-module "$LOOP_MODULE" 2>/dev/null
    rm -rf "$SCRATCH"
}
trap cleanup EXIT

cd "$REPO_DIR"
mkdir -p "$VOICE_DIR"

section "Daemons and services"
if curl -sf http://localhost:8000/api/tags >/dev/null 2>&1; then
    ok "ollama reachable on :8000"
else
    ./scripts/ollama.sh start-ollama >/dev/null 2>&1
    sleep 2
    curl -sf http://localhost:8000/api/tags >/dev/null 2>&1 \
        && ok "ollama started on :8000" || bad "ollama" "not reachable on :8000"
fi
systemctl --user is-active ydotoold.service >/dev/null 2>&1 \
    && ok "ydotoold user service active" || bad "ydotoold" "user service not active"

section "TTS -> WAV (Orpheus, silent)"
TTS_TEXT="The system check has completed successfully. All components are functioning."
# Generate inside the repo (the container only sees the repo dir), then copy.
rm -f "$VOICE_DIR/validate-tts.wav"
./scripts/dbox.sh run "MioTTS-Inference/.venv/bin/python orpheus/speak.py --no-play --text '${TTS_TEXT}' --output .voice/validate-tts.wav" >/dev/null 2>&1
cp "$VOICE_DIR/validate-tts.wav" "$SCRATCH/tts.wav" 2>/dev/null
if [ -s "$SCRATCH/tts.wav" ] && [ "$(wav_peak "$SCRATCH/tts.wav")" -gt 500 ]; then
    ok "TTS generated non-silent WAV"
else
    bad "TTS" "no or silent WAV produced"
fi

section "WAV -> STT round-trip (faster-whisper)"
STT_OUT="$(./transcribe "$SCRATCH/tts.wav" 2>/dev/null)"
SCORE="$(match_score "$TTS_TEXT" "$STT_OUT")"
if [ "${SCORE:-0}" -ge 60 ]; then
    ok "STT round-trip (match ${SCORE}%: \"${STT_OUT}\")"
else
    bad "STT" "round-trip match only ${SCORE}% (\"${STT_OUT}\")"
fi

section "Virtual-mic loopback through listen"
LOOP_MODULE="$(pactl load-module module-null-sink sink_name=voiceloop 2>/dev/null)"
if [ -z "$LOOP_MODULE" ]; then
    bad "loopback" "could not create null sink"
else
    MIC_PULSE_DEVICE=voiceloop.monitor ./listen --toggle >/dev/null 2>&1
    paplay --device=voiceloop "$SCRATCH/tts.wav" 2>/dev/null
    sleep 0.5
    LOOP_OUT="$(MIC_PULSE_DEVICE=voiceloop.monitor ./listen --toggle 2>/dev/null)"
    SCORE="$(match_score "$TTS_TEXT" "$LOOP_OUT")"
    if [ "${SCORE:-0}" -ge 60 ]; then
        ok "record->transcribe loopback (match ${SCORE}%: \"${LOOP_OUT}\")"
    else
        bad "loopback" "match only ${SCORE}% (\"${LOOP_OUT}\")"
    fi
    pactl unload-module "$LOOP_MODULE" 2>/dev/null
    LOOP_MODULE=""
fi

section "Physical microphone (informational)"
MIC_ID="$(wpctl inspect @DEFAULT_AUDIO_SOURCE@ 2>/dev/null | sed -n 's/^id \([0-9]*\),.*/\1/p')"
timeout 3 pw-record --target "${MIC_ID:-0}" --rate 16000 --channels 1 "$SCRATCH/mic.wav" 2>/dev/null
MIC_PEAK="$(wav_peak "$SCRATCH/mic.wav")"
if [ "${MIC_PEAK:-0}" -gt 50 ]; then
    ok "microphone captures live audio (peak ${MIC_PEAK})"
else
    printf '  \033[33mWARN\033[0m mic captured silence (peak %s) — check the hardware mute button on the Blue mic\n' "${MIC_PEAK:-?}"
fi

section "agentspeak (summarize + speak)"
./voicemode on >/dev/null
LOG_BEFORE="$(wc -l < "$VOICE_DIR/agentspeak.log" 2>/dev/null || echo 0)"
if ./agentspeak --source "validation" -- "The refactor is complete. I moved the parser into its own module and all 12 tests pass. Should I open a pull request?" >/dev/null 2>&1; then
    LOG_AFTER="$(wc -l < "$VOICE_DIR/agentspeak.log")"
    [ "$LOG_AFTER" -gt "$LOG_BEFORE" ] \
        && ok "agentspeak summarized and spoke ($(tail -1 "$VOICE_DIR/agentspeak.log" | cut -c30-90)…)" \
        || bad "agentspeak" "no log entry written"
else
    bad "agentspeak" "exited non-zero"
fi

section "voicemode gate"
./voicemode off >/dev/null
LOG_BEFORE="$(wc -l < "$VOICE_DIR/agentspeak.log")"
./agentspeak --source "validation" -- "This must not be spoken." >/dev/null 2>&1
LOG_AFTER="$(wc -l < "$VOICE_DIR/agentspeak.log")"
[ "$LOG_AFTER" -eq "$LOG_BEFORE" ] \
    && ok "voicemode off silences agentspeak" || bad "voicemode" "spoke while disabled"
./voicemode on >/dev/null

section "Claude Code Stop hook (simulated)"
LOG_BEFORE="$(wc -l < "$VOICE_DIR/agentspeak.log")"
echo '{"session_id":"validate","hook_event_name":"Stop","last_assistant_message":"Validation of the stop hook path is complete."}' \
    | ./scripts/claude-stop-hook.sh >/dev/null 2>&1
for _ in $(seq 1 60); do
    [ "$(wc -l < "$VOICE_DIR/agentspeak.log")" -gt "$LOG_BEFORE" ] && break
    sleep 1
done
[ "$(wc -l < "$VOICE_DIR/agentspeak.log")" -gt "$LOG_BEFORE" ] \
    && ok "simulated Stop hook spoke" || bad "stop-hook-sim" "no speech within 60s"

section "Claude Code Notification hook (simulated)"
LOG_BEFORE="$(wc -l < "$VOICE_DIR/agentspeak.log")"
echo '{"session_id":"validate","hook_event_name":"Notification","message":"Claude needs your permission to use Bash"}' \
    | ./scripts/claude-notification-hook.sh >/dev/null 2>&1
for _ in $(seq 1 30); do
    [ "$(wc -l < "$VOICE_DIR/agentspeak.log")" -gt "$LOG_BEFORE" ] && break
    sleep 1
done
[ "$(wc -l < "$VOICE_DIR/agentspeak.log")" -gt "$LOG_BEFORE" ] \
    && ok "simulated Notification hook spoke" || bad "notif-hook-sim" "no speech within 30s"

if [ "$QUICK" -eq 0 ]; then
    section "Claude Code Stop hook (real claude -p)"
    HOOK_BEFORE="$(wc -l < "$VOICE_DIR/claude-hook.log" 2>/dev/null || echo 0)"
    LOG_BEFORE="$(wc -l < "$VOICE_DIR/agentspeak.log")"
    claude -p "Reply with one short sentence: say that validation is running." --model haiku </dev/null >/dev/null 2>&1
    for _ in $(seq 1 90); do
        [ "$(wc -l < "$VOICE_DIR/agentspeak.log")" -gt "$LOG_BEFORE" ] && break
        sleep 1
    done
    HOOK_AFTER="$(wc -l < "$VOICE_DIR/claude-hook.log" 2>/dev/null || echo 0)"
    [ "$HOOK_AFTER" -gt "$HOOK_BEFORE" ] \
        && ok "real Stop hook fired" || bad "stop-hook-real" "hook did not fire"
    [ "$(wc -l < "$VOICE_DIR/agentspeak.log")" -gt "$LOG_BEFORE" ] \
        && ok "real Stop hook spoke" || bad "stop-hook-real" "no speech within 90s"

    section "OpenCode plugin (real opencode run)"
    LOG_BEFORE="$(wc -l < "$VOICE_DIR/agentspeak.log")"
    (cd "$SCRATCH" && opencode run -m zai-coding-plan/glm-5.1 --title "voice-validation" \
        "Reply with one short sentence: say that the plugin check is running." </dev/null >/dev/null 2>&1)
    for _ in $(seq 1 90); do
        grep -q "(opencode)" < <(tail -n +"$((LOG_BEFORE+1))" "$VOICE_DIR/agentspeak.log") && break
        sleep 1
    done
    tail -n +"$((LOG_BEFORE+1))" "$VOICE_DIR/agentspeak.log" | grep -q "(opencode)" \
        && ok "opencode plugin spoke" || bad "opencode-plugin" "no speech within 90s"

    section "Plugin recursion guard"
    LOG_BEFORE="$(wc -l < "$VOICE_DIR/agentspeak.log")"
    ./agentspeak --source "recursion-check" -- "Recursion guard verification message. The summarizer itself must not trigger further speech." >/dev/null 2>&1
    sleep 20
    NEW_ENTRIES="$(tail -n +"$((LOG_BEFORE+1))" "$VOICE_DIR/agentspeak.log" | wc -l)"
    [ "$NEW_ENTRIES" -eq 1 ] \
        && ok "exactly one utterance (no recursive speech)" \
        || bad "recursion" "expected 1 new log entry, got ${NEW_ENTRIES}"

    section "Voice REPL once-mode (claude)"
    OUT="$(./voice --once "Reply with one short sentence: confirm the voice loop works." --model haiku --no-speak 2>/dev/null)"
    grep -qi "claude:" <<<"$OUT" \
        && ok "REPL claude round-trip" || bad "repl-claude" "no reply ($OUT)"

    section "Voice REPL once-mode (opencode)"
    OUT="$(./voice --agent opencode --once "Reply with one short sentence: confirm the voice loop works." --no-speak 2>/dev/null)"
    grep -qi "opencode:" <<<"$OUT" \
        && ok "REPL opencode round-trip" || bad "repl-opencode" "no reply ($OUT)"
fi

section "Global hotkey registration"
busctl --user tree org.kde.kglobalaccel 2>/dev/null | grep -q net_local_voice_listen_desktop \
    && ok "KDE shortcut component registered (Meta+Alt+V)" \
    || bad "hotkey" "kglobalaccel component missing"
grep -q "X-KDE-Shortcuts=Meta+Alt+V" ~/.local/share/applications/net.local.voice-listen.desktop 2>/dev/null \
    && ok "desktop file binding present" || bad "hotkey" "desktop file missing or unbound"

printf '\n\033[1m== Summary: %d passed, %d failed ==\033[0m\n' "$PASS" "$FAIL"
if [ "$FAIL" -gt 0 ]; then
    printf '  \033[31m%s\033[0m\n' "${FAILURES[@]}"
    exit 1
fi
exit 0
