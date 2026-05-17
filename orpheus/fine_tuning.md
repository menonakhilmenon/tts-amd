# Fine-Tuning Orpheus TTS — Ignis (Final Fantasy XV) Voice

## Goal

Fine-tune the Orpheus TTS 3B model to speak in Ignis Scientia's voice, using the source audio file containing voice lines and sound effects from Final Fantasy XV.

## Source Audio

- **File:** `/var/mnt/hdd/tts-amd/Final Fantasy XV_ All Ignis Voice Sounds.mp3` (~15MB)
- **Contents:** Mix of voice lines (with various emotions) and sound effects

## Hardware & Software

| Component | Value |
|---|---|
| **GPU** | AMD Radeon RX 9070 XT (RDNA4 / gfx1201), 16GB VRAM |
| **ROCm** | 7.2 (native RDNA4 support, no `HSA_OVERRIDE_GFX_VERSION`) |
| **PyTorch** | `torch==2.12.0+rocm7.2` (in `MioTTS-Inference/.venv`) |
| **Python** | 3.12.12 |
| **Disk** | 2.2TB free on `/var/mnt/hdd/` |
| **Container** | `tts-amd` distrobox (Ubuntu 22.04) |

---

## Overview of the Pipeline

```
Phase 1: Data Preparation (local ROCm)
  MP3 → split into clips → transcribe → classify emotions → manual QC → HF Dataset

Phase 2: Audio Tokenization (local ROCm)
  HF Dataset → SNAC encode → tokenized dataset (input_ids)

Phase 3: LoRA Fine-Tuning (local ROCm, ~8-12GB VRAM)
  Tokenized dataset → train with Unsloth or modified canopy scripts

Phase 4: Inference
  Fine-tuned model → Ollama GGUF or direct PyTorch inference
```

---

## Phase 1: Data Preparation

### 1.1 Install Dependencies

```bash
# Inside the distrobox container, using the existing venv
/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python -m pip install \
    silero-vad \
    openai-whisper \
    pydub

# Already installed in venv: faster-whisper, pydub, soundfile, torch+rocm, snac
```

> **Note on faster-whisper:** It uses CTranslate2 which requires CUDA. On AMD ROCm, use
> `openai-whisper` instead (pure PyTorch, works with ROCm). If faster-whisper works with
> `device="cpu"`, it can be used as a slower fallback.

### 1.2 Pipeline: Split Source Audio into Training Clips

The pipeline is a Python script that performs these steps:

#### Step 1 — Voice Activity Detection (Silero VAD)

Detect speech segments in the source MP3, filtering out silence and most sound effects.

```python
from silero_vad import load_silero_vad, read_audio, get_speech_timestamps

vad_model = load_silero_vad()
wav = read_audio("source.mp3")  # auto-converts to 16kHz internally

speech_timestamps = get_speech_timestamps(
    wav,
    vad_model,
    return_seconds=True,
    min_silence_duration_ms=300,   # merge segments closer than 300ms
    min_speech_duration_ms=500,    # discard segments shorter than 500ms
)

# Returns: [{'start': 0.5, 'end': 2.3}, {'start': 3.1, 'end': 5.8}, ...]
```

#### Step 2 — Split Audio on VAD Boundaries

```python
from pydub import AudioSegment

audio = AudioSegment.from_file("source.mp3")

clips = []
for ts in speech_timestamps:
    start_ms = int(ts["start"] * 1000)
    end_ms = int(ts["end"] * 1000)
    clip = audio[start_ms:end_ms]
    duration_s = len(clip) / 1000.0

    # Orpheus wants 3-13 second clips
    if 2.0 <= duration_s <= 15.0:
        clips.append(clip)
```

#### Step 3 — Filter Speech from SFX via Transcription

Use Whisper to transcribe each clip. Clips with no recognizable speech are likely sound effects — discard them.

```python
import whisper

whisper_model = whisper.load_model("medium")  # or "large-v3" for best accuracy

valid_clips = []
for i, clip in enumerate(clips):
    temp_path = f"/tmp/clip_{i}.wav"
    clip.export(temp_path, format="wav")

    result = whisper_model.transcribe(temp_path, fp16=True)
    text = result["text"].strip()

    # Discard empty/gibberish transcriptions (SFX, grunts, etc.)
    if len(text) < 5:
        continue
    if text in ("...", "[music]", "(laughs)"):
        continue

    valid_clips.append({"clip": clip, "text": text, "index": i})
```

#### Step 4 — Emotion Classification

Use a wav2vec2-based Speech Emotion Recognition (SER) model to classify each clip.

