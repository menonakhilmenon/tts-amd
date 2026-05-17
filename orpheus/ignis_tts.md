# Ignis TTS — Fine-Tuned Orpheus Voice

Custom Orpheus TTS model fine-tuned to speak in **Ignis Scientia's** voice from Final Fantasy XV. Based on `canopylabs/orpheus-3b-0.1-ft` with LoRA, preserving full emotion tag support.

## Quick Start

```bash
# Generate a single line
./scripts/dbox.sh run "unset HSA_OVERRIDE_GFX_VERSION && unset HIP_VISIBLE_DEVICES && \
    CUDA_VISIBLE_DEVICES=0 /var/mnt/hdd/tts-amd/orpheus/train_venv/bin/python -c \"
import os, torch, wave, time
os.environ['CUDA_VISIBLE_DEVICES'] = '0'
from transformers import AutoModelForCausalLM, AutoTokenizer
from snac import SNAC

tokenizer = AutoTokenizer.from_pretrained('/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v2')
model = AutoModelForCausalLM.from_pretrained('/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v2', torch_dtype=torch.bfloat16, device_map='cuda:0')
model.eval()
snac = SNAC.from_pretrained('hubertsiuzdak/snac_24khz').to('cuda')
tokenizer.pad_token = tokenizer.eos_token

text = 'ignis: I propose an immediate diversion.'
ids = tokenizer.encode(text, add_special_tokens=True)
input_ids = torch.tensor([[128259] + ids + [128009, 128260, 128261, 128257]], dtype=torch.long, device='cuda')
with torch.no_grad():
    out = model.generate(input_ids, max_new_tokens=2048, temperature=0.6, top_p=0.9, repetition_penalty=1.1, do_sample=True, eos_token_id=[128009, 128258])
generated = out[0, input_ids.shape[1]:].tolist()
audio_tokens = [t for t in generated if 128266 <= t < 128266 + 7*4096]
# ... decode SNAC tokens to WAV (see generate_ignis_v2_test.py for full pipeline)
print(f'Generated {len(audio_tokens)} audio tokens')
\""
```

For full generation with WAV output, use the script:

```bash
# Edit the TEST_PHRASES list in the script, then run:
./scripts/dbox.sh run "unset HSA_OVERRIDE_GFX_VERSION && unset HIP_VISIBLE_DEVICES && \
    CUDA_VISIBLE_DEVICES=0 /var/mnt/hdd/tts-amd/orpheus/train_venv/bin/python \
    /var/mnt/hdd/tts-amd/orpheus/generate_ignis_v2_test.py"
```

## Emotion Tags

The model supports inline emotion tags inserted directly into the text. These produce emotional expressions in the generated speech.

### Supported Tags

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

### Usage Examples

```
ignis: <sigh> Perhaps we should reconsider our approach.
ignis: <chuckle> That was rather predictable.
ignis: Honestly, <sigh>, I don't know what to say.
ignis: <laugh> I didn't expect that outcome!
ignis: <gasp> What on earth is that?
```

Tags can be placed at the start, end, or middle of text. Multiple tags can be used in a single line.

### What Does NOT Work

Emotion word prefixes (`happy`, `sad`, `whisper`, `deep`, etc.) are **training-time metadata only** and will be spoken literally at inference. Only the angle-bracket tags above work for controlling emotion.

## Model Details

| Property | Value |
|---|---|
| **Base model** | `canopylabs/orpheus-3b-0.1-ft` (3B params, Llama-based) |
| **Fine-tuning method** | LoRA (rank 32, alpha 64, rsLoRA) |
| **Voice name** | `ignis` |
| **Merged model** | `orpheus/ignis_model_merged_v2/` (~6.2 GB) |
| **LoRA adapters** | `orpheus/ignis_lora_adapters_v2/` (~93 MB) |
| **Sample rate** | 24 kHz, mono, 16-bit WAV |
| **Training data** | 84 clips (9.9 min) from FFXV Ignis voice lines |

## File Structure

```
orpheus/
├── ignis_tts.md                      # This file
├── fine_tuning.md                    # Detailed fine-tuning guide
├── README.md                         # Base Orpheus TTS docs
│
├── ignis_model_merged_v2/            # Final merged model (~6.2 GB)
├── ignis_lora_adapters_v2/           # LoRA weights (~93 MB)
│
├── generate_ignis_v2_test.py         # Inference script with emotion tags
├── generate_ignis.py                 # v1 basic inference (no emotions)
├── run_orpheus.py                    # Ollama-based inference (stock voices)
│
├── train_v2.py                       # LoRA training script (ft base)
├── train.py                          # v1 training script (pretrained base)
├── prepare_data.py                   # Data prep pipeline (VAD → Whisper → SER)
├── auto_qc.py                        # Automated quality control filter
├── tokenize_data.py                  # SNAC tokenization
│
├── train_venv/                       # Python venv for training/inference
└── training_data/
    ├── clips/                        # 84 source WAV clips (24kHz mono)
    ├── metadata.csv                  # Full metadata
    ├── metadata_clean.csv            # After QC filtering
    ├── raw_dataset/                  # HuggingFace audio+text dataset
    └── tokenized_dataset/            # SNAC-tokenized (input for training)
```

