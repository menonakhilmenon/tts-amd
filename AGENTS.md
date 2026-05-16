# TTS-AMD Project

## Distrobox Setup

This repo runs entirely inside an Ubuntu 22.04 distrobox container named `tts-amd`.

### Quick Start

```bash
./scripts/dbox.sh create    # Create & start the container (first time)
./scripts/dbox.sh enter     # Enter the container shell (cd's into repo dir)
./scripts/dbox.sh run <cmd> # Run a command inside the container
./scripts/dbox.sh status    # Check container status
./scripts/dbox.sh stop      # Stop the container
./scripts/dbox.sh rebuild   # Destroy & recreate from scratch
```

### Container Details

- **Name:** tts-amd
- **Image:** ubuntu:22.04
- **Packages:** build-essential, python3, python3-pip, python3-venv, git, wget, curl
- **Repo dir:** `/var/mnt/hdd/tts-amd` (bind-mounted from host)

### Customization

- Edit `scripts/init-container.sh` to add more packages to the container
- After editing init-container.sh, run `./scripts/dbox.sh rebuild` to apply changes

### All Commands Run in Container

Any build, run, or test commands should be executed inside the distrobox container. Use `./scripts/dbox.sh run <command>` or `./scripts/dbox.sh enter` first.

## TTS Services (Ollama + MioTTS)

The TTS stack has 3 services managed by `scripts/ollama.sh`:

| Service | Port | Description |
|---|---|---|
| **Ollama** | 8000 | LLM inference backend (serves MioTTS GGUF model on AMD GPU via ROCm) |
| **MioTTS API** | 8001 | Speech synthesis API (`run_server.py`) — runs inside the distrobox container |
| **Gradio WebUI** | 7860 | Browser UI for TTS (`run_gradio.py`) — runs inside the distrobox container |

### First-Time Setup

```bash
# 1. Create the distrobox container
./scripts/dbox.sh create

# 2. Install Ollama with ROCm support (downloads binary + ROCm runtime to ~/.ollama)
./scripts/ollama.sh install

# 3. (One-time) Fix PyTorch in the MioTTS venv to use ROCm instead of CUDA
./scripts/ollama.sh fix-torch
```

### Daily Usage

```bash
./scripts/ollama.sh start    # Start all services (ollama + miotts + gradio)
./scripts/ollama.sh stop     # Stop all services
./scripts/ollama.sh restart  # Restart all services
./scripts/ollama.sh status   # Check what's running
```

After `start`, open **http://localhost:7860** in a browser to use the WebUI.

### Individual Service Control

```bash
./scripts/ollama.sh start-ollama   # Start only Ollama
./scripts/ollama.sh start-miotts   # Start only MioTTS API
./scripts/ollama.sh start-gradio   # Start only Gradio WebUI
./scripts/ollama.sh stop-ollama    # Stop only Ollama
./scripts/ollama.sh stop-miotts    # Stop only MioTTS API
./scripts/ollama.sh stop-gradio    # Stop only Gradio WebUI
```

### Logs

```bash
./scripts/ollama.sh logs ollama   # Tail Ollama server log
./scripts/ollama.sh logs miotts   # Tail MioTTS API log
./scripts/ollama.sh logs gradio   # Tail Gradio WebUI log
```

### Models

- Default model: `hf.co/Aratako/MioTTS-GGUF:MioTTS-1.2B-BF16.gguf` (auto-pulled on first `start`)
- Pull a different model: `./scripts/ollama.sh pull hf.co/Aratako/MioTTS-GGUF:MioTTS-0.6B-BF16.gguf`
- Ollama version is pinned in `scripts/ollama.sh` (currently `v0.24.0`)

## Orpheus TTS

High-quality English TTS with emotion control, running alongside MioTTS on the same Ollama instance.

See **[`orpheus/README.md`](orpheus/README.md)** for full setup instructions.

### Quick start

```bash
# 1. Start Ollama & pull the model
./scripts/ollama.sh start-ollama
./scripts/ollama.sh pull "hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M"

# 2. Install SNAC (one-time)
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python -m pip install snac"

# 3. Generate speech
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/run_orpheus.py \
    --text 'Hello world!' --voice tara --output output.wav"
```

### Voices & Emotion Tags

- **Voices:** tara, leah, jess, leo, dan, mia, zac, zoe, julia
- **Emotions:** `<laugh>`, `<chuckle>`, `<sigh>`, `<cough>`, `<sniffle>`, `<groan>`, `<yawn>`, `<gasp>` (insert in text)

### GPU Notes

- **GPU:** AMD Radeon RX 9070 XT (RDNA4 / gfx1201) — natively supported by ROCm 7.2, no `HSA_OVERRIDE_GFX_VERSION` needed
- Ollama's ROCm libs are installed to `~/.ollama/lib/ollama/rocm/` and symlinked to `~/.local/lib/ollama/`
- The script unsets `HSA_OVERRIDE_GFX_VERSION` and `HIP_VISIBLE_DEVICES` before starting Ollama, as these env vars (set by the system) interfere with GPU detection
- MioTTS's Python venv uses ROCm PyTorch (`torch==2.12.0+rocm7.2`) — if `uv sync` replaces it with CUDA, run `./scripts/ollama.sh fix-torch`
