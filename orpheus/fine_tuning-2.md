# Fine-Tuning Round 2: Fixing Voice Name Leakage

## Problem

The Ignis model occasionally speaks the word "ignis" in generated audio. This happens because the prompt format is `ignis: {text}` — the voice name is prepended to every prompt, and the model sometimes interprets it as text to speak rather than a voice selector.

## Strategy

Generate a large batch of audio clips using the current model, run Whisper ASR on each to detect if "ignis" is spoken, keep only the clean clips (where the word is absent), and retrain on the combined original + clean synthetic data.

The key insight: **we retrain from the already-merged v2 model** (`ignis_model_merged_v2`) rather than the original HuggingFace base, so we build on top of the existing voice quality while correcting this specific defect.

## Pipeline Overview

```
1. Generate 200+ synthetic audio clips with current model
2. ASR-filter: reject any clip where Whisper detects "ignis"
3. Combine clean synthetic clips with original 84 training clips
4. Retrain LoRA on merged v2 model with combined dataset
5. Convert to GGUF, update Ollama model
```

## Phase 1: Synthetic Data Generation

Generate diverse sentences in Ignis's voice, saving each as a 24kHz WAV with its text prompt.

### Input Sentences

Write ~200-300 sentences covering diverse patterns:
- Short phrases ("Yes.", "I see.", "Very well.")
- Questions ("Shall we proceed?", "Is that so?")
- Longer sentences with emotion variety
- Edge cases the model struggles with (short exclamations, single words)

### Generation Script

Use the existing Ollama-based generation path (`run_orpheus.py` or a custom script). For each sentence:

1. Send `ignis: {text}` to Ollama `/api/chat` with `stream: True`
2. Collect all audio tokens (same logic as `run_orpheus.py:43-93`)
3. Decode via SNAC to 24kHz WAV
4. Save as `training_data_v2/synthetic/{NNNN}.wav`
5. Record `{NNNN}.wav` and original text in `training_data_v2/synthetic_metadata.csv`

**Reliability note:** GGUF inference has ~70-80% reliability. Expect ~20-30% of generations to produce empty/garbled output. These will be caught by the ASR filter.

**Alternative:** Use the direct PyTorch path (`generate_ignis_v2_test.py`) for 100% reliability at ~3x slower speed.

## Phase 2: ASR Filtering

Run Whisper on every generated clip and reject any where the voice name is detected.

### Filter Criteria

| Check | Action |
|---|---|
| Whisper transcription contains "ignis" | **Reject** — voice name leakage |
| Whisper transcription is empty/garbled | **Reject** — failed generation |
| Transcription doesn't match input text well | **Keep but flag** — may still be useful for voice quality |
| Clean transcription, no "ignis" | **Keep** |

### Implementation

All required libraries are already installed in `MioTTS-Inference/.venv`:
- `openai-whisper 20250625` — for transcription
- `silero-vad 6.2.1` — for VAD segmentation (if needed)
- `soundfile 0.13.1` — for audio I/O

The codebase already has precedents for this exact pattern:
- `orpheus/prepare_data.py:92-126` — Whisper transcription + filtering
- `orpheus/auto_qc.py:14-30` — text-based rejection (HALLUCINATIONS set)
- `MioTTS-Inference/miotts_server/best_of_n.py:366-376` — ASR scoring of generated audio

### Output

- `training_data_v2/synthetic_clean/` — filtered WAV clips
- `training_data_v2/synthetic_clean_metadata.csv` — with columns: `filename, text, whisper_text, kept`

## Phase 3: Dataset Assembly

Combine original training clips with clean synthetic clips into a single HuggingFace dataset.

### Dataset Format

Same schema as the existing training data (see `tokenize_data.py`):

```
Features({
    "text": Value("string"),          # e.g. "I propose an immediate diversion."
    "audio": Audio(sampling_rate=24000),
    "source": Value("string"),        # "ignis" for all clips
})
```

### Structure

