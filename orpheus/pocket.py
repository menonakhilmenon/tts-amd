#!/usr/bin/env python3
"""Kyutai Pocket TTS voice daemon: a CPU-only drop-in for `speak.py serve`.

Same socket and protocol (server: orpheus/voiced.py); pong engine "pocket",
selected with IGNIS_TTS_ENGINE=pocket. Pocket TTS (~100M params) clones the
Ignis reference clip zero-shot (POCKET_REF, default orpheus/pocket-ref.wav)
and runs on the CPU, so the voice holds no VRAM.

The reference sets the delivery. The first one (two animated lines, 137 Hz,
pitch swing 12.6 semitones) made him sound upbeat. The live one is three
loudness-matched game lines joined with 0.4 s gaps (22 s; the list is in
orpheus/pocket-ref.txt). They were picked from training_data_v11 for a typical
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
THREADS = int(os.environ.get("POCKET_THREADS", "4"))

if os.path.isdir(PYDEPS):
    sys.path.insert(0, PYDEPS)
sys.path.insert(0, HERE)

import torch  # noqa: E402

from voiced import RATE, Daemon, say  # noqa: E402

torch.set_num_threads(THREADS)

class Voice:
    def __init__(self):
        from pocket_tts import TTSModel
        self.m = TTSModel.load_model()
        if self.m.sample_rate != RATE:
            raise RuntimeError("pocket-tts outputs %d Hz, the socket carries %d"
                               % (self.m.sample_rate, RATE))
        self.state = self.m.get_state_for_audio_prompt(REF_WAV)

    def describe(self):
        return "Pocket TTS voice (ref %s, CPU, %d threads)" % (
            os.path.basename(REF_WAV), THREADS)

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
