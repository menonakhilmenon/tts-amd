# Ignis TTS v8 — Reliability Fine-Tune (mangled words + repetition loops)

## Why v8

Daily use of v7_2 through the Ignis voice controller surfaced two failure
modes:

1. **Word mangling** — occasional mispronunciations, worst on the
   vocabulary Ignis actually speaks daily (task codenames, technical
   terms, controller phrasing).
2. **Repetition loops** — the model occasionally falls into a loop and
   babbles for a long time.

Two root causes were identified before training:

- **Train/inference prompt mismatch**: v7_2 was trained on
  `__ignis__: {text}` prompts, but the deployed `speak.py` sent bare
  text for the ignis voice — every daily request was out-of-distribution.
- **The v7_2 filter kept bad clips**: its ASR similarity check only
  *flagged* mismatches (`low_sim` reason) while still copying the clip
  into the dataset, so mangled pronunciations were trained on. It had no
  loop detection at all.

## What v8 changes

| Aspect | v7_2 | v8 |
|---|---|---|
| Sentences | 346 generic emotion/plain | 231: real `agentspeak.log` lines, all 49 FF codenames, technical vocab, status phrasing, 30 long loop-stressors, emotion tags, plain |
| ASR similarity | flag only, clip kept | **reject** < 0.40, borderline 0.40–0.62 excluded from auto-promote |
| Loop handling | none | filter rejects loops (duration vs text-length bound + repeated-phrase n-gram detection); `speak.py` gained a runtime `GenGuard` (length cap + repeated-frame cutoff) |
| Prompt format | trained `__ignis__:`, deployed bare | trained AND deployed identically (A/B probe decides; see below) |
| Review | manual listening pass | strict auto-promote (`ok`/`weak_emotion` only); `manual_review_v8.py` available for an optional listening pass |

## Pipeline (same 7-phase pattern as v7_2)

```bash
# Phase 1: sentence set
python3 orpheus/generate_v8_metadata.py

# Prompt-format A/B probe (40 sentences, both formats, ASR-scored)
./scripts/dbox.sh run scripts/run-v8-probe.sh

# Phases 2-6: generate -> filter -> promote -> assemble -> train (CPU LoRA)
./scripts/dbox.sh run scripts/run-v8-pipeline.sh

# Phase 7: GGUF convert + quantize + deploy (needs llama.cpp)
python llama.cpp/convert_hf_to_gguf.py orpheus/ignis_model_merged_v8 \
    --outfile orpheus/ignis-orpheus-F16-v8.gguf --outtype f16
llama.cpp/build/bin/llama-quantize orpheus/ignis-orpheus-F16-v8.gguf \
    orpheus/ignis-orpheus-Q4_K_M-v8.gguf Q4_K_M
# point Modelfile.ignis at the new GGUF, then:
ollama create ignis-orpheus -f orpheus/Modelfile.ignis
```

Training recipe is unchanged from v7_2 (it worked): LoRA r=32 alpha=64 on
`canopylabs/orpheus-3b-0.1-ft`, all projections, rslora, 5 epochs at 1e-4,
bf16 **on CPU** (GPU training crashes on RDNA4/gfx1201).

## Outcome (2026-07-16) and v9

