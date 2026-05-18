# Fine-Tuning Round 3: Iterative Refinement to Eliminate Voice Name Leakage

## Background

Round 2 (v3) made significant progress but did not fully eliminate the "ignis" voice name leakage.

### What Round 2 Accomplished

| Metric | v2 (before) | v3 (after) |
|---|---|---|
| Literal "ignis" in Whisper output | ~4.4% (11/250) | 0% (0/30) |
| Garbled ignis-like prefixes in Whisper output | Widespread | Still present but reduced |
| Training samples | 323 (84 original + 239 synthetic) | 167 (84 original + 83 synthetic) |
| Training loss | 3.6 → 2.6 | 3.69 → 2.35 |

### What Round 2 Revealed

The ASR-only filter (`filter_synthetic_asr.py`) caught only **literal "ignis" transcriptions** (11 clips). But Whisper misrecognizes "ignis" as many different words. The aggressive cleanup (`aggressive_cleanup.py`) found **156 additional leaked clips** among the 239 "ok" clips — a **67% false negative rate**.

Common Whisper misrecognitions of "ignis": "asian", "agents", "vision", "in yes", "inus", "easiness", "isner", "isham", "ision", "igenous", "igini", "ifness", "agents", "agness", "enjj", "ejn", "isma", "bidness", "izhen", "izhun", etc.

### Residual Problem

The v3 model no longer produces "ignis" literally, but Whisper still detects ignis-like audio artifacts at the start of many clips. The model learned to suppress the clear articulation but not the underlying tendency to produce a short audio prefix.

## Strategy

**Iterative self-improvement:** Generate new synthetic data with the v3 model, apply aggressive prefix-based cleanup, and retrain from the v3 merged model. Each round should produce cleaner data since the model improves each iteration.

Alternative: Change the voice prompt format from `ignis: {text}` to something the model won't confuse with speech (e.g., use a special token or a less speech-like voice name). This would be a more fundamental fix but requires retraining from scratch.

## Pipeline Overview

```
1. Generate 300+ synthetic clips with v3 model
2. ASR-filter: Whisper transcribe all clips
3. Automatic prefix removal: trim ignis prefix from clips using forced alignment
4. Aggressive prefix cleanup: remove remaining clips with ignis-like prefixes
5. Combine clean synthetic + original 84 clips
6. Retrain LoRA on v3 merged model with combined dataset
7. Convert to GGUF, deploy to Ollama
8. Validate with 30+ test phrases
```

## Phase 1: Synthetic Data Generation

Generate diverse sentences using the v3 model.

### Generate Sentences

```bash
# Edit generate_sentences.py to add new sentences (or create new sentence list)
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/generate_sentences.py
```

**Tips for better sentence diversity:**
- Include more medium/long sentences (these had lower leakage rates)
- Include phrases starting with common English words (reduces "ignis" confusion)
- Include phrases that stress-test the prefix: "I...", "In...", "Is..."
- Avoid very short single-word phrases (these had highest leakage)

### Generate Audio

```bash
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/generate_synthetic.py --retry-count 3
```

**Config:**
- Ollama URL: `http://localhost:8000`
- Model: `ignis-orpheus` (currently points to v3 GGUF)
- Prompt format: `ignis: {text}`
- Output: `training_data_v3/synthetic/`
- Metadata: `training_data_v3/synthetic_metadata.csv`

**Reliability:** Expect ~98-100% success rate with the v3 model.

## Phase 2: Automatic Prefix Removal

Instead of just discarding clips with "ignis" prefixes, **trim the prefix off** to salvage more training data. This uses forced alignment (WhisperX) to find word-level timestamps, identify where the real text begins, and cut the prefix.

### Why This Matters

Round 2's aggressive cleanup rejected 67% of "ok" clips — most had an ignis-like prefix. By trimming instead of rejecting, we can keep many of those clips, dramatically increasing the usable dataset size.

### Approach Comparison

