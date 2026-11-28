#!/usr/bin/env python3
"""Ignis web front-end server: the browser owns the mic and the speakers.

Nothing listens and nothing speaks unless a page is open. Both model daemons
speak the length-prefixed JSON protocol in `orpheus/ipc.py` and touch no
audio device, so this server is a second client for their sockets that
talks WebSocket instead of PulseAudio.

    browser ──ws──► segmenter (scripts/ignis_segment.py) ──► STT daemon
                                                              │
                                             scripts/ignis-ctl.py handle
                                                              │
    browser ◄─ws─── SNAC daemon (orpheus/.snac.sock) ◄─ POST /speak

Contract: docs/web-protocol.md. Rationale: docs/architecture.md §3. Change the
contract there first, never in one component only.

Run on the HOST under the project venv (numpy + faster-whisper's bundled
silero for the VAD; it must reach both Unix sockets):

    .venv/bin/python scripts/ignis-web.py            # 127.0.0.1:8787

Load-bearing rules:

1. **Never await the controller on the event loop.** `ignis-ctl.py handle`
   speaks via `agentspeak` -> `_speak_raw` -> `POST /speak` on THIS server,
   so awaiting it on the loop deadlocks. Every subprocess and blocking socket
   call runs in a thread pool, and `POST /speak` returns before synthesis.
   The loop also paces 40 ms TTS slices, so any blocking call is audible.

2. **Scratch WAVs live in /dev/shm, never under the repo.** Concurrent
   writes/truncates on ntfs3 wedge processes in D-state; /dev/shm is RAM and
   visible inside the distrobox container, which the STT daemon needs.

3. **The SNAC daemon is single-threaded and serves one `speak` per
   connection** (`orpheus/speak.py`, serve). One speech worker owns it; two
   concurrent speak connections would deadlock its accept loop.

4. **Logs rotate by rename, never by truncate** (ntfs3).

Env overrides:
  IGNIS_WEB_PORT / IGNIS_WEB_HOST   bind (default 127.0.0.1:8787)
  IGNIS_WEB_ORIGINS                 comma-separated extra allowed origins
  IGNIS_WEB_HOSTS                   comma-separated extra allowed Host values
  IGNIS_WEB_LOG                     log path (default .voice/web.log)
  IGNIS_WEB_LEAD                    playback lead in seconds (default 0.25)
  IGNIS_WEB_SLICE                   TTS forward slice, seconds (default 0.04)
  IGNIS_WEB_DUCK                    0 = don't duck other PC audio while speaking
  IGNIS_WEB_IDLE_DEAD               seconds of client silence before reaping
  IGNIS_WEB_RELEASE_GPU             0 = keep the models resident when the last
                                    tab closes (default: release immediately)
"""

import argparse
import asyncio
import base64
import contextlib
import hmac
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse,
                               Response)

