#!/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python
"""Re-score speaker similarity with kNN over clean spoken seeds.

The centroid approach in classify_speakers_v11.py mixed battle grunts
into the Ignis voiceprint, flattening discrimination. Here each clip is
scored by the mean of its top-K cosine similarities to a character's
SPOKEN seed clips (dur >= MIN_SEED_DUR), which handles the calm-speech
vs battle-shout multimodality. Also reports seed-set leave-one-out
accuracy so we know how trustworthy the classifier is before picking
thresholds. Reads embeddings.pt cache; no re-embedding.
"""

import os
import csv

import torch

BASE = "/var/mnt/hdd/tts-amd/orpheus/training_data_v11"
SCORES = os.path.join(BASE, "speaker_scores.tsv")
EMB_CACHE = os.path.join(BASE, "embeddings.pt")
OUT = os.path.join(BASE, "speaker_scores_knn.tsv")

K = 5
MIN_SEED_DUR = 1.5


def main():
    rows = list(csv.DictReader(open(SCORES), delimiter="\t"))
    cache = torch.load(EMB_CACHE, weights_only=False)
    embs = cache["embs"]

    # scores tsv rows align with manifest order used during embedding,
    # but were filtered to embedded rows only — rebuild the index map
    # via wav name from the manifest.
    man = list(csv.DictReader(
        open(os.path.join(BASE, "decode_manifest.tsv")), delimiter="\t"))
    wav_to_idx = {r["wav"]: i for i, r in enumerate(man)}

    seeds = {}
    for r in rows:
        lab = r["seed"]
        if lab and float(r["dur"]) >= MIN_SEED_DUR:
            seeds.setdefault(lab, []).append(wav_to_idx[r["wav"]])
    seed_mats = {lab: embs[idx] for lab, idx in seeds.items()
                 if len(idx) >= 15}
    for lab, m in sorted(seed_mats.items()):
        print(f"seed {lab}: {m.shape[0]} spoken clips")

    def knn_score(vec, mat, exclude_self=False):
        sims = mat @ vec
        k = min(K + (1 if exclude_self else 0), sims.shape[0])
        top = sims.topk(k).values
        if exclude_self:
            top = top[1:]
        return float(top.mean())

    # leave-one-out sanity check on the seed sets
    correct = total = 0
    for lab, idx in seeds.items():
        if lab not in seed_mats:
            continue
        for i in idx:
            best_lab, best = None, -2
            for l2, mat in seed_mats.items():
                s = knn_score(embs[i], mat, exclude_self=(l2 == lab))
                if s > best:
                    best_lab, best = l2, s
            correct += best_lab == lab
            total += 1
    print(f"seed leave-one-out accuracy: {correct}/{total} "
          f"({100 * correct / total:.1f}%)")

    labs = sorted(seed_mats)
    with open(OUT, "w", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["wav", "uri", "stream_name", "dur", "knn_ignis",
                    "best_other", "best_other_label", "margin", "seed"])
        for r in rows:
            vec = embs[wav_to_idx[r["wav"]]]
            if vec.abs().sum() == 0:
                continue
            s_ignis = knn_score(vec, seed_mats["ignis"],
                                exclude_self=(r["seed"] == "ignis"))
            bo, bol = -2, ""
            for lab in labs:
                if lab == "ignis":
                    continue
                s = knn_score(vec, seed_mats[lab],
                              exclude_self=(r["seed"] == lab))
                if s > bo:
                    bo, bol = s, lab
            w.writerow([r["wav"], r["uri"], r["stream_name"], r["dur"],
                        f"{s_ignis:.4f}", f"{bo:.4f}", bol,
                        f"{s_ignis - bo:.4f}", r["seed"]])
    print(f"DONE -> {OUT}")


if __name__ == "__main__":
    main()
