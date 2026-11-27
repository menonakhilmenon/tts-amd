#!/usr/bin/env python3
"""Headless WebSocket client for `scripts/ignis-web.py` — the automated
regression net for the browser migration (AGENTS.md § Tests).

Driving a real browser in CI is not viable, so this is the stand-in: it
speaks the exact wire contract in `docs/web-protocol.md` (512-sample
s16le/16 kHz binary mic frames inside a push-to-talk window, JSON control
frames with a `"t"` discriminator) against a *real*, running server, and
asserts on what comes back. Nothing here mocks the server, the segmenter,
the STT daemon or the SNAC daemon.

Standalone:

    .venv/bin/python scripts/web-eval.py --wav FILE --expect "text"

Built-in suites (`--suite NAME`, repeatable, or `all`):

    audio      replay the existing eval clips, assert the transcripts
    ptt        frames outside a PTT window must produce no transcript
    presence   ~/.config/voicemode/enabled tracks the live session set
    ops        the command layer on the wire: op/op-result, rid, confirms
    rowops     agent-overview row actions: gating, confirm binding, refusals
    security   bad Host / hostile Origin / missing token, HTTP and WS
    bargein    measure flush-to-silence latency, assert no audio after flush
    ttl        an over-age queued utterance is dropped, not spoken late

And `--hold SECONDS`, which just keeps one session open and idle — that is
how anything gated on "a page is open" (the presence flag, `_speak_raw`'s
web sink, `agentspeak`) gets tested, or poked at by hand, with no browser.

Output is one machine-readable line per assertion so `validate-web.sh` can
render it in the house style; anything else goes to stderr.

    RESULT <name> PASS|FAIL <detail>

Exit status is 0 only if every assertion passed.

**Run it under the project venv** — it needs numpy, `websockets`, and
faster-whisper's audio decoder:

    /home/akhil/tts-amd/.venv/bin/python scripts/web-eval.py --suite all

Two deliberate constraints, both about not breaking the live machine:

1. **Only read-only utterances are ever replayed.** A transcript that
   reaches `run_command` really does reach `ignis-ctl.py handle`, which
   really does dispatch coding agents. `SAFE_CLIPS` below is an allow-list
   of eval sentences whose worst case is a status query; the dispatch and
   elevation sentences in `scripts/stt-eval-sentences.txt` are excluded by
   name and `--wav` refuses them too unless `--i-know-this-dispatches` is
   passed. The caller is still expected to sandbox the server with
   `IGNIS_AGENTS_DIR` (see validate-web.sh).
2. **Scratch stays in tmpfs.** The repo disk is ntfs3 and the per-utterance
   file is the highest-churn object in this pipeline; nothing here writes
   under `.voice/`.
"""

import argparse
import asyncio
import base64
import contextlib
import importlib.util
import json
import os
import secrets
import socket
import subprocess
import sys
import time

REPO = "/home/akhil/tts-amd"

try:
    import numpy as np
    from websockets.asyncio.client import connect as ws_connect
except ImportError as e:                                   # pragma: no cover
    sys.exit("web-eval.py needs the project venv (%s). Run it as:\n"
             "  %s/.venv/bin/python %s" % (e, REPO, sys.argv[0]))

CHUNK = 512                     # protocol section 1 / ignis_segment.CHUNK
SR = 16000
SNAC_RATE = 24000
CLIP_DIR = os.path.join(REPO, ".voice", "stt-eval")
TOKEN_FILE = os.path.expanduser("~/.config/voicemode/web-token")
ENABLED_FLAG = os.path.expanduser("~/.config/voicemode/enabled")

# Frames are pushed onto the server's `audio_in` queue and drained by
# `mic_pump` in a separate task; a client that dumps a whole WAV instantly
# can outrun it. A browser paces at exactly 1x (one 512-sample frame every
# 32 ms). 4x keeps the suite quick while staying inside what the pump
# comfortably absorbs; `--speed 0` sends flat out, which is how the
# `ptt-release-drains-queue` assertion reproduces the drain race.
DEFAULT_SPEED = 4.0
# Grace between the last mic frame and `{"t":"ptt","on":false}`. See
# `ptt-release-drains-queue`: with zero settle the release outruns the pump
# and the utterance is silently lost, so the honest default is non-zero.
DEFAULT_SETTLE = 0.30

# Read-only eval sentences ONLY. Indices are line numbers in
# scripts/stt-eval-sentences.txt (0-based over non-comment lines), which is
# also the clipNN.wav numbering. Everything omitted here dispatches an
# agent, continues a job, or asks for an elevation — none of which a test
# may ever utter at this server.
SAFE_CLIPS = {
    0:  "plain speech, no intent",
    4:  "question about a past session (read-only)",
    5:  "status report (read-only)",
    9:  "memory recall (read-only)",
    10: "dismissal, no action",
    11: "plain speech control sentence",
    16: "status of the container (read-only)",
}
# Substrings that mark an utterance as something this harness must never
# say out loud at the controller, however it was supplied.
FORBIDDEN = ("dispatch", "full permission", "have claude", "have prompto",
             "ask gladiolus", "tell task", "tell locke", "tell the opencode",
             "start an opencode", "stop task", "confirm", "go ahead",
             "do it", "undo", "restart")


def eprint(*a):
    print(*a, file=sys.stderr, flush=True)


# ----------------------------------------------------------------- scoring

def load_stt_eval():
    """Reuse `scripts/stt-eval.py` rather than growing a second copy of the
    sentence list and the WER maths — clip numbering must not drift between
    the two harnesses (the sentence file says so in its own header)."""
    path = os.path.join(REPO, "scripts", "stt-eval.py")
    spec = importlib.util.spec_from_file_location("stt_eval", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_STT_EVAL = []


def stt_eval():
    if not _STT_EVAL:
        _STT_EVAL.append(load_stt_eval())
    return _STT_EVAL[0]


def score(ref, hyp):
    """(wer, normalised_ref, normalised_hyp) using stt-eval.py's own maths."""
    m = stt_eval()
    nref, nhyp = m.norm(ref), m.norm(hyp)
    return m.wer(nref, nhyp), nref, nhyp


# ------------------------------------------------------------------- audio

def load_pcm16(path):
    """WAV -> int16 mono @16 kHz, exactly what the browser's capture
    AudioContext({sampleRate: 16000}) hands the worklet.

    The eval clips are 24 kHz (SNAC's native rate — they were rendered by
    orpheus/speak.py), so this really does resample. faster-whisper's own
    decoder does it, which keeps the resampling identical to what the STT
    daemon would have done and keeps a hand-rolled resampler (section 5.3's
    named hazard) out of the harness."""
    from faster_whisper.audio import decode_audio
    audio = np.asarray(decode_audio(path, sampling_rate=SR))
    return (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")


def pcm_frames(pcm):
    for i in range(0, len(pcm) - CHUNK + 1, CHUNK):
        yield pcm[i:i + CHUNK].tobytes()


# ------------------------------------------------------------------ client

class Timeout(Exception):
    pass


class Client:
    """One WebSocket session, with a background receive task.

    Everything the server sends is recorded — JSON events in `self.events`,
    binary audio as (arrival_monotonic, nbytes) in `self.audio` — so an
    assertion can look backwards ("did a transcript ever arrive?") as well
    as wait forwards.
    """

    def __init__(self, base, token, origin=None, mode="ptt"):
        self.base = base                    # e.g. 127.0.0.1:8787
        self.token = token
        self.origin = origin or "http://%s" % base
        self.mode = mode
        self.ws = None
        self.events = []            # JSON events, in arrival order
        self.times = []             # parallel arrival timestamps (monotonic)
        self.audio = []             # (arrival_monotonic, nbytes)
        self.hit_time = None        # arrival time of the last wait() match
        self._rx_task = None
        self._wake = None

    async def connect(self, hello=True):
        self._wake = asyncio.Event()
        self.ws = await ws_connect(
            "ws://%s/ws?token=%s" % (self.base, self.token),
            additional_headers={"Origin": self.origin},
            # No client-side keepalive: the server drives ping/pong, and a
            # background pinger would mask a half-open socket, which is
            # exactly what the presence reaper is there to catch.
            ping_interval=None, max_size=None, open_timeout=10)
        self._rx_task = asyncio.create_task(self._rx())
        if hello:
            await self.send({"t": "hello", "mode": self.mode})
            await self.wait(lambda e: e.get("t") == "hello", 10, "hello")
        return self

    async def _rx(self):
        try:
            async for msg in self.ws:
                if isinstance(msg, (bytes, bytearray)):
                    self.audio.append((time.monotonic(), len(msg)))
                else:
                    with contextlib.suppress(Exception):
                        obj = json.loads(msg)
                        # Timestamp on ARRIVAL. A waiter that only notices
                        # after a long await would otherwise report its own
                        # latency as the server's.
                        self.times.append(time.monotonic())
                        self.events.append(obj)
                self._wake.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass                        # socket gone; assertions notice

    # -- waiting -----------------------------------------------------------

    async def wait(self, pred, timeout, what="event"):
        """Wait for a JSON event matching `pred`, scanning already-received
        events first so a fast reply can never be missed by a late waiter."""
        seen = 0
        deadline = time.monotonic() + timeout
        while True:
            while seen < len(self.events):
                ev = self.events[seen]
                seen += 1
                if pred(ev):
                    self.hit_time = self.times[seen - 1]
                    return ev
            left = deadline - time.monotonic()
            if left <= 0:
                raise Timeout("timed out after %.1fs waiting for %s"
                              % (timeout, what))
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), min(left, 0.25))

    async def wait_audio(self, timeout, what="audio"):
        n = len(self.audio)
        deadline = time.monotonic() + timeout
        while len(self.audio) == n:
            if time.monotonic() >= deadline:
                raise Timeout("timed out after %.1fs waiting for %s"
                              % (timeout, what))
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), 0.25)
        return self.audio[-1]

    def find(self, t):
        return [e for e in self.events if e.get("t") == t]

    def audio_bytes(self, since=0.0):
        return sum(n for ts, n in self.audio if ts >= since)

    # -- sending -----------------------------------------------------------

    async def send(self, obj):
        await self.ws.send(json.dumps(obj))

    async def stream(self, pcm, speed=DEFAULT_SPEED):
        """Push mic frames. `speed` is a multiple of realtime; 0/None means
        as fast as the socket takes them."""
        t0 = time.monotonic()
        n = 0
        for frame in pcm_frames(pcm):
            await self.ws.send(frame)
            n += 1
            if speed:
                slack = t0 + n * (CHUNK / SR) / speed - time.monotonic()
                if slack > 0:
                    await asyncio.sleep(slack)
        return n

    async def utter(self, pcm, speed=DEFAULT_SPEED, settle=DEFAULT_SETTLE):
        """A full push-to-talk turn: press, stream, settle, release."""
        await self.send({"t": "ptt", "on": True})
        await self.stream(pcm, speed)
        if settle:
            await asyncio.sleep(settle)
        await self.send({"t": "ptt", "on": False})

    # -- teardown ----------------------------------------------------------

    async def close(self):
        """Normal close: a proper close frame, the way a tab closing does."""
        with contextlib.suppress(Exception):
            await self.ws.close()
        await self._stop_rx()

    async def kill(self):
        """Abrupt drop: RST, no close frame, nothing flushed — a yanked
        network cable or a hard-killed browser. The server must still clear
        the presence flag, and must do it from the disconnect path rather
        than 75 seconds later from the idle reaper."""
        sock = None
        with contextlib.suppress(Exception):
            sock = self.ws.transport.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError):
                # SO_LINGER with a zero timeout turns close() into a RST.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                b"\x01\x00\x00\x00\x00\x00\x00\x00")
        with contextlib.suppress(Exception):
            self.ws.transport.abort()
        await self._stop_rx()

    async def _stop_rx(self):
        if self._rx_task is not None:
            self._rx_task.cancel()
            # CancelledError is a BaseException — suppress(Exception) alone
            # would let it escape and abort the whole run.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._rx_task
            self._rx_task = None


