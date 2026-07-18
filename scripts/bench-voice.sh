#!/usr/bin/env bash
# bench-voice.sh — stage-by-stage latency of the voice pipeline.
# Sandboxed (IGNIS_AGENTS_DIR in mktemp, IGNIS_NO_SPEAK) and silent: TTS
# renders to a file. Run after changes to see where the time goes.
set -uo pipefail

# Scripts under test come from REPO_DIR (override with IGNIS_REPO_DIR to
# bench a worktree); heavy runtime assets (STT daemon, TTS venv, test wav)
# always live in the main checkout.
REPO_DIR="${IGNIS_REPO_DIR:-/var/mnt/hdd/tts-amd}"
RUNTIME_DIR="/var/mnt/hdd/tts-amd"
CTL="${REPO_DIR}/scripts/ignis-ctl.py"
WAV="${RUNTIME_DIR}/.voice/stt-test.wav"
SANDBOX="$(mktemp -d /tmp/bench-voice.XXXXXX)"
mkdir -p "$SANDBOX"/{jobs,registry,memory,inbox}
export IGNIS_AGENTS_DIR="$SANDBOX" IGNIS_NO_SPEAK=1
trap 'rm -rf "$SANDBOX"' EXIT

# Every run also lands in the history log (append-only — ntfs3) so
# latency regressions are diagnosable across days, not just runs.
# tee -p: a consumer that exits early (| head) must kill neither tee
# nor, via SIGPIPE, the bench itself — the file still gets a full run.
exec > >(tee -ap "${RUNTIME_DIR}/.voice/bench-history.log")

t() {  # t <label> <cmd...> — run silently, print seconds
    local label="$1"; shift
    local t0 t1
    t0="$(date +%s.%N)"
    "$@" >/dev/null 2>&1
    local rc=$?
    t1="$(date +%s.%N)"
    printf '  %-28s %6.2fs%s\n' "$label" \
        "$(echo "$t1 - $t0" | bc)" "$([ $rc -ne 0 ] && echo '  (FAILED)')"
}

echo "== Voice pipeline latency ($(date '+%F %T'))"

# STT (daemon warm-up first, then the measured call)
[ -f "$WAV" ] && "${RUNTIME_DIR}/transcribe" "$WAV" >/dev/null 2>&1
[ -f "$WAV" ] && t "STT (transcribe, warm)" "${RUNTIME_DIR}/transcribe" "$WAV"

# Controller stages (smart local model)
t "clarify"            python3 "$CTL" clarify "have claude fix the tests in tts amd"
t "route"              python3 "$CTL" route "status report"
t "ack compose"        python3 "$CTL" ack "stop task 2"
t "handle: status e2e" python3 "$CTL" handle "status report"
t "handle: chat e2e"   python3 "$CTL" handle "what do you make of the weather"
t "recall (archival)"  python3 "${REPO_DIR}/scripts/ignis_memory.py" recall "voice pipeline"

# TTS (first-chunk latency is what the ear notices)
OUT="$("${RUNTIME_DIR}/MioTTS-Inference/.venv/bin/python" "${RUNTIME_DIR}/orpheus/speak.py" \
    --text "A quick benchmark sentence, nothing more." \
    --output "$SANDBOX/tts-bench.wav" --no-play 2>&1 | tail -1)" \
    || OUT="(TTS failed)"
printf '  %-28s %s\n' "TTS (speak.py)" "$OUT"

# Cloud fallback reference (one short round-trip)
t "cloud LLM (fallback ref)" bash -c "source '${REPO_DIR}/scripts/llm.sh'; llm_run 'Reply with exactly: OK'"

echo "== done"