REPO = "/home/akhil/tts-amd"
sys.path.insert(0, os.path.join(REPO, "orpheus"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
from ipc import sock_recv_json, sock_send_json  # noqa: E402
# The hands-free listener's tuned VAD state machine (hysteresis, 512 ms
# preroll, min-segment retry). Import it; never re-implement it.
from ignis_segment import CHUNK, SR, Segmenter  # noqa: E402
import ignis_voiceprint  # noqa: E402
# The same registry/job readers as the spoken status report, so the panel
# can never disagree with what he says out loud.
import ignis_agents  # noqa: E402
# The command layer: every state-changing action runs through
# ignis_ops.execute(). Stdlib-only, so this venv python and the controller's
# system python share it.
import ignis_ops  # noqa: E402

VOICE = os.path.join(REPO, ".voice")
WEB_DIR = os.path.join(REPO, "web")
LOG = os.environ.get("IGNIS_WEB_LOG", os.path.join(VOICE, "web.log"))
STT_SOCK = os.path.join(REPO, "orpheus", ".stt.sock")
SNAC_SOCK = os.path.join(REPO, "orpheus", ".snac.sock")
SNAC_LOG = os.path.join(REPO, "orpheus", ".snac-daemon.log")
EPOCH_FILE = os.path.join(VOICE, "speak-epoch")
CONFIG_DIR = os.path.expanduser("~/.config/voicemode")
TOKEN_FILE = os.path.join(CONFIG_DIR, "web-token")
ENABLED_FLAG = os.path.join(CONFIG_DIR, "enabled")
# tmpfs, shared host <-> container. See module docstring rule 2.
SHM_DIR = "/dev/shm/ignis-web"
CTL = os.path.join(REPO, "scripts", "ignis-ctl.py")
# Mirrors ignis-ctl.py's VERDICT_PREFIX: a wire constant (the controller is a
# subprocess on another python), kept in step by `verdict-prefix-agrees` in
# validate-web.sh. docs/web-protocol.md §5.1.
VERDICT_PREFIX = "IGNIS-VERDICT:"
AGENTS_DIR = os.environ.get("IGNIS_AGENTS_DIR", os.path.join(VOICE, "agents"))

HOST = os.environ.get("IGNIS_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("IGNIS_WEB_PORT", "8787"))

SNAC_RATE = 24000                # SNAC's native rate (orpheus/speak.py)
FRAMES_PER_CHUNK = 10
# Pace TTS sends to about realtime. SNAC runs faster than realtime, and audio
# already buffered in the client is lost on barge-in. Keep the client's ring
# buffer near its 150 ms target plus a small jitter lead.
SPEAK_LEAD_S = float(os.environ.get("IGNIS_WEB_LEAD", "0.25"))
# Forwarding unit. A SNAC chunk can hold ~850 ms of audio, too coarse to pace
# against SPEAK_LEAD_S; 40 ms slices (25 WS frames/s) keep the lead in check.
SPEAK_SLICE_S = float(os.environ.get("IGNIS_WEB_SLICE", "0.04"))
SPEAK_SLICE_BYTES = max(2, int(SPEAK_SLICE_S * SNAC_RATE)) * 2
SPEAK_TEXT_MAX = 4000
SPEECH_Q_MAX = 32
# ~6.4 s of mic audio in flight. If the pump ever falls this far behind, the
# audio is stale anyway — drop the oldest rather than grow without bound.
AUDIO_Q_MAX = 200
OUT_Q_MAX = 512
# Client silence (no ping, no audio) before the session is reaped: the second
# defence against half-open sockets, after uvicorn's ws ping/pong.
IDLE_DEAD_S = float(os.environ.get("IGNIS_WEB_IDLE_DEAD", "75"))
REAP_TICK_S = 5.0
# Control markers on the mic queue (str; frames are bytes). Riding the same
# FIFO orders each segmenter event after the audio that preceded it. See
# Session.queue_mic and mic_pump.
MIC_PTT_RELEASE = "ptt-release"
MIC_RESET = "reset"
DUCK = os.environ.get("IGNIS_WEB_DUCK", "1") != "0"
# Release the GPU as soon as the last tab closes (no idle grace; a cold start
# on reconnect is the accepted cost). 0 keeps the models warm.
RELEASE_GPU = os.environ.get("IGNIS_WEB_RELEASE_GPU", "1") != "0"
# SIGTERM grace for the SNAC daemon before SIGKILL. A clean stop takes ~1 s
# (1 s accept-loop poll, then it unlinks its socket); longer means wedged.
SNAC_TERM_WAIT_S = 8.0
# Agent-overview poll (the registry has no change notification). Runs only
# while a tab is open and broadcasts only on change (see agents_watcher).
AGENTS_POLL_S = float(os.environ.get("IGNIS_WEB_AGENTS_POLL", "4"))
# How long the presence flag survives the last tab closing. A refresh or a
# network blink looks exactly like a departure when the socket closes, and
# clearing the flag early silences every producer and loses words for good.
# Not applied to release_gpu_soon(): releasing early only costs a re-warm.
PRESENCE_LINGER_S = float(os.environ.get("IGNIS_WEB_PRESENCE_LINGER", "20"))

# Static assets: web/ only (realpath-checked), harmless extensions only. A
# small superset of the contract's `/app.js` and `/worklet-*.js`.
ASSET_RE = re.compile(r"^[A-Za-z0-9._-]+\.(js|css|map|svg|png|ico|woff2)$")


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


# ------------------------------------------------------------------- security

def load_token():
    """The session token, created on first start (mode 0600, 32 hex chars).

    127.0.0.1 is not a trust boundary in a browser: any page the user visits
    can POST to this port, and this server dispatches coding agents."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    try:
        tok = open(TOKEN_FILE).read().strip()
        if len(tok) >= 32:
            return tok
    except OSError:
        pass
    tok = secrets.token_hex(16)
    # 0600 from the moment it exists — write to a private tmp then rename,
    # so there is no window where the token is world-readable.
    tmp = TOKEN_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    os.replace(tmp, TOKEN_FILE)
    log("created %s" % TOKEN_FILE)
    return tok


TOKEN = ""          # filled in by main()
ALLOWED_HOSTS = set()
ALLOWED_ORIGINS = set()


def init_origins():
    global ALLOWED_HOSTS, ALLOWED_ORIGINS
    ALLOWED_HOSTS = {"localhost:%d" % PORT, "127.0.0.1:%d" % PORT}
    ALLOWED_ORIGINS = {"http://localhost:%d" % PORT,
                       "http://127.0.0.1:%d" % PORT}
    for extra in (os.environ.get("IGNIS_WEB_HOSTS") or "").split(","):
        if extra.strip():
            ALLOWED_HOSTS.add(extra.strip())
    for extra in (os.environ.get("IGNIS_WEB_ORIGINS") or "").split(","):
        if extra.strip():
            ALLOWED_ORIGINS.add(extra.strip())


def host_ok(host):
    """DNS-rebinding defence: a hostile page can make the browser resolve its
    own domain to 127.0.0.1, but it cannot forge the Host header."""
    return bool(host) and host in ALLOWED_HOSTS


def origin_ok(origin):
    # Absent Origin = not a browser request (curl, the _speak_raw shim).
    # Those still need the token; only browsers get the Origin check.
    return origin is None or origin in ALLOWED_ORIGINS


def token_ok(given):
    return bool(given) and hmac.compare_digest(str(given), TOKEN)


# ------------------------------------------------------------------- presence

def presence_set():
    """Create ~/.config/voicemode/enabled, the flag every speech producer
    already honours (agentspeak:68). This makes the Claude hooks, the
    OpenCode plugin, ignis-job.sh and reminders page-aware unchanged.

    Consumers test existence only (`[ -f ]`). The pid inside lets
    presence_reclaim() tell a live server's flag from a dead one's."""
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = "%s.%d.tmp" % (ENABLED_FLAG, os.getpid())
        with open(tmp, "w") as fh:
            fh.write("%d\n" % os.getpid())
        os.replace(tmp, ENABLED_FLAG)
        log("presence: voicemode enabled (a page is open)")
    except OSError as e:
        log("presence: could not create %s: %s" % (ENABLED_FLAG, e))


def presence_clear():
    try:
        os.remove(ENABLED_FLAG)
        log("presence: voicemode disabled (no page open)")
    except FileNotFoundError:
        pass
    except OSError as e:
        log("presence: could not remove %s: %s" % (ENABLED_FLAG, e))


def presence_reclaim():
    """Drop a flag left behind by a server that died without cleaning up.

    lifespan() clears the flag on entry and exit, but neither runs on
    SIGKILL, and a stale flag keeps every hook talking to an empty room.
    Called before presence_clear() at startup so the log tells a crash from
    a restart. The unit's ExecStopPost covers exits systemd observes."""
    try:
        with open(ENABLED_FLAG) as fh:
            pid = int((fh.read().strip() or "0").split()[0])
    except (OSError, ValueError, IndexError):
        return                       # absent, or the old zero-byte format
    if pid <= 0 or pid == os.getpid():
        return
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        log("presence: reclaiming flag left by dead server pid %d" % pid)
        return
    except PermissionError:
        pass                         # alive, just not ours — leave it


def _cancel_presence_clear():
    """Call off a pending teardown. True if there actually was one.

    Reached when a page arrives and at shutdown, so the caller logs why."""
    t = hub.presence_task
    hub.presence_task = None
    if t is not None and not t.done():
        t.cancel()
        return True
    return False


async def _presence_clear_later():
    try:
        await asyncio.sleep(PRESENCE_LINGER_S)
    except asyncio.CancelledError:
        raise
    # Re-check: a cancel and a reconnect can interleave, and the session set
    # is the authority on whether anyone is here.
    if hub.sessions:
        return
    presence_clear()
    hub.presence_task = None


# ------------------------------------------------------- GPU release on close

# One worker, so overlapping teardowns serialise (GPU_LOCK makes the second a
# no-op). Not AUX_POOL: it can be stuck in a 90 s SNAC cold start, and the
# release must not queue behind the daemon it is stopping.
GPU_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gpu")
GPU_LOCK = threading.Lock()


def _snac_daemon_pids():
    """PIDs of the SNAC daemon, matched on argv shape, never with pkill -f.

    `pkill -f` matches its own cmdline and any shell mentioning the string,
    and `speak.py serve` has several host-visible wrappers (dbox.sh,
    distrobox enter, podman exec, sh -c) carrying the same text. Only the
    final python process holds VRAM, so require argv to be exactly
    [<python>, <REPO>/orpheus/speak.py, "serve"] — or orpheus/qtts.py /
    pocket.py, the host-side voices on the same socket. Wrappers start with bash/sh/podman,
    and this server is named neither."""
    want = {os.path.realpath(os.path.join(REPO, "orpheus", f))
            for f in ("speak.py", "qtts.py", "pocket.py")}
    pids = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % entry, "rb") as f:
                argv = [a.decode("utf-8", "replace")
                        for a in f.read().split(b"\0") if a]
        except OSError:
            continue                    # exited, or not ours to read
        if len(argv) != 3 or argv[2] != "serve":
            continue
        if not os.path.basename(argv[0]).startswith("python"):
            continue
        if os.path.realpath(argv[1]) not in want:
            continue
        pids.append(int(entry))
    return pids


def _stop_snac_blocking():
    """SIGTERM the SNAC daemon, SIGKILL only if it will not go.

    On SIGTERM `orpheus/speak.py` leaves its accept loop and unlinks its
    socket, so the next `_ensure_snac_blocking` starts clean."""
    pids = _snac_daemon_pids()
    if not pids:
        return 0
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    t0 = time.time()
    while time.time() - t0 < SNAC_TERM_WAIT_S:
        time.sleep(0.25)
        if not _snac_daemon_pids():
            log("gpu release: SNAC daemon stopped (%s) in %.1fs"
                % (", ".join(str(p) for p in pids), time.time() - t0))
            return len(pids)
    for pid in _snac_daemon_pids():
        log("gpu release: SNAC daemon %d ignored SIGTERM, killing" % pid)
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    return len(pids)


def _release_gpu_blocking():
    """Runs in GPU_POOL. Hand the card back: unload the ollama models AND
    stop the SNAC daemon.

    Both halves are needed: `ollama stop` leaves `speak.py serve` (torch, in
    the container) holding the vocoder on the GPU. `scripts/ignis-gamemode.sh
    do_on` does the same two steps. Both restart on demand.

    Idempotent (GPU_LOCK) and race-safe: the session count is re-read before
    each step, never captured at schedule time, so a reconnect mid-teardown
    aborts it."""
    if not GPU_LOCK.acquire(blocking=False):
        log("gpu release: already in flight, skipping this one")
        return
    try:
        # Re-check at the point of action: a tab may have reconnected, and
        # tearing models down under a live page is worse than keeping them.
        if hub.sessions:
            log("gpu release: aborted — a page reconnected before teardown")
            return
        log("gpu release: last tab closed, freeing the GPU "
            "(IGNIS_WEB_RELEASE_GPU=0 disables this)")
        try:
            p = subprocess.run(
                [os.path.join(REPO, "scripts", "ollama.sh"), "unload"],
                capture_output=True, timeout=120)
            out = (p.stdout or b"").decode(errors="replace").strip()
            log("gpu release: ollama unload -> %s"
                % (out.replace("\n", "; ")[:300] or "no output"))
        except Exception as e:
            log("gpu release: ollama unload failed: %s" % e)
        # Re-check before the SNAC kill, the destructive half; ollama simply
        # reloads on the next request.
        if hub.sessions:
            log("gpu release: aborted before SNAC stop — a page reconnected")
            return
        try:
            n = _stop_snac_blocking()
            if not n:
                log("gpu release: SNAC daemon was not running")
        except Exception as e:
            log("gpu release: SNAC stop failed: %s" % e)
        log("gpu release: done")
    finally:
        GPU_LOCK.release()


SMART_MODEL = os.environ.get(
    "IGNIS_SMART_MODEL",
    "hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:UD-Q3_K_XL")
SMART_NUM_GPU = int(os.environ.get("IGNIS_SMART_NUM_GPU", "99"))
WARM_BRAIN = os.environ.get("IGNIS_WEB_WARM", "1") != "0"
# Which voice daemon serves orpheus/.snac.sock: "pocket" (the default since
# 2026-11-27: orpheus/pocket.py, CPU only), "orpheus" (Ollama ignis-orpheus +
# SNAC in the container) or "qwen3tts" (orpheus/qtts.py).
TTS_ENGINE = os.environ.get("IGNIS_TTS_ENGINE", "pocket")
HOST_VOICES = {"qwen3tts": "qtts.py", "pocket": "pocket.py"}
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:8000")


def _warm_brain_blocking():
    """Runs in GPU_POOL. Preload the controller's model while the user is
    still deciding what to say: with no fallback model, a cold Qwen would
    time out the first command's route(). num_ctx/num_gpu must match
    ignis-ctl.py's _llm_body or ollama reloads on the first real call."""
    if not hub.sessions:
        return
    t0 = time.time()
    body = json.dumps({"model": SMART_MODEL, "messages": [],
                       "keep_alive": "24h",
                       "options": {"num_ctx": 8192,
                                   "num_gpu": SMART_NUM_GPU}}).encode()
    try:
        req = urllib.request.Request(
            OLLAMA_URL + "/api/chat", data=body,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            r.read()
        log("brain warm in %.1fs" % (time.time() - t0))
    except Exception as e:
        log("brain warm-up failed (the first command will load it): %s" % e)
        return
    if TTS_ENGINE in HOST_VOICES:
        # The voice is its own daemon, not an ollama model: start it now so
        # the first reply does not wait ~15 s for the model to load.
        _ensure_snac_blocking()
        return
    # Then the voice. Ollama predicts Qwen at its full size (it does not see
    # LLAMA_ARG_N_CPU_MOE), so loading Qwen evicts a resident Orpheus; loaded
    # AFTER Qwen, Orpheus is sized against real free memory and both stay.
    try:
        body = json.dumps({"model": "ignis-orpheus", "raw": True,
                           "prompt": "<custom_token_3>.<|eot_id|>",
                           "stream": False, "keep_alive": "24h",
                           "options": {"num_predict": 1}}).encode()
        req = urllib.request.Request(
            OLLAMA_URL + "/api/generate", data=body,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
    except Exception as e:
        log("voice warm-up failed (the first reply will load it): %s" % e)


def warm_brain_soon():
    if WARM_BRAIN:
        with contextlib.suppress(RuntimeError):
            GPU_POOL.submit(_warm_brain_blocking)


def release_gpu_soon():
    """Fire-and-forget from the event loop. Never awaited, never blocking:
    the teardown shells out to ollama and waits on a SIGTERM, and the loop is
    pacing 40 ms audio slices."""
    if not RELEASE_GPU:
        log("gpu release: disabled by IGNIS_WEB_RELEASE_GPU=0, models stay "
            "resident")
        return
    with contextlib.suppress(RuntimeError):     # pool shut down at exit
        GPU_POOL.submit(_release_gpu_blocking)


def bump_epoch():
    """Barge-in signal for CLI producers that read the epoch file
    (agentspeak:35, ignis-ctl's may_speak). The server cancels natively."""
    try:
        os.makedirs(VOICE, exist_ok=True)
        tmp = EPOCH_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write("%d\n" % time.time_ns())
        os.replace(tmp, EPOCH_FILE)
    except OSError as e:
        log("epoch bump failed: %s" % e)


# --------------------------------------------------------------- thread pools

# Separate pools so a slow controller can never starve speech or STT, and so
# it is obvious at a glance that NOTHING blocking runs on the event loop.
CTL_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ctl")
STT_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stt")
SNAC_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="snac")
VAD_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vad")
# Voiceprint (ECAPA, CPU): one segment at a time; loads lazily.
VP_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vp")
VOICEPRINT = ignis_voiceprint.Voiceprint()
# Voice-checked barge-in: with the voiceprint enforcing, open-mic speech over
# Ignis stops him only once it sounds like the user (a TV must not cut him
# off): checked after 1 s of speech and again after 2 s, against the lenient
# ignis_voiceprint.BARGE_MIN. Push-to-talk and an un-enrolled profile stop
# him at once; a whole accepted segment stops him too (on_segment).
BARGE_CHECKS_S = (1.0, 2.0)
PREROLL_S = 0.512
AUX_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="aux")
# duck.sh on/off get one ordered worker: on a shared pool a short utterance's
# `off` could run before its `on` and leave other audio ducked.
DUCK_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="duck")
# The command layer's pool. Not AUX_POOL (it can sit in a 90 s SNAC cold
# start, stalling the board) and not CTL_POOL (the controller's; mutating ops
# serialise via `cmd_lock`, see run_op). Reads run here too: walking the
# registry's directory of small files is not event-loop work.
OPS_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="op")


