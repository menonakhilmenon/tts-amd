# Training a voice

The voice this project speaks with is a fine-tuned model, not a stock one. This page
explains what that model is, why it cannot ship in the repository, and how the
pipeline under `orpheus/` turns a pile of audio into a GGUF that Ollama can serve.

If you only want to get the stack running and you still have a backup of the weights,
you do not need this page — see [installation.md](installation.md). Read on if the
weights are gone, or if you want a voice of your own.

---

## Read this first: the weights are not in the repo

The fine-tuned voice lives in `orpheus/ignis-orpheus-Q4_K_M-v11.gguf` (roughly 2.1 GB)
and its unquantized sibling `ignis-orpheus-F16-v11.gguf` (roughly 6.6 GB). Both are
gitignored, both are absent from a fresh clone, and neither is distributed anywhere.
A clone therefore gives you a complete, working voice stack with no voice in it: the
`ollama create` step in the install will fail because the file its Modelfile points at
does not exist.

There are exactly two ways out.

**Option 1 — restore from a backup.** Copy your saved `*.gguf` files back into
`orpheus/` and continue the install. This is the fast path and the reason the GGUFs are
at the top of the "back these up" list in `REPRODUCE.md`. Restoring costs a file copy;
rebuilding costs hours and a copy of the game.

**Option 2 — train a voice yourself.** The whole pipeline is in the repository and is
described below.

### Why the Ignis weights cannot be redistributed

The current voice was trained on 1,609 clips of Ignis Scientia extracted directly from
the audio banks of an installed copy of *Final Fantasy XV: Windows Edition*. That audio
is copyrighted game content. The extraction scripts read it out of the game's own
`.earc` archives on your disk, which is why reproducing *this specific voice* requires
you to own and have installed the game — and why the trained weights, which encode that
performance, are not something this repository can hand you. There is no legitimate
download; there is only "extract it from your own copy" or "train something else".

### Training your own voice instead

Nothing in the pipeline is specific to Ignis after the extraction stage. The speaker
identification, transcription, dataset assembly, LoRA fine-tune, merge, quantization and
Ollama registration steps all operate on a directory of WAV files plus a CSV of
transcripts, and they do not care where those came from. If you have recordings of your
own voice, a public-domain audiobook, a permissively licensed speech corpus, or anything
else you have the right to train on, use that and skip stages 1 through 4 entirely: hand
`build_v11_dataset.py`'s output format straight to `assemble_dataset_v11.py`. This is
the recommended path for anyone who is not rebuilding the exact Ignis voice.

What the pipeline needs from any corpus, based on what worked and what did not:

| Property | What the working dataset had | Why it matters |
|---|---|---|
| Volume | 1,609 clips, about 76 minutes total | The 88-clip attempt lost its A/B badly; a few hundred clips is the floor, and more clean audio is the single biggest lever. |
| Clip length | 1 s to 15 s, anything outside dropped | Shorter clips carry no prosody; longer ones blow up the token sequence and the SNAC encode. |
| Speaker | Exactly one, verified per clip | Contamination from a second speaker teaches the model to drift between voices. |
| Recording quality | Studio-clean, no music bed, no combat noise | The failed attempt used clips with game music bleeding through and never recovered articulation. |
| Transcripts | One per clip, paired by filename in a CSV | The model is trained text-to-audio; a wrong transcript teaches a wrong pronunciation. |
| Format | 24 kHz mono WAV | SNAC operates at 24 kHz; anything else is resampled, so feed it the target rate. |
| Text style | Bare text, no speaker prefix, no emotion tag | The prompt format used in training must be byte-identical to the one used at inference. |

The final ingredient is the CSV. `assemble_dataset_v11.py` reads
`training_data_v11/original/metadata.csv` with the columns `filename`, `text` and
`emotion_tag`, where `emotion_tag` is deliberately left empty. Produce that layout by
any means you like and the rest of the pipeline runs unchanged.

---

## What the model is

The voice is not a text-to-speech engine in the classical sense. It is a language model
that has been taught to emit audio.

- **Backbone**: `canopylabs/orpheus-3b-0.1-ft`, a 3-billion-parameter model with the
  Llama 3.2 3B architecture. It is fine-tuned, not trained from scratch.
