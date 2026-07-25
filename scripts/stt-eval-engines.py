#!/usr/bin/env python3
"""Compare STT engines — faster-whisper vs sherpa-onnx Parakeet — on the
voice pipeline's real vocabulary.

Same clips, metrics, and verdict rules as scripts/stt-eval.py, but
engine-aware: whisper candidates get the production hotword bias,
Parakeet candidates run bare (no biasing support for TDT decoding —
part of what this eval measures is whether they need it at all).

Run inside the container venv:
  dbox.sh run "MioTTS-Inference/.venv/bin/python scripts/stt-eval-engines.py [--dir DIR]"
--dir scores a different clip directory (e.g. .voice/stt-eval-real)
against the same sentence list. Clips must exist — render them with
stt-eval.py --render first.
"""

import os
import sys
import time
from collections import Counter

REPO = os.environ.get("IGNIS_REPO", "/var/mnt/hdd/tts-amd")
CLIP_DIR = os.path.join(REPO, ".voice", "stt-eval")
MODELS_DIR = os.path.join(REPO, "models", "stt")

SENTENCE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "stt-eval-sentences.txt")
SENTENCES = [ln.strip() for ln in open(SENTENCE_FILE)
             if ln.strip() and not ln.startswith("#")]

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "orpheus"))
from transcribe import build_hotwords, fix_vocab  # noqa: E402

# (display name, engine, spec, hotwords_score). Whisper specs are
# faster-whisper model names; parakeet specs are model dirs under
# models/stt/. A non-zero score switches the transducer to
# modified_beam_search with the production hotword list encoded to the
# model's BPE pieces (see encode_hotwords).
CANDIDATES = [
    ("whisper-small", "whisper", "small", 0),
    ("whisper-base.en", "whisper", "base.en", 0),
    ("parakeet-tdt-0.6b-v2", "nemo_transducer",
     "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8", 0),
    ("parakeet-tdt-0.6b-v2+fix", "nemo_transducer+fix",
     "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8", 0),
    ("whisper-small+fix", "whisper+fix", "small", 0),
]


def encode_hotwords(hot, tokens_path, out_path):
    """Render the comma-separated hotword list as one line of BPE pieces
    per phrase, the format sherpa-onnx hotword files use when no bpe
    model ships with the export. Greedy longest-match against tokens.txt
    (all-lowercase vocab); words that cannot be fully encoded are
    dropped rather than emitting <unk>."""
    pieces = set()
    with open(tokens_path) as f:
        for line in f:
            tok = line.split()[0] if line.split() else ""
            if tok and tok != "<unk>":
                pieces.add(tok)

    def encode_word(word):
        out, s, first = [], word, True
        while s:
            for ln in range(len(s), 0, -1):
                cand = ("▁" + s[:ln]) if first else s[:ln]
                if cand in pieces:
                    out.append(cand)
                    s, first = s[ln:], False
                    break
            else:
                return None
        return out

    lines = []
    for phrase in hot.split(","):
        words = [w for w in "".join(
            c if c.isalnum() else " " for c in phrase.lower()).split() if w]
        enc = [encode_word(w) for w in words]
        if words and all(enc):
            lines.append(" ".join(p for e in enc for p in e))
    with open(out_path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return len(lines)


def wer(ref, hyp):
    r = ref.lower().split()
    h = hyp.lower().split()
    d = [[0] * (len(h) + 1) for _ in range(len(r) + 1)]
    for i in range(len(r) + 1):
        d[i][0] = i
    for j in range(len(h) + 1):
        d[0][j] = j
    for i in range(1, len(r) + 1):
        for j in range(1, len(h) + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1,
                          d[i - 1][j - 1] + (r[i - 1] != h[j - 1]))
    return d[len(r)][len(h)] / max(1, len(r))


def norm(s):
    return "".join(c for c in s.lower() if c.isalnum() or c.isspace()).strip()


def load_whisper(spec, hot):
    from faster_whisper import WhisperModel
    m = WhisperModel(spec, device="cpu", compute_type="int8")

    def run(path):
        segs, _ = m.transcribe(path, language="en", beam_size=5,
                               hotwords=hot)
        return " ".join(s.text for s in segs).strip()
    return run


def load_sherpa(engine, spec, hot="", hw_score=0):
    import sherpa_onnx
    import soundfile as sf
    d = os.path.join(MODELS_DIR, spec)
    if engine == "nemo_transducer":
        kw = {}
        if hw_score:
            hw_file = "/tmp/stt-eval-hotwords.%d.txt" % os.getpid()
            n = encode_hotwords(hot, os.path.join(d, "tokens.txt"), hw_file)
            print("  (%d hotword phrases encoded)" % n)
            kw = dict(decoding_method="modified_beam_search",
                      hotwords_file=hw_file, hotwords_score=hw_score)
        rec = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=os.path.join(d, "encoder.int8.onnx"),
            decoder=os.path.join(d, "decoder.int8.onnx"),
            joiner=os.path.join(d, "joiner.int8.onnx"),
            tokens=os.path.join(d, "tokens.txt"),
            model_type="nemo_transducer",
            num_threads=4,
            **kw,
        )
    else:
        rec = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
            model=os.path.join(d, "model.int8.onnx"),
            tokens=os.path.join(d, "tokens.txt"),
            num_threads=4,
        )

    def run(path):
        samples, sr = sf.read(path, dtype="float32", always_2d=True)
        stream = rec.create_stream()
        stream.accept_waveform(sr, samples[:, 0])
        rec.decode_stream(stream)
        return stream.result.text.strip()
    return run