# ------------------------------------------------------------------- sessions

class Session:
    """One open page. Text events go to every session; mic audio and TTS
    audio belong to the *active* one only (see Hub.active)."""

    def __init__(self, ws, ip):
        self.id = uuid.uuid4().hex[:12]
        self.ws = ws
        self.ip = ip
        self.mode = "ptt"
        self.ptt_on = False
        self.hello = False
        self.last_seen = time.time()
        self.out = asyncio.Queue(maxsize=OUT_Q_MAX)
        self.audio_in = asyncio.Queue(maxsize=AUDIO_Q_MAX)
        self.tail = b""              # partial mic frame carried between reads
        self.seg = None              # Segmenter, only while active
        self.barge = None            # None | "pending" | "checking" | "done"
        self.barge_at = 0            # index into BARGE_CHECKS_S
        self.closing = False
        self._overflow_logged = 0.0

    # -- inbound mic stream ------------------------------------------------
    # `on_audio` (receive loop) only ENQUEUES; `mic_pump` alone drives the
    # segmenter. Anything that ends or resets a segment must travel in this
    # same queue, or it is applied to whatever state a lagging pump has
    # reached (a PTT release would read `in_speech` before the speech was
    # fed and silently drop the utterance).

    def queue_mic(self, item):
        """Append an audio frame (bytes) or a control marker (str)."""
        try:
            self.audio_in.put_nowait(item)
            return
        except asyncio.QueueFull:
            pass
        # AUDIO_Q_MAX reached: drop the OLDEST audio, keep the newest, as
        # designed — audio this far behind is stale anyway.
        self._drop_oldest_frame()
        with contextlib.suppress(asyncio.QueueFull):
            self.audio_in.put_nowait(item)

    def _drop_oldest_frame(self):
        """Free one slot by discarding the oldest *audio* frame.

        Markers are kept: a dropped release marker would leave its segment
        open forever. Popping and re-pushing the whole queue is a full
        rotation, so the surviving order is unchanged."""
        dropped = False
        for _ in range(self.audio_in.qsize()):
            try:
                item = self.audio_in.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not dropped and isinstance(item, bytes):
                dropped = True
                continue
            with contextlib.suppress(asyncio.QueueFull):
                self.audio_in.put_nowait(item)
        return dropped

    # -- outbound ---------------------------------------------------------
    # One writer task per session drains this queue: a WebSocket has a
    # single send channel, and concurrent send() calls interleave frames.

    def send(self, obj):
        self._put(json.dumps(obj))

    def send_audio(self, pcm: bytes):
        self._put(pcm)

    def _put(self, item):
        if self.closing:
            return
        try:
            self.out.put_nowait(item)
        except asyncio.QueueFull:
            now = time.time()
            if now - self._overflow_logged > 5:
                self._overflow_logged = now
                log("session %s: output queue full, dropping frames "
                    "(slow or wedged client)" % self.id)

    def drop_queued_audio(self):
        """Barge-in: throw away audio already queued for this socket but not
        yet written, so {"t":"flush"} isn't stuck behind a second of speech.
        Text events keep their order."""
        keep = []
        while True:
            try:
                item = self.out.get_nowait()
            except asyncio.QueueEmpty:
                break
            if isinstance(item, str):
                keep.append(item)
        for item in keep:
            with contextlib.suppress(asyncio.QueueFull):
                self.out.put_nowait(item)

    async def writer(self):
        try:
            while True:
                item = await self.out.get()
                if isinstance(item, str):
                    await self.ws.send_text(item)
                else:
                    await self.ws.send_bytes(item)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # A dead socket usually announces itself here first; the receive
            # loop may be blocked forever on a half-open connection.
            log("session %s: write failed (%s)" % (self.id, e))
            self.closing = True
            with contextlib.suppress(Exception):
                await self.ws.close()


class SnacCall:
    """One in-flight utterance against the SNAC daemon.

    `abort()` runs on the event loop while a worker thread blocks in recv.
    Shutting the socket down is what stops the daemon; merely dropping
    frames would leave it generating, with the next utterance behind it."""

    def __init__(self):
        self.sock = None
        self.cancelled = False

    def abort(self):
        self.cancelled = True
        s = self.sock
        if s is not None:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)


class Hub:
    def __init__(self):
        self.sessions = {}           # id -> Session
        self.order = []              # connect order; newest owns the audio
        self.speech_q = None         # asyncio.Queue, created in lifespan
        self.speaking = False
        self.thinking = False
        self.transcript_seq = 0      # correlates {"t":"transcript"} with its verdict
        self.vad = None              # silero, loaded once and shared
        self.snac = None             # SnacCall while speaking
        self.speak_task = None       # inner task for the current utterance
        self.cmd_lock = None         # one command through the controller at a time
        self.pending_digest = None   # hash of the last pending set broadcast
        self.pending_last = []       # ...and the set itself, for a new tab
        self.agents_last = None      # last {"t":"agents"} payload broadcast
        self.agents_digest = None    # its content hash, minus the timestamp
        self.agents_wake = None      # asyncio.Event, created in lifespan
        self.presence_task = None    # pending presence_clear during the linger
        # Armed confirmations live in ignis_ops' on-disk store, not here.
        self.loop = None

    # -- membership -------------------------------------------------------

    @property
    def active(self):
        """Newest connection owns mic and speakers; older tabs downgrade to
        read-only observers (two tabs both capturing is a confusing failure
        mode, not a feature)."""
        return self.sessions.get(self.order[-1]) if self.order else None

    def add(self, sess):
        first = not self.sessions
        self.sessions[sess.id] = sess
        self.order.append(sess.id)
        # Unconditionally, before presence_set: a tab arriving during the
        # linger finds the flag still up, and the scheduled teardown must be
        # called off.
        if _cancel_presence_clear():
            log("presence: hold cancelled — a page came back")
        if first:
            presence_set()
        log("session %s connected from %s (%d open)"
            % (sess.id, sess.ip, len(self.sessions)))
        return first

    def remove(self, sess):
        self.sessions.pop(sess.id, None)
        with contextlib.suppress(ValueError):
            self.order.remove(sess.id)
        log("session %s gone (%d open)" % (sess.id, len(self.sessions)))
        if not self.sessions:
            # Clear presence after PRESENCE_LINGER_S, not now (a refresh
            # looks like leaving). Synchronously if the loop is gone.
            if self.loop is not None and PRESENCE_LINGER_S > 0:
                _cancel_presence_clear()
                self.presence_task = self.loop.create_task(
                    _presence_clear_later())
                log("presence: holding for %.0fs in case a page comes back"
                    % PRESENCE_LINGER_S)
            else:
                presence_clear()
            # Free the ~14 GB of resident models now; they re-warm on
            # demand. The teardown re-checks the session count before acting,
            # so a reconnect meanwhile cancels it.
            release_gpu_soon()

    # -- fan-out ----------------------------------------------------------

    def broadcast(self, obj):
        for s in list(self.sessions.values()):
            s.send(obj)

    def state(self):
        for s in list(self.sessions.values()):
            listening = (s is self.active
                         and (s.ptt_on if s.mode == "ptt" else True))
            s.send({"t": "state", "listening": listening,
                    "speaking": self.speaking, "thinking": self.thinking,
                    "mode": s.mode})


hub = Hub()


# ------------------------------------------------------------------ daemons

def _stt_request(path, source="web"):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(120)
    s.connect(STT_SOCK)
    try:
        # vad:false: segments are already VAD-bounded with a 512 ms preroll,
        # and whisper's own VAD re-trim clips soft speech onsets.
        sock_send_json(s, {"cmd": "transcribe", "path": path,
                           "source": source, "vad": False})
        return sock_recv_json(s)
    finally:
        s.close()


