#!/usr/bin/env bash
#
# fetch-stt-model.sh — download the sherpa-onnx Parakeet export used by the
# optional STT_ENGINE=parakeet path.
#
# The default engine (faster-whisper) downloads its own weights on first use and
# needs none of this. Parakeet is opt-in: it is faster, but emits no per-word
# confidence, so every confidence-based noise gate downstream fails open.
#
#   scripts/fetch-stt-model.sh            # fetch the default model
#   scripts/fetch-stt-model.sh --list     # show what is already present
#
set -euo pipefail

REPO_DIR="/var/mnt/hdd/tts-amd"
MODELS_DIR="${REPO_DIR}/models/stt"

MODEL_NAME="sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
BASE_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"

# Files transcribe.py requires to consider the export usable.
REQUIRED_FILES=(encoder.int8.onnx decoder.int8.onnx joiner.int8.onnx tokens.txt)

usage() { sed -n '3,12p' "$0" | sed 's/^# \{0,1\}//'; }

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then usage; exit 0; fi

if [ "${1:-}" = "--list" ]; then
    if [ -d "$MODELS_DIR" ]; then
        for d in "$MODELS_DIR"/*/; do
            [ -d "$d" ] || continue
            printf '%s  (%s)\n' "$(basename "$d")" "$(du -sh "$d" 2>/dev/null | cut -f1)"
        done
    else
        echo "no models under ${MODELS_DIR}"
    fi
    exit 0
fi

target="${MODELS_DIR}/${MODEL_NAME}"

complete=1
for f in "${REQUIRED_FILES[@]}"; do
    [ -f "${target}/${f}" ] || complete=0
done
if [ "$complete" -eq 1 ]; then
    echo "Already present: ${target}"
    echo "Enable it with:  STT_ENGINE=parakeet"
    exit 0
fi

command -v curl >/dev/null || { echo "error: curl not found" >&2; exit 1; }
command -v tar  >/dev/null || { echo "error: tar not found" >&2; exit 1; }
command -v bzip2 >/dev/null || echo "warning: bzip2 not found; tar may not be able to decompress .tar.bz2" >&2

mkdir -p "$MODELS_DIR"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

archive="${MODEL_NAME}.tar.bz2"
echo "Downloading ${archive} (~600 MB)..."
curl -fL --progress-bar -o "${tmp}/${archive}" "${BASE_URL}/${archive}"

echo "Extracting..."
tar -xjf "${tmp}/${archive}" -C "$tmp"

[ -d "${tmp}/${MODEL_NAME}" ] || { echo "error: archive did not contain ${MODEL_NAME}" >&2; exit 1; }

for f in "${REQUIRED_FILES[@]}"; do
    [ -f "${tmp}/${MODEL_NAME}/${f}" ] || { echo "error: ${f} missing from the archive" >&2; exit 1; }
done

# Move into place only once the download is known good, so an interrupted run
# never leaves a half-populated model dir that transcribe.py would try to load.
rm -rf "${target}.old"
[ -d "$target" ] && mv "$target" "${target}.old"
mv "${tmp}/${MODEL_NAME}" "$target"
rm -rf "${target}.old"

echo "Installed: ${target}"
echo "Enable it with:  STT_ENGINE=parakeet"
