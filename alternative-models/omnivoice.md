# OmniVoice (0.6B) — Setup Guide

Pure C++/GGML TTS. Entire pipeline runs on GPU via Vulkan — **no Python, no PyTorch needed**.

| | |
|---|---|
| **Model** | `Serveurperso/OmniVoice-GGUF` |
| **Architecture** | Qwen3 0.6B backbone + Higgs Audio v2 codec |
| **Size** | ~945MB (Q8_0: 656MB base + 289MB tokenizer) |
| **Languages** | 646 |
| **Voice cloning** | Yes (reference WAV + transcript) |
| **License** | Apache 2.0 |
| **GPU** | Vulkan (primary), ROCm/HIP (manual build) |
| **VRAM** | ~1GB |

## Prerequisites

- distrobox container running (`./scripts/dbox.sh create`)
- Vulkan drivers on host (already present for RX 9070 XT)
- Build tools: cmake, g++, git

## Setup

### 1. Install build dependencies in the container

```bash
./scripts/dbox.sh run "sudo apt-get update && sudo apt-get install -y cmake g++ git"
```

### 2. Clone omnivoice.cpp

```bash
git clone --recurse-submodules https://github.com/ServeurpersoCom/omnivoice.cpp.git
```

### 3. Build with Vulkan

```bash
cd omnivoice.cpp
./buildvulkan.sh
cd ..
```

### 4. Download models

```bash
mkdir -p omnivoice.cpp/models
./scripts/dbox.sh run "pip install huggingface-hub"
./scripts/dbox.sh run "huggingface-cli download Serveurperso/OmniVoice-GGUF \
    omnivoice-base-Q8_0.gguf omnivoice-tokenizer-Q8_0.gguf \
    --local-dir omnivoice.cpp/models"
```

## Usage

### Basic TTS (auto voice)

```bash
echo "Hello world, this is a test of text to speech." | \
    GGML_BACKEND=Vulkan0 ./omnivoice.cpp/build/omnivoice-tts \
    --model omnivoice.cpp/models/omnivoice-base-Q8_0.gguf \
    --codec omnivoice.cpp/models/omnivoice-tokenizer-Q8_0.gguf \
    --lang English -o output.wav
```

### Voice cloning

```bash
./omnivoice.cpp/build/omnivoice-tts \
    --model omnivoice.cpp/models/omnivoice-base-Q8_0.gguf \
    --codec omnivoice.cpp/models/omnivoice-tokenizer-Q8_0.gguf \
    --ref-wav reference.wav --ref-text "transcript of the reference audio" \
    --lang English -o cloned.wav < input.txt
```

### Available quantizations

| Variant | Base LM | Tokenizer | Total |
|---------|---------|-----------|-------|
| Q4_K_M | 407 MB | 252 MB | ~659 MB |
| Q8_0 (recommended) | 656 MB | 289 MB | ~945 MB |
| BF16 | 1.23 GB | 373 MB | ~1.6 GB |

## Verification

```bash
# Confirm Vulkan GPU is being used — the binary prints backend info on startup
GGML_BACKEND=Vulkan0 ./omnivoice.cpp/build/omnivoice-tts \
    --model omnivoice.cpp/models/omnivoice-base-Q8_0.gguf \
    --codec omnivoice.cpp/models/omnivoice-tokenizer-Q8_0.gguf \
    --lang English -o /tmp/test.wav <<< "Testing GPU inference"
```

Look for `Vulkan0` or similar GPU backend in the output. If it falls back to `CPU`, check that Vulkan drivers are available inside the container.

## Notes

- The container passes through `/dev/dri` and `/dev/kfd` (set in `dbox.sh`), so Vulkan should be accessible
- If Vulkan doesn't work inside the container, build on the host instead (the binary has no Python dependencies)
- MaskGIT decoder runs 32 full LLM prefills per chunk — expect ~1-2s latency for short phrases on GPU
- The project is early (38 stars) but clean architecture with no external dependencies
