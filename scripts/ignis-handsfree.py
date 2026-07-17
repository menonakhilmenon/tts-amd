#!/usr/bin/env python3
"""Ignis hands-free listener — wake word + VAD conversation loop.

Always-on mic pipeline (roadmap item 2): silero VAD segments the stream;
each speech segment gets a quick local Whisper pass (the STT daemon, which
biases toward "Ignis" via hotwords) and a fuzzy wake-word check. On
"Ignis[, command]" it acknowledges, records commands until silence (no
second hotkey press), routes them through ignis-ctl, waits for the spoken
reply to finish, then re-opens the mic for a follow-up window so the
conversation continues naturally. "Dismissed" (or window timeout) returns
to wake-word watch.

No wake-word model to train: VAD + STT-gate. The wake check only runs on
segments that survive VAD, and never while Ignis himself is speaking
(speech lock / paplay check — the mic hears him too; true voice barge-in
needs echo cancellation and stays on the roadmap).

Run via `ignis --handsfree` (foreground) or the ignis-handsfree systemd
user service (scripts/install-handsfree.sh). Needs the MioTTS venv python
(numpy + faster-whisper's bundled silero ONNX), works on the host.

Env overrides (mainly for the sandboxed validation):
  HANDSFREE_DEVICE   parecord --device (default: default pulse source;
                     e.g. voiceloop.monitor for loopback tests)
  HANDSFREE_LOG      log path (default .voice/handsfree.log)
  IGNIS_AGENTS_DIR   passed through to ignis-ctl (state sandbox)
  HANDSFREE_NO_ACK   1 = skip the spoken "Sir?" acknowledgements
"""

import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import wave

import numpy as np

REPO = "/var/mnt/hdd/tts-amd"
VOICE = os.path.join(REPO, ".voice")
LOCK = os.path.join(VOICE, "speak.lock")
STT_SOCK = os.path.join(REPO, "orpheus", ".stt.sock")
ACK_DIR = os.path.join(VOICE, "handsfree")
LOG = os.environ.get("HANDSFREE_LOG", os.path.join(VOICE, "handsfree.log"))

sys.path.insert(0, os.path.join(REPO, "orpheus"))
from ipc import sock_recv_json, sock_send_json  # noqa: E402

SR = 16000
CHUNK = 512                      # samples per VAD frame (32 ms)
VAD_WINDOW = 8                   # frames of context per VAD call (256 ms)
SPEECH_ON = 0.60                 # prob to open a segment
SPEECH_OFF = 0.35                # prob below which silence accumulates
WAKE_SIL_MS = 600                # silence that closes a wake segment
CMD_SIL_MS = 900                 # silence that closes a command
WAKE_MAX_S = 5.0                 # wake segments longer than this are chatter
CMD_MAX_S = 25.0
MIN_SEG_S = 0.35
PREROLL_FRAMES = 16              # 512 ms kept from before speech onset
FOLLOWUP_S = 6.0                 # mic-open window after a reply / wake ack
TTS_TAIL_S = 0.4                 # let the room decay after Ignis speaks

WAKE_RE = re.compile(r"^(?:hey |okay |ok |oi )?(ignis|ignes|ignus|ignace|egnis)\b[,.!?:]*\s*(.*)$", re.I)
DISMISS_RE = re.compile(
    r"^(dismissed|that (is|'s|s) all|thank you,? that('s| is)? all|never ?mind|"
    r"go (back )?to sleep|stand down|nothing|no,? nothing)[,.!]*$", re.I)


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- TTS state

def tts_active():
    """True while Ignis is speaking (speech lock held or paplay running)."""
    import fcntl
    try:
        with open(LOCK, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f, fcntl.LOCK_UN)
            except OSError:
                return True
    except OSError:
        pass
    return subprocess.run(["pgrep", "-x", "paplay"],
                          capture_output=True).returncode == 0


