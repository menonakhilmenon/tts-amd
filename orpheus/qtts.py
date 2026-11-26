#!/usr/bin/env python3
"""Qwen3-TTS voice daemon: a drop-in for `speak.py serve` on the same socket.

Same wire protocol as the SNAC daemon (orpheus/ipc.py framing):
  {"cmd":"ping"}  -> {"type":"pong","status":"ok"}
  {"cmd":"speak","text":...} -> status, text, audio{data: b64 PCM16@24k}..., done | error
so ignis-web, _speak_raw and scripts/ignis-speak-eval.py need no change; only
the launcher differs (IGNIS_TTS_ENGINE=qwen3tts). It needs no Ollama.

The model is Qwen3-TTS-12Hz-0.6B, either the Ignis fine-tune (a custom_voice
checkpoint, speaker "ignis") or the Base model cloning a reference clip. The
upstream package has no streaming, so the talker's per-step codes are tapped
and decoded in small chunks (left context 25 frames) while generation runs on
a second thread: first audio ~0.18 s, RTF ~0.6 on the RX 9070 XT.

Its Python deps (qwen-tts, transformers 4.57.3, ...) live in a --target
overlay (QTTS_PYDEPS) over .venv, so .venv's own transformers and its ROCm
torch are never touched. Install: `./install.sh --stage qtts`.

    .venv/bin/python orpheus/qtts.py serve            # what the launchers run
    .venv/bin/python orpheus/qtts.py say "Hello." -o out.wav
"""

import argparse
import base64
import functools
import json
import os
import queue
import signal
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SOCKET_DEFAULT = os.path.join(HERE, ".snac.sock")
PYDEPS = os.environ.get("QTTS_PYDEPS", os.path.join(HERE, "qtts-pydeps"))
MODEL = os.environ.get("QTTS_MODEL", os.path.join(HERE, "ignis-qtts"))
BASE_MODEL = "Qwen/Qwen3-TTS-12Hz-0.6B-Base"
REF_WAV = os.environ.get("QTTS_REF", os.path.join(HERE, "qtts-ref.wav"))
SPEAKER = "ignis"
RATE = 24000
# Chunk sizes in 80 ms frames; the last repeats. Small first chunks get audio
# out fast; they grow because the decoder pays per call. At RTF 0.6 this
# schedule never lets playback run dry (scratch eval: worst gap 0.00 s).
SCHED = [int(x) for x in os.environ.get("QTTS_SCHED", "3,4,6,8").split(",")]
LEFT_CONTEXT = 25
# Sampling temperature for the talker (unset: the checkpoint's own, 0.9).
TEMP = os.environ.get("QTTS_TEMP")

if os.path.isdir(PYDEPS):
    sys.path.insert(0, PYDEPS)
sys.path.insert(0, HERE)

import numpy as np  # noqa: E402
import torch  # noqa: E402

from ipc import sock_recv_json, sock_send_json  # noqa: E402
from pronounce import normalize as tts_normalize, split_sentences  # noqa: E402

# gfx1201: MIOpen re-tunes its conv kernels for every new input length (the
# decoder sees a new one per chunk), which took 105 s for one sentence and
# then faulted the queue (HSA_STATUS_ERROR_EXCEPTION). PyTorch's own conv
# kernels are fast enough here.
torch.backends.cudnn.enabled = False


class Cancelled(Exception):
    pass


