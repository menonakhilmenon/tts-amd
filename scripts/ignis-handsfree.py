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

No wake-word model to train: VAD + STT-gate.

Echo cancellation & voice barge-in: at startup we load PipeWire's
echo-cancel module (runtime `pactl load-module` — never restart pipewire
for this, a partial restart without wireplumber leaves the whole graph
unscheduled). The listener then captures from `ignis_aec_source` and
routes all of Ignis's own speech through `ignis_aec_sink` (PULSE_SINK is
exported, so every child — ignis-ctl, agentspeak, paplay acks — plays
into the cancellation reference). With AEC active his voice is subtracted
from the mic, so segments during his speech are real user speech:
in-conversation they hush him instantly (barge-in), and in idle watch a
wake word spoken over a job announcement works. Without AEC (module
failed to load, or IGNIS_AEC=0) behavior falls back to the old
discard-while-speaking rule.

Run via `ignis --handsfree` (foreground) or the ignis-handsfree systemd
user service (scripts/install-handsfree.sh). Needs the project venv python
(numpy + faster-whisper's bundled silero ONNX), works on the host.

Env overrides (mainly for the sandboxed validation):
  HANDSFREE_DEVICE   parecord --device (default: ignis_aec_source when
                     AEC is up, else default pulse source;
                     e.g. voiceloop.monitor for loopback tests)
  HANDSFREE_LOG      log path (default .voice/handsfree.log)
  IGNIS_AGENTS_DIR   passed through to ignis-ctl (state sandbox)
  HANDSFREE_NO_ACK   1 = skip the spoken "Sir?" acknowledgements
  IGNIS_AEC          0 = do not load/use echo cancellation
"""

import collections
import json
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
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
sys.path.insert(0, os.path.join(REPO, "scripts"))
from ipc import sock_recv_json, sock_send_json  # noqa: E402
# One shared noise heuristic for listener/controller/miner — three
# hand-synced copies drifted (only this file honored IGNIS_NOISE_CONF).
from ignis_noise import looks_like_noise, NOISE_CONF  # noqa: E402,F401

SR = 16000
CHUNK = 512                      # samples per VAD frame (32 ms)
VAD_WINDOW = 8                   # frames of context per VAD call (256 ms)
SPEECH_ON = 0.60                 # prob to open a segment
SPEECH_OFF = 0.35                # prob below which silence accumulates
WAKE_SIL_MS = 600                # silence that closes a wake segment
# 900ms cut users off mid-thought (akhil, 2026-07-18: "cuts me off
# mid-sentence") — a thinking pause is easily over a second.
CMD_SIL_MS = int(os.environ.get("IGNIS_CMD_SIL_MS", "1400"))
WAKE_MAX_S = 5.0                 # wake segments longer than this are chatter
CMD_MAX_S = 25.0
MIN_SEG_S = 0.35
PREROLL_FRAMES = 16              # 512 ms kept from before speech onset
# Hot-mic conversation: once addressed, he keeps listening turn-by-turn
# until "dismissed" or this much idle — no wake word inside a
# conversation (akhil chose this over the old fixed 6s window).
CONV_IDLE_S = float(os.environ.get("IGNIS_CONV_IDLE_S", "90"))
TTS_TAIL_S = 0.4                 # let the room decay after Ignis speaks

# Overheard media gate: the heuristic itself (and its history) lives in
# ignis_noise.py; this streak closes a conversation the media holds open.
NOISE_STREAK_MAX = int(os.environ.get("IGNIS_NOISE_STREAK", "3"))

# Coherent media lines occasionally clear every noise gate (2026-07-20:
# "Ignis, that's a good one." conf -0.791 ran as a command). They all sat
# between NOISE_CONF and clean-speech territory, and only while the room
# was full of media chatter — so when recent segments say media is
# playing, a wake in that gray band is demoted to a bare "Sir?" confirm:
# the user just repeats the command; the TV's follow-ups hit the noise
# streak and the window closes silently. Media is detected from the
# transcript stream itself (>= MEDIA_CHATTER_MIN non-wake speech events
# in the last MEDIA_WINDOW_S), because the TV plays acoustically from
# its own device — PipeWire sees nothing.
MEDIA_WAKE_CONF = float(os.environ.get("IGNIS_MEDIA_WAKE_CONF", "-0.6"))
MEDIA_WINDOW_S = float(os.environ.get("IGNIS_MEDIA_WINDOW", "120"))
MEDIA_CHATTER_MIN = int(os.environ.get("IGNIS_MEDIA_CHATTER_MIN", "3"))

WAKE_RE = re.compile(r"^(?:hey |okay |ok |oi )?(ignis|ignes|ignus|ignace|egnis)\b[,.!?:]*\s*(.*)$", re.I)
DISMISS_RE = re.compile(
    r"^(dismissed|that (is|'s|s) all|thank you,? that('s| is)? all|never ?mind|"
    r"go (back )?to sleep|stand down|nothing|no,? nothing)[,.!]*$", re.I)


def log(msg):
    line = "[%s] %s" % (time.strftime("%F %T"), msg)
    print(line, flush=True)
    try:
        # Rotate by rename, never truncate (ntfs3): one previous generation.
        if os.path.getsize(LOG) > 2_000_000:
            os.replace(LOG, LOG + ".1")
    except OSError:
        pass
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ------------------------------------------------------------- echo cancel

AEC = False                      # set by setup_aec()
AEC_SOURCE = "ignis_aec_source"
AEC_SINK = "ignis_aec_sink"


def setup_aec(attempts=3):
    """Load PipeWire's echo-cancel module (idempotent) and route our own
    speech through its sink so it becomes the cancellation reference.
    NEVER restart pipewire for this — a restart that misses wireplumber
    leaves the whole audio graph unscheduled (learned 2026-07-17).

    Retries: without AEC there is NO voice barge-in at all (replies
    block the mic), so a transient PipeWire hiccup at service start
    must not silently cost the whole feature. Failure alerts the phone
    — the fallback is easy to never notice otherwise."""
    global AEC
    if os.environ.get("IGNIS_AEC") == "0":
        log("AEC disabled by IGNIS_AEC=0")
        return
    for attempt in range(attempts):
        if attempt:
            time.sleep(5)
            log("AEC retry %d/%d" % (attempt + 1, attempts))
        _try_aec()
        if AEC:
            return
    log("AEC unavailable after %d attempts — voice barge-in OFF, "
        "replies will block the mic" % attempts)
    try:
        subprocess.run(
            ["bash", os.path.join(REPO, "scripts", "notify-phone.sh"),
             "Ignis", "Echo-cancel failed to load — I cannot be "
             "interrupted mid-reply until the audio stack is looked at."],
            capture_output=True, timeout=15)
    except Exception:
        pass


def _try_aec():
    global AEC
    try:
        out = subprocess.run(["pactl", "list", "sources", "short"],
                             capture_output=True, text=True, timeout=10).stdout
        if AEC_SOURCE not in out:
            # extended_filter + delay_agnostic: the reply plays through a
            # TV whose DSP adds 100-300ms — with default webrtc args the
            # canceller misses that delay and Ignis's own delayed voice
            # leaks back as "user speech", hushing him mid-sentence
            # (observed 2026-07-18). Gain controls off: they fight the
            # fixed-gain mic and pump the residual.
            subprocess.run(
                ["pactl", "load-module", "module-echo-cancel",
                 "aec_method=webrtc source_name=%s sink_name=%s "
                 'aec_args="analog_gain_control=0 digital_gain_control=0 '
                 'extended_filter=1 delay_agnostic=1"'
                 % (AEC_SOURCE, AEC_SINK)],
                capture_output=True, timeout=10)
            out = subprocess.run(["pactl", "list", "sources", "short"],
                                 capture_output=True, text=True, timeout=10).stdout
        if AEC_SOURCE in out:
            AEC = True
            # Children (ignis-ctl → agentspeak → paplay, and our acks)
            # inherit this: Ignis's voice plays into the reference sink.
            os.environ["PULSE_SINK"] = AEC_SINK
            if not os.environ.get("HANDSFREE_DEVICE"):
                os.environ["HANDSFREE_DEVICE"] = AEC_SOURCE
            log("AEC active: capture=%s reference=%s"
                % (os.environ["HANDSFREE_DEVICE"], AEC_SINK))
        else:
            log("AEC module load failed")
    except Exception as e:
        log("AEC setup error: %s" % e)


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

def _stt_request(path, source=""):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(60)
    s.connect(STT_SOCK)
    try:
        # vad:false — our segments are already VAD-bounded with preroll;
        # whisper's internal VAD re-trim was clipping soft speech onsets.
        sock_send_json(s, {"cmd": "transcribe", "path": path,
                           "source": source, "vad": False})
        return sock_recv_json(s)
    finally:
        s.close()


# Timestamps of recent non-wake speech events (media chatter). Only the
# idle wake-scan loop appends; a quiet room stays empty for hours.
_chatter = collections.deque(maxlen=64)


def note_chatter(ts=None):
    _chatter.append(time.time() if ts is None else ts)


def room_has_media(now=None):
    now = time.time() if now is None else now
    return sum(1 for t in _chatter
               if now - t < MEDIA_WINDOW_S) >= MEDIA_CHATTER_MIN


def wake_demote(command, conf, media):
    """True when a wake+command should drop its command and become a
    bare "Sir?" confirm: media is audible and STT confidence sits in
    the gray band below MEDIA_WAKE_CONF (clean quiet-room commands
    score above it; the 2026-07-20 media leaks scored -0.74..-0.86).
    Bare wakes already take the confirm path, and without media the
    band stays runnable — loud media drags the user's own commands
    down toward NOISE_CONF."""
    return bool(command) and media and conf is not None \
        and conf < MEDIA_WAKE_CONF


def transcribe(samples, source=""):
    """samples: int16 numpy array. Returns (text, avg_logprob, sig) —
    ("", None, {}) on failure; sig carries the daemon's worst-segment
    compression_ratio / no_speech_prob for the noise gates. source tags
    the request in .voice/stt-history.jsonl (wake-scan vs command) so
    the mishear mining can separate background media from real
    commands."""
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
            resp = _stt_request(path, source)
        except OSError:
            # Daemon not up — the wrapper knows how to start it.
            subprocess.run([os.path.join(REPO, "transcribe"), path],
                           capture_output=True, timeout=180)
            resp = _stt_request(path, source)
        if resp and resp.get("type") == "done":
            return (resp.get("text", "").strip(), resp.get("avg_logprob"),
                    {"comp": resp.get("compression_ratio"),
                     "no_speech": resp.get("no_speech_prob")})
    except Exception as e:
        log("STT error: %s" % e)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return "", None, {}


# ------------------------------------------------------------------ capture

class Mic:
    """Continuous 16k mono s16le stream from parecord (pulse layer — the
    native pipewire path needs numeric node targets and is already used by
    the hotkey flows; running both concurrently is fine)."""

    DEAF_S = 20.0                # no frames at all for this long = deaf

    def __init__(self):
        self.proc = None
        self._last_notify = 0.0

    def start(self):
        cmd = ["parecord", "--raw", "--rate=%d" % SR, "--channels=1",
               "--format=s16le"]
        dev = os.environ.get("HANDSFREE_DEVICE")
        if dev:
            cmd.append("--device=%s" % dev)
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)

    def _deaf_alert(self):
        """A wedged mic (Blue firmware wedge after every warm reboot)
        delivers no frames AT ALL — distinct from streaming zeros, and
        invisible to the zero-sample watchdog because reads just block.
        Log it and push to the phone (rate-limited) so deafness is never
        silent again."""
        log("mic delivers NO frames (wedged? unplugged?) — "
            "replug the Blue mic at the mic end")
        now = time.time()
        if now - self._last_notify > 1800:
            self._last_notify = now
            subprocess.run(
                ["bash", os.path.join(REPO, "scripts", "notify-phone.sh"),
                 "Ignis", "I seem to have gone deaf — the microphone "
                 "delivers no audio. A replug at the mic end should fix it."],
                capture_output=True, timeout=30)

    def read_chunk(self):
        """One CHUNK of samples, or None if the stream died/starved."""
        need = CHUNK * 2
        buf = b""
        waited = 0.0
        while len(buf) < need:
            fd = self.proc.stdout.fileno()
            r, _, _ = select.select([fd], [], [], 5.0)
            if not r:
                waited += 5.0
                if waited >= self.DEAF_S:
                    self._deaf_alert()
                    return None
                continue
            data = os.read(fd, need - len(buf))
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
        self._deaths = 0

    def prob(self, chunk):
        f = chunk.astype(np.float32) / 32768.0
        self.window = np.concatenate([self.window[CHUNK:], f])
        return float(self.vad(self.window)[-1])

    def flush(self):
        """Drop buffered audio (e.g. the tail of Ignis's own speech)."""
        self.mic.stop()
        self.mic.start()
        self.window[:] = 0.0

    def capture_segment(self, sil_ms, max_s, armed_s=None, preroll=None,
                        barge=False, busy=None):
        """Wait for speech and record until `sil_ms` of silence (or max_s).
        Returns int16 samples, or None if `armed_s` elapsed with no speech.

        Speech that starts while Ignis is talking: without AEC it is his
        own voice and is discarded; with AEC it is the user — kept, and
        with `barge` set Ignis is hushed the moment it starts. `busy` is
        an extra callable (e.g. thread.is_alive) that pauses the armed
        window while a reply is still composing."""
        pre = list(preroll or [])
        frames = []
        in_speech = False
        sil_frames = 0
        t0 = time.time()
        sil_needed = max(1, int(sil_ms / 1000 * SR / CHUNK))
        while True:
            chunk = self.mic.read_chunk()
            if chunk is None:
                # A wedged/unplugged mic makes parecord die instantly —
                # back off instead of spinning, and alert like the
                # no-frames path does.
                self._deaths += 1
                if self._deaths % 20 == 0:
                    self.mic._deaf_alert()
                if self._deaths <= 3:
                    log("mic stream ended — restarting")
                self.flush()
                time.sleep(min(0.5 * self._deaths, 10.0))
                continue
            self._deaths = 0
            self._watch_wedge(chunk)
            p = self.prob(chunk)
            if not in_speech:
                pre.append(chunk)
                if len(pre) > PREROLL_FRAMES:
                    pre.pop(0)
                if p >= SPEECH_ON:
                    if tts_active():
                        if not AEC:
                            # His own voice — not a command.
                            pre.clear()
                            continue
                        if barge:
                            log("barge-in: user speaking over Ignis — hush")
                            hush()
                    in_speech = True
                    frames = list(pre)
                    t0 = time.time()
                elif armed_s is not None:
                    now = time.time()
                    # Don't let the window tick down while Ignis talks
                    # or a reply is still composing.
                    if now - self._tts_check > 0.5:
                        self._tts_check = now
                        if tts_active() or (busy and busy()):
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
                        # Keep the tail as fresh preroll — clearing it
                        # meant speech resuming within 512ms lost its
                        # lead-in (clipped first syllable on retry).
                        pre = frames[-PREROLL_FRAMES:]
                        frames = []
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


def handle_command(text, conf=None, sig=None):
    """Route one command through ignis-ctl (it speaks the reply itself).
    conf and the model signals ride along in the env so ctl's gates see
    this utterance's actual scores even when stt-last.json is stale or
    disabled (the 2026-07-20 ntfs3 wedge froze it mid-evening)."""
    env = os.environ.copy()
    if conf is not None:
        env["IGNIS_STT_CONF"] = "%.3f" % conf
    for key, name in (("comp", "IGNIS_STT_COMP"),
                      ("no_speech", "IGNIS_STT_NO_SPEECH")):
        if sig and sig.get(key) is not None:
            env[name] = "%.3f" % sig[key]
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
    # Heal leaked ducks from a previous life: pactl stream volumes are
    # PERSISTED per app by stream-restore, so a speech process killed
    # mid-duck leaves Discord/games/paplay stuck at 30% until something
    # resets them (2026-07-18: Discord voice, AoE2 and paplay itself
    # were all found remembered quiet — "Ignis is silent everywhere"
    # was a 23% paplay restore entry, not a routing problem).
    subprocess.run(["bash", os.path.join(REPO, "scripts", "duck.sh"),
                    "reset"], capture_output=True, timeout=10)
    setup_aec()
    lst = Listener()
    lst.mic.start()
    log("hands-free listener up (device=%s, barge-in=%s)"
        % (os.environ.get("HANDSFREE_DEVICE") or "default source",
           "on" if AEC else "off"))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    while True:
        # ---- IDLE: watch for the wake word
        seg = lst.capture_segment(WAKE_SIL_MS, WAKE_MAX_S)
        text, conf, sig = transcribe(seg, source="wake-scan")
        if not text:
            continue
        m = WAKE_RE.match(text.strip())
        if not m:
            log("heard (no wake): %s" % text[:80])
            note_chatter()
            continue
        # Hotword bias makes "Ignis" show up in media transcripts too —
        # a noise-shaped wake segment is the TV, not the user.
        if looks_like_noise(text.strip(), conf,
                            sig.get("comp"), sig.get("no_speech")):
            log("wake ignored as noise (conf %s): %s" % (conf, text[:80]))
            note_chatter()
            continue
        remainder = m.group(2).strip()
        command = remainder if len(remainder.split()) >= 2 else ""
        if wake_demote(command, conf, room_has_media()):
            log("wake demoted to confirm (conf %s, media suspected): %s"
                % (conf, remainder[:80]))
            command = ""
        log("WAKE (conf %s): %s" % (conf, text))
        hush()

        # ---- CONVERSE: command loop with follow-up windows
        duck("on")
        try:
            _converse(lst, command, conf, sig)
        finally:
            duck("off")


def _converse(lst, command, conf=None, sig=None):
        # Hot-mic: the conversation survives empty/garbled transcripts
        # (they used to END it — one STT hiccup kicked the user out) and
        # only closes on "dismissed", CONV_IDLE_S of true silence, or a
        # streak of noise-shaped segments (overheard media otherwise
        # holds the mic open forever and feeds the clarifier garbage).
        acked = False
        noise_streak = 0
        sig = sig or {}

        def gate(text, conf, sig, src):
            """strip_wake + media filter. Returns the command ('' when
            the segment was dropped), or None when a noise streak says
            the room is media, not the user — close the conversation.
            Empty transcripts don't count toward the streak (a real
            user's STT hiccup must not end their conversation)."""
            nonlocal noise_streak
            cmd = strip_wake(text)
            if cmd and looks_like_noise(cmd, conf,
                                        sig.get("comp"),
                                        sig.get("no_speech")):
                noise_streak += 1
                log("noise dropped %d/%d (conf %s, %s): %s"
                    % (noise_streak, NOISE_STREAK_MAX, conf, src, cmd[:80]))
                return None if noise_streak >= NOISE_STREAK_MAX else ""
            if cmd:
                noise_streak = 0
            return cmd

        while True:
            if not command:
                if not acked:
                    play_ack("ack-wake.wav")
                    acked = True
                seg = lst.capture_segment(CMD_SIL_MS, CMD_MAX_S,
                                          armed_s=CONV_IDLE_S, barge=AEC)
                if seg is None:
                    log("conversation idle %.0fs — back to watch"
                        % CONV_IDLE_S)
                    break
                hush()
                text, conf, sig = transcribe(seg, source="followup")
                command = gate(text, conf, sig, "followup")
                if command is None:
                    log("media chatter — closing conversation")
                    break
                continue
            acked = True
            if DISMISS_RE.match(command.strip()):
                log("dismissed")
                play_ack("ack-dismiss.wav")
                break
            if AEC:
                # Reply runs in a thread so the mic stays open THROUGH it:
                # speaking over Ignis hushes him (capture_segment barge)
                # and what was said becomes the next command. Anything the
                # reply still had queued discards itself via the
                # speak-epoch bump.
                th = threading.Thread(target=handle_command,
                                      args=(command, conf, sig), daemon=True)
                th.start()
                command = ""
                seg = lst.capture_segment(CMD_SIL_MS, CMD_MAX_S,
                                          armed_s=CONV_IDLE_S, barge=True,
                                          busy=th.is_alive)
            else:
                handle_command(command, conf, sig)
                command = ""
                wait_tts_done()
                lst.flush()
                seg = lst.capture_segment(CMD_SIL_MS, CMD_MAX_S,
                                          armed_s=CONV_IDLE_S)
            if seg is None:
                log("conversation idle %.0fs — back to watch" % CONV_IDLE_S)
                break
            hush()
            text, conf, sig = transcribe(seg, source="converse")
            command = gate(text, conf, sig, "converse")
            if command is None:
                log("media chatter — closing conversation")
                break
            # An empty transcript loops back to listening, not to watch.


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
