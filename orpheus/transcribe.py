#!/usr/bin/env python3
"""Local speech-to-text via faster-whisper — one-shot CLI and daemon mode.

Runs on CPU (int8) so the GPU stays free for Orpheus TTS. Mirrors the SNAC
daemon pattern in speak.py: `transcribe.py serve` listens on a Unix socket,
one-shot mode auto-starts the daemon and sends the request to it.

Protocol (length-prefixed JSON, see ipc.py):
  {"cmd": "ping"}                          -> {"type": "pong", "status": "ok"}
  {"cmd": "transcribe", "path": "/x.wav"}  -> {"type": "done", "text": "...",
                                               "duration": 3.2, "elapsed": 0.4}
"""

import argparse
import os
import signal
import socket
import subprocess
import sys
import time

from ipc import ping, sock_recv_json, sock_send_json

SOCKET_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".stt.sock")
MODEL_DEFAULT = os.environ.get("STT_MODEL", "small")


class SttDaemon:
    def __init__(self, socket_path: str, model_name: str):
        self.socket_path = socket_path
        self.model_name = model_name
        self.model = None
        self.running = False
        self.server_sock = None

    def start(self):
        if ping(self.socket_path):
            print(f"ERROR: Daemon already running on {self.socket_path}", file=sys.stderr)
            sys.exit(1)
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)

        from faster_whisper import WhisperModel

        print(f"Loading faster-whisper model '{self.model_name}' (CPU int8)...", end=" ", flush=True)
        t0 = time.time()
        self.model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        print(f"✓ ({time.time() - t0:.1f}s)")

        self.server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server_sock.bind(self.socket_path)
        os.chmod(self.socket_path, 0o777)
        self.server_sock.listen(4)
        self.server_sock.settimeout(1.0)
        self.running = True

        def _shutdown(signum, frame):
            print(f"\nShutting down (signal {signum})...", file=sys.stderr)
            self.running = False

        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)

        print(f"STT daemon listening on {self.socket_path}", file=sys.stderr)
        try:
            while self.running:
                try:
                    conn, _ = self.server_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                self._handle_client(conn)
        finally:
            self._cleanup()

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
                msg = sock_recv_json(conn)
                if msg is None:
                    break
                cmd = msg.get("cmd")
                if cmd == "ping":
                    sock_send_json(conn, {"type": "pong", "status": "ok"})
                elif cmd == "transcribe":
                    self._handle_transcribe(conn, msg)
                else:
                    sock_send_json(conn, {"type": "error", "msg": f"Unknown command: {cmd}"})
        except (ConnectionError, BrokenPipeError, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle_transcribe(self, conn, msg):
        path = msg.get("path", "")
        language = msg.get("language", "en")
        if not os.path.isfile(path):
            sock_send_json(conn, {"type": "error", "msg": f"No such file: {path}"})
            return
        try:
            t0 = time.time()
            segments, info = self.model.transcribe(
                path,
                language=language,
                beam_size=5,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 300},
            )
            text = " ".join(seg.text.strip() for seg in segments).strip()
            elapsed = time.time() - t0
            sock_send_json(conn, {
                "type": "done",
                "text": text,
                "duration": round(info.duration, 2),
                "elapsed": round(elapsed, 2),
            })
        except Exception as e:
            sock_send_json(conn, {"type": "error", "msg": str(e)})


def autostart_daemon(socket_path: str, model_name: str, timeout: float = 120) -> bool:
    if ping(socket_path):
        return True
    cmd = [
        sys.executable, os.path.abspath(__file__), "serve",
        "--socket", socket_path,
        "--model", model_name,
    ]
    log_path = os.path.join(os.path.dirname(socket_path), ".stt-daemon.log")
    with open(log_path, "ab") as log:
        subprocess.Popen(cmd, stdout=log, stderr=log, start_new_session=True)
    print("Starting STT daemon...", end=" ", flush=True, file=sys.stderr)
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(0.5)
        if ping(socket_path):
            print("ready.", file=sys.stderr)
            return True
    print("timed out.", file=sys.stderr)
    return False


def transcribe_via_daemon(socket_path: str, path: str, language: str = "en") -> dict:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(300)
    sock.connect(socket_path)
    try:
        sock_send_json(sock, {"cmd": "transcribe", "path": os.path.abspath(path), "language": language})
        resp = sock_recv_json(sock)
        return resp or {"type": "error", "msg": "connection closed"}
    finally:
        sock.close()


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        parser = argparse.ArgumentParser(prog="transcribe.py serve")
        parser.add_argument("--socket", default=SOCKET_DEFAULT)
        parser.add_argument("--model", default=MODEL_DEFAULT)
        args = parser.parse_args(sys.argv[2:])
        SttDaemon(args.socket, args.model).start()
        return

    parser = argparse.ArgumentParser(description="Transcribe a WAV file (auto-starts STT daemon)")
    parser.add_argument("path", help="Audio file to transcribe")
    parser.add_argument("--socket", default=SOCKET_DEFAULT)
    parser.add_argument("--model", default=MODEL_DEFAULT)
    parser.add_argument("--language", default="en")
    parser.add_argument("--json", action="store_true", help="Print full JSON response")
    args = parser.parse_args()

    if not autostart_daemon(args.socket, args.model):
        sys.exit(1)
    resp = transcribe_via_daemon(args.socket, args.path, args.language)
    if resp.get("type") == "error":
        print(f"ERROR: {resp.get('msg')}", file=sys.stderr)
        sys.exit(1)
    if args.json:
        import json
        print(json.dumps(resp))
    else:
        print(resp.get("text", ""))


if __name__ == "__main__":
    main()