def _transcribe_blocking(samples):
    """Runs in STT_POOL. Returns (text, conf, sig)."""
    os.makedirs(SHM_DIR, exist_ok=True)
    path = os.path.join(SHM_DIR, "%s.wav" % uuid.uuid4().hex)
    try:
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes(samples.tobytes())
        try:
            resp = _stt_request(path)
        except OSError:
            # Daemon not up: the wrapper starts it and warms the model.
            log("STT daemon down, starting it via the transcribe wrapper")
            subprocess.run([os.path.join(REPO, "transcribe"), path],
                           capture_output=True, timeout=300)
            resp = _stt_request(path)
        if resp and resp.get("type") == "done":
            return (resp.get("text", "").strip(), resp.get("avg_logprob"),
                    {"comp": resp.get("compression_ratio"),
                     "no_speech": resp.get("no_speech_prob")})
        log("STT returned %r" % (resp,))
    except Exception as e:
        log("STT error: %s" % e)
    finally:
        # The scratch WAV never outlives the request. /dev/shm is RAM.
        with contextlib.suppress(OSError):
            os.unlink(path)
    return "", None, {}


def _snac_ping():
    """The voice daemon's pong, or None. qtts.py adds "engine": "qwen3tts";
    the SNAC daemon's pong has no engine field."""
    if not os.path.exists(SNAC_SOCK):
        return None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(SNAC_SOCK)
        sock_send_json(s, {"cmd": "ping"})
        resp = sock_recv_json(s)
        s.close()
        return resp if resp and resp.get("status") == "ok" else None
    except (ConnectionError, OSError):
        return None


def _snac_alive():
    return _snac_ping() is not None


def _ensure_snac_blocking(timeout=90):
    """Start the voice daemon if none answers on the socket, or replace one
    of the other engine (IGNIS_TTS_ENGINE). Orpheus is the same sequence
    `_speak_raw` uses (ollama first, then speak.py serve inside the
    distrobox); qwen3tts and pocket are host daemons that need no ollama."""
    pong = _snac_ping()
    if pong is not None:
        if pong.get("engine", "orpheus") == TTS_ENGINE:
            return True
        # IGNIS_TTS_ENGINE changed since that daemon started: replace it.
        log("voice daemon is %s, IGNIS_TTS_ENGINE wants %s: replacing it"
            % (pong.get("engine", "orpheus"), TTS_ENGINE))
        _stop_snac_blocking()
    if TTS_ENGINE in HOST_VOICES:
        return _start_voice_daemon(
            [os.path.join(REPO, ".venv", "bin", "python"),
             os.path.join(REPO, "orpheus", HOST_VOICES[TTS_ENGINE]), "serve"],
            timeout)
    try:
        subprocess.run(["curl", "-sf", "http://localhost:8000/api/tags"],
                       capture_output=True, timeout=10, check=True)
    except Exception:
        log("ollama not running, starting it")
        with contextlib.suppress(Exception):
            subprocess.run([os.path.join(REPO, "scripts", "ollama.sh"),
                            "start-ollama"], capture_output=True, timeout=180)

    python = os.path.join(REPO, ".venv", "bin", "python")
    speak_py = os.path.join(REPO, "orpheus", "speak.py")
    return _start_voice_daemon(
        [os.path.join(REPO, "scripts", "dbox.sh"), "run",
         "%s %s serve" % (python, speak_py)], timeout)


def _start_voice_daemon(argv, timeout):
    """Spawn a voice daemon (SNAC in the container, or Qwen3-TTS on the host:
    its torch is .venv's ROCm build either way) and wait for its socket."""
    log("starting the %s voice daemon (see orpheus/.snac-daemon.log)"
        % TTS_ENGINE)
    env = os.environ.copy()
    env.pop("HSA_OVERRIDE_GFX_VERSION", None)    # native gfx1201; see AGENTS.md
    # Append, never truncate (ntfs3). start_new_session so the daemon
    # outlives this server exactly as nohup/setsid does for the CLI paths.
    logf = open(SNAC_LOG, "a")
    try:
        subprocess.Popen(argv, stdout=logf, stderr=logf,
                         stdin=subprocess.DEVNULL, env=env,
                         start_new_session=True)
    finally:
        logf.close()
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(0.5)
        if _snac_alive():
            log("voice daemon ready in %.1fs" % (time.time() - t0))
            return True
    log("voice daemon failed to start within %ds" % timeout)
    return False


def _snac_stream(call, text, queue, loop):
    """Runs in SNAC_POOL. Pushes raw PCM16@24k chunks onto `queue`, then a
    None sentinel. Same exchange as `orpheus/speak.py`'s client — only the sink
    differs."""
    def emit(item):
        loop.call_soon_threadsafe(queue.put_nowait, item)

    s = None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(300)
        s.connect(SNAC_SOCK)
        call.sock = s
        if call.cancelled:          # cancelled during connect
            return
        sock_send_json(s, {"cmd": "speak", "text": text, "voice": "ignis",
                           "frames_per_chunk": FRAMES_PER_CHUNK})
        while not call.cancelled:
            msg = sock_recv_json(s)
            if msg is None:
                break
            kind = msg.get("type")
            if kind == "audio":
                emit(base64.b64decode(msg["data"]))
            elif kind == "done":
                break
            elif kind == "error":
                log("SNAC error: %s" % msg.get("msg"))
                break
    except Exception as e:
        if not call.cancelled:
            log("SNAC stream failed: %s" % e)
    finally:
        if s is not None:
            with contextlib.suppress(OSError):
                s.close()
        emit(None)