```python
from transformers import pipeline

ser_classifier = pipeline(
    "audio-classification",
    model="ehcalabres/wav2vec2-lg-xlsr-en-speech-emotion-recognition",
    device=0,  # GPU
)

# SER emotion → Orpheus emotion tag mapping
EMOTION_MAP = {
    "anger":    "angry",
    "disgust":  "disgust",
    "fear":     "frustrated",
    "happiness": "excited",
    "sadness":  "sad",
    "surprise": "surprise",
    "neutral":  None,        # no tag needed for neutral
}

for item in valid_clips:
    temp_path = f"/tmp/clip_{item['index']}.wav"
    scores = ser_classifier(temp_path)
    top_emotion = scores[0]["label"].lower()
    confidence = scores[0]["score"]

    item["emotion_raw"] = top_emotion
    item["emotion_confidence"] = confidence
    item["emotion_tag"] = EMOTION_MAP.get(top_emotion)
```

#### Step 5 — Format Conversion & Export

Convert each clip to 24kHz mono 16-bit WAV (Orpheus format) and export.

```python
import os

OUTPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/training_data/clips"
os.makedirs(OUTPUT_DIR, exist_ok=True)

for item in valid_clips:
    clip = item["clip"]
    clip = clip.set_frame_rate(24000).set_channels(1).set_sample_width(2)

    filename = f"ignis_{item['index']:04d}.wav"
    clip.export(os.path.join(OUTPUT_DIR, filename), format="wav")
    item["filename"] = filename
```

#### Step 6 — Assemble HuggingFace Dataset

Create the dataset in the format Orpheus expects: `{text, audio, source}` columns.

```python
from datasets import Dataset, Audio

texts = []
audio_paths = []
sources = []

for item in valid_clips:
    text = item["text"]

    # Embed emotion tag in text if detected
    tag = item.get("emotion_tag")
    if tag and tag != "neutral":
        text = f"<{tag}> {text}"

    texts.append(text)
    audio_paths.append(os.path.join(OUTPUT_DIR, item["filename"]))
    sources.append("ignis")

dataset = Dataset.from_dict({
    "text": texts,
    "audio": audio_paths,
    "source": sources,
}).cast_column("audio", Audio(sampling_rate=24000))

# Save locally
dataset.save_to_disk("/var/mnt/hdd/tts-amd/orpheus/training_data/raw_dataset")

# Optionally push to HuggingFace Hub
# dataset.push_to_hub("your-username/ignis-orpheus-tts")
```

### 1.3 Manual Quality Control

**This is critical.** Automated pipelines make mistakes. After generating the dataset:

1. **Listen to each clip** — verify it's clean speech, not SFX/music
2. **Verify transcriptions** — Whisper can hallucinate or mishear
3. **Verify emotion tags** — SER models are ~80% accurate, many will be wrong
4. **Fix emotion tags** — insert appropriate tags in the text:
   - Orpheus inference tags: `<laugh>`, `<chuckle>`, `<sigh>`, `<cough>`, `<sniffle>`, `<groan>`, `<yawn>`, `<gasp>`
   - Training emotion words: `happy`, `sad`, `angry`, `excited`, `frustrated`, `whisper`, `surprise`, `disgust`, `curious`, `crying`, `deep`, `sleepy`, `shout`, `fast`, `slow`
5. **Discard bad clips** — any with background music, overlapping speech, or heavy noise

Target: **at least 50 clips, ideally 300+** for best voice quality.

### 1.4 Expected Dataset Format

Each row in the HuggingFace Dataset:

| Column | Type | Example |
|---|---|---|
| `text` | string | `"I propose an immediate diversion."` |
| `text` (with emotion) | string | `"<sigh> That was a close one."` |
| `audio` | Audio(24kHz) | WAV bytes, 3-13 seconds |
| `source` | string | `"ignis"` |

---

## Phase 2: Audio Tokenization (SNAC Preprocessing)

Convert the raw audio+text dataset into tokenized `input_ids` that the Llama model can train on.

### 2.1 SNAC Encoding

