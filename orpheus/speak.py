#!/usr/bin/env python3
"""Orpheus TTS streaming inference — real-time speech synthesis and playback."""

import argparse
import base64
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import wave

import numpy as np
import requests
import torch
from snac import SNAC

from pronounce import normalize as tts_normalize, split_sentences

TOKEN_BASE = 128256
START_TOKENS = {TOKEN_BASE + 4, TOKEN_BASE + 5, TOKEN_BASE + 1}
END_TOKENS = {TOKEN_BASE + 2, TOKEN_BASE + 6, TOKEN_BASE + 3, 128009}
TOKEN_RE = re.compile(r"custom_token_(\d+)")
CUSTOM_TOKEN_OFFSET = 128266
CODEBOOK_SIZE = 4096
POS_OFFSETS = [CUSTOM_TOKEN_OFFSET + p * CODEBOOK_SIZE for p in range(7)]

VOICES = ("tara", "leah", "jess", "leo", "dan", "mia", "zac", "zoe", "julia", "ignis")
SAMPLE_RATE = 24000
SOCKET_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".snac.sock")


class GenGuard:
    """Stops runaway generation, the model's known failure mode: it can fall
    into a loop and babble for minutes. Two tripwires, checked per token:
    a length budget scaled to the text (~82 tokens per second of audio, with
    a generous allowance for slow delivery and emotion tags), and detection
    of the model emitting the exact same audio frames over and over."""

    WINDOWS = (7, 14, 28, 56)  # frames: 1, 2, 4, 8

    def __init__(self, text: str):
        est_seconds = 6 + len(text) / 8.0
        self.max_tokens = int(min(est_seconds, 90) * 82)
        self.repeats = 0

    def check(self, all_tokens: list[int]) -> str | None:
        n = len(all_tokens)
        if n >= self.max_tokens:
            return f"length cap ({self.max_tokens} tokens)"
        if n % 7 == 0 and n >= 112:
            for w in self.WINDOWS:
                if all_tokens[-w:] == all_tokens[-2 * w:-w]:
                    self.repeats += 1
                    if self.repeats >= 4:
                        return "repetition loop"
                    break
            else:
                self.repeats = 0
        return None


def tts_segments(text: str, normalize: bool = True,
                 split: bool = True) -> list[str]:
    """The pieces one speak request is generated as. Normalised for the ear
    (orpheus/pronounce.py) and cut into sentence-sized generations: one
    Orpheus generation per piece, streamed back to back, so a babble loop or
    a GenGuard cut costs one sentence rather than the rest of the reply.
    `normalize`/`split` false is the pre-2026-11-26 behaviour, kept reachable
    so scripts/ignis-speak-eval.py --raw can A/B it on the live daemon."""
    if normalize:
        text = tts_normalize(text, "orpheus")
    if not text:
        return []
    return split_sentences(text) if split else [text]


class GenStop:
    """Why the last orpheus_tokens() call stopped early, if it did."""
    reason: str | None = None


def orpheus_tokens(ollama_url: str, model: str, text: str, voice: str,
                   stop: GenStop):
    """Yield the audio token ids of ONE Orpheus generation for `text`.

    The one copy of the request + token-filter loop both speak paths used to
    carry inline. GenGuard is per generation, as before: its budget scales
    with this piece's text. Sets stop.reason when the guard cuts."""
    prompt = text if voice == "ignis" else f"{voice}: {text}"
    payload = {
        "model": model,
        # Raw, with the Orpheus framing spelled out (Modelfile.ignis's
        # TEMPLATE): ollama >= 0.40 swaps a custom TEMPLATE for the GGUF's
        # Llama-3 chat template on /api/chat, and Orpheus then speaks the
        # system prompt ("Cutting Knowledge Date...").
        "prompt": f"<custom_token_3>{prompt}<|eot_id|>",
        "raw": True,
        "stream": True,
        # Per-request keep-alive: the live ollama server was found
        # running the 5m default (not ollama.sh's 24h), silently
        # cold-reloading Orpheus after every idle lull.
        "keep_alive": "24h",
    }
    guard = GenGuard(text)
    seen: list[int] = []
    past_start = False
    stop.reason = None
    with requests.post(f"{ollama_url}/api/generate", json=payload, stream=True,
                       timeout=300) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines(decode_unicode=True):
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue
            if chunk.get("done"):
                return
            if "response" in chunk:
                content = chunk["response"]
            else:
                continue
            for match in TOKEN_RE.finditer(content):
                token_id = int(match.group(1)) + TOKEN_BASE
                if token_id in START_TOKENS:
                    past_start = True
                    continue
                if not past_start:
                    continue
                if token_id in END_TOKENS:
                    return
                seen.append(token_id)
                stop.reason = guard.check(seen)
                if stop.reason:
                    return
                yield token_id