```
training_data_v2/
├── original_clips/           # Copied from training_data/clips/ (84 files)
├── original_metadata.csv     # Copied from training_data/metadata_clean.csv
├── synthetic_clean/          # ASR-filtered synthetic clips
├── synthetic_clean_metadata.csv
├── raw_dataset/              # Combined HF Dataset
└── tokenized_dataset/        # SNAC-tokenized, ready for training
```

### Assembly Steps

1. Copy original 84 clips from `training_data/clips/` to `training_data_v2/original_clips/`
2. Copy clean synthetic clips to `training_data_v2/synthetic_clean/`
3. Build unified HuggingFace Dataset from all clips (same format as `prepare_data.py:step6`)
4. Run `tokenize_data.py` equivalent to produce `tokenized_dataset/`

**Key:** The `source` field for all clips must be `"ignis"` so the prompt format `ignis: {text}` is used consistently. Synthetic clips should NOT have emotion tags (the current model doesn't reliably use them).

## Phase 4: Retraining

Retrain LoRA using the **already-merged v2 model** as the base.

### Key Change from train_v2.py

Change the base model from the HuggingFace original to the local merged model:

```python
# train_v2.py line 12 (original):
MODEL_NAME = "canopylabs/orpheus-3b-0.1-ft"

# New:
MODEL_NAME = "/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v2"
```

This means the new LoRA adapters are trained **on top of** the already-fine-tuned Ignis voice, preserving the voice quality while correcting the name leakage.

### Training Parameters

Same as v2 unless experimentation suggests otherwise:

| Parameter | Value |
|---|---|
| LoRA rank | 32 |
| LoRA alpha | 64 |
| Target modules | q, k, v, o projections + gate, up, down projections |
| use_rslora | True |
| Epochs | 3 |
| Learning rate | 2e-4 |
| Batch size | 1 (effective 4 with grad_accum) |
| Optimizer | adamw_torch |
| Scheduler | linear |

### Considerations

- **Lower learning rate:** Since we're fine-tuning an already-fine-tuned model, a lower LR (e.g. 1e-4 or 5e-5) may be more appropriate to avoid catastrophic forgetting of the existing voice.
- **Fewer epochs:** With more data (200+ clips vs 84), 2 epochs may suffice.
- **Monitor loss:** The v2 training started at loss 5.36 and ended at 3.78. Starting from the merged model, initial loss should be much lower. If it's not, something is wrong.

### Output Paths

| Artifact | Path |
|---|---|
| LoRA adapters | `orpheus/ignis_lora_adapters_v3/` |
| Merged model | `orpheus/ignis_model_merged_v3/` |
| Training logs | `orpheus/outputs_v3/` |

## Phase 5: GGUF Conversion & Deployment

Same process as documented in `ignis_gguf.md`:

1. Convert merged model to F16 GGUF (~6.2 GB)
2. Quantize to Q4_K_M (~2.0 GB)
3. Update `Modelfile.ignis` to point to new GGUF
4. `ollama create ignis-orpheus -f Modelfile.ignis`
5. Test with `./speak "Hello world!"`

## Validation

After deployment, test with a diverse set of phrases and check:
- Voice name leakage: "ignis" should never be spoken
- Voice quality: should still sound like Ignis
- Reliability: GGUF generation success rate should remain ~70-80%
- Latency: first-chunk latency should be similar (~0.7s with `frames_per_chunk=10`)

## Files Referenced

| File | Purpose |
|---|---|
| `orpheus/train_v2.py` | Current training script (template for round 2) |
| `orpheus/prepare_data.py` | Data preparation pipeline (Whisper, VAD, dataset assembly) |
| `orpheus/tokenize_data.py` | SNAC tokenization for training |
| `orpheus/auto_qc.py` | QC filtering (template for ASR-based rejection) |
| `orpheus/run_orpheus.py` | Ollama-based audio generation |
| `orpheus/speak.py` | Streaming TTS with first-chunk latency tracking |
| `orpheus/Modelfile.ignis` | Ollama model definition |
| `orpheus/ignis_gguf.md` | GGUF conversion guide |
| `orpheus/fine_tuning.md` | Original fine-tuning documentation |
