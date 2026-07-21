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
    prompt = text if voice == "ignis" else f"{voice}: {text}"
    url = f"{ollama_url}/api/chat"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        # Per-request keep-alive: the live ollama server was found
        # running the 5m default (not ollama.sh's 24h), silently
        # cold-reloading Orpheus after every idle lull.
        "keep_alive": "24h",
    }

    chunk_size = frames_per_chunk * 7
    all_tokens: list[int] = []
    pending: list[int] = []
    past_start = False
    guard = GenGuard(text)

    t_gen_start = time.time()
    t_first_audio = None
    total_audio_samples = 0

    print("Generating...", end=" ", flush=True)
    print(f"\n  \"{text}\"", flush=True)

    try:
        with requests.post(url, json=payload, stream=True, timeout=300) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines(decode_unicode=True):
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue

                content = ""
                if "message" in chunk and "content" in chunk["message"]:
                    content = chunk["message"]["content"]
                elif chunk.get("done"):
                    break

                stop_early = None
                for match in TOKEN_RE.finditer(content):
                    token_id = int(match.group(1)) + TOKEN_BASE
                    if token_id in START_TOKENS:
                        past_start = True
                        continue
                    if not past_start:
                        continue
                    if token_id in END_TOKENS:
                        break
                    pending.append(token_id)
                    all_tokens.append(token_id)
                    stop_early = guard.check(all_tokens)
                    if stop_early:
                        print(f"\n  [guard] cut generation: {stop_early}", flush=True)
                        break

                    if len(pending) >= chunk_size:
                        audio = decode_chunk(snac_model, pending)
                        t_first_audio, total_audio_samples = _play_chunk(
                            stream, audio, t_first_audio, total_audio_samples
                        )
                        pending = []
                else:
                    continue
                break

        if pending and len(pending) >= 7:
            audio = decode_chunk(snac_model, pending)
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


def save_wav(tokens: list[int], snac_model: SNAC, path: str):
    codes = tokens_to_codebooks(tokens)
    if not codes:
        return
    with torch.no_grad():
        audio = snac_model.decode(codes)
    audio_np = audio.squeeze().cpu().numpy()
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

        prompt = text if voice == "ignis" else f"{voice}: {text}"
        url = f"{ollama_url}/api/chat"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
            # Per-request keep-alive: the live ollama server was found
            # running the 5m default (not ollama.sh's 24h), silently
            # cold-reloading Orpheus after every idle lull.
            "keep_alive": "24h",
        }

        chunk_size = frames_per_chunk * 7
        all_tokens: list[int] = []
        pending: list[int] = []
        past_start = False
        guard = GenGuard(text)

        t_gen_start = time.time()
        t_first_audio = None
        total_audio_samples = 0

        try:
            _sock_send_json(conn, {"type": "status", "msg": "Generating..."})
            _sock_send_json(conn, {"type": "text", "data": text})

            with requests.post(url, json=payload, stream=True, timeout=300) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines(decode_unicode=True):
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    content = ""
                    if "message" in chunk and "content" in chunk["message"]:
                        content = chunk["message"]["content"]
                    elif chunk.get("done"):
                        break

                    stop_early = None
                    for match in TOKEN_RE.finditer(content):
                        token_id = int(match.group(1)) + TOKEN_BASE
                        if token_id in START_TOKENS:
                            past_start = True
                            continue
                        if not past_start:
                            continue
                        if token_id in END_TOKENS:
                            break
                        pending.append(token_id)
                        all_tokens.append(token_id)
                        stop_early = guard.check(all_tokens)
                        if stop_early:
                            _sock_send_json(conn, {"type": "status",
                                                   "msg": f"guard cut: {stop_early}"})
                            break

                        if len(pending) >= chunk_size:
                            audio = decode_chunk(self.snac_model, pending)
                            if len(audio) > 0:
                                pcm = audio_to_pcm16(audio)
                                _sock_send_json(conn, {
                                    "type": "audio",
                                    "data": base64.b64encode(pcm).decode(),
                                })
                                if t_first_audio is None:
                                    t_first_audio = time.time()
                                total_audio_samples += len(audio)
                            pending = []
                    else:
                        continue
                    break

            if pending and len(pending) >= 7:
                audio = decode_chunk(self.snac_model, pending)
                if len(audio) > 0:
                    pcm = audio_to_pcm16(audio)
                    _sock_send_json(conn, {
                        "type": "audio",
                        "data": base64.b64encode(pcm).decode(),
                    })
                    total_audio_samples += len(audio)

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
