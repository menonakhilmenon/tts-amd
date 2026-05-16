# OuteTTS 1.0 (0.6B) — Setup Guide

Python-based TTS with llama-cpp-python for GGUF inference + DAC codec via PyTorch. Works like the current MioTTS pattern.

| | |
|---|---|
| **Model** | `OuteAI/OuteTTS-1.0-0.6B-GGUF` |
| **Architecture** | Qwen3 0.6B backbone + DAC (Descript Audio Codec) |
| **Size** | ~300-650MB depending on quant |
| **Languages** | 14 (EN, ZH, NL, FR, GE, HU, IT, JA, KO, LV, PL, RU, ES + more) |
| **Voice cloning** | Yes (reference audio) |
| **License** | Apache 2.0 |
| **GPU** | llama.cpp ROCm/Vulkan (LLM) + PyTorch ROCm (codec) |
| **VRAM** | ~500MB-1GB |
| **Maturity** | v0.4.4, 1.4k stars |

## Prerequisites

- distrobox container running (`./scripts/dbox.sh create`)
- ROCm PyTorch already installed in MioTTS venv (or create a new venv)

## Setup

### Option A: Use existing MioTTS venv (quickest)

The MioTTS venv already has ROCm PyTorch 2.12.0+rocm7.2.

```bash
VENV="/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python"

# Install outetts with llama-cpp-python built for ROCm
./scripts/dbox.sh run "CMAKE_ARGS='-DGGML_HIPBLAS=on' ${VENV} -m pip install outetts --upgrade"
```

### Option B: Use Vulkan instead of ROCm for llama.cpp

```bash
VENV="/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python"

./scripts/dbox.sh run "CMAKE_ARGS='-DGGML_VULKAN=on' ${VENV} -m pip install outetts --upgrade"
```

### Option C: Dedicated venv

```bash
./scripts/dbox.sh run "python3 -m venv /var/mnt/hdd/tts-amd/outetts-venv"

# Install ROCm PyTorch
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/outetts-venv/bin/pip install \
    torch torchvision torchaudio \
    --index-url https://download.pytorch.org/whl/rocm7.2"

# Install outetts with ROCm llama.cpp
./scripts/dbox.sh run "CMAKE_ARGS='-DGGML_HIPBLAS=on' \
    /var/mnt/hdd/tts-amd/outetts-venv/bin/pip install outetts --upgrade"
```

## Usage

### Basic TTS

```python
#!/usr/bin/env python3
import outetts

interface = outetts.Interface(
    config=outetts.ModelConfig.auto_config(
        model=outetts.Models.VERSION_1_0_SIZE_0_6B,
        backend=outetts.Backend.LLAMACPP,
        quantization=outetts.LlamaCppQuantization.Q8_0
    )
)

speaker = interface.load_default_speaker(name="EN-FEMALE-1-NEUTRAL")

output = interface.generate(
    config=outetts.GenerationConfig(
        text="Hello, this is a test of OuteTTS on AMD GPU.",
        speaker=speaker,
        sampler_config=outetts.SamplerConfig(temperature=0.4),
    )
)
output.save("output.wav")
```

### Voice cloning from reference audio

```python
import outetts

interface = outetts.Interface(
    config=outetts.ModelConfig.auto_config(
        model=outetts.Models.VERSION_1_0_SIZE_0_6B,
        backend=outetts.Backend.LLAMACPP,
        quantization=outetts.LlamaCppQuantization.Q8_0
    )
)

# Create speaker from reference audio (5-15 seconds recommended)
speaker = interface.create_speaker(
    audio_path="reference.wav",
    transcription="The transcript of the reference audio goes here."
)

output = interface.generate(
    config=outetts.GenerationConfig(
        text="This will sound like the reference speaker.",
        speaker=speaker,
    )
)
output.save("cloned.wav")
```

### Available default speakers

Run inside the container to list built-in speakers:

```bash
./scripts/dbox.sh run "${VENV} -c \"import outetts; print([s for s in dir(outetts.Speakers) if not s.startswith('_')])\""
```

### Available quantizations

| Quant | Size | Notes |
|-------|------|-------|
| Q2_K | ~301 MB | Smallest, some quality loss |
| Q4_K_M | ~400 MB | Good balance |
| Q8_0 | ~646 MB | Recommended |
| F16 | ~1.23 GB | Near-lossless |

## Verification

```bash
# Verify GPU is being used
./scripts/dbox.sh run "${VENV} -c \"
import torch
print(f'PyTorch: {torch.__version__}')
print(f'GPU available: {torch.cuda.is_available()}')
if torch.cuda.is_available():
    print(f'GPU name: {torch.cuda.get_device_name(0)}')

import llama_cpp
print('llama-cpp-python loaded')
\""
```

If `torch.cuda.is_available()` is `False`, ROCm PyTorch needs fixing:

```bash
./scripts/ollama.sh fix-torch
```

## Running as a server

Create a simple FastAPI wrapper (similar to MioTTS's `run_server.py`):

```python
#!/usr/bin/env python3
from fastapi import FastAPI
from fastapi.responses import FileResponse
import outetts
import tempfile
import os

app = FastAPI()
interface = None

@app.on_event("startup")
def startup():
    global interface
    interface = outetts.Interface(
        config=outetts.ModelConfig.auto_config(
            model=outetts.Models.VERSION_1_0_SIZE_0_6B,
            backend=outetts.Backend.LLAMACPP,
            quantization=outetts.LlamaCppQuantization.Q8_0
        )
    )

@app.get("/health")
def health():
    return {"status": "ok"}

@app.post("/tts")
def tts(text: str, speaker: str = "EN-FEMALE-1-NEUTRAL"):
    spk = interface.load_default_speaker(name=speaker)
    output = interface.generate(
        config=outetts.GenerationConfig(
            text=text, speaker=spk,
            sampler_config=outetts.SamplerConfig(temperature=0.4),
        )
    )
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    output.save(tmp.name)
    return FileResponse(tmp.name, media_type="audio/wav", filename="output.wav")
```

```bash
./scripts/dbox.sh run "${VENV} -m pip install fastapi uvicorn"
./scripts/dbox.sh run "${VENV} -m uvicorn server:app --host 0.0.0.0 --port 8002"
```

## Notes

- If `llama-cpp-python` fails to build with HIPBLAS, try the Vulkan path (`GGML_VULKAN=on`) — slightly slower but more portable
- The `outetts` package auto-downloads GGUF models from HuggingFace on first use
- For the 1.0B model variant, use `Models.VERSION_1_0_SIZE_1_0` (23+ languages, larger VRAM)
- Repetition penalty range is set to 64 by the library automatically — don't override it
