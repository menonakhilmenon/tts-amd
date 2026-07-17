#!/usr/bin/env python3
"""Compare faster-whisper models on the voice pipeline's real vocabulary.

Renders command-shaped sentences with the Ignis TTS voice (so no mic is
needed), then scores each candidate model on WER and CPU-int8 latency
with the same hotwords bias production uses. Synthetic speech only ranks
models RELATIVE to each other — re-check the winner against a real voice
before trusting absolute numbers.

Run inside the container venv:
  dbox.sh run "MioTTS-Inference/.venv/bin/python scripts/stt-eval.py [--render]"
--render (re)generates the eval clips via orpheus/speak.py; omit to
reuse existing clips in .voice/stt-eval/.
"""

import os
import subprocess
import sys
import time

REPO = "/var/mnt/hdd/tts-amd"
CLIP_DIR = os.path.join(REPO, ".voice", "stt-eval")
SPEAK = os.path.join(REPO, "orpheus", "speak.py")
VENV_PY = os.path.join(REPO, "MioTTS-Inference", ".venv", "bin", "python")

# Command-shaped sentences over the live vocabulary (agents, projects,
# codenames, controller verbs) plus a few plain-speech controls.
SENTENCES = [
    "Testing the voice pipeline, please transcribe this message correctly.",
    "Have claude fix the failing tests in tts amd.",
    "Start an opencode task in the ignis memory project.",
    "Tell task two to also update the documentation.",
    "What did the claude session say about the migration?",
    "Status report, what is everyone doing right now?",
    "Stop task three immediately please.",
    "Tell Locke to rebase the branch onto main.",
    "Ignis, dispatch a job with full permissions.",
    "What do you remember about the qwen branch cleanup?",
    "Never mind, go back to sleep.",
    "The quick brown fox jumps over the lazy dog.",
]

MODELS = ["small", "small.en", "base.en", "distil-small.en"]

sys.path.insert(0, os.path.join(REPO, "orpheus"))
from transcribe import build_hotwords  # noqa: E402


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


def render():
    os.makedirs(CLIP_DIR, exist_ok=True)
    for i, s in enumerate(SENTENCES):
        out = os.path.join(CLIP_DIR, "clip%02d.wav" % i)
        if os.path.exists(out):
            continue
        print("rendering %s" % out, flush=True)
        subprocess.run([VENV_PY, SPEAK, "--text", s, "--output", out,
                       "--no-play"], check=True, capture_output=True)


def main():
    if "--render" in sys.argv:
        render()
    clips = [(os.path.join(CLIP_DIR, "clip%02d.wav" % i), s)
             for i, s in enumerate(SENTENCES)
             if os.path.exists(os.path.join(CLIP_DIR, "clip%02d.wav" % i))]
    if not clips:
        sys.exit("no eval clips — run with --render first")
    hot = build_hotwords("")
    print("%d clips, hotwords: %s...\n" % (len(clips), hot[:60]))

    from faster_whisper import WhisperModel
    print("%-18s %8s %8s   %s" % ("model", "WER", "s/clip", "worst clip"))
    for name in MODELS:
        try:
            m = WhisperModel(name, device="cpu", compute_type="int8")
        except Exception as e:
            print("%-18s FAILED to load: %s" % (name, e))
            continue
        # warm-up on the first clip (not timed)
        list(m.transcribe(clips[0][0], language="en", beam_size=5,
                          hotwords=hot)[0])
        total_w, total_t, worst = 0.0, 0.0, ("", 0.0)
        for path, ref in clips:
            t0 = time.time()
            segs, _ = m.transcribe(path, language="en", beam_size=5,
                                   hotwords=hot)
            hyp = " ".join(s.text for s in segs).strip()
            dt = time.time() - t0
            w = wer(norm(ref), norm(hyp))
            total_w += w
            total_t += dt
            if w > worst[1]:
                worst = ("%s -> %s" % (ref[:34], hyp[:44]), w)
        n = len(clips)
        print("%-18s %7.1f%% %7.2fs   %s" % (name, 100 * total_w / n,
                                             total_t / n, worst[0]))
        del m


if __name__ == "__main__":
    main()
