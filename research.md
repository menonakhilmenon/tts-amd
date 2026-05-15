# TTS Model Research: MioTTS vs Qwen3-TTS vs XTTS

## TL;DR

MioTTS via Ollama/GGUF is currently the fastest option for this setup. Qwen3-TTS is more capable (voice cloning, 10 languages, voice design) but significantly slower without FlashAttention. A GGUF build of Qwen3-TTS via `qwen3-tts.cpp` with Vulkan may close the gap. XTTS cannot run in Ollama and is not recommended (Coqui is defunct).

---

## Models Compared

| Model | Size | Voice Cloning | Languages | GGUF/Ollama | License |
|---|---|---|---|---|---|
| **MioTTS** | 1.2B | Yes (ref audio) | Japanese-focused | **Yes (Ollama)** | Permissive |
| **Qwen3-TTS-1.7B-Base** | 1.7B | Yes (3s ref audio) | 10 (en, zh, ja, ko, de, fr, ru, pt, es, it) | GGUF only (not Ollama) | Apache 2.0 |
| **Qwen3-TTS-1.7B-CustomVoice** | 1.7B | No (9 preset speakers) | 10 | GGUF only | Apache 2.0 |
| **Qwen3-TTS-1.7B-VoiceDesign** | 1.7B | No (NL voice description) | 10 | GGUF only | Apache 2.0 |
| **XTTS-v2** | ~1.8B | Yes (6s ref audio) | 17 | No | CPML (non-commercial) |
| **MOSS-TTS** | 8B | Yes (zero-shot) | 20 | GGUF (not Ollama) | Apache 2.0 |
| **Spark-TTS** | 0.5B | Yes (ref audio) | en, zh | GGUF | CC-BY-NC-SA |

### Other Ollama-compatible TTS models (no voice cloning)

| Model | Size | Languages | Notes |
|---|---|---|---|
| **Orpheus TTS** | 3B | en, de, fr, hi, ko, zh, it, es | Native Ollama (`sematre/orpheus:en`), 8 English voices with emotion tags |

---

## Speed Benchmark (RX 9070 XT, ROCm)

### Test Setup
- **MioTTS**: Ollama GGUF (BF16), preset voice `en_female`
- **Qwen3-TTS**: PyTorch (bfloat16, NO FlashAttention), preset speaker `Serena` (CustomVoice model)
- 3 runs per sentence, wall-clock timing

### Results

| Text (chars) | MioTTS | Qwen3-TTS (PyTorch) | Ratio |
|---|---|---|---|
| Short (12) | **0.67s** | 0.97s | MioTTS 1.4x faster |
| Medium (63) | **0.91s** | 3.39s | MioTTS 3.7x faster |
| Long (223) | **1.93s** | 12.57s | MioTTS 6.5x faster |

### Realtime Factor (RTX = audio_duration / inference_time)

| Text | MioTTS RTX | Qwen3-TTS RTX |
|---|---|---|
| Short | 2.78x | 0.92x |
| Medium | 5.32x | 1.32x |
| Long | 6.37x | 1.32x |

### Analysis
- MioTTS benefits from Ollama's optimized GGUF inference engine
- Qwen3-TTS without FlashAttention (not available on ROCm) runs at ~1.3x realtime for medium/long text
- The gap widens with longer text
- Qwen3-TTS generates longer audio for the same text (more verbose prosody)

---

## Qwen3-TTS GGUF Runtime

GGUF versions exist but **cannot run in Ollama**. Requires dedicated runtimes:

### Available GGUF Files

| File | Source | Size |
|---|---|---|
| `qwen3-tts-12hz-1.7b-base-q8_0.gguf` | `cstr/qwen3-tts-1.7b-base-GGUF` | 1.9 GB |
| `qwen3-tts-12hz-1.7b-base.gguf` (F16) | `cstr/qwen3-tts-1.7b-base-GGUF` | 3.6 GB |
| `qwen3-tts-tokenizer-12hz.gguf` (F16, required) | `cstr/qwen3-tts-tokenizer-12hz-GGUF` | 342 MB |

### Runtime Options

| Runtime | GPU Support | Server Mode | Notes |
|---|---|---|---|
| `qwen3-tts.cpp` | Vulkan (AMD), Metal, CPU | OpenAI-compatible HTTP server | Lightweight C++ inference |
| `CrispASR` | CUDA, Vulkan, Metal, CPU | HTTP server | Fork of whisper.cpp, 24 ASR + 5 TTS backends |
| `qwen-tts` (Python) | ROCm/CUDA via PyTorch | Gradio WebUI (`qwen-tts-demo`) | Easiest setup, slower without FlashAttention |