class Voice:
    """The model plus a streaming tap. Not thread-safe: one stream at a time."""

    def __init__(self, model_path=MODEL, device="cuda:0"):
        from qwen_tts import Qwen3TTSModel
        custom = os.path.isfile(os.path.join(model_path, "config.json"))
        if custom:
            with open(os.path.join(model_path, "config.json")) as f:
                custom = json.load(f).get("tts_model_type") == "custom_voice"
        self.custom = custom
        path = model_path if custom else BASE_MODEL
        self.m = Qwen3TTSModel.from_pretrained(
            path, device_map=device, dtype=torch.bfloat16,
            attn_implementation="sdpa")
        self.prompt = None
        self.ref = None
        if not custom:
            ref_txt = os.path.splitext(REF_WAV)[0] + ".txt"
            with open(ref_txt) as f:
                self.prompt = self.m.create_voice_clone_prompt(
                    ref_audio=REF_WAV, ref_text=f.read().strip())
            self.ref = self.prompt[0].ref_code
        self.label = path
        self.dec = self.m.model.speech_tokenizer.model.decoder
        self.ups = self.dec.total_upsample
        self.eos = self.m.model.config.talker_config.codec_eos_token_id
        self.q = None
        self.cancel = threading.Event()
        talker = self.m.model.talker
        orig = talker.forward

        @functools.wraps(orig)   # HF generate checks kwargs against forward's signature
        def tap(*a, **k):
            if self.cancel.is_set():
                raise Cancelled()
            out = orig(*a, **k)
            codes = out.hidden_states[1]
            if codes is not None and self.q is not None:
                self.q.put(codes[0].detach())
            return out
        talker.forward = tap
        # Upstream hardcodes min_new_tokens=2 and drops extra kwargs, and
        # the fine-tune now and then samples end-of-speech mid-sentence
        # (speak eval: "The RX 9070 XT has 16 GB of VRAM; ..." -> 1.6 s).
        # Forbid EOS until a floor set per sentence in _generate.
        self.min_frames = 2
        orig_gen = talker.generate

        def gen(*a, **k):
            k["min_new_tokens"] = max(k.get("min_new_tokens", 2), self.min_frames)
            return orig_gen(*a, **k)
        talker.generate = gen
        # The wrapper decodes the whole utterance after generate(); the
        # stream already did, so make that a no-op.
        self.m.model.speech_tokenizer.decode = (
            lambda enc: ([np.zeros(1, np.float32)], RATE))

    def _generate(self, text):
        # A babble guard like speak.py's GenGuard: speech runs ~0.8 frames
        # per character, so 2 per character (+2.4 s) is only ever a runaway.
        kw = {"max_new_tokens": 30 + 2 * len(text)}
        # ...and a floor at about half the usual pace (0.8 frames/char), so
        # an early EOS cannot clip the sentence but a quick read still ends.
        self.min_frames = max(2, int(0.4 * len(text)))
        if TEMP:
            kw["temperature"] = float(TEMP)
        if self.custom:
            # "Auto", not "English": the SFT prompt has no language token,
            # and adding one made the fine-tune ignore the text entirely.
            self.m.generate_custom_voice(text=text, speaker=SPEAKER,
                                         language="Auto", **kw)
        else:
            self.m.generate_voice_clone(text=text, language="English",
                                        voice_clone_prompt=self.prompt, **kw)

    @torch.no_grad()
    def _chunk(self, frames, start, end):
        hist = ([self.ref.to(frames[0].device)] if self.ref is not None else [])
        if start:
            hist.append(torch.stack(frames[:start]))
        new = torch.stack(frames[start:end])
        ctx = torch.cat(hist)[-LEFT_CONTEXT:] if hist else new[:0]
        wav = self.dec(torch.cat([ctx, new]).clamp(min=0).T[None])
        return wav[0, 0, ctx.shape[0] * self.ups:].float().cpu().numpy()

    def stream(self, text):
        """Yield float32 numpy chunks @24 kHz for one generation."""
        self.q = queue.Queue()
        self.cancel.clear()
        err = []

        def run():
            try:
                self._generate(text)
            except Cancelled:
                pass
            except Exception as e:  # surfaced to the caller below
                err.append(e)
            finally:
                self.q.put(None)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        frames, emitted, k = [], 0, 0
        nxt = SCHED[0]
        try:
            while True:
                c = self.q.get()
                if c is None:
                    if len(frames) > emitted:
                        yield self._chunk(frames, emitted, len(frames))
                    break
                if int(c[0]) == self.eos:
                    continue
                frames.append(c)
                if len(frames) >= nxt:
                    yield self._chunk(frames, emitted, len(frames))
                    emitted = len(frames)
                    k += 1
                    nxt = emitted + SCHED[min(k, len(SCHED) - 1)]
        finally:
            # A client that hung up stops the generation at its next step.
            self.cancel.set()
            worker.join(timeout=30)
            self.q = None
        if err:
            raise err[0]


