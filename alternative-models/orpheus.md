# Orpheus TTS 3B — Setup Guide

LLM-based TTS using Ollama (same infrastructure as MioTTS) + SNAC decoder. Highest quality English TTS with emotion control.

| | |
|---|---|
| **Model** | `isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF` |
| **Architecture** | Llama-3.2-3B backbone + SNAC codec |
| **Size** | ~2.36 GB (Q4_K_M) |
| **Languages** | English (+ multilingual fine-tunes: German, Bangla, Urdu, Turkish, African languages) |
| **Voice cloning** | 8 preset voices + emotion tags |
| **License** | Apache 2.0 |
| **GPU** | Ollama ROCm (LLM) + PyTorch ROCm (SNAC codec) |
| **VRAM** | ~3-4 GB |

## Prerequisites

- Ollama already installed and working with ROCm (`./scripts/ollama.sh install`)
- distrobox container running (`./scripts/dbox.sh create`)
- ROCm PyTorch in MioTTS venv (`./scripts/ollama.sh fix-torch` if needed)

## Setup

### 1. Pull the Orpheus GGUF model into Ollama

```bash
# Make sure Ollama is running
./scripts/ollama.sh start-ollama

# Pull the model
./scripts/ollama.sh pull "hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M"
```

### 2. Install SNAC decoder

```bash
VENV="/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python"

# SNAC is a tiny PyTorch model (19.8M params) — works on ROCm out of the box
./scripts/dbox.sh run "${VENV} -m pip install snac soundfile"
```

### 3. Get the inference script

```bash
# Clone the orpheus-tts-local repo (contains the GGUF inference script)
git clone https://github.com/isaiahbjork/orpheus-3b-0.1-ft-GGUF.git orpheus-gguf
```

> **Note:** If this repo URL is incorrect, check `https://huggingface.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF` for the linked inference code.

### 4. Patch the API URL for Ollama

The script defaults to LM Studio at port 1234. Point it at your Ollama instance:

```bash
# Edit the API URL in the script (adjust filename as needed)
sed -i 's|http://127.0.0.1:1234|http://localhost:8000|g' orpheus-gguf/*.py
```

## Usage

### Basic TTS

```bash
VENV="/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python"

# Using the patched script
./scripts/dbox.sh run "${VENV} orpheus-gguf/gguf_orpheus.py \
    --text 'Hello world, this is Orpheus TTS on AMD GPU.' \
    --voice tara --output output.wav"
```

### 8 preset voices

`tara`, `leah`, `jess`, `leo`, `dan`, `mia`, `zac`, `zoe`

### Emotion tags

Insert emotion tags directly in the text:

```bash
./scripts/dbox.sh run "${VENV} orpheus-gguf/gguf_orpheus.py \
    --text 'That is so funny <giggle> I cannot believe it.' \
    --voice tara --output emotional.wav"
```

Available tags: `<giggle>`, `<laugh>`, `<chuckle>`, `<sigh>`, `<cough>`, `<sniffle>`, `<groan>`, `<yawn>`, `<gasp>`

### Programmatic usage

```python
#!/usr/bin/env python3
import requests
import torch
from snac import SNAC

OLLAMA_URL = "http://localhost:8000/api/generate"
MODEL = "hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M"

def generate_speech(text: str, voice: str = "tara", output: str = "output.wav"):
    prompt = f"{voice}: {text}"

    resp = requests.post(OLLAMA_URL, json={
        "model": MODEL,
        "prompt": prompt,
        "stream": False,
    })

    raw_tokens = resp.json()["response"]

    # Parse <custom_token_N> from the response
    import re
    token_ids = [int(m.group(1)) for m in re.finditer(r"<custom_token_(\d+)>", raw_tokens)]

    # Decode with SNAC on GPU
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to(device).eval()

    # Reshape tokens into SNAC codebook format (3 codebooks: 2, 1, 4 tokens per frame)
    codes = reshape_for_snac(token_ids)  # implement based on SNAC's expected format

    with torch.inference_mode():
        audio = model.decode(codes)

    import soundfile as sf
    sf.write(output, audio.squeeze().cpu().numpy(), 24000)

generate_speech("Hello from Orpheus on AMD GPU!")
```

### Alternative: Use with existing Ollama + API server

If you're already running the full MioTTS stack, you can run Orpheus alongside it by using Ollama's model routing. Ollama supports multiple models simultaneously:

```bash
# Start the full MioTTS stack as usual
./scripts/ollama.sh start

# Orpheus model is now available in Ollama alongside MioTTS
# Just reference it by name in API calls
curl http://localhost:8000/api/generate -d '{
    "model": "hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M",
    "prompt": "tara: Hello from Orpheus.",
    "stream": false
}'
```

### Multilingual variants

Different fine-tunes for other languages — pull whichever you need:

```bash
# German
./scripts/ollama.sh pull "hf.co/unsloth/orpheus-3b-0.1-ft-GGUF:Q4_K_M"

# African languages (20 languages via Sunbird project)
./scripts/ollama.sh pull "hf.co/mradermacher/orpheus-3b-tts-multilingual-GGUF:Q4_K_M"

# Bengali
./scripts/ollama.sh pull "hf.co/asif00/orpheus-bangla-tts-gguf"

# Turkish
./scripts/ollama.sh pull "hf.co/Karayakar/Orpheus-TTS-Turkish-PT-2000-GGUF"
```

## Verification

```bash
# 1. Check Ollama has the model
./scripts/ollama.sh status
env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES \
    OLLAMA_HOST=localhost:8000 ~/.local/bin/ollama list

# 2. Check SNAC works on GPU
VENV="/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python"
./scripts/dbox.sh run "${VENV} -c \"
import torch
from snac import SNAC
print(f'torch {torch.__version__}, GPU: {torch.cuda.is_available()}')
model = SNAC.from_pretrained('hubertsiuzdak/snac_24khz')
print(f'SNAC loaded, device: {next(model.parameters()).device}')
\""
```

## Notes

- This model reuses your existing Ollama + ROCm PyTorch infrastructure — minimal setup
- SNAC is only 19.8M params — decode takes milliseconds even on CPU. GPU decode is trivial.
- The 3B model is larger than MioTTS 1.2B but produces noticeably better English quality
- Ollama handles GPU offloading automatically — the model runs fully on your RX 9070 XT
- Streaming latency is ~200ms (reducible to ~100ms with input streaming)
- If the `isaiahbjork/orpheus-3b-0.1-ft-GGUF` repo doesn't have the script, look for `gguf_orpheus.py` or `orpheus-cpp` on PyPI as alternatives
- The `orpheus-cpp` PyPI package (`pip install orpheus-cpp`) wraps llama-cpp-python + SNAC in a single install if you prefer not to use Ollama