def _ctl_handle(text, conf=None, sig=None):
    """Runs in CTL_POOL. NEVER call this on the event loop (module docstring
    rule 1): this child speaks by POSTing back to /speak on this server."""
    env = os.environ.copy()
    env["IGNIS_WEB"] = "1"
    if conf is not None:
        env["IGNIS_STT_CONF"] = "%.3f" % conf
    for key, name in (("comp", "IGNIS_STT_COMP"),
                      ("no_speech", "IGNIS_STT_NO_SPEECH")):
        if sig and sig.get(key) is not None:
            env[name] = "%.3f" % sig[key]
    if sig and sig.get("voice"):
        env["IGNIS_VOICE"] = sig["voice"]      # see on_segment
    try:
        # python3, not the venv python: the controller is stdlib-only by
        # design and runs on host python everywhere else.
        p = subprocess.run(["python3", CTL, "handle", text],
                           env=env, timeout=600,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        err = (p.stderr or b"").decode(errors="replace").strip()
        verdict = None
        if err:
            # Strip the verdict line before logging: it is protocol, not a
            # diagnostic.
            keep = []
            for ln in err.splitlines():
                if ln.startswith(VERDICT_PREFIX):
                    verdict = ln[len(VERDICT_PREFIX):].strip()
                else:
                    keep.append(ln)
            err = "\n".join(keep).strip()
            if err:
                log("ignis-ctl stderr: %s" % err[:400])
        return (p.stdout or b"").decode(errors="replace").strip(), verdict
    except subprocess.TimeoutExpired:
        log("ignis-ctl handle timed out for %r" % text[:60])
        return "", "timeout the controller did not answer in 600s"


def _duck(state):
    if not DUCK:
        return
    with contextlib.suppress(Exception):
        subprocess.run(["bash", os.path.join(REPO, "scripts", "duck.sh"),
                        state], capture_output=True, timeout=15)


# ---------------------------------------------------------------- speech path

class Utterance:
    __slots__ = ("text", "ttl", "source", "queued_at")

    def __init__(self, text, ttl, source):
        self.text = text
        self.ttl = ttl
        self.source = source
        self.queued_at = time.time()

    def expired(self):
        # agentspeak's --ttl: an ack is only worth hearing now; a late one is
        # worse than silence. Real replies never set a TTL.
        return bool(self.ttl) and (time.time() - self.queued_at) > self.ttl


async def speak_one(utt):
    """Stream one utterance from the SNAC daemon into the active page."""
    if not os.path.exists(SNAC_SOCK):
        # Cold start is ~20-60s (container + SNAC + the ollama model). Say so
        # rather than letting the page sit in silence looking broken.
        hub.broadcast({"t": "log", "level": "info",
                       "msg": "starting the speech daemon — first words in "
                              "a moment"})
    ok = await hub.loop.run_in_executor(AUX_POOL, _ensure_snac_blocking)
    if not ok:
        hub.broadcast({"t": "error", "msg": "the speech daemon is not running"})
        return

    call = SnacCall()
    hub.snac = call
    hub.speaking = True
    hub.state()
    queue = asyncio.Queue()
    hub.loop.run_in_executor(SNAC_POOL, _snac_stream, call, utt.text,
                             queue, hub.loop)
    # Fire-and-forget: duck.sh shells out to pactl and must not sit on the
    # event loop (and must not be awaited in a finally block — see below).
    hub.loop.run_in_executor(DUCK_POOL, _duck, "on")
    sent_s = 0.0
    t0 = None
    try:
        while True:
            pcm = await queue.get()
            if pcm is None or call.cancelled:
                break
            # Forward in SPEAK_SLICE_S slices and pace BEFORE each send, so
            # the client's buffer holds at SPEAK_LEAD_S: whatever is buffered
            # when the user interrupts must be un-heard (docs §3, §7).
            # Nothing is held back under the lead, so time-to-first-audio is
            # unchanged.
            done = False
            for i in range(0, len(pcm), SPEAK_SLICE_BYTES):
                if call.cancelled:
                    done = True
                    break
                target = hub.active
                if target is None:
                    done = True
                    break
                slice_ = pcm[i:i + SPEAK_SLICE_BYTES]
                if t0 is None:
                    t0 = time.monotonic()
                lead = (sent_s + len(slice_) / 2.0 / SNAC_RATE
                        - (time.monotonic() - t0))
                if lead > SPEAK_LEAD_S:
                    await asyncio.sleep(lead - SPEAK_LEAD_S)
                target.send_audio(slice_)
                sent_s += len(slice_) / 2.0 / SNAC_RATE
            if done:
                break
    except asyncio.CancelledError:
        call.abort()
        raise
    finally:
        # NOTHING in here may await: this runs while a barge-in
        # CancelledError propagates, and an await would re-raise it and skip
        # the rest, leaving `speaking` stuck true and the duck leaked.
        completed = not call.cancelled
        # Idempotent; stops the daemon if we bailed out early.
        call.abort()
        hub.snac = None
        hub.speaking = False
        hub.loop.run_in_executor(DUCK_POOL, _duck, "off")
        if completed:
            hub.broadcast({"t": "audio_end"})
        hub.state()
        # No join on the reader thread: SNAC_POOL's single worker is the
        # serialisation the SNAC daemon requires (module docstring rule 3),
        # and the thread returns at once because abort() shut the socket.


async def speech_worker():
    """Replaces `agentspeak`'s flock: one utterance at a time, in order, with
    the same TTL drop, owned by one process."""
    while True:
        utt = await hub.speech_q.get()
        try:
            if utt.expired():
                log("speak: dropped (ttl %ss exceeded, %s): %r"
                    % (utt.ttl, utt.source, utt.text[:60]))
                continue
            if not hub.sessions:
                log("speak: dropped (no page open, %s): %r"
                    % (utt.source, utt.text[:60]))
                continue
            hub.speak_task = asyncio.create_task(speak_one(utt))
            # asyncio.wait, not await: cancelling the utterance must not
            # cancel this worker, and awaiting a cancelled task re-raises.
            await asyncio.wait({hub.speak_task})
            if hub.speak_task.cancelled():
                log("speak: utterance cancelled mid-flight")
            else:
                exc = hub.speak_task.exception()
                if exc:
                    log("speak: failed: %r" % exc)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log("speech worker error: %s" % e)
        finally:
            hub.speak_task = None


async def cancel_speech(reason):
    """Barge-in, per docs/web-protocol.md section 7. No pkill anywhere."""
    dropped = 0
    while hub.speech_q is not None and not hub.speech_q.empty():
        with contextlib.suppress(asyncio.QueueEmpty):
            hub.speech_q.get_nowait()
            dropped += 1
    # Bump the epoch first: producers still on the CLI path (ignis-ctl's
    # may_speak, agentspeak) compare their enqueue-time epoch and discard.
    bump_epoch()
    was_speaking = hub.speaking
    if hub.snac is not None:
        hub.snac.abort()
    task = hub.speak_task
    if task is not None and not task.done():
        task.cancel()
    for s in list(hub.sessions.values()):
        s.drop_queued_audio()
        s.send({"t": "flush"})
    if was_speaking or dropped:
        log("barge-in (%s): cancelled speech, dropped %d queued"
            % (reason, dropped))
    hub.speaking = False
    hub.state()


def enqueue_speech(text, ttl=None, source="web"):
    text = (text or "").strip()
    if not text:
        log("speak: dropped (empty text, %s)" % source)
        return False, "empty"
    if not hub.sessions:
        # No tab open: announcements are DROPPED by design, reminders and
        # job completions included (docs/web-protocol.md §6, §8). Never
        # silently: this log line is the only trace.
        log("speak: dropped (no page open, %s): %r" % (source, text[:80]))
        return False, "no-session"
    if len(text) > SPEAK_TEXT_MAX:
        log("speak: text truncated from %d chars (%s)" % (len(text), source))
        text = text[:SPEAK_TEXT_MAX]
    try:
        hub.speech_q.put_nowait(Utterance(text, ttl, source))
    except asyncio.QueueFull:
        log("speak: queue full, dropped (%s): %r" % (source, text[:60]))
        return False, "queue-full"
    return True, None


# --------------------------------------------------------------- command path

def pending_cards():
    """The armed confirmations a PAGE must click, newest first. Runs off the
    event loop (it lists a directory of JSON files).

    Records armed by the ui are skipped: that control asks in place and
    redeems from there (docs/web-protocol.md §3.4), and a card too would give
    one single-use token two buttons. What remains is confirmations armed by
    voice or the CLI, which only a click can execute."""
    cards = []
    for rec in ignis_ops.pending_records():
        if rec.get("armed_by") == "ui":
            continue
        cards.append({"id": rec.get("id"), "op": rec.get("op"),
                      # Echoed back verbatim on redeem: the token is
                      # derived from them (§3.3).
                      "args": rec.get("args") or {},
                      # "approval": the brain asking for something beyond
                      # its learned authority (ignis_ops._authority_gate).
                      "kind": "approval" if ignis_ops.is_approval(rec)
                              else "undo" if rec.get("op") == "job.undo"
                              else "elevation",
                      "summary": rec.get("summary") or {},
                      "ttl": int(rec.get("ttl") or 120),
                      "expires": int(rec.get("expires") or 0)})
    return cards


def announce_pending(cards):
    """Broadcast the pending SET when it changes. Event-loop thread only.

    Sending the whole set (change-gated, like the agent overview) means a
    redeemed or lapsed confirmation simply disappears from the page."""
    digest = json.dumps(cards, sort_keys=True)
    if digest == hub.pending_digest:
        return
    hub.pending_digest = digest
    hub.pending_last = cards
    hub.broadcast({"t": "pending", "cards": cards})


async def refresh_pending():
    """Re-read the store off the loop and broadcast any change."""
    cards = await hub.loop.run_in_executor(OPS_POOL, pending_cards)
    announce_pending(cards)


def send_pending(sess):
    """Give one page the current set on connect, so an armed elevation shows
    at once rather than a poll tick later."""
    sess.send({"t": "pending", "cards": hub.pending_last})


# --------------------------------------------------------- agent overview
#
# The spoken status report's facts, as data for the page.


def wake_agents():
    """Ask the watcher to look now. Event-loop thread only."""
    if hub.agents_wake is not None:
        hub.agents_wake.set()


def send_agents(sess):
    """Give one page the current overview — on connect, or on request."""
    if hub.agents_last is not None:
        sess.send(hub.agents_last)
    wake_agents()


async def agents_watcher():
    """Poll the registry/job dirs and broadcast the overview when it CHANGES.

    Cheap on a 4 s tick: snapshots are built only while a tab is open and
    broadcast only on change. They carry epoch timestamps (the page ages its
    own rows), so "unchanged" is a byte-for-byte comparison."""
    while True:
        try:
            await asyncio.wait_for(hub.agents_wake.wait(), AGENTS_POLL_S)
        except asyncio.TimeoutError:
            pass
        hub.agents_wake.clear()
        if not hub.sessions:
            continue
        # The pending set rides the same tick: a lapse or a CLI-armed
        # confirmation sends no message that would wake the server.
        try:
            cards = await hub.loop.run_in_executor(OPS_POOL, pending_cards)
        except Exception as e:
            log("pending sweep failed: %r" % e)
        else:
            announce_pending(cards)
        try:
            snap = await hub.loop.run_in_executor(AUX_POOL,
                                                  ignis_agents.snapshot)
        except Exception as e:
            log("agent snapshot failed: %r" % e)
            continue
        digest = json.dumps({k: v for k, v in snap.items() if k != "ts"},
                            sort_keys=True)
        if digest == hub.agents_digest:
            continue
        hub.agents_digest = digest
        payload = {"t": "agents"}
        payload.update(snap)
        hub.agents_last = payload
        hub.broadcast(payload)


# ------------------------------------------------- the command layer, on WS
#
# `{"t":"op"}` -> `{"t":"op-result"}`, docs/command-protocol.md §4.2 and
# docs/web-protocol.md §3.3. A click carries an exact identity straight to an
# op; no sentence is composed for the router to re-parse.
#
# 1. OPS RUN IN THIS PROCESS (ignis_ops is stdlib-only), so `ctx.caller` is
#    truly "ui" (docs/command-protocol.md §2.4) and no process is spawned.
# 2. NOTHING BLOCKS THE EVENT LOOP. Ops shell out and write files, so every
#    op, reads included, goes to OPS_POOL (module docstring rule 1).
# 3. A MUTATING OP TAKES `cmd_lock`, A READ-ONLY ONE DOES NOT: a stop must
#    not run while a dispatch is still being routed, and a board refresh must
#    not queue behind an LLM call.

# Ops the BOARD gates that the op layer does not, with the row's TTL.
#
# `job.stop` is `confirm="none"` in the registry so a spoken "stop task three"
# needs no click; the board's gate is a UI property (docs/web-protocol.md
# §3.2, docs/command-protocol.md §2.9). It still arms a real record in
# ignis_ops' store, with the same derivation and single-use rules.
UI_CONFIRM_OPS = {"job.stop": 20}

# `rid` correlates a result with its request and is REQUIRED on `{"t":"op"}`
# (docs/command-protocol.md §4.2). _NO_RID means "answer nobody"; a sentinel
# object because JSON null is a legal rid.
_NO_RID = object()
RID_MAX = 64


def _op_blocking(name, args, confirm, caller="ui"):
    """Runs in OPS_POOL. Returns the docs/command-protocol.md §1.1 envelope.

    Never raises: `execute()` catches everything an op body can throw, and the
    two branches above it here cannot throw at all."""
    ctx = ignis_ops.Ctx(caller=caller, logger=log)
    spec = ignis_ops.REGISTRY.get(name)
    if spec is None or not (confirm or name in UI_CONFIRM_OPS):
        # The ordinary route. Redeeming means RE-EXECUTING the op with its
        # token: only `execute(op, args, confirm=id)` hands the body the
        # record's `captured` blob, which job.dispatch/job.send need to write
        # perm:"full" (docs/command-protocol.md §5.4). Calling
        # `confirm.redeem` here instead would silently downgrade elevations.
        return ignis_ops.execute(name, args, ctx, confirm=confirm)
    # Bind BEFORE arming or checking, so a token is derived from and checked
    # against the same coerced args ("42" and 42 must not differ).
    bound = ignis_ops.coerce_args(name, args)
    if isinstance(bound, ignis_ops.Err):
        return ignis_ops.envelope(name, bound)
    if confirm and ignis_ops.is_approval(ignis_ops.read_confirm(confirm)):
        # Approving a brain request: execute() redeems it and counts the
        # approval toward Ignis's authority. Before the board's own gate,
        # which would redeem the record without counting it.
        return ignis_ops.execute(name, bound, ctx, confirm=confirm)
    if spec.confirm_class(bound) != "none":
        # The op gates this invocation itself: arming and redeeming belong
        # to execute(). Never add a second gate here.
        return ignis_ops.execute(name, bound, ctx, confirm=confirm)
    if name not in UI_CONFIRM_OPS:
        # A token for an op nobody gates. execute() would ignore it (right
        # for a CLI typo), but on the wire the sender thinks it is redeeming
        # something, so answer truthfully: mismatch. Not consumed, so the
        # record it really named stays armed.
        return ignis_ops.envelope(name, ignis_ops.Err(
            "mismatch", "that confirmation was for something else",
            id=confirm, armed_for=None))
    if confirm:
        _rec, err = ignis_ops.take(confirm, name, bound)
        if err is not None:
            # Mismatch leaves the record ARMED (ignis_ops.take), so a stale
            # click cannot disarm a confirmation the user is still holding.
            return ignis_ops.envelope(name, err)
        return ignis_ops.execute(name, bound, ctx)
    block = ignis_ops.arm(name, bound, ctx, summary=bound,
                          ttl=UI_CONFIRM_OPS[name])
    return ignis_ops.envelope(
        name, ignis_ops.Err("needs_confirm", "%s needs a click" % name),
        {"confirm": block})


# Refusals meaning "the confirmation gate stopped this", not "the op ran and
# said no". No state changed, so no other tab needs telling.
GATE_CODES = ("needs_confirm", "mismatch", "expired", "nothing_pending")


def op_gated(env):
    return (not env["ok"]) and env["error"]["code"] in GATE_CODES


def _op_log_line(env):
    """The terse line other tabs log when the board moved under them.

    Built from `error.code`, never `error.message`
    (docs/command-protocol.md §1.2)."""
    if env["ok"]:
        return "%s done." % env["op"]
    return "%s refused (%s)." % (env["op"], env["error"]["code"])


async def run_op(sess, rid, name, args, confirm, announce=_op_log_line):
    """One op, end to end: execute off the loop, answer the requester, tell
    the other tabs, wake the board.

    `announce` renders the broadcast line, or returns None for silence."""
    spec = ignis_ops.REGISTRY.get(name)
    mutates = bool(spec is not None and spec.mutates)
    if mutates:
        # Shared with run_command (rule 3 above).
        async with hub.cmd_lock:
            env = await hub.loop.run_in_executor(OPS_POOL, _op_blocking,
                                                 name, args, confirm)
    else:
        env = await hub.loop.run_in_executor(OPS_POOL, _op_blocking,
                                             name, args, confirm)
    if rid is not _NO_RID:
        out = {"t": "op-result", "rid": rid}
        out.update(env)
        sess.send(out)
    if mutates and not op_gated(env):
        line = announce(env) if announce else None
        if line:
            hub.broadcast({"t": "log", "level": "info", "msg": line})
        # The board is known to have changed; don't wait for the poll tick.
        wake_agents()
    if confirm or env.get("confirm"):
        # A token was redeemed, refused or newly armed: tell the OTHER tabs
        # (the requester already has its op-result).
        await refresh_pending()
    return env



# ------------------------------------------------------- row actions
#
# Row actions are plain `{"t":"op"}` messages with exact arguments; there is
# no separate transport. Two rules hold, enforced in ignis_ops:
#
# 1. A CLICK CARRIES AN EXACT IDENTITY: `job_id` is an integer and `session`
#    a `{kind, id}` pair, coerced for every transport. Fuzzy resolvers are
#    for speech; a button must never guess.
# 2. THE DESTRUCTIVE DIRECTION IS CONFIRMED, bound to the op AND its
#    arguments (`UI_CONFIRM_OPS` above, or the registry's `confirm=`), so a
#    token for "stop task 7" cannot execute anything else.
#
# No per-row staleness token, on purpose: a running session's `updated`
# changes every turn, so it would refuse on exactly the sessions most worth
# acting on. The click handler closes over its row's data, and every op is
# idempotent (private, focus) or self-healing (dismiss).


async def run_command(text, conf=None, sig=None, source="stt"):
    """Transcript -> controller -> reply. The controller speaks its own reply
    through agentspeak -> _speak_raw -> POST /speak on this server, so this
    function only surfaces the text for the page's log."""
    # Outside the lock, so what was heard shows at once. The id lets the
    # verdict land on THIS line: two utterances can be in flight.
    hub.transcript_seq += 1
    tid = "h%d" % hub.transcript_seq
    hub.broadcast({"t": "transcript", "id": tid, "text": text, "conf": conf,
                   "source": source})
    async with hub.cmd_lock:
        hub.thinking = True
        hub.state()
        try:
            reply, verdict = await hub.loop.run_in_executor(
                CTL_POOL, _ctl_handle, text, conf, sig)
        finally:
            hub.thinking = False
            hub.state()
        if reply:
            hub.broadcast({"t": "reply", "text": reply, "final": True})
            hub.broadcast({"t": "verdict", "id": tid, "verdict": "answered"})
        else:
            # Empty stdout is DELIBERATE silence from a gate in handle().
            # Pass the controller's stderr verdict through so a discarded
            # transcript is never shown as heard; never re-run ignis_noise.
            kind, _, detail = (verdict or "silent").partition(" ")
            hub.broadcast({"t": "verdict", "id": tid, "verdict": kind,
                           "detail": detail.strip()})
            hub.broadcast({"t": "log", "level": "info",
                           "msg": "no reply — %s%s" % (
                               kind, (": " + detail.strip()) if detail.strip()
                               else "")})
        # Commands arm the confirmations only a click can execute.
        await refresh_pending()
        # ...and are the likeliest reason the board changed.
        wake_agents()
        return reply


async def on_segment(samples, duration, mode="openmic"):
    """A VAD-bounded speech segment: check the voice (open mic), transcribe
    it, then route it. Push-to-talk is the user by construction: never
    gated, and enrolled into the voiceprint when it transcribes."""
    vp = None
    if VOICEPRINT.ready():
        try:
            vp = await hub.loop.run_in_executor(
                VP_POOL, VOICEPRINT.check, samples, duration)
        except Exception as e:                           # noqa: BLE001
            log("voiceprint check failed (passing): %s" % e)
    if vp is not None and mode != "ptt" and vp["drop"]:
        # Still transcribed, never routed: the page shows it struck through
        # ("not your voice"), so a wrongly dropped command is visible, and
        # scores.jsonl gets the words to calibrate against.
        text, conf, _ = await hub.loop.run_in_executor(
            STT_POOL, _transcribe_blocking, samples)
        VOICEPRINT.log(dict(vp, source=mode, dropped=True, text=(text or "")[:80]))
        log("dropped %.1fs of open-mic speech: not the user's voice (%.2f < %.2f): %r"
            % (vp["speech"], vp["score"], ignis_voiceprint.THRESH, (text or "")[:80]))
        if text:
            hub.transcript_seq += 1
            tid = "h%d" % hub.transcript_seq
            hub.broadcast({"t": "transcript", "id": tid, "text": text,
                           "conf": conf, "source": "stt"})
            hub.broadcast({"t": "verdict", "id": tid, "verdict": "voice",
                           "detail": "doesn't sound like you (voice match %.2f,"
                                     " needs %.2f)" % (vp["score"],
                                                       ignis_voiceprint.THRESH)})
        return
    if vp is not None and mode != "ptt" and vp["enforcing"] and \
            vp["score"] >= ignis_voiceprint.BARGE_MIN and (
            hub.speaking or (hub.speech_q and not hub.speech_q.empty())):
        # A short "stop" ends before the barge-in check had its 0.8 s.
        await cancel_speech("user spoke over Ignis (voice matched)")
    stt_samples = samples
    if vp is not None and mode != "ptt" and vp.get("crop"):
        # Passed on its windows only (the user's words inside a stretch of
        # TV speech): transcribe the user's part, not the TV's words.
        a, b = vp["crop"]
        stt_samples = samples[a:b]
        log("voiceprint: kept %.1f-%.1fs of a %.1fs segment (%.2f)"
            % (a / SR, b / SR, duration, vp["score"]))
    async with hub.cmd_lock:
        hub.thinking = True
        hub.state()
        try:
            text, conf, sig = await hub.loop.run_in_executor(
                STT_POOL, _transcribe_blocking, stt_samples)
        finally:
            hub.thinking = False
            hub.state()
    if vp is not None:
        VOICEPRINT.log(dict(vp, source=mode, text=(text or "")[:80]))
    if mode == "ptt" and text and vp is not None and \
            duration >= ignis_voiceprint.ENROLL_MIN_DUR:
        hub.loop.run_in_executor(VP_POOL, VOICEPRINT.enroll, vp["emb"],
                                 duration, "ptt")
    if not text:
        log("segment %.1fs transcribed to nothing" % duration)
        hub.broadcast({"t": "log", "level": "info",
                       "msg": "nothing intelligible in %.1fs of audio"
                              % duration})
        return
    log("heard (%.1fs, conf %s): %r" % (duration, conf, text[:100]))
    if mode == "ptt" or (vp is not None and vp["verdict"] == "you"):
        # The speaker is vouched for (the button, or the voiceprint): the
        # controller must not discard it as overheard media.
        sig = dict(sig or {}, voice="you")
    # No wake-word or noise gate here: ignis-ctl's handle() runs the shared
    # ignis_noise heuristic for every entry point. Don't copy it.
    await run_command(text, conf, sig, source="stt")


# ------------------------------------------------------------------ mic pump

def _feed(seg, chunk):
    return seg.feed(chunk)


async def mic_pump(sess):
    """Drain this session's mic frames into the segmenter and act on events.

    The VAD runs in its own thread: ~31 silero inferences a second on the
    event loop would jitter the TTS pacing.

    This task is the SOLE driver of the segmenter (feed, reset, PTT flush),
    in queue order. The receive loop hands over control as markers on
    `audio_in` (see Session.queue_mic), so a release lands after exactly the
    frames that preceded it however far behind this task is."""
    while True:
        frame = await sess.audio_in.get()
        if isinstance(frame, str):
            if frame == MIC_PTT_RELEASE:
                await flush_ptt(sess)
            elif frame == MIC_RESET and sess.seg is not None:
                sess.seg.reset()
            continue
        if sess.seg is None:
            continue
        chunk = np.frombuffer(frame, dtype=np.int16)
        if len(chunk) != CHUNK:
            continue
        try:
            events = await hub.loop.run_in_executor(VAD_POOL, _feed,
                                                    sess.seg, chunk)
        except Exception as e:
            log("VAD failed: %s" % e)
            continue
        for ev in events:
            if ev["event"] == "speech_start":
                # Fired on the ONSET frame, which is what makes barge-in
                # feel immediate.
                if hub.speaking or (hub.speech_q and not hub.speech_q.empty()):
                    if sess.mode != "ptt" and VOICEPRINT.enforcing():
                        sess.barge = "pending"   # decided once it is heard
                        sess.barge_at = 0
                    else:
                        await cancel_speech("user spoke over Ignis")
            elif ev["event"] == "segment":
                sess.barge = None
                asyncio.create_task(on_segment(ev["samples"], ev["duration"],
                                               sess.mode))
        if sess.barge == "pending":
            cur = sess.seg.current()
            if cur is None:
                sess.barge = None
            elif len(cur) >= (BARGE_CHECKS_S[sess.barge_at] + PREROLL_S) * SR:
                sess.barge = "checking"
                asyncio.create_task(voice_barge(sess, cur))


async def voice_barge(sess, samples):
    """Open-mic speech over Ignis with the voiceprint enforcing: stop him
    if what has been heard so far sounds like the user (lenient threshold);
    otherwise look again at the next BARGE_CHECKS_S mark."""
    try:
        r = await hub.loop.run_in_executor(VP_POOL, VOICEPRINT.check,
                                           samples, len(samples) / SR)
        mine = r["score"] is None or r["score"] >= ignis_voiceprint.BARGE_MIN
    except Exception as e:                               # noqa: BLE001
        log("voiceprint barge check failed (stopping anyway): %s" % e)
        r, mine = {"score": None}, True
    if sess.barge != "checking":
        return                                           # segment ended first
    if not mine:
        sess.barge_at += 1
        more = sess.barge_at < len(BARGE_CHECKS_S)
        sess.barge = "pending" if more else "done"
        log("speech over Ignis doesn't sound like the user (%.2f)%s"
            % (r["score"], "" if more else ": not stopping"))
        return
    sess.barge = "done"
    if hub.speaking or (hub.speech_q and not hub.speech_q.empty()):
        await cancel_speech("user spoke over Ignis (voice matched)")


async def ensure_voiceprint():
    if ignis_voiceprint.MODE == "off" or VOICEPRINT.ready():
        return
    t0 = time.time()
    ok = await hub.loop.run_in_executor(VP_POOL, VOICEPRINT.ensure)
    if ok:
        n, total = VOICEPRINT.enrolled()
        log("voiceprint loaded in %.1fs (%d segments, %.0f s enrolled; %s)"
            % (time.time() - t0, n, total,
               "enforcing" if VOICEPRINT.enforcing() else "shadow"))
    else:
        log("voiceprint unavailable, every voice passes: %s" % VOICEPRINT.error)


async def flush_ptt(sess):
    """Push-to-talk release: close whatever segment is open.

    The segmenter closes on silence, so feed it silence and let the
    unchanged state machine (min-segment retry included) decide; no second
    code path.

    Called ONLY from `mic_pump` when the release marker comes round: the
    `in_speech` test is only meaningful once every earlier frame is fed, and
    this silence must not overtake speech still queued in `audio_in`."""
    if sess.seg is None or not sess.seg.in_speech:
        return
    silence = np.zeros(CHUNK, dtype=np.int16)
    # sil_ms worth of 32 ms frames, plus a couple for luck.
    sil_ms = getattr(sess.seg, "sil_ms", 1400)
    for _ in range(int(sil_ms / 1000 * SR / CHUNK) + 2):
        events = await hub.loop.run_in_executor(VAD_POOL, _feed, sess.seg,
                                                silence)
        for ev in events:
            if ev["event"] == "segment":
                asyncio.create_task(on_segment(ev["samples"], ev["duration"],
                                               "ptt"))
        if not sess.seg.in_speech:
            return


async def ensure_vad():
    if hub.vad is None:
        def load():
            from faster_whisper.vad import get_vad_model
            return get_vad_model()
        t0 = time.time()
        hub.vad = await hub.loop.run_in_executor(AUX_POOL, load)
        log("silero VAD loaded in %.1fs" % (time.time() - t0))
    return hub.vad


async def make_segmenter(sess):
    vad = await ensure_vad()
    # 1400 ms of silence ends a segment; 900 ms cut users off mid-thought.
    sess.seg = Segmenter(sil_ms=1400, max_s=25.0, vad=vad)
    asyncio.create_task(ensure_voiceprint())


# ------------------------------------------------------------------ the app

async def reaper():
    """Reap sessions silent past IDLE_DEAD_S. A half-open socket would
    otherwise hold the presence flag up forever, and every hook would keep
    talking to an empty room."""
    while True:
        await asyncio.sleep(REAP_TICK_S)
        now = time.time()
        for s in list(hub.sessions.values()):
            if now - s.last_seen > IDLE_DEAD_S:
                log("session %s silent for %.0fs — reaping"
                    % (s.id, now - s.last_seen))
                s.closing = True
                with contextlib.suppress(Exception):
                    await s.ws.close(code=1001)


@contextlib.asynccontextmanager
async def lifespan(app):
    hub.loop = asyncio.get_running_loop()
    hub.speech_q = asyncio.Queue(maxsize=SPEECH_Q_MAX)
    hub.cmd_lock = asyncio.Lock()
    hub.agents_wake = asyncio.Event()
    os.makedirs(SHM_DIR, mode=0o700, exist_ok=True)
    os.makedirs(VOICE, exist_ok=True)
    # No page is open yet. Reclaim first so the log shows whether the flag
    # was left by a crashed predecessor.
    presence_reclaim()
    presence_clear()
    tasks = [asyncio.create_task(speech_worker()),
             asyncio.create_task(reaper()),
             asyncio.create_task(agents_watcher())]
    log("ignis-web listening on http://%s:%d (token in %s)"
        % (HOST, PORT, TOKEN_FILE))
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*tasks, return_exceptions=True)
        # Shutting down is the departure a pending linger was waiting for.
        _cancel_presence_clear()
        presence_clear()
        log("ignis-web stopped")


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)