```python
import torch
import torchaudio.transforms as T
from snac import SNAC

snac_model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")

TOKENIZER_LENGTH = 128256
AUDIO_TOKENS_START = TOKENIZER_LENGTH + 10  # 128266

def tokenize_audio(waveform, sample_rate):
    """Encode audio waveform into SNAC codebook tokens."""
    waveform = torch.from_numpy(waveform).unsqueeze(0).to(dtype=torch.float32)
    waveform = T.Resample(orig_freq=sample_rate, new_freq=24000)(waveform)
    waveform = waveform.unsqueeze(0).to("cuda")

    with torch.inference_mode():
        codes = snac_model.encode(waveform)

    all_codes = []
    for i in range(codes[0].shape[1]):
        all_codes.append(codes[0][0][i].item() + AUDIO_TOKENS_START)
        all_codes.append(codes[1][0][2*i].item() + AUDIO_TOKENS_START + 4096)
        all_codes.append(codes[2][0][4*i].item() + AUDIO_TOKENS_START + 2*4096)
        all_codes.append(codes[2][0][(4*i)+1].item() + AUDIO_TOKENS_START + 3*4096)
        all_codes.append(codes[1][0][(2*i)+1].item() + AUDIO_TOKENS_START + 4*4096)
        all_codes.append(codes[2][0][(4*i)+2].item() + AUDIO_TOKENS_START + 5*4096)
        all_codes.append(codes[2][0][(4*i)+3].item() + AUDIO_TOKENS_START + 6*4096)

    return all_codes

def remove_duplicate_frames(codes_list):
    """Remove consecutive duplicate audio frames."""
    if len(codes_list) % 7 != 0:
        return codes_list
    result = codes_list[:7]
    for i in range(7, len(codes_list), 7):
        if codes_list[i] != result[-7]:
            result.extend(codes_list[i:i+7])
    return result
```

### 2.2 Build input_ids

```python
from transformers import AutoTokenizer

tokenizer = AutoTokenizer.from_pretrained("canopylabs/orpheus-tts-0.1-pretrained")

# Special tokens
START_OF_HUMAN = 128259
END_OF_HUMAN   = 128260
START_OF_AI    = 128261
START_OF_SPEECH = 128257
END_OF_SPEECH  = 128258
END_OF_TEXT    = 128009
END_OF_AI      = 128262

def create_input_ids(text, audio_codes, source="ignis"):
    text_prompt = f"{source}: {text}"
    text_ids = tokenizer.encode(text_prompt, add_special_tokens=True)
    text_ids.append(END_OF_TEXT)

    input_ids = (
        [START_OF_HUMAN]
        + text_ids
        + [END_OF_HUMAN]
        + [START_OF_AI]
        + [START_OF_SPEECH]
        + audio_codes
        + [END_OF_SPEECH]
        + [END_OF_AI]
    )
    return input_ids
```

### 2.3 Process Full Dataset

```python
from datasets import load_from_disk

raw_dataset = load_from_disk("/var/mnt/hdd/tts-amd/orpheus/training_data/raw_dataset")

def preprocess_example(example):
    audio = example["audio"]
    codes = tokenize_audio(audio["array"], audio["sampling_rate"])
    codes = remove_duplicate_frames(codes)

    input_ids = create_input_ids(example["text"], codes, example.get("source", "ignis"))

    example["input_ids"] = input_ids
    example["labels"] = input_ids
    example["attention_mask"] = [1] * len(input_ids)
    return example

tokenized_dataset = raw_dataset.map(preprocess_example)
tokenized_dataset.save_to_disk("/var/mnt/hdd/tts-amd/orpheus/training_data/tokenized_dataset")
```

**Expected processing time:** <1 minute per 1000 clips.

---

## Phase 3: Fine-Tuning

Two options for training on AMD ROCm. Both work on the RX 9070 XT.

### Option A: Unsloth (Recommended)

Unsloth handles AMD/ROCm automatically — falls back to xformers when FlashAttention is unavailable, provides optimized kernels, and supports 4-bit quantization for lower VRAM usage.

#### 3A.1 Create Training Environment

```bash
# Create a separate venv for training (avoid conflicts with inference venv)
python3 -m venv /var/mnt/hdd/tts-amd/orpheus/train_venv
source /var/mnt/hdd/tts-amd/orpheus/train_venv/bin/activate
pip install uv

# Install ROCm PyTorch (use rocm7.1 wheels — no 7.2 wheels yet)
uv pip install "torch>=2.4,<2.11.0" "torchvision<0.26.0" "torchaudio<2.11.0" \
    --index-url https://download.pytorch.org/whl/rocm7.1 --upgrade --force-reinstall

# Install Unsloth with AMD extras
uv pip install "unsloth[amd]"

# Install ROCm-compatible bitsandbytes (CRITICAL — stable version has NaN bug on AMD)
pip install --force-reinstall --no-cache-dir --no-deps \
    "https://github.com/bitsandbytes-foundation/bitsandbytes/releases/download/continuous-release_main/bitsandbytes-1.33.7.preview-py3-none-manylinux_2_24_x86_64.whl"

# Install remaining deps
uv pip install snac transformers datasets trl peft accelerate wandb
```