def wait_tts_done(min_wait=4.0, timeout=180.0):
    """Wait until the spoken reply has finished. Replies can start a few
    seconds AFTER handle() returns (composition queues on the speech lock),
    so keep waiting through min_wait even if nothing is playing yet."""
    t0 = time.time()
    seen = False
    while time.time() - t0 < timeout:
        if tts_active():
            seen = True
        elif seen or time.time() - t0 > min_wait:
            time.sleep(TTS_TAIL_S)
            return True
        time.sleep(0.15)
    return False


def play_ack(name):
    if os.environ.get("HANDSFREE_NO_ACK") == "1":
        return
    path = os.path.join(ACK_DIR, name)
    if os.path.isfile(path):
        subprocess.Popen(["paplay", path], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------------- STT

def _stt_request(path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(60)
    s.connect(STT_SOCK)
    try:
        sock_send_json(s, {"cmd": "transcribe", "path": path})
        return sock_recv_json(s)
    finally:
        s.close()


def transcribe(samples):
    """samples: int16 numpy array. Returns transcript text ('' on failure)."""
    fd, path = tempfile.mkstemp(suffix=".wav", dir=ACK_DIR)
    try:
        with os.fdopen(fd, "wb") as f:
            w = wave.open(f, "wb")
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes(samples.tobytes())
            w.close()
        try:
            resp = _stt_request(path)
        except OSError:
            # Daemon not up — the wrapper knows how to start it.
            subprocess.run([os.path.join(REPO, "transcribe"), path],
                           capture_output=True, timeout=180)
            resp = _stt_request(path)
        if resp and resp.get("type") == "done":
            return resp.get("text", "").strip()
    except Exception as e:
        log("STT error: %s" % e)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return ""


# ------------------------------------------------------------------ capture

class Mic:
    """Continuous 16k mono s16le stream from parecord (pulse layer — the
    native pipewire path needs numeric node targets and is already used by
    the hotkey flows; running both concurrently is fine)."""

    def __init__(self):
        self.proc = None

    def start(self):
        cmd = ["parecord", "--raw", "--rate=%d" % SR, "--channels=1",
               "--format=s16le"]
        dev = os.environ.get("HANDSFREE_DEVICE")
        if dev:
            cmd.append("--device=%s" % dev)
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)

    def read_chunk(self):
        """One CHUNK of samples, or None if the stream died."""
        need = CHUNK * 2
        buf = b""
        while len(buf) < need:
            data = self.proc.stdout.read(need - len(buf))
            if not data:
                return None
            buf += data
        return np.frombuffer(buf, dtype=np.int16)

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc = None


class Listener:
    def __init__(self):
        from faster_whisper.vad import get_vad_model
        self.vad = get_vad_model()
        self.mic = Mic()
        self.window = np.zeros(CHUNK * VAD_WINDOW, dtype=np.float32)
        self.zero_run = 0.0
        self._tts_check = 0.0

    def prob(self, chunk):
        f = chunk.astype(np.float32) / 32768.0
        self.window = np.concatenate([self.window[CHUNK:], f])
        return float(self.vad(self.window)[-1])

    def flush(self):
        """Drop buffered audio (e.g. the tail of Ignis's own speech)."""
        self.mic.stop()
        self.mic.start()
        self.window[:] = 0.0

    def capture_segment(self, sil_ms, max_s, armed_s=None, preroll=None):
        """Wait for speech and record until `sil_ms` of silence (or max_s).
        Returns int16 samples, or None if `armed_s` elapsed with no speech.
        Discards segments that start while Ignis is speaking."""
        pre = list(preroll or [])
        frames = []
        in_speech = False
        sil_frames = 0
        t0 = time.time()
        sil_needed = max(1, int(sil_ms / 1000 * SR / CHUNK))
        while True:
            chunk = self.mic.read_chunk()
            if chunk is None:
                log("mic stream ended — restarting")
                self.flush()
                time.sleep(0.5)
                continue
            self._watch_wedge(chunk)
            p = self.prob(chunk)
            if not in_speech:
                pre.append(chunk)
                if len(pre) > PREROLL_FRAMES:
                    pre.pop(0)
                if p >= SPEECH_ON:
                    if tts_active():
                        # His own voice — not a command.
                        pre.clear()
                        continue
                    in_speech = True
                    frames = list(pre)
                    t0 = time.time()
                elif armed_s is not None:
                    now = time.time()
                    # Don't let the window tick down while Ignis talks.
                    if now - self._tts_check > 0.5:
                        self._tts_check = now
                        if tts_active():
                            t0 = now
                    if now - t0 > armed_s:
                        return None
            else:
                frames.append(chunk)
                sil_frames = sil_frames + 1 if p < SPEECH_OFF else 0
                if sil_frames >= sil_needed or time.time() - t0 > max_s:
                    seg = np.concatenate(frames)
                    if len(seg) / SR < MIN_SEG_S:
                        in_speech = False
                        frames = []
                        pre = []
                        continue
                    return seg

    def _watch_wedge(self, chunk):
        if int(np.abs(chunk).max()) <= 5:
            self.zero_run += CHUNK / SR
            if self.zero_run > 60 and int(self.zero_run) % 300 < 1:
                log("mic streaming pure silence — possibly wedged (replug)")
        else:
            self.zero_run = 0.0


# ------------------------------------------------------------------ control

def strip_wake(text):
    """In-conversation commands don't need the name, but saying it anyway
    is natural — drop a leading "Ignis," so routing sees just the command."""
    m = WAKE_RE.match(text.strip())
    if m and m.group(2).strip():
        return m.group(2).strip()
    return text.strip()


def handle_command(text):
    """Route one command through ignis-ctl (it speaks the reply itself)."""
    env = os.environ.copy()
    log("command: %s" % text)
    try:
        subprocess.run(
            ["python3", os.path.join(REPO, "scripts", "ignis-ctl.py"),
             "handle", text],
            env=env, timeout=600,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except subprocess.TimeoutExpired:
        log("ignis-ctl handle timed out")


def hush():
    subprocess.run(["bash", os.path.join(REPO, "scripts", "hush.sh")],
                   capture_output=True)


def duck(state):
    """Lower other audio for the whole conversation window (refcounted —
    agentspeak nests its own duck during replies)."""
    subprocess.run(["bash", os.path.join(REPO, "scripts", "duck.sh"), state],
                   capture_output=True)


def main():
    os.makedirs(ACK_DIR, exist_ok=True)
    lst = Listener()
    lst.mic.start()
    log("hands-free listener up (device=%s)"
        % (os.environ.get("HANDSFREE_DEVICE") or "default source"))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    while True:
        # ---- IDLE: watch for the wake word
        seg = lst.capture_segment(WAKE_SIL_MS, WAKE_MAX_S)
        text = transcribe(seg)
        if not text:
            continue
        m = WAKE_RE.match(text.strip())
        if not m:
            log("heard (no wake): %s" % text[:80])
            continue
        remainder = m.group(2).strip()
        log("WAKE: %s" % text)
        hush()

        # ---- CONVERSE: command loop with follow-up windows
        command = remainder if len(remainder.split()) >= 2 else ""
        duck("on")
        try:
            _converse(lst, command)
        finally:
            duck("off")


def _converse(lst, command):
        while True:
            if not command:
                play_ack("ack-wake.wav")
                seg = lst.capture_segment(CMD_SIL_MS, CMD_MAX_S,
                                          armed_s=FOLLOWUP_S)
                if seg is None:
                    log("follow-up window expired — back to watch")
                    break
                hush()
                command = strip_wake(transcribe(seg))
                if not command:
                    break
            if DISMISS_RE.match(command.strip()):
                log("dismissed")
                play_ack("ack-dismiss.wav")
                break
            handle_command(command)
            command = ""
            wait_tts_done()
            lst.flush()
            seg = lst.capture_segment(CMD_SIL_MS, CMD_MAX_S,
                                      armed_s=FOLLOWUP_S)
            if seg is None:
                log("conversation over — back to watch")
                break
            hush()
            command = strip_wake(transcribe(seg))
            if not command:
                break


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