@app.middleware("http")
async def guard(request: Request, call_next):
    """The two anti-rebinding checks, applied to every HTTP route including
    /healthz. Token checks are per-endpoint."""
    if not host_ok(request.headers.get("host")):
        return JSONResponse({"error": "bad host"}, status_code=403)
    if not origin_ok(request.headers.get("origin")):
        log("rejected %s %s: origin %r"
            % (request.method, request.url.path, request.headers.get("origin")))
        return JSONResponse({"error": "bad origin"}, status_code=403)
    return await call_next(request)


@app.get("/healthz")
async def healthz():
    return {"ok": True, "sessions": len(hub.sessions), "speaking": hub.speaking}


@app.get("/")
async def index():
    path = os.path.join(WEB_DIR, "index.html")
    try:
        html = open(path, encoding="utf-8").read()
    except OSError:
        return HTMLResponse(
            "<h1>Ignis</h1><p>The front-end is not installed yet: "
            "<code>web/index.html</code> is missing.</p>", status_code=503)
    inject = '<script>window.IGNIS_TOKEN=%s;</script>' % json.dumps(TOKEN)
    if "__IGNIS_TOKEN__" in html:
        html = html.replace("__IGNIS_TOKEN__", TOKEN)
    elif "<head>" in html:
        html = html.replace("<head>", "<head>" + inject, 1)
    else:
        html = inject + html
    return HTMLResponse(html)


