# Getting Started

Complete setup guide for TTS-AMD — GPU-accelerated text-to-speech with real-time audio streaming on AMD GPUs.

## Prerequisites

- **OS**: Linux (tested on Bazzite/Fedora)
- **GPU**: AMD GPU supported by ROCm 7.2 (e.g., RX 9070 XT / RDNA4)
- **Software**: `distrobox`, `podman`, `git`, `uv` (Python package manager)

Install distrobox and podman if not already available:

```bash
# Fedora / Bazzite
sudo dnf install distrobox podman

# Ubuntu
sudo apt install distrobox podman
```

Install uv:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## 1. Clone the Repository

```bash
git clone --recurse-submodules https://github.com/YOU/tts-amd.git
cd tts-amd
```

> If you already cloned without submodules: `git submodule update --init`

## 2. Create the Distrobox Container

This creates an Ubuntu 22.04 container with GPU passthrough (`/dev/kfd`, `/dev/dri`):

```bash
./scripts/dbox.sh create
```

This runs `scripts/init-container.sh` which installs:
- `build-essential`, `python3`, `python3-pip`, `python3-venv`, `python3-dev`
- `git`, `wget`, `curl`, `portaudio19-dev`

Verify:

```bash
./scripts/dbox.sh status
```

## 3. Install ROCm + PyTorch in the Container

Install ROCm 7.2 and PyTorch with ROCm support inside the container:

```bash
./scripts/dbox.sh run "sudo bash /var/mnt/hdd/tts-amd/scripts/install-rocm.sh"
```

This takes a while (downloads ~2GB of ROCm packages + ~2GB of PyTorch).

Verify:

```bash
./scripts/dbox.sh run "python3 -c 'import torch; print(torch.__version__, torch.cuda.is_available())'"
```

Should print something like `2.12.0+rocm7.2 True`.

## 4. Set Up the MioTTS Python Venv

The MioTTS-Inference venv is shared by Orpheus TTS for its dependencies (SNAC, torch, etc.):

```bash
# Create the venv and install dependencies
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd/MioTTS-Inference && uv sync"

# Fix PyTorch: uv sync may install CUDA PyTorch, replace with ROCm version
./scripts/ollama.sh fix-torch
```

Verify:

```bash
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python -c 'from snac import SNAC; print(\"SNAC OK\")'"
```

## 5. Install Ollama with ROCm Support

Ollama serves the TTS LLM models on your AMD GPU:

```bash
./scripts/ollama.sh install
```

This downloads Ollama v0.24.0 with ROCm runtime to `~/.ollama/`.

Start Ollama:

```bash
./scripts/ollama.sh start-ollama
```

Verify it detected your GPU:

```bash
./scripts/ollama.sh logs ollama
# Should show "inference compute" with your GPU name
```

## 6. Pull the Orpheus TTS Model

Pull the stock Orpheus model (supports voices: tara, leah, jess, leo, dan, mia, zac, zoe, julia):

```bash
./scripts/ollama.sh pull "hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M"
```

### (Optional) Set Up the Custom Ignis Voice

If you have the fine-tuned Ignis GGUF model file (`ignis-orpheus-Q4_K_M.gguf`), place it at:

```
orpheus/ignis-orpheus-Q4_K_M.gguf
```

Then create the Ollama model:

```bash
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd/orpheus && ~/.local/bin/ollama create ignis-orpheus -f Modelfile.ignis"
```

This registers the `ignis-orpheus` model with the `ignis` voice. If you skip this, use `--model hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M --voice tara` when running speak.py.

## 7. Stream Speech to Your Speakers

**One-shot mode:**

```bash
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/speak.py --text 'Hello world!'"
```

**Interactive REPL (keeps model loaded, lower latency per utterance):**

```bash
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/speak.py -i"
```

**With emotions:**

```bash
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/speak.py --text '<laugh> That is hilarious! <chuckle>'"
```

**Save to WAV file (no playback):**

```bash
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/speak.py --text 'Hello' --output out.wav --no-play"
```

**Pipe text in:**

```bash
echo "Hello from a pipe" | ./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/speak.py"
```

### Available Voices

| Voice | Model |
|-------|-------|
| ignis (default) | ignis-orpheus (custom fine-tune) |
| tara, leah, jess, leo, dan, mia, zac, zoe, julia | Stock Orpheus model |

### Emotion Tags

Insert these in your text for expressive speech: `<laugh>`, `<chuckle>`, `<sigh>`, `<cough>`, `<sniffle>`, `<groan>`, `<yawn>`, `<gasp>`

## 8. (Optional) MioTTS + Gradio WebUI

For Japanese TTS with a browser UI:

```bash
# Pull the MioTTS model
./scripts/ollama.sh pull

# Start all services (Ollama + MioTTS API + Gradio)
./scripts/ollama.sh start

# Open in browser
# http://localhost:7860
```

Daily usage:

```bash
./scripts/ollama.sh start    # Start all services
./scripts/ollama.sh stop     # Stop all services
./scripts/ollama.sh status   # Check what's running
```

## Troubleshooting

### No GPU detected

```bash
# Inside the container, check ROCm sees your GPU
./scripts/dbox.sh run "rocminfo | grep gfx"
```

If your GPU is RDNA3 or older, you may need to set `HSA_OVERRIDE_GFX_VERSION`. RDNA4 (gfx1201) works natively with ROCm 7.2.

### No audio from speak.py

The script uses `paplay` (PulseAudio) for audio output. Distrobox passes through the host's PulseAudio socket automatically. Verify:

```bash
./scripts/dbox.sh run "pactl info"
```

If this fails, your distrobox container may not have audio passthrough. Check that `XDG_RUNTIME_DIR` and `/run/user/$(id -u)/pulse/` are available inside the container.

### PyTorch uses CUDA instead of ROCm

If `uv sync` or `pip install` replaced ROCm PyTorch with CUDA:

```bash
./scripts/ollama.sh fix-torch
```

### Ollama not detecting GPU

The `ollama.sh` script unsets `HSA_OVERRIDE_GFX_VERSION` and `HIP_VISIBLE_DEVICES` before starting Ollama, as these system-set variables can interfere with GPU detection. Check the log:

```bash
./scripts/ollama.sh logs ollama
```

## Architecture Overview

```
User text + emotion tags
        |
        v
   Ollama (port 8000)      -- LLM generates audio tokens on AMD GPU
        |
        v
   SNAC decoder (GPU)       -- Tokens -> 24kHz PCM audio in ~920ms chunks
        |
        v
   paplay (PulseAudio)      -- Streams PCM to speakers via PipeWire
```

- **Ollama**: Serves the Orpheus GGUF model, streams `custom_token_NNN` tokens
- **SNAC**: Neural audio codec (`hubertsiuzdak/snac_24khz`), decodes 7 tokens per audio frame (441 samples = ~18ms)
- **Streaming**: Tokens are decoded in chunks of 50 frames (~920ms) and played immediately — audio starts within 1-2 seconds while generation continues
