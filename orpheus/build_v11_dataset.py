#!/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python
"""Build the v11 original-audio dataset from transcribed Ignis clips.

Applies the final quality gate to ignis_transcripts.tsv, resamples the
48kHz extraction wavs to 24kHz mono (SNAC's rate, same as every prior
dataset), and writes training_data_v11/original/{clips,metadata.csv}
in the schema assemble_dataset_v10.py reads (filename, text,
emotion_tag — tag left empty; game clips carry their own natural
delivery and the bare-text format is what the A/B probe validated).

Quality gate: no_speech_prob < 0.5 AND (>=2 words with avg_logprob >
-0.8, or a single word with avg_logprob > -0.5).
"""

import os
import csv

import torch
import torchaudio

BASE = "/var/mnt/hdd/tts-amd/orpheus/training_data_v11"
TRANSCRIPTS = os.path.join(BASE, "ignis_transcripts.tsv")
WAV_DIR = os.path.join(BASE, "wav")
OUT_DIR = os.path.join(BASE, "original")
CLIPS_DIR = os.path.join(OUT_DIR, "clips")
META = os.path.join(OUT_DIR, "metadata.csv")

SR_OUT = 24000


def keep(r):
    if float(r["no_speech_prob"]) >= 0.5:
        return False
    words = len(r["text"].split())
    alp = float(r["avg_logprob"])
    if words >= 2:
        return alp > -0.8
    if words == 1:
        return alp > -0.5
    return False


def main():
    os.makedirs(CLIPS_DIR, exist_ok=True)
    rows = list(csv.DictReader(open(TRANSCRIPTS), delimiter="\t"))
    sel = [r for r in rows if keep(r)]
    print(f"{len(sel)} of {len(rows)} clips pass the quality gate")

    resample = torchaudio.transforms.Resample(48000, SR_OUT)
    total = 0.0
    with open(META, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["filename", "text", "emotion_tag"])
        for i, r in enumerate(sel):
            src = os.path.join(WAV_DIR, r["wav"])
            name = r["stream_name"].rsplit("/", 1)[-1] or \
                os.path.splitext(r["wav"])[0]
            dst_name = f"ignis_{name}.wav"
            wav, sr = torchaudio.load(src)
            wav = wav.mean(0, keepdim=True)
            if sr != 48000:
                wav = torchaudio.functional.resample(wav, sr, SR_OUT)
            else:
                wav = resample(wav)
            torchaudio.save(os.path.join(CLIPS_DIR, dst_name), wav,
                            SR_OUT, encoding="PCM_S", bits_per_sample=16)
            w.writerow([dst_name, r["text"], ""])
            total += wav.shape[1] / SR_OUT
            if (i + 1) % 300 == 0:
                print(f"...{i + 1}/{len(sel)}")
    print(f"DONE: {len(sel)} clips, {total / 60:.1f} min -> {OUT_DIR}")


if __name__ == "__main__":
    main()