@app.get("/{asset}")
async def static_asset(asset: str):
    if not ASSET_RE.match(asset):
        return PlainTextResponse("not found", status_code=404)
    path = os.path.realpath(os.path.join(WEB_DIR, asset))
    if not path.startswith(os.path.realpath(WEB_DIR) + os.sep):
        return PlainTextResponse("not found", status_code=404)
    try:
        data = open(path, "rb").read()
    except OSError:
        return PlainTextResponse("not found", status_code=404)
    ctype = {"js": "application/javascript", "css": "text/css",
             "svg": "image/svg+xml", "png": "image/png",
             "ico": "image/x-icon", "map": "application/json",
             "woff2": "font/woff2"}[asset.rsplit(".", 1)[1]]
    return Response(data, media_type=ctype)


@app.post("/speak")
async def speak(request: Request):
    """"Make the computer talk". Token-gated, or any local process or web
    page could put words in Ignis's mouth. Returns before synthesis.

    202 {"queued":true}, or 200 {"queued":false,"reason":...} for a
    deliberate drop (no tab open, empty, queue full). `_speak_raw` treats
    queued:false as a drop and falls back to local playback only when this
    server is unreachable; never collapse the two."""
    if not token_ok(request.headers.get("x-ignis-token")):
        return JSONResponse({"error": "bad token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)
    text = str(body.get("text") or "")
    ttl = body.get("ttl")
    ttl = int(ttl) if isinstance(ttl, (int, float)) and ttl else None
    source = str(body.get("source") or "unknown")[:32]
    queued, reason = enqueue_speech(text, ttl, source)
    if not queued:
        return JSONResponse({"queued": False, "reason": reason})
    if source == "ignis brain":
        # The brain answers out of band (scripts/ignis-brain.py): no
        # controller reply carries its words, so show them as Ignis's line.
        hub.broadcast({"t": "reply", "text": text, "final": True,
                       "from": "brain"})
    log("speak queued (%s, ttl=%s): %r" % (source, ttl, text[:80]))
    return JSONResponse({"queued": True}, status_code=202)


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    # Checks BEFORE accept: closing an un-accepted WebSocket makes Starlette
    # answer the upgrade with 403, so a hostile page never gets a socket.
    if not host_ok(ws.headers.get("host")) or not origin_ok(ws.headers.get("origin")):
        log("ws rejected: host=%r origin=%r"
            % (ws.headers.get("host"), ws.headers.get("origin")))
        await ws.close(code=1008)
        return
    if not token_ok(ws.query_params.get("token")):
        log("ws rejected: bad token from %s"
            % (ws.client.host if ws.client else "?"))
        await ws.close(code=1008)
        return
    await ws.accept()

    sess = Session(ws, ws.client.host if ws.client else "?")
    if hub.add(sess):
        warm_brain_soon()
    writer = asyncio.create_task(sess.writer())
    pump = asyncio.create_task(mic_pump(sess))
    # The newest session owns the audio; anything older keeps its transcript
    # log but stops capturing.
    for other in hub.sessions.values():
        if other is not sess and other.seg is not None:
            other.seg = None
            other.send({"t": "log", "level": "warn",
                        "msg": "another tab took the microphone; this tab is "
                               "now an observer"})
    try:
        # Hello BEFORE the segmenter (silero's first load takes ~1.6 s).
        # Sent on accept as well as in reply to the client's hello, so
        # neither side can deadlock waiting for the other's.
        send_hello(sess)
        hub.state()
        # The last snapshot at once; an unchanged board would otherwise stay
        # empty until its next change.
        send_agents(sess)
        # ...and anything armed elsewhere that is still waiting for a click.
        send_pending(sess)
        await make_segmenter(sess)
        while True:
            msg = await ws.receive()
            sess.last_seen = time.time()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes") is not None:
                await on_audio(sess, msg["bytes"])
            elif msg.get("text") is not None:
                await on_text(sess, msg["text"])
    except Exception as e:
        if "disconnect" not in repr(e).lower():
            log("session %s ended: %r" % (sess.id, e))
    finally:
        # Synchronous first: an await can re-raise a pending CancelledError
        # (shutdown) and skip the rest, stranding the presence flag.
        sess.closing = True
        pump.cancel()
        writer.cancel()
        hub.remove(sess)
        with contextlib.suppress(Exception):
            await asyncio.gather(pump, writer, return_exceptions=True)
        if not hub.sessions:
            # Nobody left to hear anything. Stop mid-utterance rather than
            # stream into a dead socket, and drop the queue.
            await cancel_speech("last page closed")
        else:
            new = hub.active
            if new is not None and new.seg is None:
                await make_segmenter(new)
                new.send({"t": "log", "level": "info",
                          "msg": "this tab now owns the microphone"})
            hub.state()
        with contextlib.suppress(Exception):
            await ws.close()


async def on_audio(sess, data: bytes):
    """Mic frames: s16le mono 16 kHz, 512 samples per frame."""
    if sess is not hub.active:
        return                      # observer tab — drop, never buffer
    if sess.mode == "ptt" and not sess.ptt_on:
        # Outside a push-to-talk window audio is DISCARDED, not buffered:
        # buffering it would replay the room the moment the key goes down.
        return
    # Re-frame defensively: the contract says 1024-byte frames, but a client
    # that batches or splits them must not desync the VAD.
    buf = sess.tail + data
    n = (len(buf) // (CHUNK * 2)) * (CHUNK * 2)
    for i in range(0, n, CHUNK * 2):
        sess.queue_mic(buf[i:i + CHUNK * 2])
    sess.tail = buf[n:]


def send_hello(sess):
    sess.send({"t": "hello", "session": sess.id, "mode": sess.mode,
               # STT engine (whisper|parakeet): the two score confidence on
               # different scales.
               "engine": os.environ.get("STT_ENGINE", "whisper")})


async def on_text(sess, raw: str):
    try:
        msg = json.loads(raw)
    except Exception:
        sess.send({"t": "error", "msg": "malformed message"})
        return
    kind = msg.get("t")

    if kind == "ping":
        sess.send({"t": "pong"})
        return

    if kind == "hello":
        sess.hello = True
        mode = msg.get("mode")
        if mode in ("ptt", "openmic"):
            sess.mode = mode
        sess.ptt_on = False
        sess.queue_mic(MIC_RESET)
        send_hello(sess)
        hub.state()
        return

    if kind == "mode":
        mode = msg.get("mode")
        if mode not in ("ptt", "openmic"):
            sess.send({"t": "error", "msg": "unknown mode"})
            return
        sess.mode = mode
        sess.ptt_on = False
        sess.queue_mic(MIC_RESET)
        log("session %s mode -> %s" % (sess.id, mode))
        hub.state()
        return

    if kind == "ptt":
        on = bool(msg.get("on"))
        if on == sess.ptt_on:
            return
        sess.ptt_on = on
        if on:
            # Pressing the talk key means "I am talking now" — same reason
            # `listen` bumps the epoch on every recording start.
            sess.queue_mic(MIC_RESET)
            if hub.speaking or (hub.speech_q and not hub.speech_q.empty()):
                # Barge-in skips the mic queue: it concerns the speakers,
                # not the segmenter, and must be immediate.
                await cancel_speech("push-to-talk pressed")
        else:
            # End of turn, queued rather than applied: it must reach the
            # segmenter behind every frame sent before the release, and
            # `mic_pump` may be seconds behind (see AUDIO_Q_MAX).
            sess.queue_mic(MIC_PTT_RELEASE)
        hub.state()
        return

    if kind == "text":
        body = str(msg.get("body") or "").strip()
        if not body:
            return
        log("typed: %r" % body[:100])
        # run_command emits the transcript — don't duplicate it here.
        # No STT signals in the env: a typed command has no confidence to
        # gate on, and ignis-ctl's noise gates treat "no signal" as clean.
        asyncio.create_task(run_command(body, source="typed"))
        return

    if kind == "agents":
        # The refresh button: answer from the last snapshot now and nudge
        # the watcher, which sends a fresh one if anything changed.
        send_agents(sess)
        return

    if kind == "ops":
        # The capability list, generated from the registry
        # (docs/command-protocol.md §1.4) and filtered to what a UI caller
        # may invoke, the same filter that hides `confirm.redeem` from the
        # router. In-memory, so no thread needed.
        sess.send({"t": "ops", "catalog": ignis_ops.catalog("ui")})
        return

    if kind == "op":
        # The command layer's WS transport. Every refusal is an `op-result`
        # with the §1.1 envelope, never `{"t":"error"}`: one shape to parse.
        rid = msg.get("rid")
        if not isinstance(rid, str) or not rid or len(rid) > RID_MAX:
            # Answered on rid:null rather than dropped, so a buggy page
            # learns why instead of waiting forever.
            sess.send({"t": "op-result", "rid": None, "ok": False, "op": "",
                       "error": {"code": "bad_args",
                                 "message": "op needs a string rid"}})
            return
        name = msg.get("op")
        args = msg.get("args")
        confirm = msg.get("confirm")
        if not isinstance(name, str) or not name:
            sess.send({"t": "op-result", "rid": rid, "ok": False, "op": "",
                       "error": {"code": "bad_args",
                                 "message": "op needs a name"}})
            return
        if args is None:
            args = {}
        if not isinstance(args, dict) or not (confirm is None
                                              or isinstance(confirm, str)):
            sess.send({"t": "op-result", "rid": rid, "ok": False, "op": name,
                       "error": {"code": "bad_args",
                                 "message": "args must be an object and "
                                            "confirm a string"}})
            return
        # Not awaited: an op can wait on `cmd_lock` behind the model, and the
        # receive loop must keep draining mic frames and heartbeats.
        asyncio.create_task(run_op(sess, rid, name, args, confirm))
        return

    if kind == "cancel":
        await cancel_speech("client asked")
        return

    sess.send({"t": "error", "msg": "unknown message %r" % kind})


# ------------------------------------------------------------------- entry

def main():
    global TOKEN, HOST, PORT
    ap = argparse.ArgumentParser(
        prog="ignis-web.py", description="Ignis browser front-end server")
    ap.add_argument("--host", default=HOST)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--print-token", action="store_true",
                    help="print the session token and exit")
    args = ap.parse_args()

    HOST, PORT = args.host, args.port
    TOKEN = load_token()
    if args.print_token:
        print(TOKEN)
        return 0
    init_origins()
    if HOST not in ("127.0.0.1", "localhost", "::1"):
        # Not fatal (remote access may want it), but must be deliberate:
        # this server dispatches coding agents.
        log("WARNING: binding %s — not loopback. Token auth is the only "
            "thing between the LAN and your agents." % HOST)

    config = uvicorn.Config(
        app, host=HOST, port=PORT, log_level="warning",
        # websockets (wsproto isn't installed). Protocol ping/pong is the
        # first defence against half-open sockets; reaper() is the second.
        ws="websockets", ws_ping_interval=20.0, ws_ping_timeout=20.0,
        timeout_graceful_shutdown=5, access_log=False)
    uvicorn.Server(config).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