### qwen3-tts.cpp Setup (TODO)
```bash
# Build with Vulkan for AMD GPU
cmake -B build -DGGML_VULKAN=ON && cmake --build build --config Release

# Run server
./build/qwen3-tts-server \
    --hf-repo khimaros/Qwen3-TTS-12Hz-1.7B-Base-GGUF:Q8_0 \
    --hf-repo-v khimaros/Qwen3-TTS-Tokenizer-12Hz-GGUF:F16
```

This would likely be much faster than the PyTorch path and comparable to MioTTS's GGUF performance.

---

## Qwen3-TTS Python API

### Installation
```bash
python3 -m venv .venv-qwen3tts
source .venv-qwen3tts/bin/activate
pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/rocm6.3
pip install qwen-tts
```

### Voice Cloning (Base model)
```python
from qwen_tts import Qwen3TTSModel
import soundfile as sf

model = Qwen3TTSModel.from_pretrained(
    "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
    device_map="cuda:0",
    dtype=torch.bfloat16,
)

# Cache voice clone prompt for reuse
prompt = model.create_voice_clone_prompt(
    ref_audio="reference.wav",
    ref_text="Transcript of the reference audio.",
    x_vector_only_mode=False,
)

wavs, sr = model.generate_voice_clone(
    text="New text to speak in the cloned voice.",
    language="English",
    voice_clone_prompt=prompt,
)
sf.write("output.wav", wavs[0], sr)
```

### Preset Speakers (CustomVoice model)
```python
model = Qwen3TTSModel.from_pretrained("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", ...)
wavs, sr = model.generate_custom_voice(
    text="Hello world",
    language="English",
    speaker="Serena",  # Vivian, Serena, Uncle_Fu, Dylan, Eric, Ryan, Aiden, Ono_Anna, Sohee
    instruct="Very happy.",  # optional emotion/style instruction
)
```

### Voice Design (VoiceDesign model)
```python
model = Qwen3TTSModel.from_pretrained("Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign", ...)
wavs, sr = model.generate_voice_design(
    text="Hello world",
    language="English",
    instruct="Warm elderly female voice with a gentle, comforting tone",
)
```

### Demo WebUI
```bash
qwen-tts-demo Qwen/Qwen3-TTS-12Hz-1.7B-Base --ip 0.0.0.0 --port 7861 --device cuda --dtype bfloat16 --no-flash-attn
```

---

## Current Project Setup

### Architecture
```
Gradio UI (7860) → MioTTS API (8001) → Ollama (8000, serves MioTTS GGUF model)
                                     → MioCodec (decodes tokens → audio)
```

### Key Files
- `scripts/ollama.sh` — manages all services
- `MioTTS-Inference/run_server.py` — FastAPI server
- `MioTTS-Inference/run_gradio.py` — Gradio WebUI
- `MioTTS-Inference/api.py` — TTS endpoint and pipeline
- `MioTTS-Inference/codec.py` — MioCodec service
- `MioTTS-Inference/llm_client.py` — Ollama HTTP client
- `MioTTS-Inference/presets/` — pre-computed voice embeddings

### Qwen3-TTS venv
- Location: `.venv-qwen3tts`
- PyTorch: `2.9.1+rocm6.3`
- Model cache: `~/.cache/huggingface/`

---

## Next Steps

1. **Build `qwen3-tts.cpp` with Vulkan** — likely closes the speed gap significantly
2. **Re-run benchmark** with GGUF Qwen3-TTS vs GGUF MioTTS (fair comparison)
3. If speed is acceptable, **build a FastAPI server** for Qwen3-TTS matching the MioTTS API contract (`/v1/tts`) so the existing Gradio UI works unchanged
4. **Voice preset caching** — save `create_voice_clone_prompt()` output as `.pt` files

---

## ROCm Notes for RX 9070 XT (gfx1201)

- PyTorch 2.9.1+rocm6.3 detects GPU correctly
- Must `unset HSA_OVERRIDE_GFX_VERSION` and `unset HIP_VISIBLE_DEVICES` (system sets these, they interfere)
- FlashAttention 2 does NOT work on ROCm (CUDA-only) — significant performance penalty
- `qwen3-tts.cpp` with Vulkan backend is the best path for AMD GPU GGUF inference
