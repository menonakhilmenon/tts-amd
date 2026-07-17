#!/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python
"""Select Ignis clips (kNN scores) and transcribe with Whisper medium.

Selection: (knn_ignis > 0.5 AND margin > 0.08 AND 1s <= dur <= 15s)
OR any filename-marked ignis seed with dur >= 1s. Dedupes repeated
lines (same stream basename, e.g. base-game vs GOTY re-releases) by
keeping the highest-scoring copy. Transcribes with openai-whisper
medium on GPU (ROCm-safe; faster-whisper/CTranslate2 is CUDA-only)
using an FFXV vocabulary prompt. Output: ignis_transcripts.tsv with
whisper confidence fields for downstream filtering.
"""

import os
import csv

import torch
import whisper

BASE = "/var/mnt/hdd/tts-amd/orpheus/training_data_v11"
SCORES = os.path.join(BASE, "speaker_scores_knn.tsv")
WAV_DIR = os.path.join(BASE, "wav")
OUT = os.path.join(BASE, "ignis_transcripts.tsv")

KNN_T, MARGIN_T = 0.50, 0.08
MIN_DUR, MAX_DUR = 1.0, 15.0

PROMPT = ("Noct, Gladio, Prompto, Ignis speaking. Lucis, Insomnia, "
          "Hammerhead, Lestallum, Altissia, Tenebrae, Niflheim, Eos, "
          "Lady Lunafreya, Ardyn, Cindy, Cid, Iris, Aranea, Cor, "
          "chocobos, daemons, the Regalia, Crownsguard, Kingsglaive, "
          "Archaean, Astrals, elixirs, potions.")


def main():
    rows = list(csv.DictReader(open(SCORES), delimiter="\t"))
    picked = {}
    for r in rows:
        dur = float(r["dur"])
        knn, margin = float(r["knn_ignis"]), float(r["margin"])
        is_seed = r["seed"] == "ignis"
        if not (MIN_DUR <= dur <= MAX_DUR):
            continue
        if not (is_seed or (knn > KNN_T and margin > MARGIN_T)):
            continue
        base = r["stream_name"].rsplit("/", 1)[-1] or r["wav"]
        cur = picked.get(base)
        if cur is None or knn > float(cur["knn_ignis"]):
            picked[base] = r
    sel = sorted(picked.values(), key=lambda r: r["wav"])
    print(f"selected {len(sel)} unique clips "
          f"({sum(1 for r in sel if r['seed'] == 'ignis')} seeds)")

    model = whisper.load_model("medium", device="cuda")
    done = set()
    mode = "a" if os.path.exists(OUT) else "w"
    if mode == "a":
        done = {r["wav"] for r in
                csv.DictReader(open(OUT), delimiter="\t")}
        print(f"resuming, {len(done)} already transcribed")
    f = open(OUT, mode, newline="")
    w = csv.writer(f, delimiter="\t")
    if mode == "w":
        w.writerow(["wav", "stream_name", "dur", "knn_ignis", "margin",
                    "seed", "text", "avg_logprob", "no_speech_prob"])

    for i, r in enumerate(sel):
        if r["wav"] in done:
            continue
        path = os.path.join(WAV_DIR, r["wav"])
        try:
            res = model.transcribe(path, language="en", fp16=True,
                                   initial_prompt=PROMPT, temperature=0.0)
        except Exception as exc:
            print(f"ERR {r['wav']}: {exc}")
            continue
        segs = res.get("segments", [])
        text = " ".join(s["text"].strip() for s in segs).strip()
        alp = (sum(s["avg_logprob"] for s in segs) / len(segs)
               if segs else -99.0)
        nsp = max((s["no_speech_prob"] for s in segs), default=1.0)
        w.writerow([r["wav"], r["stream_name"], r["dur"], r["knn_ignis"],
                    r["margin"], r["seed"], text,
                    f"{alp:.3f}", f"{nsp:.3f}"])
        if (i + 1) % 100 == 0:
            f.flush()
            print(f"...{i + 1}/{len(sel)}")
    f.close()
    print(f"DONE -> {OUT}")


if __name__ == "__main__":
    main()