| Approach | Removes "ignis"? | Accuracy | Speed | Notes |
|---|---|---|---|---|
| VAD (Silero/WebRTC) | No | N/A | Fast | Prefix IS speech — VAD can't distinguish it |
| Energy/onset detection | No | N/A | Fast | Same problem — "ignis" has similar energy to real speech |
| **WhisperX forced alignment** | **Yes** | **~10-20ms** | **Medium** | **Best accuracy, aligns audio to text** |
| **Stable-ts `align()`** | **Yes** | **~30-50ms** | **Fast** | **Takes known text directly, simpler API** |
| Whisper native `word_timestamps` | Yes | ~100-500ms | Medium | Inaccurate timestamps, not recommended |
| SNAC token-level trimming | Yes | ~85ms granularity | Fast | Advanced — trims at token level before decode |

### Recommended: Two-Stage Strategy

1. **Stage 1 — WhisperX forced alignment**: Get word-level timestamps for each clip, find where the intended text starts, trim the audio at the sample level
2. **Stage 2 (optional) — SNAC token trimming**: For a more precise approach, convert Whisper timestamps to SNAC frame indices and trim the token stream before decoding (avoids re-encoding artifacts)

### Stage 1: WhisperX Forced Alignment (Recommended)

#### Installation

```bash
# Inside the distrobox container:
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python -m pip install whisperx
# Requires: ffmpeg (already in container), torch (already in venv)
```

#### How It Works

1. Whisper transcribes the audio (catches "ignis" or its misrecognitions)
2. A wav2vec2 alignment model force-aligns the transcription to audio at word level
3. We find the first word matching the intended text → its `start` timestamp is the trim point
4. Audio is trimmed from that point onward (with a small buffer to preserve the first phoneme)

#### Code: `trim_prefix.py`

