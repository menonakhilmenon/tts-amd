#!/usr/bin/env python3
"""Kyutai Pocket TTS voice daemon, Ignis's default voice (CPU only).

Same socket and protocol as `speak.py serve` (server: orpheus/voiced.py);
pong engine "pocket", the IGNIS_TTS_ENGINE default since 2026-11-27. Pocket TTS (~100M params) clones the
Ignis reference clip zero-shot (POCKET_REF, default orpheus/pocket-ref.wav)
and runs on the CPU, so the voice holds no VRAM.

The reference sets the delivery. The first one (two animated lines, 137 Hz,
pitch swing 12.6 semitones) made him sound upbeat. The live one is three
loudness-matched game lines joined with 0.4 s gaps (22 s). The wav is game
audio, so it is not in git: the clip names are (orpheus/pocket-ref.clips), and
the first start builds the wav from orpheus/training_data_v11 (the Orpheus
fine-tune's dataset, orpheus/README.md). Without those clips the voice falls
back to Pocket's stock "javert" and says so in the log. They were picked from training_data_v11 for a typical
pitch (105-125 Hz; his median is 114), a moderate swing (7-12 st), an even
pace (2.7-3.4 words/s), no "!" and ECAPA >= 0.78. Rendered: 116 Hz, swing 8.7,
likeness 0.725 vs 0.668. The user chose it by ear over a flatter "measured"
set and a deeper "lowcalm" set (2026-11-27). Its word respellings are the `voices = ["pocket"]` entries
of orpheus/lexicon.toml.
Scratch eval, 4 threads: first audio 0.07 s, RTF 0.16, WER 0.026, but
Ignis likeness 0.70 vs the Qwen3-TTS fine-tune's 0.80.

Deps: pocket-tts in a --target overlay (POCKET_PYDEPS, default
orpheus/pocket-pydeps) over .venv; install with `./install.sh --stage pocket`.
The weights are gated: accept the terms at huggingface.co/kyutai/pocket-tts
with the account whose token is in ~/.cache/huggingface/token.

    .venv/bin/python orpheus/pocket.py serve
    .venv/bin/python orpheus/pocket.py say "Hello." -o out.wav
"""

import argparse
import os
import sys
import threading

# CPU only: never open a GPU context (it would hold VRAM a game wants).
os.environ["HIP_VISIBLE_DEVICES"] = ""
os.environ["CUDA_VISIBLE_DEVICES"] = ""

HERE = os.path.dirname(os.path.abspath(__file__))
SOCKET_DEFAULT = os.path.join(HERE, ".snac.sock")
PYDEPS = os.environ.get("POCKET_PYDEPS", os.path.join(HERE, "pocket-pydeps"))
REF_WAV = os.environ.get("POCKET_REF", os.path.join(HERE, "pocket-ref.wav"))
REF_CLIPS = os.path.join(HERE, "pocket-ref.clips")
CLIP_DIR = os.path.join(HERE, "training_data_v11", "original", "clips")
STOCK_VOICE = "javert"
THREADS = int(os.environ.get("POCKET_THREADS", "4"))

if os.path.isdir(PYDEPS):
    sys.path.insert(0, PYDEPS)
sys.path.insert(0, HERE)

import torch  # noqa: E402

from voiced import RATE, Daemon, say  # noqa: E402

torch.set_num_threads(THREADS)

def build_reference(out=REF_WAV):
    """Join the clips named in pocket-ref.clips (each scaled to the same
    speech loudness, 0.4 s apart) into the reference wav. False if any clip
    is missing."""
    import numpy as np
    import soundfile as sf
    with open(REF_CLIPS) as f:
        names = f.read().split()
    paths = [os.path.join(CLIP_DIR, n) for n in names]
    if not names or not all(os.path.exists(p) for p in paths):
        return False
    gap = np.zeros(int(0.4 * RATE), np.float32)
    parts = []
    for p in paths:
        x, sr = sf.read(p, dtype="float32", always_2d=True)
        if sr != RATE:
            raise RuntimeError("%s is %d Hz, expected %d" % (p, sr, RATE))
        x = x.mean(1)
        x *= 0.1 / np.sqrt(np.mean(x[np.abs(x) > 0.01] ** 2))
        parts += [x, gap]
    tmp = out + ".tmp.wav"
    sf.write(tmp, np.concatenate(parts).clip(-1, 1), RATE)
    os.replace(tmp, out)
    return True


def reference():
    """The voice prompt: REF_WAV, built from the clip list on first use, or
    Pocket's stock voice when neither exists."""
    if os.path.exists(REF_WAV):
        return REF_WAV
    if REF_WAV == os.path.join(HERE, "pocket-ref.wav") and build_reference():
        print("built %s from %s" % (REF_WAV, os.path.basename(REF_CLIPS)),
              file=sys.stderr)
        return REF_WAV
    from pocket_tts.utils.utils import _ORIGINS_OF_PREDEFINED_VOICES as stock
    print("WARNING: no %s and its clips are not in %s: speaking with Pocket's "
          "stock voice %r, not Ignis" % (REF_WAV, CLIP_DIR, STOCK_VOICE),
          file=sys.stderr)
    return stock[STOCK_VOICE]


class Voice:
    def __init__(self):
        from pocket_tts import TTSModel
        self.m = TTSModel.load_model()
        if self.m.sample_rate != RATE:
            raise RuntimeError("pocket-tts outputs %d Hz, the socket carries %d"
                               % (self.m.sample_rate, RATE))
        self.ref = reference()
        self.state = self.m.get_state_for_audio_prompt(self.ref)

    def describe(self):
        return "Pocket TTS voice (ref %s, CPU, %d threads)" % (
            os.path.basename(str(self.ref)), THREADS)

    def stream(self, text):
        stop = threading.Event()
        try:
            for c in self.m.generate_audio_stream(self.state, text, stop=stop):
                yield c.reshape(-1).float().numpy()
        finally:
            stop.set()     # a client that hung up stops the generation


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--socket", default=SOCKET_DEFAULT)
    y = sub.add_parser("say")
    y.add_argument("text")
    y.add_argument("-o", "--output", required=True)
    args = ap.parse_args()
    if args.cmd == "serve":
        Daemon(args.socket, Voice, "pocket").start()
    else:
        say(Voice(), args.text, args.output, "pocket")


if __name__ == "__main__":
    main()
