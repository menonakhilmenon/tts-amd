#!/usr/bin/env bash
# v11 fine-tuning pipeline: assemble (SNAC, GPU) -> train (CPU LoRA).
# The dataset itself was already built by build_v11_dataset.py (game
# extraction; see ignis_v8.md). Run inside the container:
#   ./scripts/dbox.sh run scripts/run-v11-pipeline.sh
set -euo pipefail
cd /var/mnt/hdd/tts-amd/orpheus
V=/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python

echo "=== Phase 5: assemble + SNAC tokenize (v11) ==="
# gfx1201 GPU occasionally throws HSA exceptions mid-encode; the map
# is not resumable, so retry the whole phase (it's ~30min).
ok=0
for attempt in 1 2 3; do
    if $V assemble_dataset_v11.py; then
        ok=1
        break
    fi
    echo "!! assemble crashed (attempt ${attempt}), retrying in 10s..."
    sleep 10
done
[ "$ok" = "1" ] || { echo "assemble kept crashing — giving up"; exit 1; }

echo "=== Phase 6: LoRA training (CPU, 3 epochs) ==="
$V train_v11.py

echo "PIPELINE COMPLETE (through training)"
