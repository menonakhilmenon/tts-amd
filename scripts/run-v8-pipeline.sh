#!/usr/bin/env bash
# v8 fine-tuning pipeline, phases 2-6 (generate -> filter -> promote ->
# assemble -> train). Follows the v7_2 pattern (see ignis_v8.md).
# Run inside the container: ./scripts/dbox.sh run scripts/run-v8-pipeline.sh
set -euo pipefail
cd /var/mnt/hdd/tts-amd/orpheus
V=/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python
D=training_data_v8

echo "=== Phase 2: generate synthetic audio (current model) ==="
# --bare: the A/B probe showed bare-text prompts beat the '__ignis__:'
# prefix on the current model (31 vs 22 clean of 40, 0 vs 2 loops), so
# v8 trains on the same bare format the deployed speak.py uses.
# The gfx1201 GPU occasionally throws a hardware exception mid-decode;
# generation is resumable (metadata tracks done clips), so just retry.
gen_ok=0
for attempt in 1 2 3 4 5 6; do
    if $V generate_synthetic_v8.py --retry-count 3 --bare; then
        gen_ok=1
        break
    fi
    echo "!! generation crashed (attempt ${attempt}), resuming in 10s..."
    sleep 10
done
[ "$gen_ok" = "1" ] || { echo "generation kept crashing — giving up"; exit 1; }

echo "=== Phase 3: ASR filter (strict, with loop detection) ==="
$V filter_v8_asr.py --model medium

echo "=== Phase 4: auto-promote ok clips to final_clean ==="
$V - <<'EOF'
import csv, os, shutil
D = "training_data_v8"
os.makedirs(f"{D}/final_clean", exist_ok=True)
rows = list(csv.DictReader(open(f"{D}/filter_results.csv")))
kept = []
for r in rows:
    # strict auto gate: only 'ok' and 'weak_emotion' (already sim-verified)
    if r["status"] in ("ok", "weak_emotion"):
        shutil.copy2(f"{D}/synthetic_clean/{r['filename']}",
                     f"{D}/final_clean/{r['filename']}")
        kept.append({"filename": r["filename"], "text": r["text_original"]})
with open(f"{D}/final_clean/metadata.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=["filename", "text"])
    w.writeheader(); w.writerows(kept)
print(f"promoted {len(kept)}/{len(rows)} clips to final_clean")
EOF

echo "=== Phase 5: assemble + SNAC tokenize ==="
$V assemble_dataset_v8.py

echo "=== Phase 6: LoRA training (CPU) ==="
$V train_v8.py

echo "PIPELINE COMPLETE (through training)"