```python
#!/usr/bin/env python3
"""Automatic prefix removal for Orpheus TTS synthetic clips.
Uses WhisperX forced alignment to detect and trim the 'ignis' prefix."""

import csv
import os
import gc
import wave
import argparse
import numpy as np

import torch
import whisperx

BUFFER_MS = 30          # ms of padding before first real word (preserves onset)
SAMPLE_RATE = 24000
BLOCKED_WORD = "ignis"

INPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic"
METADATA_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_metadata.csv"
OUTPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_trimmed"
OUTPUT_CSV = "/var/mnt/hdd/tts-amd/orpheus/training_data_v3/synthetic_trimmed_metadata.csv"


def load_model(device="cuda", whisper_size="base.en"):
    model = whisperx.load_model(whisper_size, device, compute_type="float32",
                                language="en")
    align_model, align_metadata = whisperx.load_align_model(
        language_code="en", device=device)
    return model, align_model, align_metadata


def find_trim_point(words, intended_text):
    """Find where the intended text starts in the word list."""
    intended_words = intended_text.strip().lower().split()
    if not intended_words:
        return None

    first_intended = intended_words[0][:4]  # fuzzy match on first 4 chars

    for i, w in enumerate(words):
        w_text = w["word"].strip().lower().strip(".,!?;:'\"")
        if w_text.startswith(first_intended) or first_intended.startswith(w_text):
            return w["start"]
    return None


def trim_wav(input_path, output_path, start_seconds, buffer_ms=BUFFER_MS):
    """Trim WAV file from start_seconds onward."""
    with wave.open(input_path, "rb") as wf:
        sr = wf.getframerate()
        n_frames = wf.getnframes()
        audio = wf.readframes(n_frames)

    audio_np = np.frombuffer(audio, dtype=np.int16)
    buffer_samples = int(sr * buffer_ms / 1000)
    start_sample = max(0, int(start_seconds * sr) - buffer_samples)
    trimmed = audio_np[start_sample:]

    with wave.open(output_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(trimmed.tobytes())


def main():
    parser = argparse.ArgumentParser(description="Trim ignis prefix from synthetic clips")
    parser.add_argument("--device", default="cuda", help="torch device (cuda/cpu)")
    parser.add_argument("--whisper-model", default="base.en", help="Whisper model size")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be trimmed")
    args = parser.parse_args()

    with open(METADATA_CSV, "r") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    print(f"Loading WhisperX ({args.whisper_model}) on {args.device}...")
    model, align_model, align_metadata = load_model(args.device, args.whisper_model)

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    stats = {"trimmed": [], "no_prefix": [], "no_match": [], "error": []}

    for idx, row in enumerate(rows):
        filename = row["filename"]
        intended_text = row["text"]
        wav_path = os.path.join(INPUT_DIR, filename)

        if not os.path.exists(wav_path):
            stats["error"].append((filename, intended_text, "file not found"))
            continue

        try:
            audio = whisperx.load_audio(wav_path)
            result = model.transcribe(audio, batch_size=16, language="en")
            result = whisperx.align(result["segments"], align_model,
                                    align_metadata, audio, args.device,
                                    return_char_alignments=False)

            all_words = []
            for seg in result["segments"]:
                all_words.extend(seg.get("words", []))

            if not all_words:
                stats["error"].append((filename, intended_text, "no words detected"))
                continue

            first_word_text = all_words[0]["word"].strip().lower().strip(".,!?;:")
            first_word_is_prefix = (
                first_word_text == BLOCKED_WORD or
                any(first_word_text == m for m in [
                    "asian", "agents", "vision", "in yes", "inus",
                    "easiness", "isner", "igenous", "igini", "ifness",
                ]) or
                (len(first_word_text) >= 3 and
                 _edit_distance(first_word_text, BLOCKED_WORD) <= 3)
            )

            trim_point = find_trim_point(all_words, intended_text)

            if first_word_is_prefix and trim_point is not None and trim_point > 0.05:
                if not args.dry_run:
                    trim_wav(wav_path, os.path.join(OUTPUT_DIR, filename), trim_point)
                stats["trimmed"].append((filename, intended_text,
                                         all_words[0]["word"], f"{trim_point:.3f}s"))
            else:
                # No prefix detected — copy as-is
                if not args.dry_run:
                    import shutil
                    shutil.copy2(wav_path, os.path.join(OUTPUT_DIR, filename))
                stats["no_prefix"].append((filename, intended_text, all_words[0]["word"]))

        except Exception as e:
            stats["error"].append((filename, intended_text, str(e)))

        if (idx + 1) % 25 == 0:
            print(f"  [{idx+1}/{len(rows)}] "
                  f"trimmed={len(stats['trimmed'])} "
                  f"no_prefix={len(stats['no_prefix'])} "
                  f"errors={len(stats['error'])}")

        gc.collect()
        if args.device == "cuda":
            torch.cuda.empty_cache()

    with open(OUTPUT_CSV, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["filename", "text", "status", "detail"])
        for cat in ["trimmed", "no_prefix", "error"]:
            for item in stats[cat]:
                writer.writerow([item[0], item[1], cat, item[2]])

    print("\n" + "=" * 60)
    print("PREFIX TRIMMING SUMMARY")
    print("=" * 60)
    total = sum(len(v) for v in stats.values())
    print(f"Total processed:    {total}")
    print(f"  Trimmed:          {len(stats['trimmed'])}")
    print(f"  No prefix found:  {len(stats['no_prefix'])}")
    print(f"  Errors:           {len(stats['error'])}")
    print(f"\nOutput: {OUTPUT_DIR}")
    print(f"Metadata: {OUTPUT_CSV}")


def _edit_distance(a, b):
    if len(a) < len(b):
        return _edit_distance(b, a)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for ca in a:
        curr = [prev[0] + 1]
        for j, cb in enumerate(b):
            curr.append(min(prev[j + 1] + 1, curr[j] + 1, prev[j] + (ca != cb)))
        prev = curr
    return prev[-1]


if __name__ == "__main__":
    main()
```

#### Usage

```bash
# Dry run first to see what would be trimmed
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/trim_prefix.py --dry-run

# Actually trim (GPU recommended, ~30min for 300 clips)
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/trim_prefix.py

# On CPU (slower but works):
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/trim_prefix.py --device cpu
```

#### Output

| File | Description |
|---|---|
| `training_data_v3/synthetic_trimmed/` | Trimmed WAV files (prefix removed) |
| `training_data_v3/synthetic_trimmed_metadata.csv` | Status: `trimmed`, `no_prefix`, `error` |

### Stage 2 (Advanced): SNAC Token-Level Trimming

For maximum precision, trim at the **SNAC token level** instead of the sample level. This avoids any re-encoding artifacts.

#### How It Works

SNAC at 24kHz has an exact frame-to-time mapping:

```
samples per coarse frame = 4 (stride) × 512 (hop) = 2048 samples
time per frame           = 2048 / 24000 ≈ 85.33ms
frame rate               = 24000 / 2048 ≈ 11.72 frames/sec
```