## Running Inference

### Prerequisites

- Distrobox container `tts-amd` running
- Training venv at `orpheus/train_venv/` with: `torch+rocm7.1`, `transformers`, `peft`, `snac`, `accelerate`
- AMD GPU with ROCm (RX 9070 XT tested)

### Environment Variables

Always set these before running to avoid GPU detection issues:

```bash
unset HSA_OVERRIDE_GFX_VERSION
unset HIP_VISIBLE_DEVICES
export CUDA_VISIBLE_DEVICES=0
```

### Custom Inference Script

The easiest approach is to copy and modify `generate_ignis_v2_test.py`. Edit the `TEST_PHRASES` list with your desired text (with or without emotion tags), then run:

```bash
./scripts/dbox.sh run "unset HSA_OVERRIDE_GFX_VERSION && unset HIP_VISIBLE_DEVICES && \
    CUDA_VISIBLE_DEVICES=0 /var/mnt/hdd/tts-amd/orpheus/train_venv/bin/python \
    /var/mnt/hdd/tts-amd/orpheus/generate_ignis_v2_test.py"
```

Output WAV files go to `orpheus/ignis_v2_test/` by default (configurable in the script).

### Prompt Format

The model expects input in this specific token format:

```
[128259] + tokenize("ignis: {your text here}") + [128009, 128260, 128261, 128257]
```

| Token ID | Name | Purpose |
|---|---|---|
| 128259 | `START_OF_HUMAN` | Begin user input |
| 128009 | `END_OF_TEXT` | End text content |
| 128260 | `END_OF_HUMAN` | End user input |
| 128261 | `START_OF_AI` | Begin model output |
| 128257 | `START_OF_SPEECH` | Begin audio generation |
| 128258 | `END_OF_SPEECH` | End audio (model generates this) |

The voice name `ignis:` prefix is required — it tells the model which voice to use.

### Generation Parameters

Recommended settings:

```python
max_new_tokens=2048
temperature=0.6
top_p=0.9
repetition_penalty=1.1
do_sample=True
eos_token_id=[128009, 128258]
```

## Re-Training (If Needed)

The full pipeline is documented in `fine_tuning.md`. Summary:

```bash
# Phase 1: Data preparation (from source audio)
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
    /var/mnt/hdd/tts-amd/orpheus/prepare_data.py"

# Phase 1.3: Auto QC
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
    /var/mnt/hdd/tts-amd/orpheus/auto_qc.py"

# Phase 2: SNAC tokenization
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
    /var/mnt/hdd/tts-amd/orpheus/tokenize_data.py"

# Phase 3: LoRA training (~1 min on RX 9070 XT)
./scripts/dbox.sh run "unset HSA_OVERRIDE_GFX_VERSION && unset HIP_VISIBLE_DEVICES && \
    CUDA_VISIBLE_DEVICES=0 /var/mnt/hdd/tts-amd/orpheus/train_venv/bin/python \
    /var/mnt/hdd/tts-amd/orpheus/train_v2.py"
```

Training uses `canopylabs/orpheus-3b-0.1-ft` as the base to preserve emotion tag support.

## Performance

| Metric | Value |
|---|---|
| Model load time | ~6s (cached) |
| Inference per phrase | ~3-5s (2-4s audio) |
| Training time (84 clips, 3 epochs) | ~66s |
| VRAM usage (inference) | ~6.6 GB |
| VRAM usage (training) | ~10-12 GB |

## Converting to Ollama GGUF (Optional)

To use via Ollama instead of direct PyTorch:

```bash
# 1. Convert to GGUF
git clone https://github.com/ggerganov/llama.cpp
cd llama.cpp && pip install -r requirements.txt
python convert_hf_to_gguf.py /var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v2 \
    --outfile /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-f16.gguf --outtype f16

# 2. Quantize
./llama-quantize /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-f16.gguf \
    /var/mnt/hdd/tts-amd/orpheus/ignis-orpheus-Q4_K_M.gguf Q4_K_M

# 3. Create Ollama model
ollama create ignis-orpheus -f /var/mnt/hdd/tts-amd/orpheus/Modelfile.ignis
```

Then modify `run_orpheus.py` to use model `ignis-orpheus` and voice `ignis`.