- **Fine-tune method**: LoRA adapters (rank 32, alpha 64, rsLoRA scaling) applied to all
  seven attention and MLP projections, trained on a single speaker's clips, then merged
  back into the base weights to produce a standalone model.
- **Output**: the model does not emit waveforms. It emits text tokens of the form
  `<custom_token_NNN>`, seven of which encode one audio frame across three SNAC
  codebooks.
- **Vocoder**: the [SNAC](https://github.com/hubertsiuzdak/snac) 24 kHz codec
  (`hubertsiuzdak/snac_24khz`) decodes those codebooks into 24 kHz mono PCM. This runs
  in PyTorch on the GPU, in a resident daemon, and is entirely separate from the
  language model. It is stock and is downloaded automatically — you never train it.
- **Serving**: the merged model is converted to GGUF, quantized to Q4_K_M, and served by
  Ollama on port 8000 like any other chat model. `orpheus/speak.py` streams tokens out of
  Ollama's `/api/chat` and feeds them to the SNAC daemon as they arrive.

See [architecture.md](architecture.md) for how those pieces are wired together at
runtime.

### `Modelfile.ignis` and `ollama create`

The bridge between a quantized file on disk and a usable voice is five lines:

```
FROM <repo>/orpheus/ignis-orpheus-Q4_K_M-v11.gguf

TEMPLATE """<custom_token_3>{{ .Prompt }}<|eot_id|>"""

PARAMETER temperature 0.1
```

Three things about it are worth understanding.

`FROM` is an **absolute path**, not a model name and not a relative path. Ollama reads
the GGUF from that location at create time. If your checkout is anywhere other than the
path baked into the repo, this line has to be edited along with the rest of the
hardcoded paths (see [installation.md](installation.md)). It is also the line you edit
to switch voices: point it at a different GGUF and re-run `ollama create` to swap or
roll back.

`TEMPLATE` wraps whatever you send in `<custom_token_3>` and `<|eot_id|>`. That framing
is what tells the model to start producing audio tokens. Because the framing lives here,
`speak.py` sends the utterance as **bare text** with no speaker prefix — the two must
agree, and an earlier version of the voice was trained with a `__ignis__:` prefix while
the runtime sent bare text, which put every single request out of distribution.

`temperature 0.1` is near-greedy on purpose. Audio token streams have no useful
creativity to sample for, and higher temperatures make the model more likely to fall
into the repetition loop that `speak.py`'s runtime guard exists to catch.

Registering the voice is one command, and it is what makes `speak` work:

```bash
export OLLAMA_HOST=localhost:8000
cd orpheus && ollama create ignis-orpheus -f Modelfile.ignis
```

Nothing else references the GGUF by name. `ignis-orpheus` is the name every caller uses.

---

## Prerequisites

Training runs inside the same distrobox container as the runtime, because it needs the
same ROCm PyTorch build.

- **The container and ROCm.** `./scripts/dbox.sh create` then `./scripts/install-rocm.sh`.
  Everything below is run through `./scripts/dbox.sh run …` or from inside
  `./scripts/dbox.sh enter`.
- **Python dependencies.** Install `requirements/training.txt` into the venv:
  `.venv/bin/python -m pip install -r requirements/training.txt`. It
  pulls in `transformers`, `peft`, `datasets` and `accelerate` for the fine-tune,
  `speechbrain` for speaker embeddings, `openai-whisper` for transcription, plus
  `torchaudio`, `soundfile`, `pydub` and an optional `lz4`. Re-run
  `./scripts/ollama.sh fix-torch` afterwards — pip will happily pull a CUDA torch over
  your ROCm one.
- **GPU.** A 16 GB card is enough for the fine-tune with gradient checkpointing enabled,
  which is what the current trainer does. It is *not* enough to merge the adapters in the
  same process afterwards, which is why a separate CPU-only merge script exists.
- **Disk.** Budget generously. The raw extracted audio alone is about 6.4 GB, the merged
  model directory and the F16 GGUF are several gigabytes each, and intermediates are kept
  so the dataset can be re-filtered without redoing extraction. The archived artifacts
  from three failed attempts came to 44 GB.
- **`vgmstream-cli`.** Required only for the game-audio path, to decode the SAB banks and
  the CRI HCA streams inside them. Build it from the vgmstream project.
- **`ffmpeg`.** On `PATH`, used by the audio-processing dependencies.
- **`llama.cpp`.** Built, for `convert_hf_to_gguf.py` and `llama-quantize`. The repo
  expects a checkout at `llama.cpp/`, which is gitignored.
- **The game**, if and only if you are rebuilding the Ignis voice specifically.

---

## The pipeline, stage by stage

All scripts live in `orpheus/` and all of them hardcode their input and output paths
under `orpheus/training_data_v11/`, so they are run without arguments and in order.

| # | Stage | Script | Consumes | Produces |
|---|---|---|---|---|
| 1 | Index archives | `scan_earcs_v11.py` | The game install | `earc_audio_index.tsv` |
| 2 | Extract and decode | `earc_extract.py`, `extract_v11_audio.py` | The index | `wav/`, `decode_manifest.tsv` |
| 3 | Identify the speaker | `classify_speakers_v11.py` | `wav/` | `speaker_scores.tsv`, `embeddings.pt` |
| 4 | Re-score the speaker | `rescore_speakers_v11.py` | `speaker_scores.tsv` | `speaker_scores_knn.tsv` |
| 5 | Transcribe | `transcribe_v11.py` | kNN scores | `ignis_transcripts.tsv` |
| 6 | Gate and resample | `build_v11_dataset.py` | Transcripts | `original/{clips,metadata.csv}` |
| 7 | SNAC-encode and tokenize | `assemble_dataset_v11.py` | `original/` | `tokenized_dataset` |
| 8 | Fine-tune | `train_v11_gpu.py` | `tokenized_dataset` | `ignis_lora_adapters_v11` |
| 9 | Merge | `merge_v11.py` | The adapters | `ignis_model_merged_v11` |
| 10 | Quantize | `llama.cpp` | The merged model | `ignis-orpheus-Q4_K_M-v11.gguf` |
| 11 | Register | `ollama create` | The GGUF | The `ignis-orpheus` model |

### 1. Index the archives

`scan_earcs_v11.py` walks every `.earc` file under the game's `datas` directory — around
42,000 archives — and records every `.sax`/`.sab`/`.max`/`.mab` entry it finds, with its
size, flags and per-entry key, into a TSV. Only headers and entry tables are read, never
the payloads, so this is mostly stat and seek work rather than decompression. The index
found roughly 129,000 audio entries, of which about 24,000 were English voice banks.

The game path is hardcoded at the top of the script and will need editing for your
install.

### 2. Extract and decode

`earc_extract.py` is a minimal read-only Python port of the Luminous EARC container
format (magic `CRAF`), covering protected-header dekeying, per-entry XOR keys and
chunked zlib. The format was reverse-engineered by the open-source Flagrum project; AES
entries are rare and are skipped with a warning. It is a library here, though it also has
a small `list`/`extract` CLI.

`extract_v11_audio.py` drives it: it filters the index down to English voice banks
(skipping fifteen other language directories, and keeping unlocalized banks such as
battle voice which carry no language directory at all), extracts each bank, and decodes
it with `vgmstream-cli`. Banks contain many subsongs, so it expands all of them and
writes a manifest mapping each output WAV back to its source entry and stream name. The
full pass produced about 25,000 WAV files at 48 kHz with no decode failures.

> **You must fix a path here.** `extract_v11_audio.py` hardcodes the location of
> `vgmstream-cli` to a throwaway temporary directory that does not exist on any other
> machine. Edit the `VGMSTREAM` constant near the top of the file to wherever your
> `vgmstream-cli` binary actually lives before running it, or the stage fails immediately.

### 3 and 4. Find the one speaker

25,000 clips of every character in the game are not a training set. Two stages narrow
them to one voice.

`classify_speakers_v11.py` seeds a voiceprint per character from clips whose *filenames*
identify the speaker — the game ships dedicated `battle_` and `ai_` directories per
character, and dialogue pair codes name their participants. It then embeds every WAV with
ECAPA (`speechbrain/spkrec-ecapa-voxceleb`) and scores each one by cosine similarity to
the target centroid against the best competing character's centroid, writing both the
similarity and the margin between them. The embeddings are cached so later stages never
re-embed.

That first pass has a known weakness: battle grunts and shouts pull the centroid away
from calm speech and flatten discrimination. `rescore_speakers_v11.py` fixes it by
replacing the centroid with a k-nearest-neighbour score — the mean of a clip's top-5
similarities to the character's *spoken* seed clips only, filtered to seeds of at least
1.5 seconds. This handles the calm-versus-shouting multimodality properly. It also
reports leave-one-out accuracy on the seed set, so you know how much to trust the
classifier before you pick thresholds. It reads the cached embeddings, so it is cheap to
re-run while tuning.

At the chosen operating point, contamination on labelled negatives was about 0.2%.

If you re-run the embedding stage, pad GPU batches to fixed bucket lengths. Variable
tensor shapes make MIOpen re-tune its kernels on every batch on this GPU, which is
roughly a tenfold slowdown.

### 5. Transcribe

`transcribe_v11.py` selects the clips that will actually be trained on — kNN score above
0.5, margin above 0.08, duration between 1 and 15 seconds, or any clip whose filename
already identifies the speaker — and de-duplicates lines that appear in both the base
game and its re-release by keeping the highest-scoring copy. It then transcribes each one
with OpenAI Whisper `medium` on the GPU, biased by an `initial_prompt` full of in-game
proper nouns so that character and place names come back spelled correctly.

The reference Whisper implementation is used here rather than faster-whisper on purpose:
faster-whisper's CTranslate2 backend only does GPU inference on CUDA, so on an AMD card
it would be stuck on CPU. The output TSV carries Whisper's `avg_logprob` and
`no_speech_prob` per line, which the next stage uses as a quality signal.

This stage produced about 1,621 unique lines.

### 6. Gate and resample

`build_v11_dataset.py` applies the final quality gate: `no_speech_prob` under 0.5, and
either at least two words with `avg_logprob` above -0.8 or a single word above -0.5. In
practice this drops mumbles, grunts and anything Whisper was clearly guessing at — twelve
clips in the reference run. Survivors are resampled from 48 kHz to 24 kHz mono and
written to `training_data_v11/original/clips/` with a `metadata.csv` pairing each filename
to its transcript, and an empty `emotion_tag` column.

The tag is left empty deliberately. Real performances carry their own delivery, and bare
text is the format the prompt-format probe validated.

The result is 1,609 clips, about 75.9 minutes. **This is the point at which your own
corpus joins the pipeline.**

### 7. SNAC-encode and tokenize

`assemble_dataset_v11.py` encodes every clip with SNAC at 24 kHz, interleaves the three
codebooks into the flat 7-tokens-per-frame layout, wraps each example in the Orpheus
special-token frame (`START_OF_HUMAN` … `END_OF_AI`, with the transcript on the human
side and the audio tokens on the AI side), tokenizes the text with the base model's
tokenizer, and saves a HuggingFace dataset to `training_data_v11/tokenized_dataset`.

This takes roughly half an hour and it is the flakiest stage in the pipeline: the GPU
occasionally throws HSA exceptions mid-encode, and because the dataset `map` is not
resumable, a crash means starting the stage over. `scripts/run-v11-pipeline.sh` wraps it
in a three-attempt retry loop for exactly this reason.

### 8. Fine-tune

`train_v11_gpu.py` is the current trainer. It loads the base model in bfloat16 on the
GPU, attaches LoRA adapters (r=32, alpha=64, rsLoRA, all seven projections, no dropout),
enables non-reentrant gradient checkpointing, and trains for 3 epochs at learning rate
1e-4 with batch size 1 and gradient accumulation 4, linear schedule, 5 warmup steps,
`group_by_length`, seed 3407. It checkpoints every 150 steps and resumes automatically
from the newest checkpoint in its output directory if one exists, which matters because
runs are long.

It also clears two environment variables at import: `HSA_OVERRIDE_GFX_VERSION` and
`HIP_VISIBLE_DEVICES`. The GPU here is natively supported by ROCm, and a stale override
inherited from the shell breaks it.

Do not read anything into the loss curve. Training loss stayed around 4.0 throughout the
winning run, which is normal for real audio, and across this whole campaign loss level
has been *anti*-correlated with A/B results — the runs that reached a low, comfortable
loss were the ones that lost.

`train_v11.py` is the older CPU-only variant, kept because GPU training used to be
unstable on this architecture. It is now obsolete and roughly 1.5 to 2 times slower.

> **Caveat: the pipeline runner calls the wrong trainer.**
> `scripts/run-v11-pipeline.sh` orchestrates stages 7 and 8, but its training phase
> invokes `train_v11.py` — the CPU trainer — while `train_v11_gpu.py` is the verified
> current one that produced the deployed voice. If you run the script as-is you get a
> correct but much slower CPU run. Either edit the script to call `train_v11_gpu.py`, or
> use the script only for the assemble phase and launch the trainer yourself.

### 9. Merge

The trainer ends by trying to merge the adapters into the base weights itself. On a 16 GB
card that merge can run out of memory right after training has already filled the
allocator. `merge_v11.py` exists for that case: it forces both `CUDA_VISIBLE_DEVICES` and
`HIP_VISIBLE_DEVICES` empty, loads the adapters with `AutoPeftModelForCausalLM` on CPU,
calls `merge_and_unload()`, and saves the merged model plus tokenizer to
`ignis_model_merged_v11`. Running the merge in a fresh CPU-only process is the reliable
path; treat it as the default rather than the fallback.

### 10. Quantize to GGUF

Two commands, from the `llama.cpp` checkout:

```bash
python llama.cpp/convert_hf_to_gguf.py orpheus/ignis_model_merged_v11 \
    --outfile orpheus/ignis-orpheus-F16-v11.gguf --outtype f16
llama.cpp/build/bin/llama-quantize orpheus/ignis-orpheus-F16-v11.gguf \
    orpheus/ignis-orpheus-Q4_K_M-v11.gguf Q4_K_M
```

The F16 file is the intermediate and is worth keeping if you have the disk — requantizing
from it is far cheaper than re-merging. The Q4_K_M file is what gets served.

### 11. Register with Ollama

Point `Modelfile.ignis` at the new GGUF, then create the model as shown earlier. A smoke
test of `./speak "Reporting for duty."` should produce audio in the new voice. If it does
not, [troubleshooting.md](troubleshooting.md) covers the usual causes.

---

## Evaluation: nothing ships without winning a blind A/B

A new voice replaces the incumbent only if it measurably beats it. "It sounds better to
me" is not a criterion — three consecutive candidates sounded fine and were all worse.

The protocol is a fixed-probe A/B, scored mechanically:

1. **A fixed probe set** of 40 sentences, held constant across every comparison so that
   results from different attempts are directly comparable. The sentences are drawn from
   the vocabulary the voice actually has to speak — task codenames, technical terms,
   controller phrasing — plus deliberate long-utterance stressors that provoke the
   repetition failure mode.
2. **Both models render all 40 sentences** through the same synthesis path, in the same
   prompt format that will be used in production.
3. **An ASR judge scores every clip.** Each rendered clip is transcribed with Whisper and
   compared against the sentence that was requested. The comparison assigns one of four
   statuses: `ok` (a faithful match), `borderline` (similarity between 0.40 and 0.62 —
   audible but degraded), `mismatch` (below 0.40 — the model said something else), and
   `loop` (caught by a duration-versus-text-length bound plus repeated-phrase n-gram
   detection). The judge is a transcription model comparing text to text; it has no idea
   which model produced which clip, which is what makes the comparison blind and
   repeatable rather than a listening impression.
4. **The bar is the incumbent's `ok` count.** The candidate must exceed it. The winning
   run scored 35 `ok` / 4 borderline / 1 mismatch / 0 loops against the incumbent's
   31 / 4 / 5 / 0, and only then was it deployed. Every result CSV is preserved so future
   candidates are scored against a stored baseline rather than a re-run one.

Keep the previous GGUF on disk after a deployment. Rolling back is editing the `FROM`
line in `Modelfile.ignis` and re-running `ollama create` — nothing else in the stack
knows or cares which weights are behind the `ignis-orpheus` name.

---

## Lessons that shaped this pipeline

Each of these cost a full training run to learn.

- **Never train on model-generated synthetic audio.** The first retrain generated its
  corpus with the *incumbent voice itself* and lost, 27 against 31. Self-distillation
  drift degrades articulation: the model learns its own artifacts as targets, and word
  mangling gets measurably worse rather than better.
- **Do not blame the recipe before you blame the data.** The next attempt changed exactly
  one knob — 5 epochs down to 3 — to test an overfitting hypothesis, and scored 25, worse
  still. The monotone decline across three runs on the same corpus falsified the recipe
  hypothesis and pointed squarely at the training set.
- **Do not mix real and synthetic audio.** Anchoring the synthetic corpus with 88 real
  clips produced a bimodal loss, per-epoch batch losses around 4.6 on the real clips
  against 1.1 on the synthetic ones, a score of 26, and the only run in the whole campaign
  to reintroduce repetition loops. A mixed corpus destabilizes generation.
- **Train on real, clean, single-speaker clips.** The only run that ever won used pure
  studio audio, no synthetic material at all, and the win was large. Quantity of clean
  data was the variable that mattered — 88 noisy clips lost, 1,609 clean ones won.
- **The incumbent must be beaten in a blind A/B before it is replaced.** Three of four
  candidates lost. Without a mechanical gate, at least one of them would have shipped.
- **Train format and deploy format must be byte-identical.** An earlier voice was trained
  on prefixed prompts and deployed with bare text, putting every production request out of
  distribution. Whatever framing you train with must be exactly what the Modelfile
  template and `speak.py` produce.
- **Ignore the loss curve.** Across this campaign loss level was anti-correlated with A/B
  outcomes. Low loss on synthetic data meant the model had learned to imitate its own
  artifacts well.
- **Merge in a separate CPU-only process.** Merging inside the training process OOMs a
  16 GB card that has just finished training.
- **Keep the raw intermediates.** The extracted WAVs, the manifest, the embedding cache
  and the score tables are all preserved so the dataset can be re-filtered at a different
  threshold without redoing extraction or embedding — the expensive stages.
- **Keep the previous GGUF.** Rollback is a two-line operation only if the file is still
  there.

---

## Version history

Four fine-tune attempts exist in `orpheus/`, and only one of them is the one to run. The
scripts for the failures are all still in git as a record of what was tried; their
*artifacts* were moved off this disk.

| Version | Corpus | A/B result | Status |
|---|---|---|---|
| v7_2 | 346 generic synthetic clips | 31/40 — the long-time incumbent | **Superseded.** Its Q4_K_M GGUF is kept on disk as the documented rollback. Its build scripts no longer exist. |
| v8 | 231 sentences synthesized by v7_2 itself | 27/40 — lost | Dead. `generate_v8_metadata.py`, `generate_synthetic_v8.py`, `filter_v8_asr.py`, `manual_review_v8.py`, `assemble_dataset_v8.py`, `train_v8.py`, `scripts/run-v8-pipeline.sh`, `scripts/run-v8-probe.sh`, `ignis_v8.md`. |
| v9 | Identical to v8; epochs 5 → 3 | 25/40 — lost | Dead. `train_v9.py` differs from v8's by three lines. |
| v10 | 88 real clips re-cut from a compilation, mixed with v8's synthetic | 26/40 — lost | Dead. `prepare_data_v10.py`, `assemble_dataset_v10.py`, `train_v10.py`. |
| **v11** | **1,609 game-file clips, 75.9 min, no synthetic** | **35/40 — won** | **Live.** The full stage list above. |

So: `train_v8.py`, `train_v9.py` and `train_v10.py` are history, not instructions.
`train_v11_gpu.py` is the trainer. Everything in the stage table above is current.

Two pieces of the v8-era tooling remain genuinely useful even though the model lost:
`scripts/run-v8-probe.sh` and `filter_v8_asr.py` are the A/B harness described in the
evaluation section, and `ignis_v8.md` is the running postmortem log for the whole
campaign.

### Archived artifacts

The weights, merged model directories, LoRA adapters and datasets from the three failed
attempts — 44 GB in total — were moved, not deleted, to
`/var/mnt/storage/ignis-archive/orpheus/`. Restore any of them by moving the directory
back into `orpheus/`. They were reproducible from the scripts and were only occupying
space on the slow disk. `ARCHIVED.md` in `orpheus/` records exactly what moved.

### A note on `orpheus/README.md`

Do not follow it. It documents the *stock* Orpheus model pulled from a public GGUF
repository, driven through `run_orpheus.py`, a non-streaming ancestor of the current
`speak.py` that writes a WAV file and exits. It predates the fine-tuned voice, the SNAC
daemon and the streaming path, and none of its setup steps produce the current stack. It
survives only because `run_orpheus.py` still works as a minimal reference implementation
of the token-to-audio math. For the real runtime, read
[architecture.md](architecture.md); for the commands, read
[cli-reference.md](cli-reference.md) and
[scripts-reference.md](scripts-reference.md).
