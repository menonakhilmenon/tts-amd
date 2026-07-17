#!/usr/bin/env bash
# record-eval-set.sh — guided real-voice recording of the STT eval set.
#
# Reads the sentences from scripts/stt-eval-sentences.txt and records
# one clip per line into .voice/stt-eval-real/clipNN.wav (16kHz mono,
# same numbering as the TTS-rendered set). Run it in a terminal with a
# WORKING mic (replug the Blue mic first — warm reboots wedge it):
#
#   scripts/record-eval-set.sh
#
# Per sentence: Enter starts recording, Enter again stops it. Each take
# gets an automatic level check — silence (<2% peak: wedged mic or too
# far) and clipping (>97%) both prompt a redo. p replays the take,
# r re-records, Enter accepts, s skips, q quits (progress is kept;
# rerunning resumes at the first missing clip).
#
# Then score every whisper candidate on the real clips:
#   scripts/dbox.sh run "MioTTS-Inference/.venv/bin/python \
#       scripts/stt-eval.py --dir .voice/stt-eval-real"
# The TTS-rendered comparison (2026-07-17) ranked base.en best (9.3%
# WER, 0.35s/clip vs small's 10.1%/0.79s) but synthetic audio can
# flatter small models — this real-voice run is the deciding one.
set -uo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SENT_FILE="${REPO_DIR}/scripts/stt-eval-sentences.txt"
OUT_DIR="${REPO_DIR}/.voice/stt-eval-real"
mkdir -p "$OUT_DIR"

peak_pct() {  # prints the take's peak as an integer percent of full scale
    python3 - "$1" <<'EOF'
import array, sys, wave
try:
    w = wave.open(sys.argv[1])
    data = array.array("h", w.readframes(w.getnframes()))
    print(int(100 * (max((abs(x) for x in data), default=0)) / 32767))
except Exception:
    print(0)
EOF
}

mapfile -t LINES < <(grep -v '^#' "$SENT_FILE" | sed '/^$/d')
total=${#LINES[@]}
echo "=== STT eval set recorder — ${total} sentences ==="
echo "Clips go to ${OUT_DIR}; existing clips are skipped."
echo

for i in "${!LINES[@]}"; do
    clip="$(printf '%s/clip%02d.wav' "$OUT_DIR" "$i")"
    [ -s "$clip" ] && continue
    sentence="${LINES[$i]}"
    while true; do
        echo
        echo "[$((i + 1))/${total}] Read this, then press Enter to stop:"
        echo
        echo "    ${sentence}"
        echo
        read -r -p "Enter to record (s=skip, q=quit)> " key
        case "$key" in
            q) echo "Stopped. Rerun to resume at clip $((i)); "; exit 0 ;;
            s) echo "skipped"; break ;;
        esac
        parecord --rate=16000 --channels=1 --format=s16le \
            --file-format=wav "$clip" &
        rec_pid=$!
        read -r -p "Recording... Enter to stop> " _
        kill "$rec_pid" 2>/dev/null
        wait "$rec_pid" 2>/dev/null
        pct="$(peak_pct "$clip")"
        if [ "$pct" -lt 2 ]; then
            echo "!! peak ${pct}% — silence. Mic wedged or muted? Redoing."
            rm -f "$clip"
            continue
        elif [ "$pct" -gt 97 ]; then
            echo "!! peak ${pct}% — clipping. Back off a little. Redoing."
            rm -f "$clip"
            continue
        fi
        echo "take OK (peak ${pct}%)"
        verdict=""
        while [ -z "$verdict" ]; do
            read -r -p "Enter=accept, p=play, r=redo> " key
            case "$key" in
                p) paplay "$clip" 2>/dev/null ;;
                r) verdict="redo" ;;
                *) verdict="accept" ;;
            esac
        done
        if [ "$verdict" = "redo" ]; then
            rm -f "$clip"
            continue
        fi
        break
    done
done

n=$(ls "$OUT_DIR"/clip*.wav 2>/dev/null | wc -l)
echo
echo "=== Done: ${n}/${total} clips in ${OUT_DIR} ==="
echo "Score with:"
echo "  scripts/dbox.sh run \"MioTTS-Inference/.venv/bin/python scripts/stt-eval.py --dir .voice/stt-eval-real\""
