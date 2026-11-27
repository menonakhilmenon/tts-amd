# orpheus/ — Ignis's voice (TTS) and ears (STT)

The voice is a fine-tuned Orpheus 3B served by Ollama as the model `ignis-orpheus`;
a resident SNAC daemon turns its audio tokens into 24 kHz PCM. This directory also
holds the STT daemon and the v11 training pipeline. For how the pieces are wired into
the rest of the stack see [../docs/architecture.md](../docs/architecture.md); for
commands and env vars see [../docs/reference.md](../docs/reference.md).

## Runtime

| Piece | What it is |
|---|---|
| `ignis-orpheus-Q4_K_M-v11.gguf` | The live voice (~2.1 GB). `ignis-orpheus-F16-v11.gguf` (~6.6 GB) is its unquantized source. Both gitignored |
| `Modelfile.ignis` | Registers the GGUF with Ollama as `ignis-orpheus` |
| `speak.py` | Streaming synthesis: Ollama `/api/generate` (raw prompt, Orpheus framing in code) → `<custom_token_N>` stream → SNAC → `paplay` (or `--output` WAV). `speak.py serve` is the SNAC daemon on `orpheus/.snac.sock` |
| `pronounce.py` | Rewrites text for the ear before it reaches Orpheus (`normalize`), and splits long text into generation-sized sentences (`split_sentences`) |
| `run_orpheus.py` | Minimal non-streaming reference: text → tokens → WAV, no daemon |
| `transcribe.py` | The STT daemon (faster-whisper `small` on CPU int8, `orpheus/.stt.sock`) |
| `ipc.py` | Shared length-prefixed JSON helpers for both Unix sockets |

### The model

- **Backbone**: `canopylabs/orpheus-3b-0.1-ft` (Llama 3.2 3B architecture), LoRA
  fine-tuned on one speaker and merged back into the base weights.
- **Output**: text tokens `<custom_token_NNN>`; seven of them encode one audio frame
  across three SNAC codebooks.
- **Vocoder**: stock `hubertsiuzdak/snac_24khz`, run in PyTorch (ROCm) on the GPU. It is
  downloaded automatically and never trained.
- **Serving**: Ollama on `localhost:8000` (`scripts/ollama.sh`), beside the resident
  Qwen3-30B-A3B. Every caller uses the name `ignis-orpheus`; nothing references the GGUF
  directly.

`Modelfile.ignis`:

```
FROM /home/akhil/tts-amd/orpheus/ignis-orpheus-Q4_K_M-v11.gguf
TEMPLATE """<custom_token_3>{{ .Prompt }}<|eot_id|>"""
PARAMETER temperature 0.1
```

- `FROM` is an absolute path; edit it if the checkout lives elsewhere. It is also how
  you swap or roll back a voice.
- `TEMPLATE` supplies the framing, so callers send **bare text** (no `ignis:` prefix).
  Training prompts must match this byte for byte.
- `temperature 0.1` is near-greedy on purpose: higher values make babble loops likelier.

Register (install.sh does this too):

```bash
export OLLAMA_HOST=localhost:8000
cd orpheus && ollama create ignis-orpheus -f Modelfile.ignis
```

### speak.py

The normal entry point is `../speak` / `../_speak_raw`, which start Ollama and the
daemon and call `speak.py`. Directly:

```bash
.venv/bin/python orpheus/speak.py serve            # SNAC daemon (auto-started by clients)
.venv/bin/python orpheus/speak.py --text "Hello."  # speak through the daemon
echo "Hello." | .venv/bin/python orpheus/speak.py  # text on stdin
.venv/bin/python orpheus/speak.py --text "Hi." --output out.wav --no-play
```

Flags: `--text`, `-i/--interactive`, `--voice` (default `ignis`), `--output`,
`--no-play`, `--ollama-url` (default `http://localhost:8000`), `--model` (default
`ignis-orpheus`), `--frames-per-chunk` (default 10, ~184 ms), `--socket` (default
`orpheus/.snac.sock`), `--local` (skip the daemon, load SNAC in-process),
`--list-voices`. `serve` takes `--socket`, `--ollama-url`, `--model`,
`--frames-per-chunk`.

`GenGuard` stops runaway generation, the model's known failure mode: a token budget
scaled to text length (~82 tokens per second of audio, capped at 90 s) plus detection
of repeated identical audio frames. Text is split into sentences first, so a cut costs
one sentence, not the reply.

### pronounce.py