Conversion formulas:
```python
frame_idx = int(timestamp_seconds * 24000 / 2048)   # time → frame
token_offset = frame_idx * 7                          # frame → token index
time_seconds = frame_idx * 2048 / 24000               # frame → time
```

#### Two-Pass Pipeline

1. Generate all SNAC tokens via Ollama (save intermediate tokens)
2. Decode to audio via SNAC (first decode)
3. Run WhisperX to get word timestamps
4. Find where real text starts → get timestamp
5. Convert timestamp → frame index → token offset
6. Trim `tokens[offset:]` and re-decode (second decode)

#### Code Sketch

```python
SAMPLES_PER_FRAME = 2048
TOKENS_PER_FRAME = 7

def trim_tokens_at_timestamp(tokens, trim_time_seconds):
    """Trim SNAC token list at a given timestamp."""
    frame_idx = int(trim_time_seconds * SAMPLE_RATE / SAMPLES_PER_FRAME)
    # Back up 1 frame for safety (prevents cutting into first phoneme)
    frame_idx = max(0, frame_idx - 1)
    token_offset = frame_idx * TOKENS_PER_FRAME
    return tokens[token_offset:]


# In generate_synthetic.py — save tokens for later trimming:
tokens = generate_tokens(text, ollama_url, model)
audio = decode_audio(snac_model, tokens)

# First decode for Whisper analysis
save_wav(audio, "/tmp/tmp_whisper.wav")

# Run WhisperX, get trim point
trim_time = get_trim_point_via_whisperx("/tmp/tmp_whisper.wav", text)

if trim_time > 0.05:
    # Trim at token level and re-decode
    clean_tokens = trim_tokens_at_timestamp(tokens, trim_time)
    clean_audio = decode_audio(snac_model, clean_tokens)
    save_wav(clean_audio, output_path)
else:
    save_wav(audio, output_path)
```

#### Trade-offs

| Aspect | Sample-level trim | Token-level trim |
|---|---|---|
| Precision | Sample-level (0.04ms) | Frame-level (85ms) |
| Audio quality | Minor click risk at cut point | No re-encoding artifacts |
| Complexity | Simple (just slice waveform) | Requires saving intermediate tokens |
| Speed | No re-decode needed | Requires second SNAC decode (~1s on GPU) |
| Recommended for | Most use cases | Maximum quality requirements |

### Alternative: Stable-ts `align()` Method

If WhisperX has ROCm compatibility issues, use **stable-ts** which has a simpler API:

```bash
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python -m pip install stable-ts
```

```python
import stable_whisper

model = stable_whisper.load_model("base.en")

# Align KNOWN text to audio — first word's start = trim point
result = model.align("clip.wav", intended_text, language="en")
if result.words:
    trim_start = result.words[0].start  # where real content begins
```

Advantage: `model.align(audio, text)` takes the known intended text directly — no need for fuzzy matching against Whisper's transcription. The alignment tells you exactly where that text starts in the audio.

### ROCm Compatibility

- **WhisperX** uses `faster-whisper` (CTranslate2 backend) which may not have ROCm support out of the box. If GPU fails, fall back to `--device cpu` with `base.en` model (small enough for reasonable CPU speed).
- **Stable-ts** uses vanilla PyTorch Whisper, which works with the existing ROCm PyTorch setup.
- **Recommendation**: Try WhisperX first. If GPU issues occur, switch to stable-ts or use CPU mode.

## Phase 3: ASR Filtering + Aggressive Cleanup

> **Note:** After Phase 2 (automatic prefix removal), this phase operates on the **trimmed** clips in `synthetic_trimmed/`. Many clips that would have been rejected in previous rounds will now have clean audio after trimming. This phase catches the remaining clips where trimming failed or was insufficient.

### Step 3a: Whisper Transcription

```bash
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/filter_synthetic_asr.py --model medium
```

This produces `synthetic_clean_metadata.csv` with Whisper transcriptions. Runs in ~15-30 minutes for 300 clips.

### Step 3b: Aggressive Prefix Cleanup

```bash
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/aggressive_cleanup.py
```

This runs instantly (no Whisper inference — reuses existing transcriptions).