#### 3A.2 Training Script

```python
import torch
from unsloth import FastLanguageModel
from trl import SFTTrainer
from transformers import TrainingArguments
from peft import LoraConfig

# Load model (Unsloth handles AMD fallback automatically)
model, tokenizer = FastLanguageModel.from_pretrained(
    model_name="canopylabs/orpheus-tts-0.1-pretrained",
    max_seq_length=8192,
    dtype=torch.bfloat16,
    load_in_4bit=True,  # 4-bit saves VRAM (~4-6GB instead of ~8-12GB)
)

# Add LoRA adapters
model = FastLanguageModel.get_peft_model(
    model,
    r=32,
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                     "gate_proj", "up_proj", "down_proj"],
    lora_alpha=64,
    lora_dropout=0,
    bias="none",
    use_gradient_checkpointing="unsloth",
    random_state=3407,
    use_rslora=True,
)

# Load tokenized dataset
from datasets import load_from_disk
dataset = load_from_disk("/var/mnt/hdd/tts-amd/orpheus/training_data/tokenized_dataset")

# Train
trainer = SFTTrainer(
    model=model,
    tokenizer=tokenizer,
    train_dataset=dataset,
    args=TrainingArguments(
        per_device_train_batch_size=1,
        gradient_accumulation_steps=4,
        warmup_steps=5,
        num_train_epochs=3,
        learning_rate=2e-4,
        logging_steps=1,
        optim="adamw_8bit",
        weight_decay=0.001,
        lr_scheduler_type="linear",
        seed=3407,
        output_dir="/var/mnt/hdd/tts-amd/orpheus/outputs",
        bf16=True,
        report_to="none",  # or "wandb" for logging
    ),
)

trainer.train()

# Merge LoRA weights and save
model.save_pretrained("/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged")
tokenizer.save_pretrained("/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged")
```

#### 3A.3 VRAM Estimates

| Config | Estimated VRAM |
|---|---|
| 4-bit quantized + LoRA rank 32 | ~4-6 GB |
| bf16 + LoRA rank 32 | ~8-12 GB |
| bf16 full fine-tune | ~12-14 GB |

All fit within the RX 9070 XT's 16GB.

---

### Option B: Modified Canopy Scripts with SDPA

A simpler approach: clone the official Orpheus repo and change one line.

#### 3B.1 Setup

```bash
source /var/mnt/hdd/tts-amd/orpheus/train_venv/bin/activate

# Clone the official repo
git clone https://github.com/canopyai/Orpheus-TTS.git /var/mnt/hdd/tts-amd/orpheus/Orpheus-TTS

# Install deps (skip flash_attn)
pip install transformers datasets wandb trl peft accelerate torch snac
```

#### 3B.2 Fix for AMD ROCm

The **only change** needed — replace `flash_attention_2` with `sdpa` in these files:

| File | Line | Change |
|---|---|---|
| `Orpheus-TTS/finetune/train.py` | ~25 | `attn_implementation="flash_attention_2"` → `"sdpa"` |
| `Orpheus-TTS/finetune/lora.py` | ~27 | `attn_implementation="flash_attention_2"` → `"sdpa"` |
| `Orpheus-TTS/pretrain/train.py` | ~119 | `attn_implementation="flash_attention_2"` → `"sdpa"` |

PyTorch SDPA works on ROCm via its C++ math backend. `bf16=True` works on RDNA4. No other changes needed.

#### 3B.3 Configure & Train

```bash
# Edit config
cat > /var/mnt/hdd/tts-amd/orpheus/Orpheus-TTS/finetune/config.yaml << EOF
TTS_dataset: /var/mnt/hdd/tts-amd/orpheus/training_data/tokenized_dataset
model_name: "canopylabs/orpheus-tts-0.1-pretrained"
epochs: 3
batch_size: 1
number_processes: 1
pad_token: 128263
save_steps: 100
learning_rate: 5.0e-5
save_folder: "/var/mnt/hdd/tts-amd/orpheus/checkpoints"
project_name: "ignis-orpheus"
run_name: "ignis-lora"
EOF

# Train (LoRA)
cd /var/mnt/hdd/tts-amd/orpheus/Orpheus-TTS/finetune
accelerate launch lora.py
```

---

## Phase 4: Inference with Fine-Tuned Model

### 4.1 Direct PyTorch Inference