Applied inside the daemon (`_handle_speak`) and the local `stream_speak`, so every
producer gets it; callers still log and display the original text. Word respellings come
from the pronunciation dictionary `lexicon.toml` (e.g. `tts-amd` → "TTS AMD", `Qwen` →
"Kwen"; entries can be limited to one voice or to a before/after context, and carry their
evidence), re-read whenever it changes; file paths and markdown
are flattened; Orpheus's own tags (`<laugh>`, `<chuckle>`, `<sigh>`, `<cough>`,
`<sniffle>`, `<groan>`, `<yawn>`, `<gasp>`) pass through and other `<...>` markup is
dropped; URLs become "a link".
Add an entry only after A/B-ing candidates with the judge on the live voice:

```bash
scripts/ignis-lexicon.py ab Aranea Arranea "Arra-nay-a" [--carrier "Shall I ask {}?"] [--play]
scripts/ignis-lexicon.py add Aranea Arranea --voice pocket --why "raw 3/9, Arranea 8/9"
```

Keep it short — an entry applies everywhere its voice and context allow.

### run_orpheus.py

```bash
.venv/bin/python orpheus/run_orpheus.py --text 'Hello world!' --voice ignis --output out.wav
```

Flags: `--text` (required), `--voice` (default `tara`; non-`ignis` voices are sent as
`<voice>: <text>`, a stock-Orpheus convention the fine-tune was not trained on — use
`ignis`), `--output`
(default `orpheus_output.wav`), `--ollama-url`, `--model` (default `ignis-orpheus`).

## Training (v11) and retraining

### The weights are not in the repo

The GGUFs are gitignored and not distributed: v11 was trained on 1,609 clips of Ignis
Scientia extracted from an installed copy of *Final Fantasy XV: Windows Edition*, which is
copyrighted game audio. A fresh clone has a working stack with no voice, and
`ollama create` fails until the GGUF exists. Either restore `*.gguf` from a backup (see
the disaster-recovery list in the top-level `README.md`), or train one — on the game you own, or on any single-speaker corpus you
have the right to use.

### Using your own corpus

Everything after speaker selection is corpus-agnostic. Skip stages 1-6 below and produce
`training_data_v11/original/clips/*.wav` plus `training_data_v11/original/metadata.csv`
(columns `filename,text,emotion_tag`, `emotion_tag` empty). What worked:

| Property | Requirement |
|---|---|
| Volume | Hundreds of clips at minimum; v11 had 1,609 (~76 min). Clean quantity is the biggest lever |
| Length | 1-15 s per clip |
| Speaker | Exactly one, verified per clip |
| Quality | Studio-clean; no music bed or background noise |
| Transcripts | One accurate transcript per clip |
| Format | 24 kHz mono WAV |
| Text | Bare text, no speaker prefix or emotion tag (matches `Modelfile.ignis`) |

### Prerequisites

Run inside the distrobox container (`./scripts/dbox.sh enter`), which has ROCm PyTorch.

- `.venv/bin/python -m pip install -r requirements/training.txt`, then
  `./scripts/ollama.sh fix-torch` (pip may pull a CUDA torch over the ROCm one).
- A 16 GB GPU (enough for the fine-tune with gradient checkpointing).
- `vgmstream-cli` (game path only): on `PATH`, or set `VGMSTREAM_CLI`.
- `ffmpeg` on `PATH`; a built `llama.cpp/` checkout (gitignored) for conversion.
- Generous disk: raw extracted audio alone is ~6.4 GB.

### Pipeline

Every script hardcodes its paths (under `orpheus/training_data_v11/` unless shown
otherwise) and runs without arguments, in order. Intermediates are kept so the set can be re-filtered without
re-extracting or re-embedding.