# ------------------------------------------------- raw HTTP / WS handshakes
#
# The security assertions have to forge `Host` and `Origin`, which no
# ordinary HTTP or WebSocket client will let you do (the Host header comes
# from the URL). So they are spoken by hand over a plain socket. That is
# also exactly the threat model: the attacker is a hostile page or a local
# process, not a well-behaved library.

async def raw_request(base, request_bytes, read_timeout=10.0, to_eof=True):
    """Write a request verbatim and return (status, whole_response).

    `to_eof=False` stops at the end of the headers, which is what a
    WebSocket upgrade needs — a 101 response has no body and the connection
    would otherwise stay open until the read timeout."""
    host, port = base.split(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    try:
        writer.write(request_bytes)
        await writer.drain()
        data = b""
        deadline = time.monotonic() + read_timeout
        while True:
            if not to_eof and b"\r\n\r\n" in data:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                part = await asyncio.wait_for(reader.read(4096), left)
            except asyncio.TimeoutError:
                break
            if not part:
                break                       # Connection: close -> EOF
            data += part
        if not data:
            return 0, b""
        status = int(data.split(b" ")[1]) if b" " in data else 0
        return status, data
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def http(base, method, path, host_hdr=None, origin=None, token=None,
               body=None):
    lines = ["%s %s HTTP/1.1" % (method, path),
             "Host: %s" % (host_hdr if host_hdr is not None else base),
             "Connection: close"]
    if origin is not None:
        lines.append("Origin: %s" % origin)
    if token is not None:
        lines.append("X-Ignis-Token: %s" % token)
    raw = b""
    if body is not None:
        raw = json.dumps(body).encode()
        lines.append("Content-Type: application/json")
        lines.append("Content-Length: %d" % len(raw))
    req = ("\r\n".join(lines) + "\r\n\r\n").encode() + raw
    status, data = await raw_request(base, req)
    payload = data.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in data else b""
    return status, payload


async def ws_handshake(base, host_hdr=None, origin=None, token=None):
    """Return the HTTP status of a WebSocket upgrade attempt. 101 means the
    server accepted it; Starlette answers a pre-accept `close()` with 403,
    so a rejected upgrade never becomes a socket."""
    qs = "?token=%s" % token if token is not None else ""
    lines = ["GET /ws%s HTTP/1.1" % qs,
             "Host: %s" % (host_hdr if host_hdr is not None else base),
             "Upgrade: websocket",
             "Connection: Upgrade",
             "Sec-WebSocket-Key: %s" % base64.b64encode(
                 secrets.token_bytes(16)).decode(),
             "Sec-WebSocket-Version: 13"]
    if origin is not None:
        lines.append("Origin: %s" % origin)
    status, _ = await raw_request(base, ("\r\n".join(lines) + "\r\n\r\n").encode(),
                                  to_eof=False)
    return status


# ----------------------------------------------------------------- results

class Results:
    def __init__(self):
        self.rows = []

    def add(self, name, ok, detail=""):
        self.rows.append((name, ok))
        print("RESULT %s %s %s" % (name, "PASS" if ok else "FAIL", detail),
              flush=True)

    def check(self, name, ok, detail_ok="", detail_bad=""):
        self.add(name, ok, detail_ok if ok else (detail_bad or detail_ok))
        return ok

    @property
    def failed(self):
        return [n for n, ok in self.rows if not ok]


# ------------------------------------------------------------------ suites

async def suite_audio(args, res):
    """WAV in -> correct transcript out, over the real socket.

    Only the read-only sentences in SAFE_CLIPS are replayed; the transcript
    reaches the real controller."""
    sentences = stt_eval().SENTENCES
    clips = [(i, sentences[i]) for i in sorted(SAFE_CLIPS)
             if i < len(sentences)
             and os.path.exists(os.path.join(CLIP_DIR, "clip%02d.wav" % i))]
    if not clips:
        res.add("audio-clips-present", False,
                "no eval clips in %s — run stt-eval.py --render" % CLIP_DIR)
        return
    res.add("audio-clips-present", True, "%d safe clips" % len(clips))

    cli = await Client(args.base, args.token).connect()
    try:
        total, scored = 0.0, 0
        for idx, ref in clips:
            path = os.path.join(CLIP_DIR, "clip%02d.wav" % idx)
            pcm = load_pcm16(path)
            before = len(cli.find("transcript"))
            t0 = time.monotonic()
            await cli.utter(pcm, args.speed, args.settle)
            try:
                await cli.wait(lambda e, b=before: (
                    e.get("t") == "transcript"
                    and len(cli.find("transcript")) > b),
                    args.stt_timeout, "transcript for clip%02d" % idx)
            except Timeout as e:
                res.add("audio-clip%02d" % idx, False, str(e))
                continue
            hyp = cli.find("transcript")[-1]
            w, nref, nhyp = score(ref, hyp.get("text") or "")
            total += w
            scored += 1
            # Word-joining ("never mind" -> "nevermind") is a tokenisation
            # artefact, not damage in transit: it costs two edits out of six
            # words but not one letter. Treat an identical letter stream as
            # a pass and let the WER threshold catch everything else — a
            # genuinely broken transport (wrong rate, byte order, dropped
            # frames) scores near 100%, not 33%.
            same = nref.replace(" ", "") == nhyp.replace(" ", "")
            res.add("audio-clip%02d" % idx, same or w <= args.max_wer,
                    "wer=%.0f%%%s conf=%s %.1fs heard=%r"
                    % (100 * w, " (spacing only)" if same and w else "",
                       hyp.get("conf"), time.monotonic() - t0, nhyp[:70]))
        if scored:
            mean = total / scored
            res.add("audio-corpus-wer", mean <= args.max_corpus_wer,
                    "%.1f%% mean WER over %d clips (budget %.0f%%)"
                    % (100 * mean, scored, 100 * args.max_corpus_wer))
    finally:
        await cli.close()


async def suite_voiceprint(args, res):
    """The voiceprint gate over the real socket (scripts/ignis_voiceprint.py).

    The sandbox profile is enrolled from the Ignis eval clips (the "user");
    an impostor is a piper voice saying a safe sentence. Open mic: the
    impostor is dropped before STT, the user is transcribed. Push-to-talk:
    never gated (and enrols, so it runs last)."""
    agents_dir = os.environ.get("IGNIS_AGENTS_DIR")
    if not agents_dir or agents_dir.startswith(os.path.join(REPO, ".voice")):
        res.add("voiceprint-sandboxed", False,
                "refusing: IGNIS_AGENTS_DIR must be a sandbox (it enrols a profile)")
        return
    enrol = [os.path.join(CLIP_DIR, "clip%02d.wav" % i)
             for i in (1, 2, 3, 6, 7, 8, 12, 13, 14, 15, 17)]
    enrol = [p for p in enrol if os.path.exists(p)]
    user = os.path.join(CLIP_DIR, "clip11.wav")
    piper_model = os.path.expanduser("~/.local/share/piper/en_US-lessac-medium.onnx")
    if len(enrol) < 8 or not os.path.exists(user) or not os.path.exists(piper_model):
        res.add("voiceprint-inputs", False,
                "need eval clips (stt-eval.py --render) and the piper lessac voice")
        return
    r = subprocess.run([sys.executable, os.path.join(REPO, "scripts", "ignis_voiceprint.py"),
                        "enroll", *enrol], capture_output=True, text=True, timeout=180)
    res.add("voiceprint-enrolled", r.returncode == 0,
            (r.stdout.strip().splitlines() or [r.stderr.strip()[-200:]])[-1])
    if r.returncode:
        return
    import wave
    from piper import PiperVoice
    imp_path = os.path.join(os.environ.get("TMPDIR", "/dev/shm"),
                            "ignis-vp-impostor-%d.wav" % os.getpid())
    with wave.open(imp_path, "wb") as w:
        PiperVoice.load(piper_model).synthesize_wav(stt_eval().SENTENCES[11], w)
    impostor = load_pcm16(imp_path)
    os.unlink(imp_path)
    tail = np.zeros(int(2.5 * SR), "<i2")       # lets the open-mic segment close

    cli = await Client(args.base, args.token, mode="openmic").connect()
    try:
        await cli.send({"t": "mode", "mode": "openmic"})
        t0 = time.monotonic()
        while time.monotonic() - t0 < 60:       # the model loads on first activation
            if args.log and "voiceprint loaded" in open(args.log, errors="replace").read():
                break
            await asyncio.sleep(0.5)
        res.add("voiceprint-loaded", time.monotonic() - t0 < 60,
                "%.1fs" % (time.monotonic() - t0))

        await cli.stream(np.concatenate([impostor, tail]), args.speed)
        try:
            await cli.wait(lambda e: e.get("t") == "verdict", args.stt_timeout,
                           "verdict for the impostor")
        except Timeout:
            pass
        await asyncio.sleep(1.0)
        v = cli.find("verdict")
        res.add("voiceprint-openmic-impostor-dropped",
                len(v) == 1 and v[0].get("verdict") == "voice" and not cli.find("reply"),
                "shown struck through, not routed: %r" % [
                    e.get("text") for e in cli.find("transcript")]
                if len(v) == 1 and v[0].get("verdict") == "voice"
                else "verdicts=%r replies=%d" % (v, len(cli.find("reply"))))

        await cli.stream(np.concatenate([load_pcm16(user), tail]), args.speed)
        try:
            await cli.wait(lambda e: e.get("t") == "verdict" and e.get("verdict") != "voice",
                           args.stt_timeout, "user verdict")
            res.add("voiceprint-openmic-user-passes", True,
                    repr(cli.find("transcript")[-1].get("text")))
        except Timeout as e:
            res.add("voiceprint-openmic-user-passes", False, str(e))

        await cli.send({"t": "mode", "mode": "ptt"})
        before = len(cli.find("transcript"))
        await cli.utter(impostor, args.speed, args.settle)
        try:
            await cli.wait(lambda e, b=before: e.get("t") == "transcript"
                           and len(cli.find("transcript")) > b,
                           args.stt_timeout, "push-to-talk transcript")
            res.add("voiceprint-ptt-never-gated", True,
                    repr(cli.find("transcript")[-1].get("text")))
        except Timeout as e:
            res.add("voiceprint-ptt-never-gated", False, str(e))
    finally:
        await cli.close()
        # Later suites (bargein) share this sandbox: an enrolled profile
        # would make them voice-checked.
        with contextlib.suppress(OSError):
            os.remove(os.path.join(agents_dir, "voiceprint", "profile.npz"))


async def suite_ptt(args, res):
    """Push-to-talk gating: `on_audio` must DISCARD frames outside a PTT
    window (protocol section 3), never buffer them for later replay."""
    pcm = load_pcm16(os.path.join(CLIP_DIR, "clip%02d.wav" % args.ptt_clip))
    cli = await Client(args.base, args.token).connect()
    try:
        # 1. No PTT press at all: the room must stay out of the transcript.
        await cli.stream(pcm, args.speed)
        await asyncio.sleep(args.ptt_quiet)
        leaked = cli.find("transcript")
        res.add("ptt-gated-silent", not leaked,
                "no transcript after %.1fs of ungated audio (%d frames)"
                % (args.ptt_quiet, len(pcm) // CHUNK) if not leaked
                else "leaked: %r" % leaked[-1].get("text"))

        # 2. Pressing PTT must not replay the audio that was discarded —
        #    a gate that buffered would transcribe it the moment it opens.
        await cli.send({"t": "ptt", "on": True})
        await asyncio.sleep(1.5)
        await cli.send({"t": "ptt", "on": False})
        await asyncio.sleep(1.5)
        leaked = cli.find("transcript")
        res.add("ptt-no-replay-on-press", not leaked,
                "opening the window replayed nothing" if not leaked
                else "replayed: %r" % leaked[-1].get("text"))

        # 3. Control: the same audio inside a window IS transcribed.
        await cli.utter(pcm, args.speed, args.settle)
        try:
            ev = await cli.wait(lambda e: e.get("t") == "transcript",
                                args.stt_timeout, "transcript")
            res.add("ptt-window-transcribes", True, "heard=%r"
                    % (ev.get("text") or "")[:60])
        except Timeout as e:
            res.add("ptt-window-transcribes", False, str(e))

        # 4. Release must not outrun the mic pump. Frames sit in the
        #    server's `audio_in` queue (AUDIO_Q_MAX = 200 frames = 6.4 s,
        #    so the design explicitly expects the pump to fall behind);
        #    `flush_ptt` reads `seg.in_speech` on the receive loop, which is
        #    only true once the pump has fed those frames to the segmenter.
        #    Burst-send, release immediately, and the utterance is lost.
        before = len(cli.find("transcript"))
        await cli.utter(pcm, speed=0, settle=0.0)
        lost = False
        try:
            # The happy path above answered in ~2 s; no need to sit out the
            # full STT timeout to learn that nothing is coming.
            await cli.wait(lambda e, b=before: (
                e.get("t") == "transcript"
                and len(cli.find("transcript")) > b),
                min(args.stt_timeout, 25.0), "transcript after burst")
        except Timeout:
            lost = True
        res.add("ptt-release-drains-queue", not lost,
                "burst-sent %d frames, released with no settle" % (len(pcm) // CHUNK)
                if not lost else
                "utterance SILENTLY LOST: %d frames burst-sent, "
                "{\"t\":\"ptt\",\"on\":false} outran mic_pump, "
                "flush_ptt saw in_speech=False and returned"
                % (len(pcm) // CHUNK))
    finally:
        await cli.close()


async def suite_presence(args, res):
    """`~/.config/voicemode/enabled` is the ONE flag every existing speech
    producer already honours (agentspeak:68), so its lifetime IS the
    "nothing speaks unless a page is open" guarantee."""
    async def flag_becomes(present, timeout=6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if os.path.exists(ENABLED_FLAG) == present:
                return True, time.monotonic()
            await asyncio.sleep(0.05)
        return False, time.monotonic()

    # Poll rather than sample: an earlier suite may have closed a session a
    # moment ago and the server is entitled to a few milliseconds.
    ok, _ = await flag_becomes(False, 5.0)
    res.add("presence-clear-at-rest", ok,
            "%s absent with no session" % ENABLED_FLAG if ok
            else "%s exists with no session open" % ENABLED_FLAG)

    # A POST with nobody listening is dropped, not queued for later
    # (protocol section 6 / known gap: announcements to a closed tab are lost).
    status, body = await http(args.base, "POST", "/speak", token=args.token,
                              body={"text": "presence probe, must not queue",
                                    "source": "web-eval"})
    ok = status == 200 and json.loads(body or b"{}").get("reason") == "no-session"
    res.add("presence-speak-dropped-no-session", ok,
            "HTTP %s %s" % (status, (body or b"")[:80].decode(errors="replace")))

    t0 = time.monotonic()
    cli = await Client(args.base, args.token).connect()
    ok, t1 = await flag_becomes(True)
    res.add("presence-set-on-connect", ok,
            "flag created %.0f ms after connect" % (1000 * (t1 - t0))
            if ok else "flag never appeared")

    status, body = await http(args.base, "GET", "/healthz")
    res.add("presence-healthz-counts-session",
            status == 200 and json.loads(body or b"{}").get("sessions") == 1,
            "healthz=%s" % (body or b"")[:60].decode(errors="replace"))

    # The linger: the flag outlives the last socket by
    # IGNIS_WEB_PRESENCE_LINGER seconds (validate-web.sh sets 3). A refresh,
    # a dropped wifi frame and actually leaving are indistinguishable at the
    # moment the socket closes, and for every second the server guesses wrong
    # the WHOLE machine goes quiet — hooks, jobs, reminders — and those words
    # are never recovered. So it waits a little and finds out.
    linger = float(os.environ.get("IGNIS_WEB_PRESENCE_LINGER", "20"))
    t0 = time.monotonic()
    await cli.close()
    await asyncio.sleep(min(0.5, linger / 4))
    res.add("presence-lingers-after-close", os.path.exists(ENABLED_FLAG),
            "flag held %.1fs into a %.0fs window"
            % (time.monotonic() - t0, linger)
            if os.path.exists(ENABLED_FLAG)
            else "flag cleared immediately — the linger is not in effect")

    ok, t1 = await flag_becomes(False, max(6.0, linger * 2))
    res.add("presence-clear-on-clean-close", ok,
            "flag removed %.0f ms after close frame" % (1000 * (t1 - t0))
            if ok else "flag survived a clean disconnect")

    # ...and a page that comes back inside the window calls the teardown off.
    # This is the case the linger exists for; without the cancel it would
    # merely delay the outage rather than prevent it.
    cli = await Client(args.base, args.token).connect()
    ok, _ = await flag_becomes(True)
    if ok:
        await cli.close()
        await asyncio.sleep(min(0.5, linger / 4))
        cli = await Client(args.base, args.token).connect()
        await asyncio.sleep(linger + 1.0)
        held = os.path.exists(ENABLED_FLAG)
        res.add("presence-linger-cancelled-by-reconnect", held,
                "flag still up %.0fs after a reconnect inside the window"
                % (linger + 1.0) if held
                else "a pending clear fired despite a page being back")
        await cli.close()
        await flag_becomes(False, max(6.0, linger * 2))
    else:
        res.add("presence-linger-cancelled-by-reconnect", False,
                "flag never set, cannot test the cancel")

    # The half-open case the reaper exists for: RST, no close frame. This
    # must be handled by the disconnect path, NOT 75 s later by the idle
    # reaper, or every hook in the system keeps talking to an empty room.
    cli = await Client(args.base, args.token).connect()
    ok, _ = await flag_becomes(True)
    if not ok:
        res.add("presence-clear-on-abrupt-drop", False,
                "flag was never set, cannot test the drop")
    else:
        t0 = time.monotonic()
        await cli.kill()
        ok, t1 = await flag_becomes(False, timeout=max(15.0, linger * 3))
        dt = t1 - t0
        res.add("presence-clear-on-abrupt-drop", ok,
                "flag removed %.0f ms after RST (no close frame)" % (1000 * dt)
                if ok else "flag STRANDED after an abrupt drop")
        res.add("presence-drop-not-via-reaper", ok and dt < 10.0,
                "%.1fs — from the disconnect path, not the 75 s idle reaper"
                % dt)


async def suite_rowops(args, res):
    """The board's row actions, end to end against the real registry
    (docs/web-protocol.md §3.2, docs/command-protocol.md §2.13-2.14).

    The board became a control surface on 2026-08-07. The two properties
    worth a standing test are the ones a careless refactor would quietly
    lose: a gated op must change NOTHING until it is confirmed, and a
    confirmation must be bound to the op AND the target it was issued for.

    Sent as `{"t":"op"}`, which is what the page sends. Until Phase 5 these
    went through the `{"t":"agent-op"}` alias — five actions named by
    nickname, translated into ops by a table in the server — and the alias is
    gone, so they say what the page says. What they still cover that
    `suite_ops` does not is the SESSION half: `session.private` is gated by
    the REGISTRY (`confirm_if`, one direction only) where `job.stop` is gated
    by the BOARD (`UI_CONFIRM_OPS`), and these ops really do shell out to
    `agent-registry.sh` and really do write a mark.

    Runs against the sandboxed registry (`IGNIS_REGISTRY_ROOT`, set by
    validate-web.sh) — these ops really do write to disk.
    """
    import subprocess
    root = os.environ.get("IGNIS_REGISTRY_ROOT")
    if not root:
        res.add("rowops-sandboxed", False,
                "IGNIS_REGISTRY_ROOT unset — refusing to act on the live registry")
        return
    res.add("rowops-sandboxed", True, root)

    reg = os.path.join(REPO, "scripts", "agent-registry.sh")
    sid = "web-eval-%s" % secrets.token_hex(4)

    def registry(*a):
        return subprocess.run(["bash", reg] + list(a),
                              capture_output=True, text=True).stdout.strip()

    def marked():
        return registry("private", "claude", sid) == "1"

    registry("upsert", "claude", sid, "status=idle", "dir=/tmp/web-eval-proj")
    cli = await Client(args.base, args.token).connect()

    target = {"kind": "claude", "id": sid}

    async def op(rid, name, op_args=None, confirm=None, timeout=20.0):
        """One op, correlated by rid — which is why the alias's `wait_new`
        dance is gone: every answer here says which request it answers."""
        m = {"t": "op", "rid": rid, "op": name, "args": op_args or {}}
        if confirm:
            m["confirm"] = confirm
        await cli.send(m)
        return await cli.wait(
            lambda e: e.get("t") == "op-result" and e.get("rid") == rid,
            timeout, "op-result for %s" % rid)

    try:
        # Ungated: private-on only ever REMOVES Ignis's reach, so it runs on
        # the first click.
        r = await op("p1", "session.private", {"session": target, "on": True})
        res.add("rowops-private-on-immediate", r.get("ok") is True and marked(),
                "mark written without a confirmation step" if marked()
                else "private-on did not take effect: %s" % json.dumps(r)[:80])

        # Gated: private-off REMOVES a protection the user placed, so it asks.
        r = await op("p2", "session.private", {"session": target, "on": False})
        conf = r.get("confirm") or {}
        res.add("rowops-gated-op-asks-first",
                r.get("ok") is False
                and r["error"]["code"] == "needs_confirm"
                and bool(conf.get("id")) and marked(),
                "confirmation armed and the mark is untouched" if marked()
                else "private-off took effect WITHOUT confirmation")

        # The binding, which is the whole safety property: a token issued for
        # one op cannot execute another. `dismiss` would retire the record.
        r = await op("p3", "session.dismiss", {"session": target},
                     conf.get("id"))
        rec = os.path.join(root, "registry", "claude-%s.json" % sid)
        res.add("rowops-confirm-bound-to-op",
                r.get("ok") is False and r["error"]["code"] == "mismatch"
                and os.path.exists(rec),
                "refused: %s, and the record is still on the board"
                % r["error"]["code"])

        # ...and refusing must not have consumed it. Popping first and
        # validating after is the obvious shape and it is wrong: one
        # malformed message would silently disarm a confirmation the user is
        # holding, and their next (correct) click would fail for no visible
        # reason.
        r = await op("p4", "session.private", {"session": target, "on": False},
                     conf.get("id"))
        res.add("rowops-mismatch-does-not-consume",
                r.get("ok") is True and not marked(),
                "the original confirmation still worked" if not marked()
                else "a mismatched attempt burned the token")

        # Single-use.
        r = await op("p5", "session.private", {"session": target, "on": False},
                     conf.get("id"))
        res.add("rowops-confirm-single-use",
                r.get("ok") is False
                and r["error"]["code"] in ("nothing_pending", "expired"),
                "a redeemed confirmation cannot be replayed (%s)"
                % r["error"]["code"])

        # An unusable target never reaches a subprocess. The alias enforced
        # this with two regexes of its own (`AGENT_ID_RE`, `JOB_ID_RE`); the
        # check now lives in `ignis_ops`' `session` coercion and applies to
        # every transport, which is why these two cases move here rather than
        # going with the alias.
        #
        # `rowops-rejects-unknown-op` went with it and did not move: once the
        # nickname table is gone, "rm-rf is not one of the five" is just "that
        # is not an op", which `ops-unknown-op-is-a-result` already asserts —
        # and asserts more strongly, since it also pins that the refusal
        # arrives as an `op-result` rather than a `{"t":"error"}`.
        cases = (
            ("x2", "session.dismiss",
             {"session": {"kind": "claude", "id": "../../etc/passwd"}},
             "rowops-rejects-bad-id"),
            ("x3", "session.dismiss", {"session": {"kind": "", "id": "7"}},
             "rowops-rejects-empty-kind"),
        )
        for rid, name, op_args, label in cases:
            r = await op(rid, name, op_args, timeout=10.0)
            res.add(label,
                    r.get("ok") is False and r["error"]["code"] == "bad_args",
                    "%s: %s" % (r["error"]["code"],
                                r["error"].get("message", "")[:50]))
    finally:
        await cli.close()
        registry("private", "claude", sid, "off")
        registry("retire", "claude", sid)


async def suite_ops(args, res):
    """The command layer's WS transport (docs/command-protocol.md §4.2,
    docs/web-protocol.md §3.3).

    What is worth a standing test here is not "does an op work" —
    validate-ignis.sh owns that, against the same `execute()` — but the four
    properties that belong to the TRANSPORT and that a careless refactor
    would quietly lose: a result is correlated with its request, a refusal is
    an `op-result` rather than a second message shape, an op the board gates
    changes nothing until it is confirmed, and the token that gates it is
    bound to the op AND its arguments.

    Everything runs against the sandboxed IGNIS_AGENTS_DIR that
    validate-web.sh sets, and against a job record this suite writes there
    itself. Nothing here dispatches, spawns or signals anything: the fixture
    job is `status: "done"`, so `job.stop` redeems its token and then
    truthfully reports `not_running`. That is the point — it proves the
    redeem ran without asking a process to die for it.
    """
    agents_dir = os.environ.get("IGNIS_AGENTS_DIR")
    if not agents_dir or agents_dir.startswith(os.path.join(REPO, ".voice")):
        res.add("ops-sandboxed", False,
                "IGNIS_AGENTS_DIR is unset or live — refusing to write jobs")
        return
    res.add("ops-sandboxed", True, agents_dir)

    jid = 90000 + secrets.randbelow(9000)
    job = {"id": jid, "agent": "claude", "project": "web-eval",
           "dir": "/tmp", "prompt": "fixture, never runs", "status": "done",
           "perm": "edits", "name": "Rydia", "started": int(time.time()) - 60,
           "updated": int(time.time())}
    os.makedirs(os.path.join(agents_dir, "jobs"), exist_ok=True)
    with open(os.path.join(agents_dir, "jobs", "job-%d.json" % jid), "w") as fh:
        json.dump(job, fh)

    cli = await Client(args.base, args.token).connect()

    async def op(rid, name, op_args=None, confirm=None, timeout=20.0):
        m = {"t": "op", "rid": rid, "op": name, "args": op_args or {}}
        if confirm:
            m["confirm"] = confirm
        await cli.send(m)
        return await cli.wait(
            lambda e: e.get("t") == "op-result" and e.get("rid") == rid,
            timeout, "op-result for %s" % rid)

    try:
        # -- the envelope and the correlation id --------------------------
        r = await op("r1", "projects.list")
        res.add("ops-envelope-round-trip",
                r.get("ok") is True and r.get("op") == "projects.list"
                and isinstance(r.get("data"), dict) and "error" not in r,
                "ok/op/data present, error absent: %s"
                % json.dumps(r)[:90])

        # Two in flight at once is the reason `rid` exists at all: with
        # twenty ops and a page that can fire several, a result has to say
        # which request it answers.
        await cli.send({"t": "op", "rid": "rA", "op": "projects.list",
                        "args": {}})
        await cli.send({"t": "op", "rid": "rB", "op": "status.facts",
                        "args": {}})
        a = await cli.wait(lambda e: e.get("rid") == "rA", 20, "rA")
        b = await cli.wait(lambda e: e.get("rid") == "rB", 20, "rB")
        res.add("ops-rid-echoed-verbatim",
                a.get("op") == "projects.list" and b.get("op") == "status.facts",
                "rA->%s rB->%s" % (a.get("op"), b.get("op")))

        # A refusal is an op-result, never a `{"t":"error"}`. A page that has
        # to parse two shapes to learn what happened will parse one of them.
        nerr = len(cli.find("error"))
        r = await op("r2", "no.such.op")
        res.add("ops-unknown-op-is-a-result",
                r.get("ok") is False
                and r["error"]["code"] == "bad_args"
                and len(cli.find("error")) == nerr,
                "code=%s, no {\"t\":\"error\"} raised" % r["error"]["code"])

        await cli.send({"t": "op", "op": "projects.list", "args": {}})
        r = await cli.wait(
            lambda e: e.get("t") == "op-result" and e.get("rid") is None,
            10, "rid-less refusal")
        res.add("ops-rid-required", r["error"]["code"] == "bad_args",
                "%s: %s" % (r["error"]["code"], r["error"]["message"]))

        # -- ctx.caller is genuinely "ui" ---------------------------------
        # The whole point of executing in-process. Until Phase 3 the board
        # reached its verbs by spawning the controller, so every row action
        # was logged as "cli" however it arrived.
        line = ""
        if args.log:
            for _ in range(20):
                try:
                    with open(args.log) as fh:
                        hits = [ln for ln in fh
                                if "op projects.list from ui" in ln]
                except OSError:
                    hits = []
                if hits:
                    line = hits[-1].strip()
                    break
                await asyncio.sleep(0.1)
        res.add("ops-caller-is-ui", bool(line),
                line[-70:] if line else "no 'from ui' invocation in the log")

        # -- a job is not a session (drift #23) ---------------------------
        r = await op("r3", "session.private",
                     {"session": {"kind": "job", "id": str(jid)},
                      "on": True})
        res.add("ops-job-is-not-a-session",
                r.get("ok") is False and r["error"]["code"] == "bad_args",
                "%s: %s" % (r["error"]["code"], r["error"]["message"]))

        # -- the board's own gate on job.stop ------------------------------
        focus = os.path.join(agents_dir, "focus.json")
        with contextlib.suppress(OSError):
            os.unlink(focus)
        r = await op("r4", "job.stop", {"job_id": jid})
        armed = r.get("confirm") or {}
        res.add("ops-ui-gated-op-arms-and-does-nothing",
                r.get("ok") is False
                and r["error"]["code"] == "needs_confirm"
                and armed.get("id", "").startswith("job.stop:")
                and armed.get("ttl") == 20
                and not os.path.exists(focus),
                "armed %s ttl=%s; job.stop's own side effect (focus) did not "
                "happen" % (armed.get("id", "")[:28], armed.get("ttl")))

        # On disk, not in memory: a server restart must not silently disarm a
        # confirmation the user is holding, which is what the in-memory store
        # this replaced did to every one of them.
        cdir = os.path.join(agents_dir, "confirm")
        recs = os.listdir(cdir) if os.path.isdir(cdir) else []
        res.add("ops-confirm-record-on-disk", bool(recs),
                "%s -> %s" % (cdir, ", ".join(recs[:3]) or "nothing"))

        # Bound to the op AND the args. A mismatch is refused WITHOUT
        # consuming, so a stale click cannot disarm a live confirmation.
        r = await op("r5", "job.stop", {"job_id": jid + 1}, armed.get("id"))
        res.add("ops-token-bound-to-args",
                r["error"]["code"] == "mismatch",
                "a token armed for task %d refused task %d (%s)"
                % (jid, jid + 1, r["error"]["code"]))
        # ...and to the op. `job.focus` is gated by nobody, so this one is
        # about the answer being true rather than about privilege — the op was
        # reachable without a token anyway. Executing it and ignoring the
        # token would tell a caller it had redeemed something it had not, and
        # would leave a moved focus as the only evidence.
        focus_before = os.path.exists(focus)
        r = await op("r6", "job.focus", {"job_id": jid}, armed.get("id"))
        res.add("ops-token-bound-to-op",
                r.get("ok") is False and r["error"]["code"] == "mismatch"
                and os.path.exists(focus) == focus_before,
                "a job.stop token cannot execute job.focus (%s), and did not"
                " execute it anyway" % r["error"]["code"])

        r = await op("r7", "job.stop", {"job_id": jid}, armed.get("id"))
        res.add("ops-mismatch-did-not-consume",
                r.get("ok") is False and r["error"]["code"] == "not_running",
                "the original token still redeemed: %s (the fixture job is "
                "not running, which is why nothing was signalled)"
                % r["error"]["code"])

        r = await op("r8", "job.stop", {"job_id": jid}, armed.get("id"))
        res.add("ops-token-single-use",
                r["error"]["code"] == "nothing_pending",
                "a redeemed token cannot be replayed (%s)"
                % r["error"]["code"])

        # -- the generated capability list --------------------------------
        await cli.send({"t": "ops"})
        cat = await cli.wait(lambda e: e.get("t") == "ops", 10, "catalogue")
        entries = cat.get("catalog") or {}
        shaped = all(isinstance(v.get("args"), dict)
                     and v.get("confirm") in ("none", "token")
                     and "ui" in (v.get("callers") or [])
                     for v in entries.values())
        res.add("ops-catalogue-is-generated",
                len(entries) >= 20 and shaped and "job.stop" in entries,
                "%d ops, every one shaped and invocable from the ui"
                % len(entries))
        # The page builds its controls from this and draws nothing for an op
        # that is not in it, so the ones §3.4 lists have to be here.
        want = ["job.focus", "job.stop", "job.read", "job.diff", "job.undo",
                "job.send", "job.dispatch", "session.private", "session.read",
                "session.send", "session.dismiss", "reminder.list",
                "reminder.create", "reminder.cancel", "voicemode.set",
                "projects.list"]
        missing = [o for o in want if o not in entries]
        res.add("ops-catalogue-covers-the-page", not missing,
                "every control in web-protocol §3.4 has its op"
                if not missing else "missing: %s" % ", ".join(missing))
        # ...and what the dispatch picker's choices are generated from.
        agent_arg = ((entries.get("job.dispatch") or {}).get("args")
                     or {}).get("agent") or {}
        res.add("ops-catalogue-carries-the-enums",
                agent_arg.get("enum") == ["claude", "opencode"],
                "job.dispatch.agent enum = %s" % (agent_arg.get("enum"),))

        # -- the legacy elevation path is gone (§3.5) ---------------------
        # `{"t":"confirm"}` redeemed the `pending.json` singleton through
        # `ignis-ctl.py confirm-id`. Store, verbs, both hand-rolled token
        # derivations and this message went together, because the store held
        # the untracked list an undo deletes from: half a removal leaves an
        # armed confirmation that nothing can redeem.
        nerr = len(cli.find("error"))
        await cli.send({"t": "confirm", "id": "elevation:1:1"})
        e = await cli.wait(lambda ev: ev.get("t") == "error", 10,
                           "refusal of the retired message")
        res.add("ops-legacy-confirm-message-is-gone",
                len(cli.find("error")) > nerr and "unknown" in e.get("msg", ""),
                e.get("msg", "")[:60])
        res.add("ops-no-legacy-pending-file",
                not os.path.exists(os.path.join(agents_dir, "pending.json")),
                "no pending.json singleton under %s" % agents_dir)

        await _pending_cards(res, cli, agents_dir, op)
    finally:
        await cli.close()
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(agents_dir, "jobs", "job-%d.json" % jid))


async def _pending_cards(res, cli, agents_dir, op):
    """Confirmations armed ELSEWHERE, redeemed from the page (§3.5).

    A confirmation armed by voice has no control on the page to ask from —
    the thing that armed it was a sentence spoken at the room — so the server
    lists the armed records and the page redeems one by re-sending its op
    with its token. That re-send is the only route that reaches an op body
    with the record's `captured` blob, which is what makes an undo delete
    exactly the files it saw and an elevation grant `perm:"full"`
    (docs/command-protocol.md §5.4).

    `job.undo` is what this redeems, deliberately: it is the one gated op
    whose execution can be proved without spawning a coding agent or
    signalling a process. It runs against a throwaway git repo in tmpfs.
    """
    import shutil
    import subprocess

    spec = importlib.util.spec_from_file_location(
        "ignis_ops_eval", os.path.join(REPO, "scripts", "ignis_ops.py"))
    ops = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ops)

    # /dev/shm, never the repo disk: ntfs3, and this churns a git index.
    repo = os.path.join("/dev/shm", "ignis-web-eval-undo-%s"
                        % secrets.token_hex(4))
    os.makedirs(repo)
    jid = 91000 + secrets.randbelow(900)
    try:
        def git(*a):
            subprocess.run(["git", "-C", repo] + list(a),
                           capture_output=True, timeout=30)
        git("init", "-q")
        with open(os.path.join(repo, "kept.txt"), "w") as fh:
            fh.write("hello\n")
        git("add", "-A")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i")
        await asyncio.sleep(1.1)          # a commit inside the job's window
        started = int(time.time())        # would be `has_commits`
        with open(os.path.join(repo, "kept.txt"), "w") as fh:
            fh.write("vandalised\n")
        with open(os.path.join(repo, "gone.txt"), "w") as fh:
            fh.write("new\n")
        job = {"id": jid, "agent": "claude", "project": "web-eval",
               "dir": repo, "prompt": "fixture", "status": "done",
               "perm": "edits", "name": "Rydia", "started": started,
               "updated": started}
        with open(os.path.join(agents_dir, "jobs",
                               "job-%d.json" % jid), "w") as fh:
            json.dump(job, fh)

        # Armed as VOICE, in this process but through the real arming path —
        # every guard, the capture, the token derivation.
        seen = len(cli.find("pending"))
        env = ops.execute("job.undo", {"job_id": jid},
                          ops.Ctx(caller="voice"))
        armed = (env.get("confirm") or {}).get("id", "")
        res.add("pending-voice-arms-a-record",
                env.get("ok") is False
                and env["error"]["code"] == "needs_confirm"
                and armed.startswith("job.undo:"),
                "armed %s" % armed[:28])

        # The server's own tick is what notices a record armed in another
        # process; there is nothing to wake it.
        deadline = time.monotonic() + 20
        card = None
        while time.monotonic() < deadline:
            for ev in cli.find("pending")[seen:]:
                for c in ev.get("cards") or []:
                    if c.get("id") == armed:
                        card = c
            if card:
                break
            await asyncio.sleep(0.2)
        res.add("pending-card-reaches-the-page", card is not None,
                "the page is told about a confirmation it did not arm"
                if card else "no {\"t\":\"pending\"} card within 20s")
        if card is None:
            return
        res.add("pending-card-carries-its-redeem",
                card.get("op") == "job.undo"
                and card.get("args") == {"job_id": jid}
                and card.get("kind") == "undo"
                and (card.get("summary") or {}).get("total") == 2,
                "op/args/summary present, so a re-send can be byte-identical")

        # A file created while the user was deciding must survive: the redeem
        # deletes exactly what was captured, never a blind `git clean`.
        with open(os.path.join(repo, "while-deciding.txt"), "w") as fh:
            fh.write("mine\n")

        r = await op("p1", card["op"], card["args"], card["id"], timeout=40)
        restored = open(os.path.join(repo, "kept.txt")).read().strip()
        res.add("pending-redeem-is-the-op-re-sent",
                r.get("ok") is True and r["data"]["now"] == "undone"
                and restored == "hello"
                and not os.path.exists(os.path.join(repo, "gone.txt"))
                and os.path.exists(os.path.join(repo,
                                                "while-deciding.txt")),
                "captured state reached the body: 1 restored, 1 removed, the "
                "file created during the window kept")

        r = await op("p2", card["op"], card["args"], card["id"], timeout=40)
        res.add("pending-token-single-use",
                r.get("ok") is False
                and r["error"]["code"] == "nothing_pending",
                "a redeemed card cannot be replayed (%s)"
                % r["error"]["code"])

        # ...and the card goes away by itself, because the server sends the
        # SET. The singleton this replaced had no way to say "that one is
        # gone", so a superseded Confirm button sat there looking live.
        deadline = time.monotonic() + 20
        cleared = False
        while time.monotonic() < deadline:
            last = cli.find("pending")[-1]
            if all(c.get("id") != armed for c in last.get("cards") or []):
                cleared = True
                break
            await asyncio.sleep(0.2)
        res.add("pending-card-clears-itself", cleared,
                "the redeemed card is out of the broadcast set"
                if cleared else "the card is still being advertised")

        # A confirmation the UI armed for itself is NOT a card: the control
        # that armed it asks in place, and one single-use token with two
        # buttons is a button that always loses.
        r = await op("p3", "session.dismiss",
                     {"session": {"kind": "claude",
                                  "id": "web-eval-not-a-card"}})
        ui_id = (r.get("confirm") or {}).get("id", "")
        # Longer than one agent-overview tick (IGNIS_WEB_AGENTS_POLL, 4 s),
        # which is what would broadcast a changed set if this were one.
        await asyncio.sleep(6.0)
        last = cli.find("pending")[-1]
        res.add("pending-omits-ui-armed-confirmations",
                bool(ui_id) and all(c.get("id") != ui_id
                                    for c in last.get("cards") or []),
                "the row asks in place; no second button for %s"
                % ui_id[:28])
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(agents_dir, "jobs", "job-%d.json" % jid))


async def suite_security(args, res):
    """127.0.0.1 is not a trust boundary in a browser. Every one of these is
    a request a hostile page (or a local process) can actually make, and
    this server dispatches coding agents."""
    base = args.base
    bad_host = "evil.example.com:8787"
    bad_origin = "http://evil.example.com"
    good_origin = "http://%s" % base
    wrong_token = "0" * len(args.token)

    # -- HTTP -------------------------------------------------------------
    status, _ = await http(base, "GET", "/healthz")
    res.add("sec-http-baseline", status == 200, "GET /healthz -> %s" % status)

    status, _ = await http(base, "GET", "/healthz", host_hdr=bad_host)
    res.add("sec-http-bad-host", status == 403,
            "Host: %s -> %s (want 403)" % (bad_host, status))

    status, _ = await http(base, "GET", "/", origin=bad_origin)
    res.add("sec-http-bad-origin", status == 403,
            "Origin: %s -> %s (want 403)" % (bad_origin, status))

    status, _ = await http(base, "POST", "/speak", body={"text": "unauthorised"})
    res.add("sec-speak-no-token", status == 403,
            "POST /speak without a token -> %s (want 403)" % status)

    status, _ = await http(base, "POST", "/speak", token=wrong_token,
                           body={"text": "unauthorised"})
    res.add("sec-speak-wrong-token", status == 403,
            "POST /speak with a wrong token -> %s (want 403)" % status)

    status, _ = await http(base, "POST", "/speak", token=args.token,
                           origin=bad_origin, body={"text": "unauthorised"})
    res.add("sec-speak-hostile-origin", status == 403,
            "valid token + Origin %s -> %s (want 403)" % (bad_origin, status))

    status, _ = await http(base, "POST", "/speak", token=args.token,
                           host_hdr=bad_host, body={"text": "unauthorised"})
    res.add("sec-speak-bad-host", status == 403,
            "valid token + Host %s -> %s (want 403)" % (bad_host, status))

    # Control: the token really is the thing that opens the door. With no
    # session this is dropped rather than spoken, so nothing is uttered.
    status, body = await http(base, "POST", "/speak", token=args.token,
                              origin=good_origin,
                              body={"text": "security control, dropped",
                                    "source": "web-eval"})
    res.add("sec-speak-good-token", status in (200, 202),
            "valid token + Origin %s -> %s %s"
            % (good_origin, status, (body or b"")[:50].decode(errors="replace")))

    # -- WebSocket upgrade -------------------------------------------------
    status = await ws_handshake(base, token=args.token, origin=good_origin)
    res.add("sec-ws-baseline", status == 101,
            "valid upgrade -> %s (want 101)" % status)

    status = await ws_handshake(base, token=args.token, origin=good_origin,
                                host_hdr=bad_host)
    res.add("sec-ws-bad-host", status != 101,
            "Host: %s -> %s (want a rejection)" % (bad_host, status))

    status = await ws_handshake(base, token=args.token, origin=bad_origin)
    res.add("sec-ws-hostile-origin", status != 101,
            "Origin: %s -> %s (want a rejection)" % (bad_origin, status))

    status = await ws_handshake(base, token=None, origin=good_origin)
    res.add("sec-ws-no-token", status != 101,
            "no token -> %s (want a rejection)" % status)

    status = await ws_handshake(base, token=wrong_token, origin=good_origin)
    res.add("sec-ws-wrong-token", status != 101,
            "wrong token -> %s (want a rejection)" % status)


BARGE_TEXT = ("This is a barge in latency probe, and I shall keep talking "
              "for a good while so that there is ample audio in flight to "
              "interrupt, which is precisely the point of the exercise.")


async def suite_bargein(args, res):
    """Barge-in latency, measured (protocol section 7).

    Real synthesis from the SNAC daemon into this socket — no PC speaker is
    involved, the browser owns playback now. Two numbers matter: how long
    `{"t":"flush"}` takes to arrive after `{"t":"cancel"}`, and how much
    audio the client is holding when it does (that buffer is the rest of
    the flush-to-silence latency, and section 3 targets ~150 ms)."""
    cli = await Client(args.base, args.token).connect()
    try:
        t_post = time.monotonic()
        status, body = await http(args.base, "POST", "/speak", token=args.token,
                                  body={"text": BARGE_TEXT, "source": "web-eval"})
        if status != 202:
            res.add("bargein-queued", False, "POST /speak -> %s %s"
                    % (status, (body or b"")[:80].decode(errors="replace")))
            return
        res.add("bargein-queued", True, "POST /speak -> 202 in %.0f ms"
                % (1000 * (time.monotonic() - t_post)))

        try:
            await cli.wait_audio(args.snac_timeout, "first TTS frame")
        except Timeout as e:
            res.add("bargein-audio-arrives", False, str(e))
            return
        t_first = cli.audio[0][0]
        res.add("bargein-audio-arrives", True,
                "first PCM frame %.2fs after the POST" % (t_first - t_post))

        # Let real audio accumulate so the cancel lands mid-utterance.
        await asyncio.sleep(args.bargein_listen)
        heard_s = cli.audio_bytes() / 2.0 / SNAC_RATE
        elapsed = time.monotonic() - t_first
        lead_ms = 1000 * (heard_s - elapsed)
        # Peak, not just the value at cancel time: the pacing loop in
        # speak_one only sleeps once the lead exceeds IGNIS_WEB_LEAD, so the
        # buffer sawtooths up by one whole SNAC chunk each time. The peak is
        # what a barge-in at the worst moment would throw away.
        peak_ms, run_s, chunk_ms = 0.0, 0.0, 0.0
        for ts, n in cli.audio:
            run_s += n / 2.0 / SNAC_RATE
            chunk_ms = max(chunk_ms, 1000 * n / 2.0 / SNAC_RATE)
            peak_ms = max(peak_ms, 1000 * (run_s - (ts - t_first)))

        t_cancel = time.monotonic()
        await cli.send({"t": "cancel"})
        try:
            await cli.wait(lambda e: e.get("t") == "flush", 10, "flush")
        except Timeout as e:
            res.add("bargein-flush-latency", False, str(e))
            return
        t_flush = cli.hit_time
        flush_ms = 1000 * (t_flush - t_cancel)
        res.add("bargein-flush-latency", flush_ms <= args.max_flush_ms,
                "%.1f ms from {\"t\":\"cancel\"} to {\"t\":\"flush\"} "
                "(limit %.0f ms)" % (flush_ms, args.max_flush_ms))

        # Silence really has to be silence: any PCM after the flush is audio
        # the page has already been told to throw away, and would be played
        # over the user.
        await asyncio.sleep(args.bargein_drain)
        after = cli.audio_bytes(since=t_flush)
        res.add("bargein-silence-after-flush", after == 0,
                "0 bytes in the %.1fs after the flush" % args.bargein_drain
                if after == 0 else
                "%d PCM bytes (%.0f ms of audio) arrived AFTER the flush"
                % (after, 1000 * after / 2.0 / SNAC_RATE))

        # The other half of the story. The flush itself is instant, but the
        # audio already in the client's ring buffer is speech the user has
        # effectively "heard as pending" and now loses. Protocol section 3
        # targets ~150 ms; the pacing loop in speak_one only sleeps once the
        # lead exceeds IGNIS_WEB_LEAD, so the steady state is that lead plus
        # up to one SNAC chunk. The ceiling here is a regression bound (drop
        # the pacing entirely and this becomes the whole utterance), not the
        # target — read the number, not just the verdict.
        res.add("bargein-buffer-lead", peak_ms <= args.max_lead_ms,
                "%.0f ms held at cancel, %.0f ms peak (%.2f s received in "
                "%.2f s elapsed; biggest SNAC chunk %.0f ms; target ~150 ms, "
                "IGNIS_WEB_LEAD=%s, regression ceiling %.0f ms)"
                % (lead_ms, peak_ms, heard_s, elapsed, chunk_ms,
                   os.environ.get("IGNIS_WEB_LEAD", "0.25"), args.max_lead_ms))

        res.add("bargein-no-audio-end", not cli.find("audio_end"),
                "no audio_end for a cancelled utterance"
                if not cli.find("audio_end") else
                "server reported audio_end for an utterance it cancelled")
    finally:
        await cli.close()

    # The two triggers a real user actually pulls. `{"t":"cancel"}` above is
    # the explicit "be quiet" button; these are the ones section 7 is really
    # about — pressing the talk key, and simply talking over him.
    await _bargein_trigger(
        args, res, "bargein-ptt-press-cancels", mode="ptt",
        trigger=lambda cli: cli.send({"t": "ptt", "on": True}),
        note="pressing push-to-talk while he is speaking")

    pcm = load_pcm16(os.path.join(CLIP_DIR, "clip%02d.wav" % args.ptt_clip))
    await _bargein_trigger(
        args, res, "bargein-speech-onset-cancels", mode="openmic",
        # 1x realtime, not args.speed: this assertion reports a latency, and
        # feeding faster than a browser would flatter it.
        trigger=lambda cli: cli.stream(pcm[:CHUNK * 40], 1.0),
        note="open mic, real speech over the top at 1x — the segmenter's "
             "speech_start must fire on the onset frame")


async def _bargein_trigger(args, res, name, mode, trigger, note):
    """Start an utterance, wait until it is audibly streaming, then pull
    `trigger` and require a flush with no audio behind it."""
    cli = await Client(args.base, args.token, mode=mode).connect()
    try:
        status, _ = await http(args.base, "POST", "/speak", token=args.token,
                               body={"text": BARGE_TEXT, "source": "web-eval"})
        if status != 202:
            res.add(name, False, "POST /speak -> %s" % status)
            return
        try:
            await cli.wait_audio(args.snac_timeout, "first TTS frame")
        except Timeout as e:
            res.add(name, False, str(e))
            return
        await asyncio.sleep(args.bargein_listen)
        t0 = time.monotonic()
        await trigger(cli)
        try:
            await cli.wait(lambda e: e.get("t") == "flush", 15, "flush")
        except Timeout as e:
            res.add(name, False, "%s: %s" % (note, e))
            return
        t_flush = cli.hit_time
        await asyncio.sleep(args.bargein_drain)
        after = cli.audio_bytes(since=t_flush)
        res.add(name, after == 0,
                "%s -> flush after %.0f ms, %s"
                % (note, 1000 * (t_flush - t0),
                   "silence" if after == 0 else
                   "%d PCM bytes still arrived" % after))
    finally:
        # Leave nothing generating on the GPU for the next assertion.
        with contextlib.suppress(Exception):
            await cli.send({"t": "cancel"})
            await asyncio.sleep(0.2)
        await cli.close()


TTL_KEEP = ("A first utterance, deliberately unhurried, so that the second "
            "one has time to go stale while it waits its turn in the queue.")


async def suite_ttl(args, res):
    """An over-age queued utterance is dropped, not spoken late.

    This is `agentspeak --ttl` semantics moved onto the server's queue
    (migration section 5.6): filler that waited longer than its TTL is worse
    than silence. Aged genuinely — the second POST really does sit behind
    the first one's synthesis for longer than its TTL."""
    nonce = "ttlprobe%s" % secrets.token_hex(3)
    cli = await Client(args.base, args.token).connect()
    try:
        status, _ = await http(args.base, "POST", "/speak", token=args.token,
                               body={"text": TTL_KEEP, "source": "web-eval"})
        if status != 202:
            res.add("ttl-first-queued", False, "POST /speak -> %s" % status)
            return
        try:
            await cli.wait_audio(args.snac_timeout, "first TTS frame")
        except Timeout as e:
            res.add("ttl-first-queued", False, str(e))
            return
        res.add("ttl-first-queued", True,
                "the queue is busy synthesising the first utterance")

        status, _ = await http(args.base, "POST", "/speak", token=args.token,
                               body={"text": "%s stale filler that must "
                                             "never be spoken" % nonce,
                                     "ttl": args.ttl, "source": "web-eval"})
        res.add("ttl-second-queued", status == 202,
                "POST /speak ttl=%ds -> %s" % (args.ttl, status))
        queued_at = time.monotonic()

        try:
            await cli.wait(lambda e: e.get("t") == "audio_end",
                           args.snac_timeout, "audio_end for the first utterance")
        except Timeout as e:
            res.add("ttl-dropped-not-spoken", False, str(e))
            return
        waited = time.monotonic() - queued_at
        mark = cli.audio_bytes()
        end_t = time.monotonic()
        await asyncio.sleep(args.ttl_drain)

        res.add("ttl-aged-past-limit", waited > args.ttl,
                "the second utterance waited %.1fs behind the first "
                "(ttl=%ds)" % (waited, args.ttl))
        after = cli.audio_bytes(since=end_t)
        res.add("ttl-dropped-not-spoken", after == 0 and len(cli.find("audio_end")) == 1,
                "no audio in the %.1fs after the first utterance ended"
                % args.ttl_drain
                if after == 0 else
                "%d PCM bytes arrived — the stale utterance was spoken late"
                % after)

        if args.log and os.path.exists(args.log):
            tail = open(args.log, errors="replace").read()[-20000:]
            hit = [ln for ln in tail.splitlines()
                   if "dropped (ttl" in ln and nonce in ln]
            res.add("ttl-drop-logged", bool(hit),
                    hit[-1].strip()[-110:] if hit else
                    "no 'speak: dropped (ttl ...)' line naming %s in %s"
                    % (nonce, args.log))
        # Silence is the whole point, but assert we did not just lose the
        # first utterance too: it must have really played.
        res.add("ttl-first-really-spoke", mark > 0,
                "%.1f s of PCM delivered for the first utterance"
                % (mark / 2.0 / SNAC_RATE))
    finally:
        await cli.close()


# -------------------------------------------------------------- standalone

async def run_hold(args):
    """Hold one live session open and idle (`--hold SECONDS`).

    Nothing asserts here: this exists so a shell test — or a human — can
    exercise everything that is gated on "a page is open" (the presence
    flag, `_speak_raw`'s web sink, `agentspeak`) without a browser. Received
    audio is counted and discarded."""
    cli = await Client(args.base, args.token).connect()
    eprint("holding a session for %.0fs (%s)" % (args.hold, cli.base))
    try:
        deadline = time.monotonic() + args.hold
        while time.monotonic() < deadline:
            await asyncio.sleep(min(15.0, max(0.1, deadline - time.monotonic())))
            with contextlib.suppress(Exception):
                await cli.send({"t": "ping"})
        eprint("held session done: %d events, %d PCM bytes"
               % (len(cli.events), cli.audio_bytes()))
    finally:
        await cli.close()


async def run_one(args, res):
    """`--wav FILE --expect "text"` — one clip, one assertion."""
    ref = args.expect
    low = (ref or "").lower()
    if not args.i_know_this_dispatches:
        for bad in FORBIDDEN:
            if bad in low:
                sys.exit("refusing to replay %r: it contains %r, and this "
                         "server really dispatches coding agents. Pass "
                         "--i-know-this-dispatches to override."
                         % (args.wav, bad))
    pcm = load_pcm16(args.wav)
    cli = await Client(args.base, args.token).connect()
    try:
        eprint("streaming %s (%.2f s, %d frames) at %s"
               % (args.wav, len(pcm) / SR, len(pcm) // CHUNK,
                  "%gx realtime" % args.speed if args.speed else "full speed"))
        await cli.utter(pcm, args.speed, args.settle)
        try:
            ev = await cli.wait(lambda e: e.get("t") == "transcript",
                                args.stt_timeout, "transcript")
        except Timeout as e:
            res.add("roundtrip", False, str(e))
            return
        heard = ev.get("text") or ""
        if ref is None:
            res.add("roundtrip", bool(heard.strip()),
                    "heard=%r conf=%s" % (heard, ev.get("conf")))
            return
        w, nref, nhyp = score(ref, heard)
        same = nref.replace(" ", "") == nhyp.replace(" ", "")
        res.add("roundtrip", same or w <= args.max_wer,
                "wer=%.0f%%%s (limit %.0f%%) conf=%s expected=%r heard=%r"
                % (100 * w, " (spacing only)" if same and w else "",
                   100 * args.max_wer, ev.get("conf"), nref, nhyp))
    finally:
        await cli.close()


async def suite_verdict(args, res):
    """Every transcript gets a verdict, and a gated one says so
    (docs/web-protocol.md §5.1).

    The gates themselves belong to validate-ignis.sh, against the real
    heuristic. What belongs HERE is the property the browser depends on and
    that no unit test can see: silence from the controller arrives at the page
    ATTRIBUTED, and attributed to the right line. Before this existed, a
    discarded hallucination and a sentence Ignis was still thinking about
    looked identical in the transcript — which is how two Whisper artifacts at
    conf -1.23/-1.37 came to sit in akhil's log on 2026-08-08 as though they
    had been heard.

    Both sentences go in the same connection and the noisy one FIRST, so a
    server that simply marked the most recent transcript would fail here
    rather than pass by luck.
    """
    cli = await Client(args.base, args.token).connect()
    try:
        await cli.send({"t": "text", "body": "STUBNOISE rhubarb rhubarb"})
        v1 = await cli.wait(lambda e: e.get("t") == "verdict", 20.0,
                            what="verdict for the gated line")
        t1 = [e for e in cli.find("transcript")
              if "STUBNOISE" in (e.get("text") or "")]
        res.add("verdict-transcript-has-id",
                bool(t1) and isinstance(t1[0].get("id"), str),
                "transcript id=%r" % (t1[0].get("id") if t1 else None))
        res.add("verdict-noise-is-attributed",
                v1.get("verdict") == "noise",
                "verdict=%r detail=%r" % (v1.get("verdict"), v1.get("detail")))
        res.add("verdict-correlates-with-its-line",
                bool(t1) and v1.get("id") == t1[0].get("id"),
                "verdict id=%r, transcript id=%r"
                % (v1.get("id"), t1[0].get("id") if t1 else None))
        # The detail is prose for a tooltip; all the page may rely on is that
        # it survived the trip. Parsing it is forbidden by §5.1, so this only
        # asserts it is carried, not what it says.
        res.add("verdict-detail-carried",
                bool((v1.get("detail") or "").strip()),
                "detail=%r" % v1.get("detail"))

        # ...and an ordinary command is answered, with a verdict of its own.
        # A page that only ever hears about failures cannot tell "judged
        # fine" from "not judged yet".
        await cli.send({"t": "text", "body": "status report"})
        v2 = await cli.wait(
            lambda e: e.get("t") == "verdict" and e.get("id") != v1.get("id"),
            20.0, what="verdict for the answered line")
        res.add("verdict-answered-when-replied",
                v2.get("verdict") == "answered",
                "verdict=%r" % v2.get("verdict"))

        # The sentinel is a protocol message, not a diagnostic: it must not
        # also reach the user as an error line.
        leaked = [e for e in cli.find("error") + cli.find("log")
                  if "IGNIS-VERDICT" in json.dumps(e)]
        res.add("verdict-prefix-not-leaked-to-ui", not leaked,
                "%d message(s) carried the raw sentinel" % len(leaked))
    finally:
        await cli.close()


# ------------------------------------------------------------------- entry

# Ordered by the coverage areas, and
# cheapest-first: the two that need the GPU-backed SNAC daemon come last.
SUITES = {"audio": suite_audio, "ptt": suite_ptt, "presence": suite_presence,
          "ops": suite_ops, "rowops": suite_rowops, "verdict": suite_verdict,
          "security": suite_security, "bargein": suite_bargein,
          "ttl": suite_ttl, "voiceprint": suite_voiceprint}
ALL_SUITES = ["audio", "ptt", "presence", "ops", "rowops", "verdict",
              "security", "bargein", "ttl", "voiceprint"]


def read_token(path):
    try:
        tok = open(path).read().strip()
    except OSError as e:
        sys.exit("cannot read the session token (%s). Start the server once, "
                 "or pass --token." % e)
    if len(tok) < 32:
        sys.exit("token in %s looks wrong (%d chars)" % (path, len(tok)))
    return tok


def parse_args(argv):
    ap = argparse.ArgumentParser(
        prog="web-eval.py",
        description="Headless WebSocket client for scripts/ignis-web.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="suites: " + ", ".join(ALL_SUITES) + ", all")
    ap.add_argument("--host", default=os.environ.get("IGNIS_WEB_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("IGNIS_WEB_PORT", "8787")))
    ap.add_argument("--token", default=None,
                    help="default: read ~/.config/voicemode/web-token")
    ap.add_argument("--wav", help="stream this WAV through a PTT window")
    ap.add_argument("--expect", help="the transcript --wav should produce")
    ap.add_argument("--suite", action="append", default=[],
                    help="run a built-in suite (repeatable, or 'all')")
    ap.add_argument("--log", default=os.environ.get("IGNIS_WEB_LOG"),
                    help="server log, for assertions that read it (ttl)")
    ap.add_argument("--speed", type=float, default=DEFAULT_SPEED,
                    help="mic pacing as a multiple of realtime; 0 = flat out "
                         "(default %g; a browser is 1)" % DEFAULT_SPEED)
    ap.add_argument("--settle", type=float, default=DEFAULT_SETTLE,
                    help="pause between the last frame and the PTT release "
                         "(default %g s)" % DEFAULT_SETTLE)
    ap.add_argument("--max-wer", type=float, default=0.35,
                    help="per-clip WER ceiling (default 0.35)")
    ap.add_argument("--max-corpus-wer", type=float, default=0.20,
                    help="mean WER budget across the clips (default 0.20)")
    ap.add_argument("--stt-timeout", type=float, default=90.0)
    ap.add_argument("--snac-timeout", type=float, default=150.0,
                    help="TTS can be a cold start (container + model)")
    ap.add_argument("--ptt-clip", type=int, default=5)
    ap.add_argument("--ptt-quiet", type=float, default=6.0,
                    help="how long to wait for a transcript that must not come")
    ap.add_argument("--bargein-listen", type=float, default=1.5)
    ap.add_argument("--bargein-drain", type=float, default=2.0)
    ap.add_argument("--max-flush-ms", type=float, default=250.0)
    ap.add_argument("--max-lead-ms", type=float, default=1400.0,
                    help="regression ceiling on the peak client buffer "
                         "(default 1400 ms: IGNIS_WEB_LEAD plus one SNAC chunk)")
    ap.add_argument("--ttl", type=int, default=1)
    ap.add_argument("--ttl-drain", type=float, default=3.0)
    ap.add_argument("--hold", type=float, default=0.0,
                    help="hold one idle session open for N seconds and exit; "
                         "makes everything gated on \"a page is open\" "
                         "testable without a browser")
    ap.add_argument("--i-know-this-dispatches", action="store_true",
                    help="allow --expect text that looks like a dispatch or "
                         "an elevation. Do not use on a live machine.")
    args = ap.parse_args(argv)
    args.base = "%s:%d" % (args.host, args.port)
    args.token = args.token or read_token(TOKEN_FILE)
    if not args.wav and not args.suite and not args.hold:
        ap.error("give --wav, --suite or --hold")
    return args


async def amain(args):
    res = Results()
    if args.hold:
        await run_hold(args)
        return 0
    if args.wav:
        await run_one(args, res)
    names = []
    for s in args.suite:
        names.extend(ALL_SUITES if s == "all" else [s])
    for name in names:
        if name not in SUITES:
            sys.exit("unknown suite %r (have: %s)"
                     % (name, ", ".join(ALL_SUITES) + ", all"))
        eprint("== suite: %s" % name)
        try:
            await SUITES[name](args, res)
        except Timeout as e:
            res.add("%s-suite" % name, False, "aborted: %s" % e)
        except Exception as e:
            res.add("%s-suite" % name, False, "crashed: %r" % e)
    if res.failed:
        eprint("FAILED: %s" % ", ".join(res.failed))
    return 1 if res.failed else 0


def main():
    args = parse_args(sys.argv[1:])
    try:
        return asyncio.run(amain(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