```python
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer
from snac import SNAC

model_path = "/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged"
tokenizer = AutoTokenizer.from_pretrained(model_path)
model = AutoModelForCausalLM.from_pretrained(
    model_path,
    attn_implementation="sdpa",
    torch_dtype=torch.bfloat16,
    device_map="cuda",
)
snac_model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")

# Generate speech (same token format as run_orpheus.py)
text = "I propose an immediate diversion."
prompt = f"ignis: {text}"
# ... decode SNAC tokens from model output → 24kHz WAV
```

### 4.2 Convert to Ollama GGUF (Optional)

To use the fine-tuned model through the existing Ollama setup:

```bash
# 1. Convert merged model to GGUF using llama.cpp
git clone https://github.com/ggerganov/llama.cpp
cd llama.cpp
pip install -r requirements.txt
python convert_hf_to_gguf.py /var/mnt/hdd/tts-amd/orpheus/ignis_model_merged \
    --outfile /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-f16.gguf \
    --outtype f16

# 2. Quantize for smaller size
./llama-quantize /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-f16.gguf \
    /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-Q4_K_M.gguf Q4_K_M

# 3. Create Ollama Modelfile
cat > /var/mnt/hdd/tts-amd/orpheus/Modelfile.ignis << EOF
FROM /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-Q4_K_M.gguf
TEMPLATE """{{- if .Messages }}{{- range $i, $m := .Messages }}{{ .Role }}: {{ .Content }}{{ end }}{{- else }}{{ .Prompt }}{{- end }}"""
PARAMETER stop "</s>"
PARAMETER stop "<|end_of_text|>"
PARAMETER stop "<|eot_id|>"
PARAMETER num_predict 4096
EOF

# 4. Create and run in Ollama
ollama create ignis-orpheus -f /var/mnt/hdd/tts-amd/orpheus/Modelfile.ignis
```

Then modify `run_orpheus.py` to use the `ignis-orpheus` model and `ignis` voice name.

---

## ROCm Gotchas & Troubleshooting

| Issue | Solution |
|---|---|
| `flash_attention_2` not found | Use `attn_implementation="sdpa"` — it's a 1-line fix |
| Unsloth FlashAttention warning on AMD | Safe to ignore — falls back to xformers automatically |
| bitsandbytes NaN outputs on AMD | Must use pre-release wheel (v1.33.7.preview), not stable |
| `HSA_OVERRIDE_GFX_VERSION` set by system | Unset it: `unset HSA_OVERRIDE_GFX_VERSION` (not needed for RDNA4) |
| `HIP_VISIBLE_DEVICES` hides GPU | Unset it: `unset HIP_VISIBLE_DEVICES` |
| No ROCm 7.2 PyTorch wheels | Use rocm7.1 wheels — they work on 7.2 systems |
| faster-whisper won't use GPU | Uses CTranslate2 (CUDA-only). Use `openai-whisper` with ROCm PyTorch instead |
| OOM during training | Reduce `gradient_accumulation_steps`, use `load_in_4bit=True`, or reduce `max_seq_length` |
| Training loss not decreasing | Check: dataset quality, learning rate (try 1e-4 to 5e-4), verify tokenized data format |

---

## Timeline Estimate

| Phase | Time | Notes |
|---|---|---|
| Data prep pipeline (script) | 2-4 hours | Write + debug the splitting/transcription pipeline |
| Data prep (run on source MP3) | 10-30 min | Silero VAD + Whisper + SER on 15MB MP3 |
| Manual QC | 1-3 hours | Listen to clips, verify transcriptions, fix emotion tags |
| SNAC tokenization | <5 min | For ~100-300 clips |
| LoRA training (300 clips, 3 epochs) | 30-90 min | On RX 9070 XT with 4-bit quantization |
| GGUF conversion (optional) | 15-30 min | llama.cpp conversion + quantization |

---

## References

- [Orpheus TTS (Canopy)](https://github.com/canopyai/Orpheus-TTS) — official repo with finetune scripts
- [canopylabs/zac-sample-dataset](https://huggingface.co/datasets/canopylabs/zac-sample-dataset) — sample dataset format
- [Unsloth Orpheus Notebook](https://colab.research.google.com/github/unslothai/notebooks/blob/main/nb/Orpheus_(3B)-TTS.ipynb)
- [Unsloth AMD Guide](https://docs.unsloth.ai/get-started/installing-unsloth/amd-gpus)
- [Silero VAD](https://github.com/snakers4/silero-vad) — voice activity detection
- [OpenAI Whisper](https://github.com/openai/whisper) — speech transcription
- [SNAC Codec](https://huggingface.co/hubertsiuzdak/snac_24khz) — 24kHz audio tokenizer