def segments(text, normalize=True, split=True):
    """Same pieces as speak.py's tts_segments: one generation per sentence."""
    if normalize:
        text = tts_normalize(text)
    if not text:
        return []
    return split_sentences(text) if split else [text]


def pcm16(a):
    return (np.clip(a, -1.0, 1.0) * 32767).astype("<i2").tobytes()


class Daemon:
    def __init__(self, socket_path):
        self.socket_path = socket_path
        self.voice = None
        self.running = False

    def start(self):
        if os.path.exists(self.socket_path):
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2)
                s.connect(self.socket_path)
                sock_send_json(s, {"cmd": "ping"})
                if (sock_recv_json(s) or {}).get("status") == "ok":
                    print("ERROR: a voice daemon is already on %s"
                          % self.socket_path, file=sys.stderr)
                    sys.exit(1)
            except (ConnectionError, OSError):
                pass
            os.unlink(self.socket_path)
        t0 = time.time()
        self.voice = Voice()
        for _ in self.voice.stream("Ready."):
            pass                      # first call compiles kernels
        print("Qwen3-TTS voice (%s) loaded in %.1fs, %.2f GB VRAM"
              % (self.voice.label, time.time() - t0,
                 torch.cuda.max_memory_allocated() / 1e9), file=sys.stderr)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        srv.bind(self.socket_path)
        os.chmod(self.socket_path, 0o777)
        srv.listen(4)
        srv.settimeout(1.0)
        self.running = True

        def _shutdown(signum, frame):
            self.running = False
        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)
        print("Qwen3-TTS daemon listening on %s" % self.socket_path,
              file=sys.stderr, flush=True)
        try:
            while self.running:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                conn.settimeout(60.0)   # a dead client must not wedge the loop
                self._client(conn)
        finally:
            srv.close()
            if os.path.exists(self.socket_path):
                os.unlink(self.socket_path)
            print("Daemon stopped.", file=sys.stderr)

    def _client(self, conn):
        try:
            while self.running:
                msg = sock_recv_json(conn)
                if msg is None:
                    break
                cmd = msg.get("cmd")
                if cmd == "ping":
                    sock_send_json(conn, {"type": "pong", "status": "ok",
                                          "engine": "qwen3tts"})
                elif cmd == "speak":
                    self._speak(conn, msg)
                    break
                else:
                    sock_send_json(conn, {"type": "error",
                                          "msg": "Unknown command: %s" % cmd})
        except (ConnectionError, BrokenPipeError, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _speak(self, conn, msg):
        text = msg.get("text", "")
        out_path = msg.get("output")
        t0 = time.time()
        first = None
        n = 0
        kept = []
        try:
            sock_send_json(conn, {"type": "status", "msg": "Generating..."})
            sock_send_json(conn, {"type": "text", "data": text})
            for piece in segments(text, msg.get("normalize", True),
                                  msg.get("split", True)):
                for a in self.voice.stream(piece):
                    if not len(a):
                        continue
                    sock_send_json(conn, {"type": "audio",
                                          "data": base64.b64encode(pcm16(a)).decode()})
                    if first is None:
                        first = time.time()
                    n += len(a)
                    if out_path:
                        kept.append(a)
            if out_path and kept:
                import soundfile as sf
                sf.write(out_path, np.concatenate(kept), RATE)
            sock_send_json(conn, {
                "type": "done", "audio_duration": n / RATE,
                "first_latency": (first - t0) if first else 0,
                "total_time": time.time() - t0, "output": out_path})
        except (ConnectionError, BrokenPipeError, OSError):
            raise
        except Exception as e:
            try:
                sock_send_json(conn, {"type": "error", "msg": str(e)})
            except OSError:
                pass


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
        Daemon(args.socket).start()
        return
    import soundfile as sf
    v = Voice()
    t0 = time.time()
    parts = [a for p in segments(args.text) for a in v.stream(p)]
    sf.write(args.output, np.concatenate(parts), RATE)
    print("%.2fs audio in %.2fs" % (sum(map(len, parts)) / RATE,
                                     time.time() - t0))


if __name__ == "__main__":
    main()
