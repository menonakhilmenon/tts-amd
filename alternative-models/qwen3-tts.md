# Qwen3-TTS 1.7B via CrispASR — Setup Guide

Pure C++/GGML TTS engine. Entire pipeline runs on GPU via Vulkan — **no Python, no PyTorch needed**. Best quality-to-size ratio.

| | |
|---|---|
| **Model** | `cstr/qwen3-tts-1.7b-customvoice-GGUF` (fixed speakers) or `Solidaxel/Qwen3-TTS-12Hz-1.7B-Base-GGUF` (voice cloning) |
| **Architecture** | Qwen3 1.7B talker + 0.1B predictor + Qwen3-TTS-Tokenizer-12Hz codec |
| **Size** | ~2-4GB depending on variant |
| **Languages** | English, Chinese (Beijing/Sichuan dialects) |
| **Voice cloning** | Yes (Base variant, ICL with reference audio) |
| **License** | Apache 2.0 |
| **GPU** | GGML Vulkan |
| **VRAM** | ~2-4GB |
| **RTF** | ~0.35 on similar GPUs |

## Prerequisites

- distrobox container running (`./scripts/dbox.sh create`)
- Vulkan drivers on host (already present for RX 9070 XT)
- Build tools: cmake, g++, git

## Setup

### 1. Install build dependencies

```bash
./scripts/dbox.sh run "sudo apt-get update && sudo apt-get install -y cmake g++ git"
```

### 2. Clone CrispASR

```bash
git clone https://github.com/nicobailey/CrispASR.git
```

> **Note:** The actual repo URL may differ. Check `https://huggingface.co/cstr/qwen3-tts-1.7b-customvoice-GGUF` for the latest CrispASR link.

### 3. Build with Vulkan

```bash
cd CrispASR
mkdir -p build && cd build
cmake .. -DCMAKE_BUILD_TYPE=Release -DGGML_VULKAN=ON
cmake --build . --config Release -j "$(nproc)"
cd ../..
```

### 4. Download models

#### CustomVoice variant (9 built-in speakers, no reference audio needed)

```bash
mkdir -p CrispASR/models
./scripts/dbox.sh run "pip install huggingface-hub"
./scripts/dbox.sh run "huggingface-cli download cstr/qwen3-tts-1.7b-customvoice-GGUF \
    --local-dir CrispASR/models"
```

Files downloaded:
- `qwen3-tts-1.7b-customvoice-Q8_0.gguf` (~2.04 GB) — talker model
- `qwen3-tts-tokenizer-12hz-F16.gguf` — codec/tokenizer

#### Base variant (voice cloning via ICL)

```bash
./scripts/dbox.sh run "huggingface-cli download Solidaxel/Qwen3-TTS-12Hz-1.7B-Base-GGUF \
    --local-dir CrispASR/models"
```

Files downloaded:
- `qwen3_tts_talker.q5_k.gguf` (~960 MB)
- `qwen3_tts_predictor.q8_0.gguf` (~145 MB)
- Codec/tokenizer GGUF

## Usage

### Built-in speakers (CustomVoice variant)

9 speakers available: `aiden`, `dylan`, `eric`, `ono_anna`, `ryan`, `serena`, `sohee`, `uncle_fu`, `vivian`

```bash
./CrispASR/build/bin/crispasr \
    --backend qwen3-tts-1.7b-customvoice \
    -m auto \
    --voice ryan \
    --tts "Hello world, this is Qwen3 TTS running on AMD GPU." \
    --tts-output output.wav
```

### Voice cloning (Base variant)

```bash
./CrispASR/build/bin/crispasr \
    --backend qwen3-tts-1.7b-base \
    -m auto \
    --ref-audio reference.wav \
    --ref-text "Transcript of the reference audio." \
    --tts "This will sound like the reference speaker." \
    --tts-output cloned.wav
```

### Specify model paths explicitly

```bash
./CrispASR/build/bin/crispasr \
    --backend qwen3-tts-1.7b-customvoice \
    -m CrispASR/models/qwen3-tts-1.7b-customvoice-Q8_0.gguf \
    --codec CrispASR/models/qwen3-tts-tokenizer-12hz-F16.gguf \
    --voice serena \
    --tts "Testing with explicit model paths." \
    --tts-output test.wav
```

### Available quantizations (CustomVoice)

| Quant | Talker Size | Notes |
|-------|-------------|-------|
| Q8_0 | ~2.04 GB | Recommended |
| F16 | ~3.84 GB | Near-lossless |

## Verification

```bash
# The binary prints GPU backend info on startup
./CrispASR/build/bin/crispasr \
    --backend qwen3-tts-1.7b-customvoice \
    -m auto \
    --voice ryan \
    --tts "GPU test" \
    --tts-output /tmp/test.wav
```

Look for Vulkan GPU backend in the output. If it falls back to CPU, check Vulkan driver availability.

## Running as a service

CrispASR can run as an OpenAI-compatible API server:

```bash
./CrispASR/build/bin/crispasr \
    --backend qwen3-tts-1.7b-customvoice \
    -m auto \
    --server --port 8002
```

Then call via HTTP:

```bash
curl -X POST http://localhost:8002/v1/audio/speech \
    -H "Content-Type: application/json" \
    -d '{"input": "Hello from Qwen3 TTS", "voice": "ryan"}' \
    --output speech.wav
```

## Notes

- CrispASR is a fork of whisper.cpp — large codebase (~1750 commits) but well-maintained
- Vulkan is the recommended backend for AMD. ROCm/HIP may also work but Vulkan is more tested
- The `--backend` flag determines which TTS engine to use — CrispASR supports multiple backends (Qwen3-TTS, Kokoro, Orpheus, Parler, etc.)
- RTF ~0.35 means generating 1 second of audio takes ~0.35 seconds on GPU
- If building inside the container fails, build on the host — the binary has no Python dependencies
