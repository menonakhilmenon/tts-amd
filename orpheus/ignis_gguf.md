# Ignis TTS — GGUF Conversion Guide

Convert the merged Ignis Orpheus model to GGUF and run it through Ollama for faster inference (GGUF Q4_K_M is ~3x faster than direct PyTorch bf16 on the same hardware).

## Prerequisites

- The merged model at `orpheus/ignis_model_merged_v2/` (~6.2 GB safetensors)
- `llama.cpp` cloned and built at `llama.cpp/` (already present in this repo)
- Ollama running on port 8000

## Step 1: Convert to GGUF (F16)

```bash
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
    /var/mnt/hdd/tts-amd/llama.cpp/convert_hf_to_gguf.py \
    /var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v2 \
    --outfile /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-f16.gguf \
    --outtype f16"
```

This produces an F16 GGUF (~6.2 GB). Keep this file if you want lossless quality.

## Step 2: Quantize to Q4_K_M

Q4_K_M is the sweet spot for TTS models — good quality with a much smaller file and faster inference:

```bash
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/llama.cpp/build/bin/llama-quantize \
    /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-f16.gguf \
    /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-Q4_K_M.gguf \
    Q4_K_M"
```

This produces a ~2.0 GB quantized file.

## Step 3: Create Ollama Model

Create `orpheus/Modelfile.ignis`:

```
FROM /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-Q4_K_M.gguf

TEMPLATE """<custom_token_3>{{ .Prompt }}<|eot_id|>"""

PARAMETER temperature 0.1
```

Then create the model in Ollama:

```bash
ollama create ignis-orpheus -f /var/mnt/hdd/tts-amd/orpheus/Modelfile.ignis
```

## Step 4: Test It

Use the Orpheus Ollama pipeline with the `ignis` voice. The model recognizes the `ignis:` prefix from fine-tuning:

```bash
./scripts/dbox.sh run "unset HSA_OVERRIDE_GFX_VERSION && unset HIP_VISIBLE_DEVICES && \
    CUDA_VISIBLE_DEVICES=0 /var/mnt/hdd/tts-amd/orpheus/train_venv/bin/python \
    /var/mnt/hdd/tts-amd/orpheus/run_orpheus.py \
    --text 'I propose an immediate diversion.' \
    --voice ignis \
    --ollama-url http://localhost:8000 \
    --output orpheus/ignis_gguf_test.wav"
```

Alternatively, call the Ollama API directly and decode with SNAC — see `run_orpheus.py` for the full pipeline.

## Inference Flow

```
Text ("ignis: <your text>")
  → Ollama chat API (model: ignis-orpheus)
    → Streams back custom_token_NN tokens
      → Parse audio tokens
        → SNAC decode to waveform
          → Save WAV (24 kHz, mono, 16-bit)
```

## Template Explanation

The Orpheus family uses a custom template format, not the standard Llama chat template:

- `<custom_token_3>` (token 128259 = `START_OF_HUMAN`) wraps the user prompt
- `<|eot_id|>` (token 128009 = `END_OF_TEXT`) marks the end of text content
- The model then generates `START_OF_AI` → `START_OF_SPEECH` → audio tokens → `END_OF_SPEECH`

The `orpheus-ignis` model already in Ollama uses the Llama chat template, which works but adds extra overhead. The `orpheus-custom` model uses the minimal custom template above, which is what you should use for optimal performance.

## Performance Comparison

Based on benchmarks run on an RX 9070 XT (10 phrases):

| Metric | Direct PyTorch (bf16) | Ollama GGUF (Q4_K_M) |
|---|---|---|
| Avg total time | 3.80s | ~1.25s |
| RTF | 1.71x (slower than realtime) | ~0.58x |
| VRAM (inference) | 6.7 GB | ~0.2 GB (+ Ollama overhead) |
| Reliability | 10/10 | 7-8/10 (occasional empty output) |
| Quality | Full bf16 | Near-identical for speech |

GGUF is approximately **3x faster** and uses **far less VRAM**, at the cost of occasional failed generations on short/exclamatory phrases. For production use, add retry logic (re-generate on empty output).

## Quantization Options

| Format | Size | Speed | Quality |
|---|---|---|---|
| F16 | ~6.2 GB | Baseline | Lossless |
| Q8_0 | ~3.3 GB | ~1.2x faster than F16 | Near-lossless |
| Q5_K_M | ~2.3 GB | ~1.5x faster | Excellent |
| **Q4_K_M** | **~2.0 GB** | **~2-3x faster** | **Recommended** |
| Q3_K_M | ~1.5 GB | ~3x faster | Slight degradation |

## Troubleshooting

**Model produces no audio tokens** — Short exclamatory phrases sometimes fail. Retry with slightly rephrased text, or add padding like "Well, <your text>".

**`convert_hf_to_gguf.py` errors about tokenizer** — The Ignis model uses a Mistral-based tokenizer that may warn about regex patterns. The conversion still succeeds; the warning is cosmetic.

**Ollama can't find the GGUF file** — Use an absolute path in the Modelfile `FROM` line. Ollama copies the file into its own storage, so the original can be deleted after `ollama create`.
