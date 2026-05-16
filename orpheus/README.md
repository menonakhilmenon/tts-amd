# Orpheus TTS

Emotionally expressive text-to-speech using Orpheus 3B via Ollama + SNAC codec, running on AMD GPU.

## Overview

| Component | Details |
|---|---|
| **Model** | `hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M` (Q4_K_M quantized, ~2.4GB) |
| **Architecture** | Llama 3.2 3B backbone + SNAC codec (24kHz audio) |
| **GPU** | AMD RX 9070 XT via Ollama ROCm (LLM) + PyTorch ROCm (SNAC decoder) |

## Prerequisites

- Distrobox container created: `./scripts/dbox.sh create`
- Ollama installed: `./scripts/ollama.sh install`
- MioTTS venv exists with ROCm PyTorch: `./scripts/ollama.sh fix-torch` if needed

## Setup

### 1. Start Ollama

```bash
./scripts/ollama.sh start-ollama
```

### 2. Pull the Orpheus model

```bash
./scripts/ollama.sh pull "hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M"
```

### 3. Install SNAC in the venv

```bash
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python -m pip install snac"
```

### 4. Verify

```bash
./scripts/dbox.sh run "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python -c \"import torch; from snac import SNAC; print(f'GPU: {torch.cuda.is_available()}, SNAC: OK')\""
```

## Usage

### Basic synthesis

```bash
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/run_orpheus.py \
    --text 'Hello world!' \
    --voice tara \
    --output output.wav"
```

### With emotion tags

```bash
./scripts/dbox.sh run "cd /var/mnt/hdd/tts-amd && MioTTS-Inference/.venv/bin/python orpheus/run_orpheus.py \
    --text 'That is so funny <chuckle> I cannot believe it.' \
    --voice leah \
    --output emotional.wav"
```

## Available Voices

tara, leah, jess, leo, dan, mia, zac, zoe, julia

## Emotion Tags

`<laugh>`, `<chuckle>`, `<sigh>`, `<cough>`, `<sniffle>`, `<groan>`, `<yawn>`, `<gasp>`

## CLI Options

| Flag | Default | Description |
|---|---|---|
| `--text` | (required) | Text to synthesize |
| `--voice` | `tara` | Voice name |
| `--output` | `orpheus_output.wav` | Output WAV path |
| `--ollama-url` | `http://localhost:8000` | Ollama API URL |

## Performance

- Short text: ~4s
- Longer text: ~10s
- SNAC decode: <1s on GPU
- Output format: 24kHz 16-bit mono WAV

## How It Works

1. Text + voice name sent to Ollama `/api/chat` (model runs on GPU via ROCm)
2. Ollama streams back `<custom_token_NNN>` tokens
3. Tokens grouped into 3 SNAC codebooks (7 tokens per audio frame)
4. SNAC decodes codebooks to audio waveform on GPU
5. Audio saved as WAV