def check_gpu():
    if not torch.cuda.is_available():
        print("ERROR: No GPU detected. This script requires a GPU (ROCm/CUDA).", file=sys.stderr)
        sys.exit(1)
    print(f"GPU: {torch.cuda.get_device_name(0)}")


def load_snac_model() -> SNAC:
    print("Loading SNAC model...", end=" ")
    sys.stdout.flush()
    t0 = time.time()
    model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")
    elapsed = time.time() - t0
    print(f"\u2713 ({elapsed:.1f}s)")
    return model


def tokens_to_codebooks(tokens: list[int]) -> list[torch.Tensor]:
    if len(tokens) % 7 != 0:
        tokens = tokens[: len(tokens) - (len(tokens) % 7)]
    if not tokens:
        return []

    num_frames = len(tokens) // 7
    cb0, cb1, cb2 = [], [], []

    for i in range(num_frames):
        base = i * 7
        cb0.append(tokens[base + 0] - POS_OFFSETS[0])
        cb1.append(tokens[base + 1] - POS_OFFSETS[1])
        cb2.append(tokens[base + 2] - POS_OFFSETS[2])
        cb2.append(tokens[base + 3] - POS_OFFSETS[3])
        cb1.append(tokens[base + 4] - POS_OFFSETS[4])
        cb2.append(tokens[base + 5] - POS_OFFSETS[5])
        cb2.append(tokens[base + 6] - POS_OFFSETS[6])

    return [
        torch.tensor([cb0], dtype=torch.long, device="cuda"),
        torch.tensor([cb1], dtype=torch.long, device="cuda"),
        torch.tensor([cb2], dtype=torch.long, device="cuda"),
    ]


def decode_chunk(snac_model: SNAC, tokens: list[int]) -> np.ndarray:
    if len(tokens) < 7:
        return np.array([], dtype=np.float32)
    codes = tokens_to_codebooks(tokens)
    if not codes:
        return np.array([], dtype=np.float32)
    with torch.no_grad():
        audio = snac_model.decode(codes)
    return audio.squeeze().cpu().numpy().astype(np.float32)


