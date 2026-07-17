#!/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python
"""Classify every extracted FFXV voice wav by speaker (v11 dataset).

Seeds per-character voiceprints from filename-marked lines (dedicated
battle_/ai_ dirs; aipc speaker-pair codes), embeds all wavs with ECAPA
(speechbrain/spkrec-ecapa-voxceleb), and scores each wav's cosine
similarity to the Ignis centroid vs the best non-Ignis character
centroid. Output: speaker_scores.tsv (wav, dur, sim_ignis, best_other,
margin, seed_label) for threshold tuning.
"""

import os
import re
import csv

import torch
import torchaudio

BASE = "/var/mnt/hdd/tts-amd/orpheus/training_data_v11"
WAV_DIR = os.path.join(BASE, "wav")
MANIFEST = os.path.join(BASE, "decode_manifest.tsv")
OUT = os.path.join(BASE, "speaker_scores.tsv")
EMB_CACHE = os.path.join(BASE, "embeddings.pt")

SEED_DIRS = {
    "ignis": ["15001battle_ignis", "14001ai_ignis"],
    "noctis": ["15002battle_noct", "14002ai_noct"],
    "gladio": ["15000battle_gladio", "14000ai_gladio"],
    "prompto": ["15003battle_prompto", "14003ai_prompto"],
    "aranea": ["15005battle_aranea", "14013ai_aranea"],
    "cor": ["15006battle_cor", "14014ai_cor"],
    "ardyn": ["15010battle_ardyn"],
    "ravus": ["15008battle_ravus"],
    "avatar_m": ["15015battle_avatar_male"],
    "avatar_f": ["15014battle_avatar_female"],
}
PAIR_CODE = {"i": "ignis", "n": "noctis", "g": "gladio", "p": "prompto"}

SR = 16000
MAX_SECONDS = 10
BATCH = 48


def seed_label(uri, stream):
    for label, dirs in SEED_DIRS.items():
        if any(f"/{d}/" in uri for d in dirs):
            return label
    name = stream.rsplit("/", 1)[-1]
    m = re.search(r"_([ingp])_([ingpa])_[0-9]", name)
    if m and m.group(1) in PAIR_CODE:
        return PAIR_CODE[m.group(1)]
    m = re.search(r"_(i|n|g|p)(_[0-9]+[a-z]?)?$", name)
    if m and m.group(1) in PAIR_CODE:
        return PAIR_CODE[m.group(1)]
    return ""


def main():
    rows = []
    with open(MANIFEST, newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            rows.append((r["wav"], r["uri"], r["stream_name"]))
    print(f"{len(rows)} wavs")

    from speechbrain.inference.speaker import EncoderClassifier
    model = EncoderClassifier.from_hparams(
        "speechbrain/spkrec-ecapa-voxceleb", run_opts={"device": "cuda"})

    resamplers = {}
    embs = torch.zeros(len(rows), 192)
    durs = torch.zeros(len(rows))

    if os.path.exists(EMB_CACHE):
        cached = torch.load(EMB_CACHE)
        embs, durs, done = cached["embs"], cached["durs"], cached["done"]
    else:
        done = 0

    batch_wavs, batch_idx = [], []

    def flush():
        nonlocal batch_wavs, batch_idx
        if not batch_wavs:
            return
        # Pad to whole-second buckets: fixed tensor shapes keep MIOpen
        # from re-tuning conv kernels every batch (huge slowdown on
        # gfx1201 otherwise).
        maxlen = max(w.shape[0] for w in batch_wavs)
        maxlen = min(((maxlen + SR - 1) // SR) * SR, SR * MAX_SECONDS)
        sig = torch.zeros(len(batch_wavs), maxlen)
        lens = torch.zeros(len(batch_wavs))
        for j, w in enumerate(batch_wavs):
            sig[j, :w.shape[0]] = w
            lens[j] = w.shape[0] / maxlen
        for attempt in range(3):
            try:
                with torch.no_grad():
                    e = model.encode_batch(sig.cuda(), lens.cuda())
                break
            except RuntimeError as exc:  # gfx1201 HSA hiccups
                print(f"  retry {attempt}: {exc}")
                torch.cuda.empty_cache()
        emb = torch.nn.functional.normalize(e.squeeze(1).cpu(), dim=-1)
        for j, i in enumerate(batch_idx):
            embs[i] = emb[j]
        batch_wavs, batch_idx = [], []

    for i, (wav, _uri, _stream) in enumerate(rows):
        if i < done:
            continue
        path = os.path.join(WAV_DIR, wav)
        try:
            w, sr = torchaudio.load(path)
        except Exception as exc:
            print(f"  ERR load {wav}: {exc}")
            continue
        durs[i] = w.shape[1] / sr
        w = w.mean(0)
        if sr != SR:
            if sr not in resamplers:
                resamplers[sr] = torchaudio.transforms.Resample(sr, SR)
            w = resamplers[sr](w)
        w = w[: SR * MAX_SECONDS]
        if w.shape[0] < SR // 4:  # <0.25s, too short to embed
            continue
        batch_wavs.append(w)
        batch_idx.append(i)
        if len(batch_wavs) >= BATCH:
            flush()
        if (i + 1) % 2000 == 0:
            flush()
            torch.save({"embs": embs, "durs": durs, "done": i + 1},
                       EMB_CACHE)
            print(f"...{i + 1}/{len(rows)} embedded")
    flush()
    torch.save({"embs": embs, "durs": durs, "done": len(rows)}, EMB_CACHE)

    # centroids from seeds
    labels = [seed_label(u, s) for _w, u, s in rows]
    centroids = {}
    for lab in set(labels) - {""}:
        idx = [i for i, l in enumerate(labels)
               if l == lab and embs[i].abs().sum() > 0]
        if len(idx) >= 10:
            c = torch.nn.functional.normalize(
                embs[idx].mean(0, keepdim=True), dim=-1)
            centroids[lab] = c.squeeze(0)
            print(f"centroid {lab}: {len(idx)} seeds")

    ignis_c = centroids.pop("ignis")
    other_labs = sorted(centroids)
    other_mat = torch.stack([centroids[l] for l in other_labs])

    with open(OUT, "w", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["wav", "uri", "stream_name", "dur", "sim_ignis",
                    "best_other", "best_other_label", "margin", "seed"])
        for i, (wav, uri, stream) in enumerate(rows):
            if embs[i].abs().sum() == 0:
                continue
            si = float(embs[i] @ ignis_c)
            so = other_mat @ embs[i]
            bi = int(so.argmax())
            w.writerow([wav, uri, stream, f"{durs[i]:.2f}", f"{si:.4f}",
                        f"{float(so[bi]):.4f}", other_labs[bi],
                        f"{si - float(so[bi]):.4f}", labels[i]])
    print(f"DONE -> {OUT}")


if __name__ == "__main__":
    main()
