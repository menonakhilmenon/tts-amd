#!/usr/bin/env python3
"""Kyutai Pocket TTS voice daemon: a CPU-only drop-in for `speak.py serve`.

Same socket and protocol (server: orpheus/voiced.py); pong engine "pocket",
selected with IGNIS_TTS_ENGINE=pocket. Pocket TTS (~100M params) clones the
Ignis reference clip zero-shot (POCKET_REF, default orpheus/pocket-ref.wav,
15 s of game audio) and runs on the CPU, so the voice holds no VRAM.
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
import re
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

# Respellings for this voice only, on top of pronounce.py's shared LEXICON
# (applied by voiced.segments first). Chosen like pronounce.py's: 3 carrier
# sentences x 3 renders, judge faster-whisper small.en (2026-11-27).
# Aranea: raw 3/9 ("Araneer"), "Arranea" 8/9; "Arra-nay-a" 4/9, the other
# hyphenations 0-1/9. Qwen: no respelling beat pronounce.py's "Kwen" (3/9,
# heard "qen"/"Quinn"; "Kuh-wen", "Chwen", "Kwehn" 0/9).
LEXICON = [(re.compile(r"\bAranea\b"), "Arranea")]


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
        for rx, rep in LEXICON:
            text = rx.sub(rep, text)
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
        say(Voice(), args.text, args.output)


if __name__ == "__main__":
    main()