class ChunkDecoder:
    """Streaming SNAC decode with a small first chunk, context frames and
    a crossfade — the perceived-latency lever.

    The old inline loops decoded every FRAMES_PER_CHUNK (10) frames
    independently: first audio waited for 70 tokens (~0.5-0.7s wall),
    and each chunk's edges were decoded blind (SNAC is convolutional),
    concatenated raw. Here:

    - The FIRST chunk emits after ORPHEUS_FIRST_FRAMES (3) frames — 21
      tokens instead of 70 — cutting time-to-first-audio roughly in
      proportion; later chunks use the caller's frames_per_chunk.
    - Every later chunk is decoded with ORPHEUS_CTX_FRAMES (4) of
      already-played frames prepended, and those samples discarded, so
      its left edge is decoded warm instead of blind.
    - The last ORPHEUS_FADE_MS (5ms) of each emission is held back and
      crossfaded against the context-decode's version of the same
      region — the seam the raw concatenation used to leave audible.
      The hold-back adds 5ms of latency, nothing more.

    ORPHEUS_FIRST_FRAMES=<frames_per_chunk> and ORPHEUS_CTX_FRAMES=0
    restore the old behavior. ORPHEUS_STREAM_DUMP=<path> appends every
    emitted chunk (f32 raw) for seam inspection.
    """

    def __init__(self, snac_model, frames_per_chunk: int):
        self.snac = snac_model
        self.steady = max(1, frames_per_chunk)
        self.first = min(
            int(os.environ.get("ORPHEUS_FIRST_FRAMES", "3")) or self.steady,
            self.steady)
        self.ctx = int(os.environ.get("ORPHEUS_CTX_FRAMES", "4"))
        self.fade_s = int(os.environ.get("ORPHEUS_FADE_MS", "5")) \
            * SAMPLE_RATE // 1000
        self.pending: list[int] = []
        self.history: list[int] = []      # last ctx frames already emitted
        self.chunks = 0
        self.tail = np.array([], dtype=np.float32)  # held-back fade region
        self.dump = os.environ.get("ORPHEUS_STREAM_DUMP")

    def _emit(self, audio: np.ndarray) -> np.ndarray:
        if self.dump and len(audio):
            try:
                with open(self.dump, "ab") as f:
                    f.write(audio.astype(np.float32).tobytes())
            except OSError:
                pass
        return audio

    def _decode_pending(self) -> np.ndarray:
        """Decode pending (with context), crossfade against the held
        tail, hold back the new tail; return what is ready to play."""
        ctx = self.history[-self.ctx * 7:] if self.ctx else []
        audio = decode_chunk(self.snac, ctx + self.pending)
        if len(audio) == 0:
            return audio
        n_frames = (len(ctx) + len(self.pending)) // 7
        spf = len(audio) // n_frames if n_frames else len(audio)
        ctx_samples = (len(ctx) // 7) * spf
        # The held tail overlaps the end of the context region: fade the
        # old rendering into the new one there. With no context there is
        # no overlap — plain concatenation (the old behavior).
        overlap = min(len(self.tail), ctx_samples)
        new = audio[ctx_samples - overlap:]
        if overlap:
            ramp = np.linspace(0.0, 1.0, overlap, dtype=np.float32)
            head = (self.tail[len(self.tail) - overlap:] * (1.0 - ramp)
                    + new[:overlap] * ramp)
            new = np.concatenate(
                [self.tail[:len(self.tail) - overlap], head, new[overlap:]])
        elif len(self.tail):
            new = np.concatenate([self.tail, new])
        keep = self.fade_s if self.fade_s < len(new) else 0
        self.tail = new[len(new) - keep:] if keep else \
            np.array([], dtype=np.float32)
        out = new[:len(new) - keep] if keep else new
        self.history = (self.history + self.pending)[-max(self.ctx, 1) * 7:]
        self.pending = []
        self.chunks += 1
        return self._emit(out)

    def add(self, token_id: int) -> np.ndarray:
        """Feed one token; returns audio ready to play ([] most calls)."""
        self.pending.append(token_id)
        goal = self.first if self.chunks == 0 else self.steady
        if len(self.pending) >= goal * 7:
            return self._decode_pending()
        return np.array([], dtype=np.float32)

    def flush(self) -> np.ndarray:
        """End of generation: decode any full leftover frames and
        release the held-back tail."""
        out = []
        if len(self.pending) >= 7:
            out.append(self._decode_pending())
        if len(self.tail):
            out.append(self._emit(self.tail))
            self.tail = np.array([], dtype=np.float32)
        return np.concatenate(out) if out else \
            np.array([], dtype=np.float32)


def audio_to_pcm16(audio: np.ndarray) -> bytes:
    return (audio * 32767).clip(-32768, 32767).astype("<i2").tobytes()


class PaplayStream:
    # A healthy sink drains the pipe in real time. When the default sink
    # never runs (no speakers / unplugged HDMI), paplay accepts one pipe
    # buffer and then stops reading — a blocking write would hang this
    # process FOREVER and, through the speech lock, wedge every speech
    # request behind it (a validate-suite murmur once sat 16 minutes on
    # a 15-second sentence, 2026-07-18). So: never block more than
    # STALL_S without progress; a stalled sink kills playback and the
    # rest of the utterance is dropped.
    STALL_S = 10.0

    def __init__(self):
        if not shutil.which("paplay"):
            print("ERROR: paplay not found. Install pulseaudio-utils.", file=sys.stderr)
            sys.exit(1)
        self.dead = False
        self.proc = subprocess.Popen(
            ["paplay", "--raw", f"--rate={SAMPLE_RATE}", "--channels=1", "--format=s16le"],
            stdin=subprocess.PIPE,
        )

    def _abort(self):
        print("playback stalled (sink not draining) — dropping audio",
              file=sys.stderr)
        self.dead = True
        try:
            self.proc.kill()
        except OSError:
            pass

    def write(self, audio: np.ndarray):
        if self.dead:
            return
        fd = self.proc.stdin.fileno()
        view = memoryview(audio_to_pcm16(audio))
        while view:
            if not select.select([], [fd], [], self.STALL_S)[1]:
                self._abort()
                return
            try:
                n = os.write(fd, view[:65536])
            except (BrokenPipeError, OSError):
                self.dead = True
                return
            view = view[n:]

    def close(self):
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except BrokenPipeError:
                pass
        try:
            # Generous: pipe + pulse buffers hold a few seconds at most.
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self._abort()
            self.proc.wait()


def _play_chunk(stream, audio: np.ndarray, t_first_audio, total_audio_samples):
    if len(audio) == 0:
        return t_first_audio, total_audio_samples
    if t_first_audio is None:
        t_first_audio = time.time()
        print("Playing...", end=" ", flush=True)
    if stream is not None:
        stream.write(audio)
    total_audio_samples += len(audio)
    return t_first_audio, total_audio_samples


def stream_speak(
    snac_model: SNAC,
    text: str,
    voice: str,
    ollama_url: str,
    model: str,
    stream,
    frames_per_chunk: int,
    output_path: str | None = None,
) -> list[int]:
    all_tokens: list[int] = []
    t_gen_start = time.time()
    t_first_audio = None
    total_audio_samples = 0

    print("Generating...", end=" ", flush=True)
    print(f"\n  \"{text}\"", flush=True)

    try:
        for piece in tts_segments(text):
            decoder = ChunkDecoder(snac_model, frames_per_chunk)
            stop = GenStop()
            for token_id in orpheus_tokens(ollama_url, model, piece, voice,
                                           stop):
                all_tokens.append(token_id)
                audio = decoder.add(token_id)
                if len(audio):
                    t_first_audio, total_audio_samples = _play_chunk(
                        stream, audio, t_first_audio, total_audio_samples
                    )
            if stop.reason:
                print(f"\n  [guard] cut generation: {stop.reason}", flush=True)
            audio = decoder.flush()
            if len(audio):
                t_first_audio, total_audio_samples = _play_chunk(
                    stream, audio, t_first_audio, total_audio_samples
                )

    except requests.ConnectionError:
        print(f"\nERROR: Cannot connect to Ollama at {ollama_url}", file=sys.stderr)
        print("Is Ollama running? Try: ./scripts/ollama.sh start-ollama", file=sys.stderr)
        return all_tokens

    audio_duration = total_audio_samples / SAMPLE_RATE if total_audio_samples > 0 else 0
    total_time = time.time() - t_gen_start
    first_latency = (t_first_audio - t_gen_start) if t_first_audio else 0

    if total_audio_samples > 0:
        print(
            f"\u2713 ({audio_duration:.1f}s audio, "
            f"{first_latency:.1f}s first-chunk latency, "
            f"{total_time:.1f}s total)"
        )
    else:
        print("no audio generated")

    if output_path and all_tokens:
        save_wav(all_tokens, snac_model, output_path)

    return all_tokens


def _decode_windowed(tokens: list[int], snac_model: SNAC,
                     win: int = 100, ctx: int = 8) -> np.ndarray:
    """Decode in windows with context overlap — the whole-utterance
    fallback for a full GPU (a single decode of a long utterance needs
    a ~250MB allocation, which OOMed on the 0.7GiB-headroom card,
    2026-07-21). Slightly worse than one full decode at window edges,
    infinitely better than no file."""
    out = []
    n = len(tokens) // 7
    spf = None
    for start in range(0, n, win):
        lo = max(0, start - ctx)
        chunk = tokens[lo * 7:min(n, start + win) * 7]
        audio = decode_chunk(snac_model, chunk)
        frames = len(chunk) // 7
        if spf is None and frames and len(audio):
            spf = len(audio) // frames
        out.append(audio[(start - lo) * (spf or 0):])
    return np.concatenate(out) if out else np.array([], dtype=np.float32)


def save_wav(tokens: list[int], snac_model: SNAC, path: str):
    codes = tokens_to_codebooks(tokens)
    if not codes:
        return
    try:
        with torch.no_grad():
            audio = snac_model.decode(codes)
        audio_np = audio.squeeze().cpu().numpy()
    except RuntimeError as e:  # torch OOM subclasses RuntimeError
        print(f"full decode failed ({str(e)[:80]}) — windowed fallback",
              file=sys.stderr)
        audio_np = _decode_windowed(tokens, snac_model)
        if len(audio_np) == 0:
            return
    audio_int16 = (audio_np * 32767).clip(-32768, 32767).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio_int16.tobytes())
    duration = len(audio_int16) / SAMPLE_RATE
    print(f"Saved: {path} ({duration:.2f}s, {SAMPLE_RATE}Hz, 16-bit mono)")


