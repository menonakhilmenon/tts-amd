# Qwen3-TTS Ignis fine-tune

Builds `orpheus/ignis-qtts/`, the custom-voice checkpoint `orpheus/qtts.py` serves
when `IGNIS_TTS_ENGINE=qwen3tts`. `dataset.py` is upstream's, unchanged; `prep.py`
and `sft.py` are adapted from [QwenLM/Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS)
`finetuning/` (Apache-2.0).

```bash
./install.sh --stage qtts                       # deps overlay orpheus/qtts-pydeps
P=orpheus/qtts-pydeps; PY=.venv/bin/python; export PYTHONPATH=$P
unset HSA_OVERRIDE_GFX_VERSION                  # native gfx1201, see AGENTS.md
scripts/ignis-gamemode.sh on                    # training wants ~13 GB VRAM

# 1. codec codes for every clip (~3 min). ref = the speaker-embedding clip.
$PY orpheus/qtts_finetune/prep.py orpheus/training_data_v11/original \
    orpheus/qtts-ref.wav /dev/shm/ignis-codes.jsonl
# 2. train (~5 min/epoch for 1,609 clips on the RX 9070 XT)
(cd orpheus/qtts_finetune && PYTHONUNBUFFERED=1 ../../$PY sft.py \
    --init_model_path Qwen/Qwen3-TTS-12Hz-0.6B-Base --output_model_path /dev/shm/qtts-out \
    --train_jsonl /dev/shm/ignis-codes.jsonl --batch_size 2 --lr 2e-5 --num_epochs 3 \
    --speaker_name ignis)
# 3. install the checkpoint you pick (by ear + the scratch scorer)
rm -rf orpheus/ignis-qtts && cp -r /dev/shm/qtts-out/checkpoint-epoch-N orpheus/ignis-qtts
```

Two upstream defects this copy fixes, both of which produce a model that speaks
fluent nonsense and never stops:

- **Double-shifted losses.** Upstream passes `labels=codec_0_labels[:, 1:]` into
  a forward whose transformers-4.57 `ForCausalLMLoss` shifts again, so every
  position learns the frame two ahead; the code-predictor loss is shifted the
  same way, and the sub-talker was fed the hidden state one position late.
  `sft.py` computes both losses itself, aligned exactly as `generate()` reads
  them. The sign it is right: step-0 code-0 loss ≈ 1.0 (the pretrained model
  already predicts the data), not ≈ 10.
- **0.6B text width.** Its text embeddings are 2048-wide and its hidden size 1024;
  upstream skipped `text_projection` (it only ran on the 1.7B).

At inference use `language="Auto"`: the training prompt has no language token,
and `"English"` adds one, which made the model ignore the text.