v8 **lost** the 40-sentence bare A/B to v7_2: 27/40 ok vs 31/40
(borderline 8 vs 4, mismatch 5=5, loops 0=0 — GenGuard covers loops at
runtime anyway). Word mangling regressed ("Prompto" -> "prompt turn",
"tts-amd" -> "Dwayse are blamed"). Rolled back to v7_2. Untested
hypotheses: overfit (5 epochs on 186 clips, final-epoch loss 0.54),
strict filter skewing the set, self-distillation drift (v8 trains on
v7_2's own output; v7 clips no longer exist to mix back in).

**v9** tested the overfit hypothesis alone: `train_v9.py` = same tokenized
v8 dataset, 3 epochs instead of 5, nothing else changed. Same phase-7 +
A/B gate (probe vs the preserved `probe_bare_results_v7_2.csv` baseline;
deploy only if it beats 31/40).

**v9 outcome (2026-07-16): lost, 25/40 — worse than v8's 27.** Fewer
epochs did not help, so overfitting is falsified. The monotonic decline
v7_2 (31) -> v8@5ep (27) -> v9@3ep (25) points at the DATA: training on
v7_2's own synthetic output degrades articulation regardless of epoch
count (self-distillation drift), possibly compounded by the strict
filter's skew. A future v10 needs training audio that is NOT generated
by the model being improved — original Ignis voice lines, human
recordings, or a stronger TTS teacher. Both losing models' artifacts are
kept on disk (GGUFs, merged dirs, probe CSVs).

## v10 outcome (2026-07-16): lost, 26/40 — and reintroduced loops

v10 anchored the dataset with 88 real FFXV clips (re-cut from the
original compilation by the recovered prepare_data_v10.py) mixed with
v8's 186 synthetic vocab clips, 5 epochs. Result: 26/40 ok, 4
borderline, 6 mismatch, **2 loop + 1 long** — the only model today with
nonzero loop statuses. The real-audio anchor did not restore articulation
on controller vocabulary, and the bimodal mix (per-epoch batch losses
~4.6 real vs ~1.1 synthetic) appears to have destabilized generation.

Final standings: v7_2 **31** > v8 27 > v10 26 > v9 25 (of 40 clean).
Conclusion after three attempts: v7_2 is not reproducible-from-base with
the data currently available (its own training set no longer exists);
every retrain regressed. **v7_2 stays deployed.** A future attempt needs
materially better data — more and cleaner real Ignis audio (the 88 clips
carry game noise/music bleed and Whisper-guessed transcripts), or human
recordings of the problem vocabulary — not another recipe knob.

## v11 dataset (2026-07-17): game-file extraction — DATA READY, not trained

The "materially better data" the v10 postmortem demanded now exists:
**1,609 studio-clean Ignis clips (75.9 min, 24kHz mono)** extracted
directly from the installed FFXV Windows Edition
(`/var/mnt/hdd/SteamLibrary/steamapps/common/FINAL FANTASY XV`), in
`training_data_v11/original/{clips,metadata.csv}` (same schema as v10).

Pipeline (all in `orpheus/`):

1. `earc_extract.py` — parser for Luminous EARC ("CRAF") archives:
   protected-header dekeying, per-entry XOR keys, chunked-zlib
   (format per the open-source Flagrum project).
2. `scan_earcs_v11.py` — indexed all 42,465 game archives: 129,043
   audio entries, 24,207 English voice banks.
3. `extract_v11_audio.py` — extracted + decoded every US voice bank
   via vgmstream (SAB/CRI HCA → 25,161 wavs, 48kHz, zero failures).
4. `classify_speakers_v11.py` + `rescore_speakers_v11.py` — ECAPA
   speaker embeddings for all wavs; Ignis voiceprint seeded from 423
   filename-marked lines (battle_ignis/ai_ignis dirs, `_i_` pair
   codes); kNN scoring vs 5 other character voiceprints. At the
   operating point (knn>0.5, margin>0.08): ~0.2% contamination on
   labeled negatives. NOTE for reruns: pad GPU batches to fixed
   bucket lengths — variable shapes make MIOpen re-tune kernels every
   batch (gfx1201), a 10x slowdown.
5. `transcribe_v11.py` — Whisper-medium transcripts with FFXV
   vocabulary prompt; 1,621 unique lines after GOTY/base dedup.
6. `build_v11_dataset.py` — ASR-confidence quality gate (dropped 12
   mumbles/grunts), resample to 24kHz.

Raw intermediates kept for re-filtering: `training_data_v11/wav/`
(all 25k English clips, 6.4GB), `earc_audio_index.tsv`,
`speaker_scores*.tsv`, `embeddings.pt`, `decode_manifest.tsv`.

## v11 outcome (2026-07-17): WON, 35/40 — DEPLOYED

First win in four attempts. Trained 3 epochs on the 1,609 game clips
alone (no synthetic — avoiding both prior failure modes), **on GPU**:
gfx1201 training works under ROCm 7.2 + torch 2.12 with gradient
checkpointing (`train_v11_gpu.py`; the CPU-only workaround is
obsolete, ~1.5-2x slower). Train loss ~4.0 throughout — normal for
real audio; loss level has been anti-correlated with A/B results
across this campaign. One post-training quirk: run the LoRA merge in
a fresh CPU-only process (`merge_v11.py`) — merging in the training
process OOMs the 16GB card.

A/B (bare probe, ASR-scored): **35 ok / 4 borderline / 1 mismatch /
0 loops** vs v7_2's 31/4/5/0. Final standings:
**v11 35 > v7_2 31 > v8 27 > v10 26 > v9 25.**
Deployed as `ignis-orpheus` (digest b7b8731e714b); v7_2 GGUF stays on
disk as the rollback (see below).

## Rollback

`orpheus/ignis-orpheus-Q4_K_M-v7_2.gguf` stays on disk. To roll back:
point `Modelfile.ignis` back at it and `ollama create ignis-orpheus -f
orpheus/Modelfile.ignis`.