# ── Socket protocol helpers ──────────────────────────────────────────


def _sock_send(sock, data: bytes):
    sock.sendall(struct.pack("<I", len(data)) + data)


def _sock_recv(sock) -> bytes | None:
    raw_len = _sock_recv_exact(sock, 4)
    if raw_len is None:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len == 0:
        return b""
    return _sock_recv_exact(sock, msg_len)


def _sock_recv_exact(sock, n: int) -> bytes | None:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _sock_send_json(sock, obj: dict):
    _sock_send(sock, json.dumps(obj).encode())


def _sock_recv_json(sock) -> dict | None:
    data = _sock_recv(sock)
    if data is None:
        return None
    return json.loads(data)


# ── SNAC Daemon (server) ────────────────────────────────────────────


class SnacDaemon:
    def __init__(self, socket_path, ollama_url, model, frames_per_chunk):
        self.socket_path = socket_path
        self.ollama_url = ollama_url
        self.model = model
        self.frames_per_chunk = frames_per_chunk
        self.snac_model = None
        self.running = False
        self.server_sock = None

    def start(self):
        if os.path.exists(self.socket_path):
            try:
                test = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                test.connect(self.socket_path)
                _sock_send_json(test, {"cmd": "ping"})
                resp = _sock_recv_json(test)
                test.close()
                if resp and resp.get("status") == "ok":
                    print(f"ERROR: Daemon already running on {self.socket_path}", file=sys.stderr)
                    sys.exit(1)
            except (ConnectionError, OSError):
                pass
            os.unlink(self.socket_path)

        check_gpu()
        self.snac_model = load_snac_model()

        self.server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        self.server_sock.bind(self.socket_path)
        os.chmod(self.socket_path, 0o777)
        self.server_sock.listen(4)
        self.server_sock.settimeout(1.0)
        self.running = True

        orig_sigterm = signal.getsignal(signal.SIGTERM)
        orig_sigint = signal.getsignal(signal.SIGINT)

        def _shutdown(signum, frame):
            print(f"\nShutting down (signal {signum})...", file=sys.stderr)
            self.running = False

        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)

        print(f"Orpheus SNAC daemon listening on {self.socket_path}", file=sys.stderr)
        print("Press Ctrl+C to stop.", file=sys.stderr)

        try:
            while self.running:
                try:
                    conn, _ = self.server_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                # A dead client must never wedge the single-threaded
                # accept loop: tonight (2026-07-18) a killed speak left
                # the daemon blocked in a socket send for 3.5h, backlog
                # full, every TTS request queueing forever. Any send or
                # recv stalled >60s raises timeout (an OSError, already
                # handled in _handle_client) and drops the connection.
                conn.settimeout(60.0)
                self._handle_client(conn)
        except Exception as e:
            if self.running:
                print(f"Server error: {e}", file=sys.stderr)
        finally:
            self._cleanup()
            signal.signal(signal.SIGTERM, orig_sigterm)
            signal.signal(signal.SIGINT, orig_sigint)

    def _cleanup(self):
        try:
            if self.server_sock:
                self.server_sock.close()
        except OSError:
            pass
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
        print("Daemon stopped.", file=sys.stderr)

    def _handle_client(self, conn):
        try:
            while self.running:
                msg = _sock_recv_json(conn)
                if msg is None:
                    break
                cmd = msg.get("cmd")
                if cmd == "ping":
                    _sock_send_json(conn, {"type": "pong", "status": "ok"})
                elif cmd == "decode":
                    self._handle_decode(conn, msg)
                elif cmd == "speak":
                    self._handle_speak(conn, msg)
                    break
                else:
                    _sock_send_json(conn, {"type": "error", "msg": f"Unknown command: {cmd}"})
        except (ConnectionError, BrokenPipeError, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle_decode(self, conn, msg):
        tokens = msg.get("tokens", [])
        audio = decode_chunk(self.snac_model, tokens)
        pcm = audio_to_pcm16(audio)
        _sock_send_json(conn, {
            "type": "done",
            "audio": base64.b64encode(pcm).decode(),
            "sample_rate": SAMPLE_RATE,
        })

    def _handle_speak(self, conn, msg):
        text = msg.get("text", "")
        voice = msg.get("voice", "ignis")
        model = msg.get("model", self.model)
        ollama_url = msg.get("ollama_url", self.ollama_url)
        frames_per_chunk = msg.get("frames_per_chunk", self.frames_per_chunk)
        output_path = msg.get("output")

        all_tokens: list[int] = []
        segments = tts_segments(text, normalize=msg.get("normalize", True),
                                split=msg.get("split", True))

        t_gen_start = time.time()
        t_first_audio = None
        total_audio_samples = 0

        def send_audio(audio):
            nonlocal t_first_audio, total_audio_samples
            if len(audio) == 0:
                return
            _sock_send_json(conn, {
                "type": "audio",
                "data": base64.b64encode(audio_to_pcm16(audio)).decode(),
            })
            if t_first_audio is None:
                t_first_audio = time.time()
            total_audio_samples += len(audio)

        try:
            _sock_send_json(conn, {"type": "status", "msg": "Generating..."})
            _sock_send_json(conn, {"type": "text", "data": text})

            # One generation per segment, back to back on this one reply:
            # the protocol is unchanged (audio..., done), and a client that
            # hangs up mid-reply still aborts it — the next send raises.
            for piece in segments:
                decoder = ChunkDecoder(self.snac_model, frames_per_chunk)
                stop = GenStop()
                for token_id in orpheus_tokens(ollama_url, model, piece,
                                               voice, stop):
                    all_tokens.append(token_id)
                    send_audio(decoder.add(token_id))
                if stop.reason:
                    _sock_send_json(conn, {"type": "status",
                                           "msg": f"guard cut: {stop.reason}"})
                send_audio(decoder.flush())

            if output_path and all_tokens:
                save_wav(all_tokens, self.snac_model, output_path)

            audio_duration = total_audio_samples / SAMPLE_RATE if total_audio_samples > 0 else 0
            total_time = time.time() - t_gen_start
            first_latency = (t_first_audio - t_gen_start) if t_first_audio else 0

            _sock_send_json(conn, {
                "type": "done",
                "audio_duration": audio_duration,
                "first_latency": first_latency,
                "total_time": total_time,
                "output": output_path,
            })

        except requests.ConnectionError:
            _sock_send_json(conn, {
                "type": "error",
                "msg": f"Cannot connect to Ollama at {ollama_url}",
            })
        except Exception as e:
            try:
                _sock_send_json(conn, {"type": "error", "msg": str(e)})
            except (ConnectionError, BrokenPipeError, OSError):
                pass


# ── Client (daemon-aware) ───────────────────────────────────────────


def _daemon_alive(socket_path):
    if not os.path.exists(socket_path):
        return False
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(socket_path)
        sock.settimeout(2)
        _sock_send_json(sock, {"cmd": "ping"})
        resp = _sock_recv_json(sock)
        sock.close()
        return resp is not None and resp.get("status") == "ok"
    except (ConnectionError, OSError):
        return False


def _autostart_daemon(socket_path, ollama_url, model, frames_per_chunk, timeout=60):
    if _daemon_alive(socket_path):
        return True

    cmd = [
        sys.executable, os.path.abspath(__file__), "serve",
        "--socket", socket_path,
        "--ollama-url", ollama_url,
        "--model", model,
        "--frames-per-chunk", str(frames_per_chunk),
    ]
    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    print("Starting SNAC daemon...", end=" ", flush=True)
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(0.5)
        if _daemon_alive(socket_path):
            print("ready.")
            return True

    print("timed out.", file=sys.stderr)
    return False


def _try_daemon_speak(socket_path, text, voice, ollama_url, model, frames_per_chunk, output_path, no_play):
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(socket_path)
        sock.settimeout(300)
    except (ConnectionError, OSError):
        return False

    stream = None
    try:
        _sock_send_json(sock, {
            "cmd": "speak",
            "text": text,
            "voice": voice,
            "ollama_url": ollama_url,
            "model": model,
            "frames_per_chunk": frames_per_chunk,
            "output": output_path,
        })

        if not no_play:
            stream = PaplayStream()

        while True:
            msg = _sock_recv_json(sock)
            if msg is None:
                break

            msg_type = msg.get("type")
            if msg_type == "status":
                print(msg.get("msg", ""), end=" ", flush=True)
            elif msg_type == "text":
                print(f"  \"{msg.get('data', '')}\"", flush=True)
            elif msg_type == "audio":
                if stream is not None:
                    pcm = base64.b64decode(msg["data"])
                    audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32767.0
                    stream.write(audio)
                if not no_play and stream is not None:
                    pass
            elif msg_type == "done":
                dur = msg.get("audio_duration", 0)
                flat = msg.get("first_latency", 0)
                tot = msg.get("total_time", 0)
                out = msg.get("output")
                if dur > 0:
                    print(f"\u2713 ({dur:.1f}s audio, {flat:.1f}s first-chunk latency, {tot:.1f}s total)")
                else:
                    print("no audio generated")
                return True
            elif msg_type == "error":
                print(f"\nERROR: {msg.get('msg', 'Unknown error')}", file=sys.stderr)
                return True
    except Exception as e:
        print(f"\nDaemon error: {e}", file=sys.stderr)
        return False
    finally:
        if stream is not None:
            stream.close()
        sock.close()

    return False


# ── Entry points ────────────────────────────────────────────────────


def _serve_main(argv):
    parser = argparse.ArgumentParser(
        prog="speak.py serve",
        description="Start the Orpheus SNAC daemon (persistent SNAC model in GPU memory)",
    )
    parser.add_argument("--socket", default=SOCKET_DEFAULT, help=f"Unix socket path (default: {SOCKET_DEFAULT})")
    parser.add_argument("--ollama-url", default="http://localhost:8000", help="Ollama API URL")
    parser.add_argument("--model", default="ignis-orpheus", help="Ollama model name")
    parser.add_argument("--frames-per-chunk", type=int, default=10, help="SNAC frames per decode chunk (default: 10)")
    args = parser.parse_args(argv)

    daemon = SnacDaemon(args.socket, args.ollama_url, args.model, args.frames_per_chunk)
    daemon.start()


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        _serve_main(sys.argv[2:])
        return

    parser = argparse.ArgumentParser(
        description="Orpheus TTS — Streaming real-time speech synthesis",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            '  speak.py --text "Hello world!"\n'
            '  speak.py --text "Hello!" --voice leah --output out.wav\n'
            "  echo 'Hello from a pipe' | speak.py\n"
            "  speak.py -i --voice ignis\n"
            "  speak.py serve                     # start SNAC daemon\n"
            "  speak.py --local --text 'Hello!'   # skip daemon, load SNAC locally\n"
        ),
    )
    parser.add_argument("--text", help="Text to synthesize (one-shot mode)")
    parser.add_argument("-i", "--interactive", action="store_true", help="Interactive REPL mode")
    parser.add_argument("--voice", default="ignis", choices=VOICES, help="Voice name (default: ignis)")
    parser.add_argument("--output", help="Optional WAV output path")
    parser.add_argument(
        "--ollama-url", default="http://localhost:8000", help="Ollama API URL (default: http://localhost:8000)"
    )
    parser.add_argument(
        "--model",
        default="ignis-orpheus",
        help="Ollama model name (default: ignis-orpheus)",
    )
    parser.add_argument("--list-voices", action="store_true", help="List available voices and exit")
    parser.add_argument(
        "--frames-per-chunk",
        type=int,
        default=10,
        help="SNAC frames per decode chunk (default: 10, ~184ms)",
    )
    parser.add_argument("--no-play", action="store_true", help="Don't play audio (useful with --output)")
    parser.add_argument("--socket", default=SOCKET_DEFAULT, help=f"Daemon socket path (default: {SOCKET_DEFAULT})")
    parser.add_argument("--local", action="store_true", help="Skip daemon, always load SNAC locally")
    args = parser.parse_args()

    if args.list_voices:
        print("Available voices:", ", ".join(VOICES))
        sys.exit(0)

    if not args.text and not args.interactive:
        if sys.stdin.isatty():
            parser.error("specify --text, --interactive, or pipe text via stdin")

    if args.interactive:
        check_gpu()
        snac_model = load_snac_model()
        stream = None
        if not args.no_play:
            stream = PaplayStream()
        try:
            print(f"Orpheus TTS Streaming \u2014 Interactive Mode")
            print(f"Voice: {args.voice} | Type text and press Enter. Ctrl+C or 'quit' to exit.\n")
            while True:
                try:
                    text = input("> ").strip()
                except EOFError:
                    break
                if not text:
                    continue
                if text.lower() in ("quit", "exit", "q"):
                    break
                stream_speak(
                    snac_model,
                    text,
                    args.voice,
                    args.ollama_url,
                    args.model,
                    stream,
                    args.frames_per_chunk,
                    args.output,
                )
                print()
            print("Goodbye!")
        except KeyboardInterrupt:
            print("\nInterrupted.")
        finally:
            if stream is not None:
                stream.close()
        return

    text = args.text or sys.stdin.read().strip()
    if not text:
        return

    if not args.local:
        _autostart_daemon(
            args.socket, args.ollama_url, args.model, args.frames_per_chunk,
        )
        if _try_daemon_speak(
            args.socket,
            text,
            args.voice,
            args.ollama_url,
            args.model,
            args.frames_per_chunk,
            args.output,
            args.no_play,
        ):
            return

    print("(loading SNAC locally)", file=sys.stderr)
    check_gpu()
    snac_model = load_snac_model()

    stream = None
    if not args.no_play:
        stream = PaplayStream()

    try:
        stream_speak(
            snac_model,
            text,
            args.voice,
            args.ollama_url,
            args.model,
            stream,
            args.frames_per_chunk,
            args.output,
        )
    except KeyboardInterrupt:
        print("\nInterrupted.")
    finally:
        if stream is not None:
            stream.close()


if __name__ == "__main__":
    main()