**How it works:**
1. For each clip, checks if the Whisper text has extra prefix words before the original text
2. Compares prefix words against:
   - Exact "ignis" match
   - Edit distance ≤ 3 from "ignis"
   - ~60+ known Whisper misrecognitions (`KNOWN_MISRECOGNITIONS` set)
   - Suffix patterns (-ness, -ous, -ius) with stem matching
   - Single short capitalized prefix words (likely a name)
3. Keeps clips only if the Whisper text closely matches the original text with no suspicious prefix

**Tuning the filter:**
- `SAFE_PREFIXES`: Words like "yeah", "so", "well" that are common Whisper artifacts, not "ignis" leakage
- `KNOWN_MISRECOGNITIONS`: Add new misrecognitions discovered during validation
- Edit distance threshold: Currently ≤ 3; lower to ≤ 2 for more aggressive filtering

**Output:**
- `synthetic_clean_metadata_v2.csv` with status: `kept`, `rejected_ignis`, `rejected_prefix`, `rejected_garbled`
- `synthetic_clean/` repopulated with only kept clips

### Round 2 Results for Reference

| Category | Count |
|---|---|
| Total reviewed | 250 |
| Kept | 83 (33%) |
| Rejected (literal ignis) | 11 |
| Rejected (prefix) | 156 |
| Rejected (garbled) | 0 |

**Expectation for Round 3:** The v3 model should produce cleaner output, so the keep rate should be higher (~50-70%).

## Phase 4: Dataset Assembly

```bash
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/assemble_dataset_v3.py
```

Update the script paths for v4:
- Source dirs: `training_data_v3/...` (or reuse `training_data_v2/`)
- **Trimmed clips**: `training_data_v3/synthetic_trimmed/` (from Phase 2 prefix removal)
- Synthetic metadata: `synthetic_trimmed_metadata.csv` (use trimmed clips) + `synthetic_clean_metadata_v2.csv` (from aggressive cleanup)
- Output: `training_data_v3/tokenized_dataset/`

**Dataset format:**
```
Features({
    "text": Value("string"),
    "audio": Audio(sampling_rate=24000),
    "source": Value("string"),       # "ignis" for all clips
})
```

Tokenization wraps each sample as:
```
START_OF_HUMAN + tokenize("ignis: {text}") + END_OF_TEXT + END_OF_HUMAN +
START_OF_AI + START_OF_SPEECH + audio_codes + END_OF_SPEECH + END_OF_AI
```

## Phase 5: Retraining

```bash
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/train_v3.py
```

### Configuration

Update `train_v3.py` (or create `train_v4.py`):

| Parameter | Value | Notes |
|---|---|---|
| Base model | `ignis_model_merged_v3` | Retrain from v3 merged model |
| Dataset | `training_data_v3/tokenized_dataset` | New combined dataset |
| LoRA rank | 32 | |
| LoRA alpha | 64 | |
| Target modules | q, k, v, o, gate, up, down proj | |
| use_rslora | True | |
| Epochs | 2 | More data → fewer epochs needed |
| Learning rate | 1e-4 or 5e-5 | Conservative for iterative refinement |
| Batch size | 1 (effective 4 with grad_accum) | |
| Optimizer | adamw_torch | |
| Scheduler | linear | |
| Device | CPU | GPU training crashes on RX 9070 XT (gfx1201) — CPU is the only stable option |

CPU training takes ~15-25 minutes for 167-300 samples. Reliable and simple.

```python
# In train_v3.py
model = AutoModelForCausalLM.from_pretrained(MODEL_NAME, device_map="cpu", torch_dtype=torch.bfloat16)
training_args = TrainingArguments(use_cpu=True, bf16=True, ...)
```

### Output Paths

| Artifact | Path |
|---|---|
| LoRA adapters | `orpheus/ignis_lora_adapters_v4/` |
| Merged model | `orpheus/ignis_model_merged_v4/` |
| Training logs | `orpheus/outputs_v4/` |

### Training Monitoring

- v3 training started at loss ~3.69 and ended at 2.35
- v4 should start at a lower loss since it's fine-tuning an already-improved model
- If initial loss is significantly higher than 2.35, something is wrong
- Target: final loss below 2.0

## Phase 6: GGUF Conversion & Deployment

### Convert

