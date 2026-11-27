"""The socket server shared by the host-side voice daemons (qtts.py, pocket.py):
a drop-in for `speak.py serve` on orpheus/.snac.sock, same wire protocol
(orpheus/ipc.py framing):

  {"cmd":"ping"}  -> {"type":"pong","status":"ok","engine":<engine>}
  {"cmd":"speak","text":...} -> status, text, audio{data: b64 PCM16@24k}..., done | error

A voice is any object with `stream(text)` yielding float32 numpy chunks at
24 kHz for one sentence (closing the generator must stop the generation) and
`describe()` for the startup log line. ignis-web replaces a daemon whose
pong's engine differs from IGNIS_TTS_ENGINE.
"""

import base64
import os
import signal
import socket
import sys
import time

import numpy as np

from ipc import sock_recv_json, sock_send_json
from pronounce import normalize as tts_normalize, split_sentences

RATE = 24000


def segments(text, normalize=True, split=True, voice=None):
    """Same pieces as speak.py's tts_segments: one generation per sentence,
    normalised with `voice`'s entries of orpheus/lexicon.toml."""
    if normalize:
        text = tts_normalize(text, voice)
    if not text:
        return []
    return split_sentences(text) if split else [text]


def pcm16(a):
    return (np.clip(a, -1.0, 1.0) * 32767).astype("<i2").tobytes()


def say(voice, text, out_path, engine=None):
    """The `say` CLI: one utterance to a wav file."""
    import soundfile as sf
    t0 = time.time()
    parts = [a for p in segments(text, voice=engine) for a in voice.stream(p)]
    sf.write(out_path, np.concatenate(parts), RATE)
    print("%.2fs audio in %.2fs" % (sum(map(len, parts)) / RATE,
                                     time.time() - t0))


class Daemon:
    def __init__(self, socket_path, make_voice, engine):
        self.socket_path = socket_path
        self.make_voice = make_voice
        self.engine = engine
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
        self.voice = self.make_voice()
        for _ in self.voice.stream("Ready."):
            pass                      # the first call compiles/warms kernels
        print("%s loaded in %.1fs" % (self.voice.describe(), time.time() - t0),
              file=sys.stderr)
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
        print("%s voice daemon listening on %s" % (self.engine, self.socket_path),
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
                                          "engine": self.engine})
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
                                  msg.get("split", True), self.engine):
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