| # | Script | Produces |
|---|---|---|
| 1 | `scan_earcs_v11.py` — index audio entries in every `.earc` (edit `ROOT` to your game's `datas` dir) | `earc_audio_index.tsv` |
| 2 | `extract_v11_audio.py [--filter SUBSTR] [--limit N]` — English voice banks via `earc_extract.py` + `vgmstream-cli` | `raw_banks/`, `wav/`, `decode_manifest.tsv` |
| 3 | `classify_speakers_v11.py` — ECAPA embeddings, per-character seed centroids | `speaker_scores.tsv`, `embeddings.pt` |
| 4 | `rescore_speakers_v11.py` — kNN (k=5) over spoken seeds ≥1.5 s; prints leave-one-out accuracy | `speaker_scores_knn.tsv` |
| 5 | `transcribe_v11.py` — select (kNN > 0.5, margin > 0.08, 1-15 s, or filename-marked), dedupe, Whisper `medium` on GPU | `ignis_transcripts.tsv` |
| 6 | `build_v11_dataset.py` — gate (`no_speech_prob` < 0.5 and logprob thresholds), resample to 24 kHz | `original/clips/`, `original/metadata.csv` |
| 7 | `assemble_dataset_v11.py` — SNAC-encode, 7-token frames, Orpheus special-token framing, tokenize | `raw_dataset/`, `tokenized_dataset/` |
| 8 | `train_v11_gpu.py` — LoRA fine-tune, then merge | `orpheus/outputs_v11/checkpoint-*`, `orpheus/ignis_lora_adapters_v11/`, `orpheus/ignis_model_merged_v11/` |
| 9 | `merge_v11.py` — CPU-only merge (use when step 8's merge OOMs) | `orpheus/ignis_model_merged_v11/` |
| 10 | `llama.cpp` convert + quantize | the GGUFs |
| 11 | `ollama create` | `ignis-orpheus` |

Notes:

- `earc_extract.py` is a read-only port of the Luminous EARC format (from the Flagrum
  project); a library for step 2, with its own `list`/`extract` CLI.
- Step 3: pad GPU batches to fixed bucket lengths if you change it — variable shapes make
  MIOpen re-tune per batch (~10x slower).
- Step 5 uses reference `openai-whisper`, not faster-whisper: CTranslate2 has no ROCm GPU
  path.
- Step 7 (~30 min) occasionally dies with GPU HSA exceptions and is not resumable.
  `scripts/run-v11-pipeline.sh` wraps it in a three-attempt retry, then trains — but it
  calls **`train_v11.py`, the older CPU trainer** (1.5-2x slower). Use the script for
  step 7 only and launch `train_v11_gpu.py` yourself, or edit it.
- Step 8 recipe: bf16 on GPU, LoRA r=32, alpha=64, rsLoRA, all seven attention/MLP
  projections, no dropout, gradient checkpointing; 3 epochs, lr 1e-4, batch 1 × grad-accum
  4, 5 warmup steps, seed 3407; checkpoints every 150 steps and resumes from the newest
  `outputs_v11/checkpoint-*` automatically. It unsets `HSA_OVERRIDE_GFX_VERSION` and
  `HIP_VISIBLE_DEVICES`. Ignore the loss (~4.0 on the winning run) — it was
  anti-correlated with A/B results.
- Step 9 forces `CUDA_VISIBLE_DEVICES`/`HIP_VISIBLE_DEVICES` empty and merges on CPU;
  treat it as the default path.

Step 10:

```bash
python llama.cpp/convert_hf_to_gguf.py orpheus/ignis_model_merged_v11 \
    --outfile orpheus/ignis-orpheus-F16-v11.gguf --outtype f16
llama.cpp/build/bin/llama-quantize orpheus/ignis-orpheus-F16-v11.gguf \
    orpheus/ignis-orpheus-Q4_K_M-v11.gguf Q4_K_M
```

Keep the F16 (requantizing is cheap; re-merging is not). Step 11: point
`Modelfile.ignis` at the new GGUF, `ollama create`, then `./speak "Reporting for duty."`.

### Shipping a new voice: blind A/B

A candidate replaces the incumbent only if it beats it on a fixed 40-sentence probe set
(project vocabulary plus long-utterance stressors), both models rendered through the
production path and judged by Whisper: `ok`, `borderline` (similarity 0.40-0.62),
`mismatch` (< 0.40), `loop` (duration bound + repeated n-grams). The bar is the
incumbent's `ok` count. v11 scored 35/4/1/0 against v7_2's 31/4/5/0. The v8-era harness
that ran this (`scripts/run-v8-probe.sh`, `orpheus/filter_v8_asr.py`) and the campaign
log `orpheus/ignis_v8.md` were deleted and are recoverable from git at `1a32cc3`.
`scripts/ignis-speak-eval.py` (live daemon → Whisper WER, loudness envelope, latency) is
the current check of the deployed voice.

Keep the previous GGUF. Rollback = edit `FROM`, re-run `ollama create`.

### Lessons (each cost a training run)

- Never train on audio the model generated itself (v8: 27/40), and never mix real with
  synthetic (v10: 26/40, reintroduced loops). Real, clean, single-speaker clips won.
- Blame the data before the recipe (v9 changed only epochs 5 → 3 and scored 25/40).
- Train and deploy prompt formats must be byte-identical.
- Merge in a separate CPU-only process.

### History and archive

v7_2 (synthetic, 31/40), v8, v9 and v10 all lost or were superseded; only v11 is live.
Their pipelines were removed from the tree and their artifacts (including v7_2's Q4
rollback GGUF) moved off-disk — see [ARCHIVED.md](ARCHIVED.md) for where and how to
restore.