```bash
# F16 (~6.2 GB)
python llama.cpp/convert_hf_to_gguf.py \
    /var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v4 \
    --outfile /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-f16-v4.gguf \
    --outtype f16

# Q4_K_M (~2.0 GB, recommended)
llama-quantize \
    /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-f16-v4.gguf \
    /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-Q4_K_M-v4.gguf \
    Q4_K_M
```

### Deploy

```bash
# Update Modelfile.ignis to point to new GGUF
ollama create ignis-orpheus -f /var/mnt/hdd/tts-amd/orpheus/Modelfile.ignis
```

## Phase 7: Validation

```bash
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python orpheus/validate_v3.py
```

### Pass Criteria

| Check | Target |
|---|---|
| Literal "ignis" in Whisper transcription | 0/30 |
| Ignis-like garbled prefixes | < 3/30 |
| Voice quality | Should still sound like Ignis |
| Generation reliability | > 80% (GGUF) |
| First-chunk latency | ~0.7s with frames_per_chunk=10 |

### Test Phrases

The validation script uses 30 phrases including:
- Short commands: "Quite.", "Move.", "Yes.", "No.", "Come.", "Stop."
- Questions: "Shall we proceed?", "Is that so?", "Are you certain?"
- Medium sentences: diverse topics
- Ignis-adjacent words: "Ignore that.", "The ignition is failing.", "I see now."
- The word "Ignis." itself (tests if model can still say the name when explicitly asked)

## Alternative Approach: Change Voice Prompt Format

If iterative refinement doesn't fully solve the leakage, consider changing the voice prompt format entirely.

### Option A: Use a Non-Speech Voice Name

Train with a voice name the model won't confuse with speech, like `xignis` or `ign1s`:

```
xignis: {text}
```

This would require:
1. Re-tokenize all training data with the new voice name in `source` field
2. Retrain from the base Orpheus model (not the merged model)
3. Update `Modelfile.ignis` prompt template
4. Update `run_orpheus.py` and `speak.py` to use the new voice name

### Option B: Use Special Token Prefix

Investigate if Orpheus supports a non-text voice selector token that wouldn't be interpreted as speech.

## Files Reference

| File | Purpose |
|---|---|
| `generate_sentences.py` | Generate diverse sentence list |
| `generate_synthetic.py` | Batch audio generation via Ollama |
| `trim_prefix.py` | **Automatic ignis prefix removal via WhisperX forced alignment** |
| `filter_synthetic_asr.py` | Whisper ASR transcription + literal filter |
| `aggressive_cleanup.py` | Prefix-based leakage detection |
| `assemble_dataset_v3.py` | Dataset assembly + SNAC tokenization |
| `train_v3.py` | LoRA training script (CPU mode) |
| `validate_v3.py` | Post-deployment leakage validation |
| `ignis_gguf.md` | GGUF conversion guide |
| `Modelfile.ignis` | Ollama model definition |
| `fine_tuning.md` | Original fine-tuning documentation |
| `fine_tuning-2.md` | Round 2 plan (voice name leakage fix) |

## Lessons Learned

1. **Whisper misrecognizes "ignis" in ~15 different ways** — literal string matching is insufficient for ASR filtering
2. **The leakage appears as a spoken prefix** before the actual text — detectable by comparing Whisper output to original text
3. **Aggressive filtering removes ~67% of "ok" clips** — most synthetic data from a leaked model is contaminated
4. **Prefix trimming salvages contaminated clips** — instead of rejecting clips with ignis prefixes, use forced alignment (WhisperX) to trim the prefix and keep the clean portion
5. **WhisperX forced alignment provides ~10-20ms accuracy** — sufficient for clean trimming at word boundaries
6. **SNAC tokens map linearly to time** — 1 frame = 7 tokens = 85.33ms at 24kHz, enabling token-level trimming
7. **Iterative refinement works** — v3 reduced literal leakage to 0% and improved loss convergence
8. **CPU training is viable** — ~15-25 min per round is acceptable for iterative refinement
9. **Each round should produce cleaner data** — the model improves, so the next synthetic generation round should have fewer leaks
10. **GGUF Q4_K_M is the sweet spot** — 2.0 GB, ~3x faster than PyTorch, ~0.2 GB VRAM
