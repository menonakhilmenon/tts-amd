# Ignis TTS v7_2 — Emotion-Enhanced Fine-Tuning

## Overview

Ignis v7_2 extends the v7 model with **emotion tag support**. The v7 model speaks clearly in Ignis's voice but does not reliably respond to Orpheus emotion tags (`<laugh>`, `<sigh>`, etc.). V7_2 fine-tunes on emotion-tagged synthetic data so the model learns to produce emotional speech when prompted with these tags.

## What Changed from v7 → v7_2

| Aspect | v7 | v7_2 |
|---|---|---|
| Dataset | 151 plain synthetic clips | 151 v7 clips + ~200-300 emotion-tagged clips |
| Emotion tags | Not in training data | Included in text (e.g., `<sigh> Perhaps we should reconsider.`) |
| Goal | Clean voice, no leakage | Clean voice + emotional expressiveness |
| Base model | `canopylabs/orpheus-3b-0.1-ft` | Same |

## Orpheus Emotion Tags

These 8 tags control emotional speech at inference time:

| Tag | Effect |
|---|---|
| `<laugh>` | Laughter |
| `<chuckle>` | Light chuckle |
| `<sigh>` | Sighing |
| `<gasp>` | Gasping |
| `<groan>` | Groaning |
| `<yawn>` | Yawning |
| `<cough>` | Coughing |
| `<sniffle>` | Sniffling |

Tags can be placed at start, middle, or end of text. Multiple tags per line are allowed.

**Important:** Training-time emotion words (`happy`, `sad`, `angry`, etc.) are metadata-only and will be spoken literally at inference. Only the angle-bracket tags above produce emotional speech.

## Pipeline (7 Phases)

### Phase 1: Generate Emotion-Tagged Sentences

```bash
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
    orpheus/generate_v7_2_metadata.py"
```

- **Script:** `orpheus/generate_v7_2_metadata.py`
- **Output:** `orpheus/training_data_v7_2/sentences_emotion.csv`
- **Content:** ~346 sentences (296 emotion-tagged + 50 plain stability sentences)
- 8 emotions × ~37 sentences each, with tags at varied positions (start/middle/end)
- 50 plain sentences (no tags) to maintain base voice quality

### Phase 2: Generate Synthetic Audio

```bash
./scripts/ollama.sh start-ollama

./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
    orpheus/generate_synthetic_v7_2.py --retry-count 3"
```

- **Script:** `orpheus/generate_synthetic_v7_2.py`
- **Input:** `training_data_v7_2/sentences_emotion.csv`
- **Output:** `training_data_v7_2/synthetic_emotion/*.wav` + `synthetic_emotion_metadata.csv`
- Uses current `ignis-orpheus` (v7) model via Ollama to generate audio
- SNAC decoding on GPU (ROCm)
- Retry logic (3 attempts per sentence), skip-already-generated support
- Expected success rate: ~70-80%

### Phase 3: Automated QC Filtering

```bash
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
    orpheus/filter_v7_2_asr.py --model medium"
```

- **Script:** `orpheus/filter_v7_2_asr.py`
- **Input:** `training_data_v7_2/synthetic_emotion/` + metadata
- **Output:** `training_data_v7_2/synthetic_clean/` + `filter_results.csv`
- Checks performed:
  - Duration (0.3s–30s)
  - Audio energy (reject silent clips)
  - Whisper ASR transcription
  - "ignis" leakage detection
  - Garbled/empty transcription detection
  - Hallucination detection (YouTube-style endings)
  - Emotion energy heuristic (first-half vs second-half RMS ratio)
- Status codes: `ok`, `weak_emotion`, `leak`, `empty`, `short`, `long`, `silent`
- Both `ok` and `weak_emotion` clips are copied to `synthetic_clean/`

### Phase 4: Manual Review

```bash
./scripts/dbox.sh enter
# Inside container:
cd /var/mnt/hdd/tts-amd
MioTTS-Inference/.venv/bin/python orpheus/manual_review_v7_2.py
```

- **Script:** `orpheus/manual_review_v7_2.py`
- **Input:** `training_data_v7_2/filter_results.csv`
- **Output:** `training_data_v7_2/manual_review.csv` + `training_data_v7_2/final_clean/`
- Interactive tool: plays each clip, user rates `g` (good) / `b` (bad) / `s` (skip) / `q` (quit)
- Increments save to `manual_review.csv` (resume-safe)
- Only `g`-rated clips go to `final_clean/metadata.csv`
- **This is the critical quality gate** — listen for:
  - Whether the emotion is actually conveyed (not just plain speech)
  - No voice name leakage
  - Natural sounding (no artifacts, robotic tone, or weird pacing)
  - Emotion doesn't sound forced or unnatural

### Phase 5: Assemble Dataset

```bash
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
    orpheus/assemble_dataset_v7_2.py"
```

