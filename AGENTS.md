# TTS-AMD: Ignis Voice via Orpheus TTS

## Pipeline Overview

```
User text
   |
   v
speak [--ignis] "some text"
   |
   +-- with --ignis --> ignisify (LLM rewrites in Ignis's voice) --> _speak_raw
   |                                                                     |
   +-- no flag -------> _speak_raw <------------------------------------+
                           |
                           +--> Ensures Ollama is running (scripts/ollama.sh)
                           +--> Ensures SNAC daemon is running (orpheus/.snac.sock)
                           +--> Calls orpheus/speak.py (via MioTTS venv Python)
                                    |
                                    +--> Ollama (port 8000) generates audio tokens
                                           using ignis-orpheus GGUF model (AMD GPU)
                                    +--> SNAC decoder decodes tokens to 24kHz PCM
                                    +--> paplay streams audio to speakers
```

## Distrobox Setup

This repo runs inside an Ubuntu 22.04 distrobox container named `tts-amd`.

```bash
./scripts/dbox.sh create    # Create & start the container (first time)
./scripts/dbox.sh enter     # Enter the container shell (cd's into repo dir)
./scripts/dbox.sh run <cmd> # Run a command inside the container
./scripts/dbox.sh status    # Check container status
./scripts/dbox.sh stop      # Stop the container
./scripts/dbox.sh rebuild   # Destroy & recreate from scratch
```

- **Container:** ubuntu:22.04, bind-mounted at `/var/mnt/hdd/tts-amd`
- Edit `scripts/init-container.sh` to add system packages, then `./scripts/dbox.sh rebuild`

## First-Time Setup

```bash
# 1. Create the distrobox container
./scripts/dbox.sh create

# 2. Install Ollama with ROCm support
./scripts/ollama.sh install

# 3. Fix PyTorch in the MioTTS venv to use ROCm instead of CUDA
./scripts/ollama.sh fix-torch

# 4. Install SNAC in the venv
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python -m pip install snac"

# 5. Create the ignis-orpheus model in Ollama
./scripts/ollama.sh start-ollama
cd orpheus && ollama create ignis-orpheus -f Modelfile.ignis
```

## Daily Usage

```bash
# Speak as Ignis
./speak --ignis "Shall we prepare a recipe?"

# Speak with raw text (no Ignis persona)
./speak "Hello world!"

# Alternative: batch generation to WAV
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/run_orpheus.py \
    --text 'Hello world!' --voice ignis --output output.wav"
```

## Service Management

```bash
./scripts/ollama.sh start    # Start all services (ollama + miotts + gradio)
./scripts/ollama.sh stop     # Stop all services
./scripts/ollama.sh status   # Check what's running
./scripts/ollama.sh logs ollama   # Tail Ollama log
```

## GPU Notes

- **GPU:** AMD Radeon RX 9070 XT (RDNA4 / gfx1201) — natively supported by ROCm 7.2
- No `HSA_OVERRIDE_GFX_VERSION` needed
- The script unsets `HSA_OVERRIDE_GFX_VERSION` and `HIP_VISIBLE_DEVICES` before starting Ollama
- MioTTS's Python venv uses ROCm PyTorch (`torch==2.12.0+rocm7.2`) — if `uv sync` replaces it with CUDA, run `./scripts/ollama.sh fix-torch`

## Key Files

| File | Purpose |
|---|---|
| `speak` | Main CLI entry point (`--ignis` flag for Ignis persona) |
| `ignisify` | Rewrites text in Ignis Scientia's voice via LLM |
| `_speak_raw` | Low-level TTS orchestrator (starts Ollama + SNAC daemon) |
| `orpheus/speak.py` | Core TTS engine with streaming real-time synthesis |
| `orpheus/run_orpheus.py` | Alternative one-shot WAV generation |
| `orpheus/Modelfile.ignis` | Ollama model definition for ignis-orpheus |
| `scripts/ollama.sh` | Manages Ollama + MioTTS + Gradio services |
| `scripts/dbox.sh` | Manages the distrobox container |
| `MioTTS-Inference/.venv/` | Python runtime (torch+ROCm, snac, numpy) |