def main():
    global CLIP_DIR
    if "--dir" in sys.argv:
        CLIP_DIR = sys.argv[sys.argv.index("--dir") + 1]
    clips = [(os.path.join(CLIP_DIR, "clip%02d.wav" % i), s)
             for i, s in enumerate(SENTENCES)
             if os.path.exists(os.path.join(CLIP_DIR, "clip%02d.wav" % i))]
    if not clips:
        sys.exit("no eval clips — run stt-eval.py --render first")
    hot = build_hotwords("")
    terms = sorted({norm(t) for t in hot.split(",")} - {""})
    print("%d clips, whisper hotwords: %s...\n" % (len(clips), hot[:60]))

    print("%-22s %8s %8s %8s   %s"
          % ("model", "WER", "vocab", "s/clip", "worst clip"))
    for name, engine, spec, hw_score in CANDIDATES:
        base_engine, _, suffix = engine.partition("+")
        try:
            run = (load_whisper(spec, hot) if base_engine == "whisper"
                   else load_sherpa(base_engine, spec, hot, hw_score))
        except Exception as e:
            print("%-22s FAILED to load: %s" % (name, e))
            continue
        if suffix == "fix":
            inner = run
            run = lambda p, _i=inner: fix_vocab(_i(p), hot)[0]  # noqa: E731
        run(clips[0][0])  # warm-up, not timed
        total_w, total_t, worst = 0.0, 0.0, ("", 0.0)
        v_hits, v_all, missed = 0, 0, Counter()
        for path, ref in clips:
            t0 = time.time()
            hyp = run(path)
            dt = time.time() - t0
            nref, nhyp = norm(ref), norm(hyp)
            w = wer(nref, nhyp)
            total_w += w
            total_t += dt
            for t in terms:
                if t in nref:
                    v_all += 1
                    if t in nhyp:
                        v_hits += 1
                    else:
                        missed[t] += 1
            if w > worst[1]:
                worst = ("%s -> %s" % (ref[:34], hyp[:44]), w)
        n = len(clips)
        recall = "%.0f%%" % (100 * v_hits / v_all) if v_all else "n/a"
        print("%-22s %7.1f%% %8s %7.2fs   %s"
              % (name, 100 * total_w / n, recall, total_t / n, worst[0]))
        if missed:
            print("%-22s missed vocab: %s"
                  % ("", ", ".join("%s x%d" % kv
                                   for kv in missed.most_common(5))))
        del run


if __name__ == "__main__":
    main()