- **Script:** `orpheus/assemble_dataset_v7_2.py`
- **Sources:**
  1. `ignis_voice_lines/synthetic_clean/` (v7's 151 plain clips)
  2. `training_data_v7_2/final_clean/` (v7_2's emotion-tagged clips)
- **Voice prompt:** `__ignis__: {text}` (same as v7)
- **Process:**
  - Build HuggingFace Dataset with `{text, audio, source}` features
  - SNAC encode audio → 3 codebooks → 7 tokens/frame
  - Build `input_ids`: `[START_OF_HUMAN] + text_tokens + [END_OF_TEXT, END_OF_HUMAN, START_OF_AI, START_OF_SPEECH] + audio_codes + [END_OF_SPEECH, END_OF_AI]`
  - Remove duplicate frames (consecutive identical 7-token frames)
- **Output:** `training_data_v7_2/raw_dataset/` + `training_data_v7_2/tokenized_dataset/`

### Phase 6: LoRA Fine-Tuning

```bash
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
    orpheus/train_v7_2.py"
```

- **Script:** `orpheus/train_v7_2.py`
- **Configuration:**

| Parameter | Value |
|---|---|
| Base model | `canopylabs/orpheus-3b-0.1-ft` |
| LoRA rank | 32 |
| LoRA alpha | 64 |
| Target modules | q, k, v, o, gate, up, down projections |
| use_rslora | True |
| Epochs | 5 |
| Learning rate | 1e-4 |
| Batch size | 1 (gradient_accumulation=4) |
| Device | CPU (ROCm gfx1201 workaround) |
| bf16 | True |

- **Output:**
  - LoRA adapters: `orpheus/ignis_lora_adapters_v7_2/`
  - Merged model: `orpheus/ignis_model_merged_v7_2/`
- **Time:** ~15-30 min on CPU for ~200-400 samples

### Phase 7: GGUF Conversion & Deployment

```bash
# F16 (~6.2 GB)
python llama.cpp/convert_hf_to_gguf.py \
    /var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v7_2 \
    --outfile orpheus/ignis-orpheus-F16-v7_2.gguf --outtype f16

# Q4_K_M (~2.0 GB, recommended)
llama.cpp/build/bin/llama-quantize \
    orpheus/ignis-orpheus-F16-v7_2.gguf \
    orpheus/ignis-orpheus-Q4_K_M-v7_2.gguf Q4_K_M

# Deploy to Ollama
# Update Modelfile.ignis to point to new GGUF:
# FROM /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-Q4_K_M-v7_2.gguf
ollama create ignis-orpheus -f orpheus/Modelfile.ignis
```

## Testing Emotion Tags

```bash
# Test each emotion
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/run_orpheus.py \
    --text '<laugh> That is a rather amusing turn of events.' --voice ignis --output test_laugh.wav"

./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/run_orpheus.py \
    --text '<sigh> It seems we have no choice but to proceed.' --voice ignis --output test_sigh.wav"

./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/run_orpheus.py \
    --text '<gasp> What on earth is that?' --voice ignis --output test_gasp.wav"

# Test without tags (should still work normally)
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/run_orpheus.py \
    --text 'I shall escort you to the dining hall whenever you are ready.' --voice ignis --output test_plain.wav"
```

## Expected Results

- **Plain speech:** Should maintain v7 quality (no regression)
- **Emotion tags:** Model should now produce appropriate emotional responses:
  - `<laugh>` → audible laughter mixed with speech
  - `<chuckle>` → light chuckle
  - `<sigh>` → sighing sound
  - `<gasp>` → sharp intake of breath
  - `<groan>` → groaning tone
  - `<yawn>` → yawning sound
  - `<cough>` → coughing
  - `<sniffle>` → sniffling sound
- **No voice name leakage:** Same v7 standard

## File Inventory

| File | Purpose |
|---|---|
| `generate_v7_2_metadata.py` | Generate 346 emotion-tagged + plain sentences |
| `generate_synthetic_v7_2.py` | Batch audio generation via Ollama |
| `filter_v7_2_asr.py` | Automated QC (ASR + energy + leakage) |
| `manual_review_v7_2.py` | Interactive listening + rating tool |
| `assemble_dataset_v7_2.py` | Combine v7 + v7_2 clips, SNAC tokenize |
| `train_v7_2.py` | LoRA fine-tuning on CPU |

## Key Lessons from v1–v7

1. **Voice name leakage** is the main problem — v7 uses `__ignis__:` format
2. **Synthetic data quality matters** — always filter with ASR + manual review
3. **CPU training works** — GPU crashes on RDNA4/gfx1201
4. **Q4_K_M is optimal** — 2.0 GB, ~3x faster inference, near-lossless speech
5. **Emotion tags are untested in fine-tunes** — v7_2 is the first attempt to train on tagged data
6. **GGUF inference ~70-80% reliable** — always use retry logic

## GPU Notes

- **GPU:** AMD Radeon RX 9070 XT (RDNA4 / gfx1201)
- **Training:** CPU only (GPU training crashes)
- **Inference:** Ollama with ROCm 7.2, native gfx1201 support
- **SNAC encoding:** GPU-accelerated during dataset assembly
