#!/usr/bin/env bash
# v8 prompt-format A/B probe: generate the probe set with both prompt
# formats using the CURRENT ignis-orpheus model, then ASR-filter both.
# Run INSIDE the container: ./scripts/dbox.sh run scripts/run-v8-probe.sh
set -euo pipefail
cd /var/mnt/hdd/tts-amd/orpheus
V=/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python
D=training_data_v8

$V generate_synthetic_v8.py --sentences-csv $D/probe.csv \
    --output-dir $D/probe_prefix --metadata-csv $D/probe_prefix_meta.csv --retry-count 2
$V generate_synthetic_v8.py --bare --sentences-csv $D/probe.csv \
    --output-dir $D/probe_bare --metadata-csv $D/probe_bare_meta.csv --retry-count 2
$V filter_v8_asr.py --model small --input-dir $D/probe_prefix \
    --metadata $D/probe_prefix_meta.csv --output-dir $D/probe_prefix_clean \
    --output-csv $D/probe_prefix_results.csv
$V filter_v8_asr.py --model small --input-dir $D/probe_bare \
    --metadata $D/probe_bare_meta.csv --output-dir $D/probe_bare_clean \
    --output-csv $D/probe_bare_results.csv
echo "PROBE COMPLETE"
