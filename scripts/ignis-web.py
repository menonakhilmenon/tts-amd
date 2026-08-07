#!/usr/bin/env python3
"""Ignis web front-end server — the browser owns the mic and the speakers.

This is the replacement for the always-on desktop listener
(`ignis-handsfree.py`): nothing listens and nothing speaks unless a page is
open. It is a *front-end swap*, not a rewrite — both model daemons already
speak the length-prefixed JSON protocol in `orpheus/ipc.py` and neither one
touches an audio device, so this server is simply a second client for those
sockets that talks WebSocket instead of PulseAudio.

    browser ──ws──► segmenter (scripts/ignis_segment.py) ──► STT daemon
                                                              │
                                             scripts/ignis-ctl.py handle
                                                              │
    browser ◄─ws─── SNAC daemon (orpheus/.snac.sock) ◄─ POST /speak

Contract: docs/web-protocol.md. Rationale: docs/web-migration.md. Change the
contract there first, never in one component only.

Run it on the HOST under the project venv (it needs numpy + faster-whisper's
bundled silero for the VAD, and it must reach both Unix sockets):

    .venv/bin/python scripts/ignis-web.py            # 127.0.0.1:8787

Four things in here are load-bearing and encode failures this project has
already paid for:

1. **The controller must never be awaited on the event loop.**
   `ignis-ctl.py handle` speaks its reply by shelling out to `agentspeak` →
   `_speak_raw` → `POST /speak` on THIS server. Awaiting the child on the
   loop thread deadlocks the server against its own grandchild. Every
   subprocess and every blocking socket call therefore runs in a thread
   pool, and `POST /speak` returns 202 before a single sample is generated.

2. **Scratch WAVs live in /dev/shm, never under the repo.** The repo disk is
   ntfs3; concurrent writes/truncates there wedged the whole pipeline in
   unkillable D-state on 2026-07-17. The per-segment WAV is the
   highest-churn file in the pipeline, and /dev/shm is visible from inside
   the distrobox container, which is all the STT daemon needs.

3. **The SNAC daemon serves one `speak` per connection and is
   single-threaded** (`orpheus/speak.py:589-591` breaks the loop after
   handling it). One speech worker task owns that socket; two concurrent
   speak connections would deadlock the daemon's accept loop.

4. **Logs rotate by rename, never by truncate** — same ntfs3 lesson.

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
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse,
                               Response)

REPO = "/var/mnt/hdd/tts-amd"
sys.path.insert(0, os.path.join(REPO, "orpheus"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
from ipc import sock_recv_json, sock_send_json  # noqa: E402
# The segmenter is the hands-free listener's `capture_segment` state machine
# verbatim (hysteresis, 512 ms preroll, min-segment retry). Never
# re-implement it — that tuning cost real evenings.
from ignis_segment import CHUNK, SR, Segmenter  # noqa: E402
# The registry/job readers ignis-ctl.py uses for its spoken status report.
# The page shows the same facts as data; both go through that one module so
# the panel can never disagree with what he says out loud.
import ignis_agents  # noqa: E402
# ...and the one shared home for MUTATION. Stdlib-only by design, so the same
# file serves this venv python and the controller's system python; a row
# action that changes state runs through execute() here rather than growing a
# second implementation of the same guard.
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
# tmpfs, shared host <-> container. See headline note 2.
SHM_DIR = "/dev/shm/ignis-web"
CTL = os.path.join(REPO, "scripts", "ignis-ctl.py")
# Where ignis-ctl keeps the two-step confirmation token (elevation / undo).
AGENTS_DIR = os.environ.get("IGNIS_AGENTS_DIR", os.path.join(VOICE, "agents"))
PENDING_FILE = os.path.join(AGENTS_DIR, "pending.json")

HOST = os.environ.get("IGNIS_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("IGNIS_WEB_PORT", "8787"))

SNAC_RATE = 24000                # SNAC's native rate (orpheus/speak.py:33)
FRAMES_PER_CHUNK = 10
# Pace TTS sends to roughly realtime. SNAC generates faster than realtime, so
# dumping the whole utterance would leave the client holding seconds of audio
# that a barge-in then throws away — the user hears speech they already
# "heard" get cut. Keep the client's ring buffer near the 150 ms target with
# a small lead for jitter.
SPEAK_LEAD_S = float(os.environ.get("IGNIS_WEB_LEAD", "0.25"))
# The unit we FORWARD in, which is deliberately not the unit the SNAC daemon
# hands us: at frames_per_chunk=10 one chunk is up to ~850 ms of audio, and a
# pacing loop that can only act between chunks overshoots the buffer target by
# most of a second however small SPEAK_LEAD_S is. 40 ms slices put the lead
# back under the server's control (25 WS frames a second, which is a tenth of
# what the mic path already sends the other way).
SPEAK_SLICE_S = float(os.environ.get("IGNIS_WEB_SLICE", "0.04"))
SPEAK_SLICE_BYTES = max(2, int(SPEAK_SLICE_S * SNAC_RATE)) * 2
SPEAK_TEXT_MAX = 4000
SPEECH_Q_MAX = 32
# ~6.4 s of mic audio in flight. If the pump ever falls this far behind, the
# audio is stale anyway — drop the oldest rather than grow without bound.
AUDIO_Q_MAX = 200
OUT_Q_MAX = 512
# Client silence (no ping, no audio, no anything) before the session is
# reaped. The contract has the page send {"t":"ping"}; uvicorn's protocol
# level ping/pong is the first line of defence against half-open sockets and
# this is the second, for a client whose TCP stack is lying to us.
IDLE_DEAD_S = float(os.environ.get("IGNIS_WEB_IDLE_DEAD", "75"))
REAP_TICK_S = 5.0
# Control markers that travel on the mic queue with the audio frames (str,
# where a frame is bytes). See Session.queue_mic and mic_pump: every event
# that advances the segmenter's state machine is ordered against the audio
# by riding the same FIFO, so it can never be applied to a segmenter that has
# not yet seen the frames the user produced before it.
MIC_PTT_RELEASE = "ptt-release"
MIC_RESET = "reset"
DUCK = os.environ.get("IGNIS_WEB_DUCK", "1") != "0"
# Closing the last tab hands the GPU back (akhil, 2026-08-07: immediate
# release, no idle grace — a cold start on reconnect is the accepted cost).
# Kill-switch for when you want the models to stay warm across a reload.
RELEASE_GPU = os.environ.get("IGNIS_WEB_RELEASE_GPU", "1") != "0"
# How long the SNAC daemon gets to honour SIGTERM before SIGKILL. Its accept
# loop polls with a 1 s timeout and then unlinks its socket, so a clean stop
# takes about a second; anything past this is wedged.
SNAC_TERM_WAIT_S = 8.0
# Agent-overview poll. The registry is a directory of small JSON files with
# no change notification, so this is a poll — but only ever while a tab is
# open, and only the files whose mtime is inside the display window are read.
# Broadcasts are change-gated (see agents_watcher), so a quiet machine costs
# one stat sweep every few seconds and no traffic at all.
AGENTS_POLL_S = float(os.environ.get("IGNIS_WEB_AGENTS_POLL", "4"))
# How long the presence flag survives the last tab closing. A refresh, a
# dropped wifi frame or a laptop lid takes a few seconds to come back, and
# for every one of those seconds the OLD behaviour told the entire machine
# that nobody was listening: hooks fell silent, agentspeak dropped its
# utterances on the floor (ignis-web.py:1052 is the only record they ever
# existed), and the reminder timer skipped its turn. Clearing on a real
# departure is right; clearing on a blink is not, and the two are
# indistinguishable at the moment the socket closes — so wait a little and
# find out. Deliberately NOT applied to release_gpu_soon(), which akhil
# chose to keep immediate: handing the card back early costs a re-warm,
# while going quiet early loses words outright.
PRESENCE_LINGER_S = float(os.environ.get("IGNIS_WEB_PRESENCE_LINGER", "20"))

# Static assets: same directory only, harmless extensions only. The contract
# names `/app.js` and `/worklet-*.js`; this is a small superset so the
# front-end can add a stylesheet without a server change, but it can never
# escape web/ (checked by realpath below).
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
    can POST to this port, and this server can dispatch coding agents with
    elevated permissions. The token is also exactly what the later
    LAN/Tailscale phase needs, so it exists from day one rather than being
    retrofitted."""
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
    """Create ~/.config/voicemode/enabled — the ONE flag every existing
    speech producer already honours (agentspeak:68). Touching it here is what
    makes Claude hooks, the OpenCode plugin, ignis-job.sh and the reminder
    timer page-aware without a line changed in any of them.

    The file's EXISTENCE is the value and that contract is not changing —
    every consumer tests `[ -f ]`. We write our pid into it anyway, which no
    existing reader looks at and which lets presence_reclaim() tell a flag
    this server is standing behind from one a dead server left lying."""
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

    lifespan() clears the flag on entry and exit, but neither runs when the
    process is SIGKILLed (OOM, `systemctl kill -s KILL`, a hard reset) — and
    the flag that survives that tells every hook on the machine to keep
    talking to a room with nobody in it, forever, with nothing to indicate
    why. Called before presence_clear() at startup so the log distinguishes
    "we crashed last time" from an ordinary restart. The unit also carries an
    ExecStopPost for the cases systemd does observe."""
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

    The caller says WHY, because this is reached from two places that mean
    opposite things — a page arriving (the hold was wrong) and the server
    shutting down (the hold is moot) — and a log line that guessed would be
    wrong half the time."""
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
    # Re-check rather than trust the schedule: the cancel and a reconnect can
    # interleave, and the session set is the authority on whether anyone is
    # actually here.
    if hub.sessions:
        return
    presence_clear()
    hub.presence_task = None


# ------------------------------------------------------- GPU release on close

# One worker, so two overlapping teardowns serialise instead of racing; the
# lock below then makes the second one a no-op. Its own pool because AUX_POOL
# can be sitting in a 90 s SNAC cold start, and a release that queues behind
# the very daemon it is trying to stop is not a release.
GPU_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gpu")
GPU_LOCK = threading.Lock()


def _snac_daemon_pids():
    """PIDs of the SNAC daemon — matched on ARGV SHAPE, never with pkill -f.

    `pkill -f` has bitten this repo three times: the pattern matches the
    killing command's own cmdline, or an innocent shell that merely mentions
    the string. It is especially wrong here, because `speak.py serve` has
    four host-visible ancestors that all carry the same text —

        bash scripts/dbox.sh run .venv/bin/python orpheus/speak.py serve
        sh   /usr/bin/distrobox enter tts-amd -- sh -c cd … speak.py serve
        podman exec … sh -c cd … speak.py serve
        sh -c cd … && .venv/bin/python orpheus/speak.py serve
        .venv/bin/python /var/mnt/hdd/tts-amd/orpheus/speak.py serve   <-- this

    — and only the last one holds any VRAM. Killing the wrappers would leave
    the torch process (and the GPU memory) exactly where it was.

    So: require the argv to be precisely [<python>, <REPO>/orpheus/speak.py,
    "serve"]. A wrapper's argv[0] is bash/sh/podman and never matches; our
    own process cannot match either, because we are not named speak.py."""
    want = os.path.realpath(os.path.join(REPO, "orpheus", "speak.py"))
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
        if os.path.realpath(argv[1]) != want:
            continue
        pids.append(int(entry))
    return pids


def _stop_snac_blocking():
    """SIGTERM the SNAC daemon, SIGKILL only if it will not go.

    SIGTERM is the clean path: `orpheus/speak.py`'s accept loop polls with a
    1 s timeout, drops out on the flag, and unlinks its socket on the way,
    so the next `_ensure_snac_blocking` starts from a clean slate."""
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

    Both halves are required. `ollama stop` does not touch `speak.py serve`,
    which is a torch process inside the distrobox container holding the SNAC
    vocoder on the GPU — `scripts/ignis-gamemode.sh do_on` is the reference
    implementation and does exactly these two things for exactly this reason.

    Everything restarts on demand, which is what makes an immediate release
    affordable: `_ensure_snac_blocking` re-spawns the daemon before the next
    utterance, and ollama reloads a model on its first request.

    Safe to run twice (the lock makes the second call a no-op) and safe to
    lose the race (the session count is re-read at each step, not captured
    at schedule time — a reconnect that lands mid-teardown aborts it)."""
    if not GPU_LOCK.acquire(blocking=False):
        log("gpu release: already in flight, skipping this one")
        return
    try:
        # Re-check at the point of action, not at schedule time: a tab can
        # reconnect between the disconnect and this thread being picked up,
        # and tearing the models down under a live page is worse than
        # leaving them resident.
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
        # Second re-check: `ollama stop` takes a moment, and the SNAC kill is
        # the destructive half. If a page arrived while we were unloading,
        # stop here — ollama will simply reload on the next request.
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
    """Barge-in signal for the CLI producers that still read the file
    (agentspeak:35, ignis-ctl's may_speak). The server cancels natively; this
    keeps anything not yet routed through /speak in step."""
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
AUX_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="aux")
# The command layer's own pool, and it is deliberately not AUX_POOL — which is
# where row actions ran until Phase 3, and which can be sitting in a 90 s SNAC
# cold start (`_ensure_snac_blocking`). A board refresh that queued behind the
# speech daemon starting up is a board that looks broken. Not CTL_POOL either:
# that one is the controller's, and a mutating op already serialises against
# the controller through `cmd_lock` (see run_op) rather than through a shared
# worker count. Every op runs here, reads included: ignis_agents' readers walk
# a directory of small files on an ntfs3 disk, which is not event-loop work.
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
        self.closing = False
        self._overflow_logged = 0.0

    # -- inbound mic stream ------------------------------------------------
    # `on_audio` (receive loop) only ever ENQUEUES here; `mic_pump` is the
    # only thing that touches the segmenter's state machine. Anything that
    # ends, resets or otherwise punctuates the audio must therefore travel
    # in this same queue rather than reaching across into the segmenter:
    # otherwise it is applied to whatever state the pump happens to have
    # reached, which under any pump lag at all is not the state the user's
    # audio implies. A push-to-talk release taking that short cut read
    # `in_speech` before the speech had been fed and dropped the entire
    # utterance with no error, no log and no transcript.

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

        Markers are stepped over rather than discarded: a dropped release
        marker leaves the segment it was meant to close open forever, which
        is precisely the silent-loss failure this ordering exists to remove.
        Popping the whole queue and re-pushing all but the sacrificed frame
        is a full rotation, so the surviving order is unchanged."""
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
    # Everything the server sends goes through a queue drained by one writer
    # task per session: a WebSocket has a single send channel, and having
    # the TTS pump, the reaper and the command tasks all call send()
    # concurrently is how you get interleaved frames.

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

    `abort()` is called from the event loop while a worker thread sits in a
    blocking recv: shutting the socket down is what actually stops the
    daemon's stream. Merely dropping the frames on the floor would leave the
    daemon generating (and holding the GPU) for the rest of the sentence,
    and the next utterance would queue behind it."""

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
        self.vad = None              # silero, loaded once and shared
        self.snac = None             # SnacCall while speaking
        self.speak_task = None       # inner task for the current utterance
        self.cmd_lock = None         # one command through the controller at a time
        self.pending_id = None       # token id last announced to the page
        self.agents_last = None      # last {"t":"agents"} payload broadcast
        self.agents_digest = None    # its content hash, minus the timestamp
        self.agents_wake = None      # asyncio.Event, created in lifespan
        self.presence_task = None    # pending presence_clear during the linger
        # No confirm store here any more. Row confirmations used to live in
        # `self.agent_confirms`, in memory, which lost every armed one on a
        # restart and forced `Ctx.confirmed` to exist so the op layer would
        # not gate a second time. Phase 3 moved them to ignis_ops' on-disk
        # store: one derivation, one expiry check, one place a token is
        # consumed, and the CLI and the server now agree about what is armed.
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
        # Before presence_set, and unconditionally: a tab arriving during the
        # linger window finds the flag already up, so `first` is True but
        # there is nothing to set — the thing that actually needs doing is
        # calling off the teardown that is still scheduled.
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
            # Presence goes down after PRESENCE_LINGER_S, not now: a refresh
            # or a wifi blink is indistinguishable from leaving at this exact
            # moment, and being wrong costs spoken words that are never
            # recovered. The GPU below is the opposite trade and stays
            # immediate. If the loop is gone (shutdown), clear synchronously
            # — there will be no later.
            if self.loop is not None and PRESENCE_LINGER_S > 0:
                _cancel_presence_clear()
                self.presence_task = self.loop.create_task(
                    _presence_clear_later())
                log("presence: holding for %.0fs in case a page comes back"
                    % PRESENCE_LINGER_S)
            else:
                presence_clear()
            # Nothing can hear us and nothing will ask us anything, so the
            # ~14 GB of resident models are pure occupancy. Hand the card
            # back at once (akhil chose this over an idle grace period);
            # everything re-warms on demand. Fire-and-forget — the teardown
            # runs in GPU_POOL and re-checks the session count before it
            # acts, so a tab that reconnects meanwhile cancels it.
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
        # vad:false — our segments are already VAD-bounded with a 512 ms
        # preroll; whisper's internal VAD re-trim ate soft speech onsets
        # ("misses the start of what I say", 2026-07-18).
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
            # Daemon not up — the wrapper knows how to start it (and, being
            # a transcribe call itself, warms the model on the way).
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


def _snac_alive():
    if not os.path.exists(SNAC_SOCK):
        return False
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(SNAC_SOCK)
        sock_send_json(s, {"cmd": "ping"})
        resp = sock_recv_json(s)
        s.close()
        return bool(resp) and resp.get("status") == "ok"
    except (ConnectionError, OSError):
        return False


def _ensure_snac_blocking(timeout=90):
    """Start the SNAC daemon if its socket is missing — the same sequence
    `_speak_raw:20-42` uses (ollama first, then speak.py serve inside the
    distrobox), because the model lives on the GPU inside the container."""
    if _snac_alive():
        return True
    try:
        subprocess.run(["curl", "-sf", "http://localhost:8000/api/tags"],
                       capture_output=True, timeout=10, check=True)
    except Exception:
        log("ollama not running, starting it")
        with contextlib.suppress(Exception):
            subprocess.run([os.path.join(REPO, "scripts", "ollama.sh"),
                            "start-ollama"], capture_output=True, timeout=180)

    log("starting SNAC daemon (see orpheus/.snac-daemon.log)")
    python = os.path.join(REPO, ".venv", "bin", "python")
    speak_py = os.path.join(REPO, "orpheus", "speak.py")
    # Append, never truncate (ntfs3). start_new_session so the daemon
    # outlives this server exactly as nohup/setsid does for the CLI paths.
    logf = open(SNAC_LOG, "a")
    try:
        subprocess.Popen(
            [os.path.join(REPO, "scripts", "dbox.sh"), "run",
             "%s %s serve" % (python, speak_py)],
            stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
            start_new_session=True)
    finally:
        logf.close()
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(0.5)
        if _snac_alive():
            log("SNAC daemon ready in %.1fs" % (time.time() - t0))
            return True
    log("SNAC daemon failed to start within %ds" % timeout)
    return False


def _snac_stream(call, text, queue, loop):
    """Runs in SNAC_POOL. Pushes raw PCM16@24k chunks onto `queue`, then a
    None sentinel. Same exchange as `orpheus/speak.py:772` — only the sink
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
    """Runs in CTL_POOL. NEVER call this on the event loop — see headline
    note 1: this child speaks by POSTing back to /speak on this server."""
    env = os.environ.copy()
    env["IGNIS_WEB"] = "1"
    if conf is not None:
        env["IGNIS_STT_CONF"] = "%.3f" % conf
    for key, name in (("comp", "IGNIS_STT_COMP"),
                      ("no_speech", "IGNIS_STT_NO_SPEECH")):
        if sig and sig.get(key) is not None:
            env[name] = "%.3f" % sig[key]
    try:
        # python3, not the venv python: the controller is stdlib-only by
        # design and runs on host python everywhere else.
        p = subprocess.run(["python3", CTL, "handle", text],
                           env=env, timeout=600,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        err = (p.stderr or b"").decode(errors="replace").strip()
        if err:
            log("ignis-ctl stderr: %s" % err[:400])
        return (p.stdout or b"").decode(errors="replace").strip()
    except subprocess.TimeoutExpired:
        log("ignis-ctl handle timed out for %r" % text[:60])
        return ""


def _ctl_confirm(pending_id):
    """Runs in CTL_POOL. The button, and the only executing confirm route.

    This deliberately does NOT go through `handle "confirm"`. That used to be
    how the button worked, and it made the click and a spoken "go ahead"
    literally the same call — so the strongest thing the front-end had to
    offer (a control the room cannot operate) was worth nothing. `confirm-id`
    is not an intent, `route()` cannot emit it, and its argument is a
    content-derived token no utterance can produce.

    Same threading rule as _ctl_handle: this child speaks its outcome
    through agentspeak -> POST /speak on this server, so it must never be
    awaited on the event loop."""
    env = os.environ.copy()
    env["IGNIS_WEB"] = "1"
    try:
        p = subprocess.run(["python3", CTL, "confirm-id", pending_id],
                           env=env, timeout=600,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        err = (p.stderr or b"").decode(errors="replace").strip()
        if err:
            log("ignis-ctl stderr: %s" % err[:400])
        return (p.stdout or b"").decode(errors="replace").strip()
    except subprocess.TimeoutExpired:
        log("ignis-ctl confirm-id timed out for %r" % pending_id)
        return ""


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
        # The --ttl semantics agentspeak had on the flock: acks and murmurs
        # are only worth hearing NOW. One spoken "bear with me" landing 90s
        # late is worse than silence. Real replies never set a TTL.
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
    hub.loop.run_in_executor(AUX_POOL, _duck, "on")
    sent_s = 0.0
    t0 = None
    try:
        while True:
            pcm = await queue.get()
            if pcm is None or call.cancelled:
                break
            # Forward in SPEAK_SLICE_S slices rather than passing the SNAC
            # chunk straight through, and pace BEFORE each send rather than
            # after. Both halves are needed to hold the client's ring buffer
            # at the lead: the daemon's chunk is up to ~850 ms of audio, so
            # a loop that can only pace between chunks hands the page most
            # of a second in one go, and sleeping afterwards means the slice
            # has already landed. What is in that buffer when the user
            # interrupts is speech they must now un-hear (docs §3, §7).
            #
            # Time-to-first-audio is untouched: nothing is ever held back
            # while the lead is under target, so the deliberately small
            # first chunk from orpheus/speak.py's ChunkDecoder
            # (ORPHEUS_FIRST_FRAMES=3) still starts leaving as soon as it
            # arrives.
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
        # NOTHING in here may await. This block runs while a CancelledError
        # is propagating (barge-in cancels this task), and any await would
        # re-raise it immediately and skip the rest — leaving `speaking`
        # stuck true and a duck leaked at 30% forever, which is precisely
        # the failure class the duck refcount was already burned by.
        completed = not call.cancelled
        # Idempotent, and the thing that actually stops the daemon
        # generating if we bailed out early (no session left, error).
        call.abort()
        hub.snac = None
        hub.speaking = False
        hub.loop.run_in_executor(AUX_POOL, _duck, "off")
        if completed:
            hub.broadcast({"t": "audio_end"})
        hub.state()
        # No join on the reader thread: SNAC_POOL has exactly one worker, so
        # the next utterance's thread cannot start until this one returns —
        # and it returns at once because abort() shut the socket down. That
        # single worker IS the serialisation the single-threaded SNAC daemon
        # requires (it serves one `speak` per connection and breaks its loop
        # afterwards, orpheus/speak.py:589-591).


async def speech_worker():
    """The queue that replaces `agentspeak`'s flock. One utterance at a time,
    in order, with the same TTL drop — but without the fd-inheritance leak,
    the 28 unexplained lock timeouts or the stall detector, none of which can
    exist when one process owns playback."""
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
        # docs/web-protocol.md §6 and §8: with no tab open an announcement is
        # DROPPED, deliberately — reminders and job completions included.
        # akhil re-confirmed that policy on 2026-08-07 over queue-and-replay.
        # It must never be a SILENT drop, though: a lost reminder with no
        # trace is indistinguishable from a broken pipeline, and this log
        # line is the only place it is recoverable from.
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

def read_pending():
    """ignis-ctl arms a two-step confirmation by writing pending.json. Give
    it a stable id derived from its content so a click on a *stale* button
    can never confirm a newer, different elevation.

    This id is now the ONLY thing that can clear a pending action: since
    2026-08-07 the controller refuses spoken confirmation outright, and the
    button's `{"t":"confirm","id":…}` becomes `ignis-ctl.py confirm-id <id>`
    — a verb no transcript can reach, keyed on a value no one can utter.
    That is §5.8 of the migration doc, taken to its end.

    The derivation MUST match `ignis-ctl.py:pending_token()`, which is the
    authority that re-validates the id before executing. `validate-ignis.sh`
    (pending-id-agrees) fails if the two drift apart."""
    try:
        with open(PENDING_FILE) as f:
            p = json.load(f)
    except Exception:
        return None
    if time.time() > p.get("expires", 0):
        return None
    kind = "undo" if p.get("action") == "undo" else "elevation"
    pid = "%s:%s:%s" % (kind, p.get("job_id", "?"), p.get("expires", 0))
    return {"id": pid, "kind": kind, "job_id": p.get("job_id")}


def announce_pending(summary=""):
    p = read_pending()
    if not p:
        hub.pending_id = None
        return
    if p["id"] == hub.pending_id:
        return
    hub.pending_id = p["id"]
    hub.broadcast({"t": "pending", "id": p["id"], "kind": p["kind"],
                   "summary": summary})


# --------------------------------------------------------- agent overview
#
# What is running on this machine, as data. The controller answers "what is
# everyone doing" in three spoken sentences; this is the same question asked
# with the eyes, and it needs no wake word, no round trip and no LLM.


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

    Two things keep this cheap enough to run on a 4 s tick forever:
    the snapshot is only built while at least one tab is open, and a
    broadcast only happens when the payload differs from the last one. The
    snapshot carries epoch timestamps rather than rendered ages precisely so
    that "nothing changed" is a byte-for-byte fact — the page ages its own
    rows on a local timer."""
    while True:
        try:
            await asyncio.wait_for(hub.agents_wake.wait(), AGENTS_POLL_S)
        except asyncio.TimeoutError:
            pass
        hub.agents_wake.clear()
        if not hub.sessions:
            continue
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
# docs/web-protocol.md §3.3. This is the point of the whole refactor: until
# now, clicking a row composed the English sentence "tell Locke to " and
# shipped it back through the clarifier and the router so the server could
# recover an integer the page already had (web/app.js:727). A click carries an
# exact identity; this is the transport that lets it stay one.
#
# Three properties are load-bearing and none of them is obvious.
#
# 1. THE OPS RUN IN THIS PROCESS. `ignis_ops` is stdlib-only precisely so that
#    both the controller's system python and this venv python can import it,
#    and that is what finally makes `ctx.caller == "ui"` TRUE. Every phase
#    until now noted that the field lied: `do_stop_id` and `do_focus_id` pass
#    "cli" even when the board pressed them, because the board reached them by
#    spawning the controller (docs/command-protocol.md §2.4). It is also two
#    process spawns and ~120 ms saved per click.
#
# 2. NOTHING BLOCKS THE EVENT LOOP. Ops shell out (agent-registry.sh, git,
#    systemd-run, hush.sh, the `voicemode` script) and ops write files; see
#    headline note 1 for what awaiting a child on the loop thread costs here.
#    Every op goes to OPS_POOL, reads included.
#
# 3. A MUTATING OP TAKES `cmd_lock`, A READ-ONLY ONE DOES NOT. Row actions
#    took no lock at all until Phase 3 (drift #21), so a stop could execute
#    while a dispatch was still being routed by the model. A read that took
#    the lock would be worse in the other direction: the board's refresh would
#    queue behind a four-second LLM call.

# Ops the BOARD gates that the op layer does not, with the TTL the row uses.
#
# `job.stop` is `confirm="none"` in the registry and that is not a regression
# against docs/web-protocol.md §3.2 — the gate is a UI property ("the row
# leaves the board either way"), and making it an op-level token would mean a
# spoken "stop task three" also needed a click. So the op holds the weaker
# class and the transport arms explicitly (docs/command-protocol.md §2.9).
#
# It arms a REAL record in ignis_ops' store — same derivation, same file, same
# single-use and mismatch rules — never a private one. `hub.agent_confirms`
# was that private one and it is gone: it lost every armed confirmation on a
# server restart, and it was the reason `Ctx.confirmed` had to exist.
UI_CONFIRM_OPS = {"job.stop": 20}

# `rid` correlates a result with its request and is REQUIRED on `{"t":"op"}`:
# with twenty ops and a page that can fire several, a result has to say which
# request it answers (docs/command-protocol.md §4.2). The alias below has no
# rid at all, so it needs a value meaning "answer nobody" that is not a legal
# rid — and JSON null IS a legal rid, hence a sentinel object.
_NO_RID = object()
RID_MAX = 64


def _op_blocking(name, args, confirm, caller="ui"):
    """Runs in OPS_POOL. Returns the docs/command-protocol.md §1.1 envelope.

    Never raises: `execute()` catches everything an op body can throw, and the
    two branches above it here cannot throw at all."""
    ctx = ignis_ops.Ctx(caller=caller, logger=log)
    spec = ignis_ops.REGISTRY.get(name)
    if spec is None or not (confirm or name in UI_CONFIRM_OPS):
        # The ordinary route, and the one that matters: redeeming is
        # RE-EXECUTING the op with its token. `execute(op, args, confirm=id)`
        # is the only branch that hands a body the record's `captured` blob,
        # and `captured` is the only thing that lets job.dispatch/job.send
        # write perm:"full" (docs/command-protocol.md §5.4). A redeem route
        # that called `confirm.redeem` here instead would silently downgrade
        # every elevation the board ever granted — that exact bug has shipped
        # once already.
        return ignis_ops.execute(name, args, ctx, confirm=confirm)
    # Bind BEFORE arming or checking, so the dict a token is derived from on
    # the first click is the same dict it is checked against on the second — a
    # page that sent {"job_id": "42"} once and {"job_id": 42} the next time
    # would otherwise arm a token it could never redeem.
    bound = ignis_ops.coerce_args(name, args)
    if isinstance(bound, ignis_ops.Err):
        return ignis_ops.envelope(name, bound)
    if spec.confirm_class(bound) != "none":
        # The op layer gates THIS invocation itself, so arming and redeeming
        # are execute()'s and nothing here may add a second gate.
        # Double-gating is precisely the problem `Ctx.confirmed` was invented
        # to paper over, and it is not coming back.
        return ignis_ops.execute(name, bound, ctx, confirm=confirm)
    if name not in UI_CONFIRM_OPS:
        # A token was supplied for an op that is gated by nobody. Executing it
        # and ignoring the token is what `execute()` does — right for the CLI,
        # where `--confirm` on an ungated op is a typo — but wrong on a wire
        # where the sender believes it is redeeming something. It grants
        # nothing either way (the op was already reachable without a token),
        # so this is about the answer being true rather than about privilege:
        # the token named a different op, and that is a mismatch. Refused
        # without consuming, so the record it really named stays armed.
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


# The four refusals that mean "the confirmation gate stopped this", as
# opposed to "the op ran and said no". Nothing happened on any of them: no
# state changed, so no other tab needs telling and the board has not moved.
GATE_CODES = ("needs_confirm", "mismatch", "expired", "nothing_pending")


def op_gated(env):
    return (not env["ok"]) and env["error"]["code"] in GATE_CODES


def _op_log_line(env):
    """The line other tabs see in their log when the board moved under them.

    Deliberately terse and deliberately not a phrase layer: an op returns
    facts and Phase 4 is what turns them into sentences. Composed from
    `error.code`, never from `error.message` (docs/command-protocol.md §1.2)."""
    if env["ok"]:
        return "%s done." % env["op"]
    return "%s refused (%s)." % (env["op"], env["error"]["code"])


async def run_op(sess, rid, name, args, confirm, announce=_op_log_line):
    """One op, end to end: execute off the loop, answer the requester, tell
    the other tabs, wake the board.

    `announce` renders the broadcast line, or returns None for "say nothing".
    The row-action alias passes its own so the sentences the page has always
    shown do not change; everything else gets the terse default."""
    spec = ignis_ops.REGISTRY.get(name)
    mutates = bool(spec is not None and spec.mutates)
    if mutates:
        # Shared with run_command/run_confirm: a stop must not execute while a
        # dispatch is still being routed. Read-only ops stay outside it.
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
        # The board is stale by definition now — this is the one moment we
        # KNOW it changed, so do not make the user wait out the poll tick.
        wake_agents()
    return env



# ------------------------------------------------------- row actions
#
# The board became a control surface on 2026-08-07: until then the only thing
# a row could do was pre-fill the composer with "tell the claude session in
# X to ", and marking a session private was possible ONLY from inside that
# session — which is exactly when you are least likely to think of it.
#
# Two rules shape everything below.
#
# 1. A CLICK CARRIES AN EXACT IDENTITY. Every op names its target literally
#    and the controller resolves it with load_job_exact / a literal session
#    id. The fuzzy resolvers (resolve_job_target, _match_session) exist to
#    interpret speech and deliberately guess when they are unsure; a button
#    has nothing to guess about, and a guess here means stopping the wrong
#    task.
# 2. THE DESTRUCTIVE DIRECTION IS CONFIRMED, and the confirmation is bound to
#    the op AND the target. A token issued for "stop task 7" cannot execute
#    "private off on session X" — that binding, not the timing, is what makes
#    a second click safe on a board that redraws itself every four seconds.
#
# There is deliberately no per-row staleness token. The obvious design — hash
# each row's identity and `updated` into the snapshot, refuse on mismatch —
# refuses far more often than it protects: a running session's `updated`
# changes every turn, so "make this private" would fail precisely on the
# sessions most worth marking. The click handler closes over the row's own
# data, so a redraw cannot retarget it, and every op is either idempotent
# (private, focus) or self-healing (dismiss: the session's next hook writes
# the record straight back).

# One row action -> one op. `label` is display-only and never reaches an
# argument list; `kind`/`id` carry the identity.
#
# WHICH TARGET TYPE EACH OP TAKES IS DECLARED HERE, and that closes drift #23.
# Until Phase 3 `on_text` validated the op name and the SHAPE of `kind`/`id`
# and never that the op suited the target TYPE, so
# `{"op":"private-on","kind":"job","id":"42"}` cheerfully wrote a privacy mark
# named `job-42` — marking nothing, and unmarkable afterwards. Neither session
# op looks its target up (both are deliberately idempotent, and both must work
# on records the registry has already retired), so nothing downstream would
# ever have caught it. Refused twice now: here, by target type, and in
# ignis_ops' `session` coercion, which rejects `kind == "job"` for every
# transport (docs/command-protocol.md §5.3).
#
# WHICH DIRECTION IS GATED IS NOT DECLARED HERE, and that is the point of the
# migration: the op layer answers `needs_confirm` and hands back a token, and
# this table no longer has an opinion. `private-off` and `dismiss` are gated
# because their ops are (§2.13, §2.14); `stop` is gated because the BOARD
# gates it (UI_CONFIRM_OPS, §2.9) — a spoken "stop task three" still needs no
# click. There is one store now, on disk, and it survives a server restart.
#
# op -> (op name, target type, what the confirmation says)
AGENT_OPS = {
    "private-on":  ("session.private", "session", "make %s private"),
    "private-off": ("session.private", "session", "let Ignis see %s again"),
    "focus":       ("job.focus",       "job",     "focus on %s"),
    "stop":        ("job.stop",        "job",     "stop %s"),
    "dismiss":     ("session.dismiss", "session", "dismiss %s from the board"),
}
# Session ids are UUIDs and kinds are `claude`/`opencode`. Nothing reaches a
# subprocess argument list unvalidated even though there is no shell in the
# path — a session id with a slash in it would escape the registry's naming
# convention, which is a correctness problem before it is a security one.
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
# A job row's id is the task number and nothing else (web/app.js:978 sends
# String(j.id)). Bounded, because it becomes an int.
JOB_ID_RE = re.compile(r"^[0-9]{1,9}$")


def _agent_target_ok(kind, ident):
    return bool(AGENT_ID_RE.match(kind or "") and AGENT_ID_RE.match(ident or ""))


def _agent_op_args(op, kind, ident):
    """(op name, args) for one row action, or (None, why it cannot be one).

    The whole of the legacy message's translation, and the only place a
    `(kind, id)` pair becomes a typed identity."""
    spec = AGENT_OPS.get(op)
    if spec is None:
        return None, "unknown action %r" % op
    name, target, _summary = spec
    if target == "job":
        # `kind` is literally the string "job" in the snapshot the page
        # renders from (web/app.js:977), so a job op that arrives naming a
        # session kind is a bug in the caller, not a job to go looking for.
        if kind != "job" or not JOB_ID_RE.match(ident or ""):
            return None, "that row has no usable id"
        return name, {"job_id": int(ident)}
    if kind == "job" or not _agent_target_ok(kind, ident):
        return None, "that row has no usable id"
    args = {"session": {"kind": kind, "id": ident}}
    if name == "session.private":
        args["on"] = (op == "private-on")
    return name, args


def _phrase_session_op(op, ident, r):
    """One ignis_ops envelope, as the line the page has always shown.

    The registry ops print nothing on stdout (agent-registry.sh:363-415,
    :240-254), so the `out or done` passthrough never fired for them — which
    is why they can come through the command layer, which returns facts rather
    than a helper's stdout, with no change to a single character."""
    if r["ok"]:
        if op == "dismiss":
            return "Dismissed. The record is in retired/, not deleted."
        return ("%s is private now — I shall leave it be." if op == "private-on"
                else "%s is no longer private.") % ident[:12]
    if r["error"]["code"] == "timeout":
        return "That timed out."
    return "That did not work (%s exited %d)." % (
        op, r["error"].get("exit_code", 1))


def _phrase_job_op(op, asked, r):
    """The same, for the two job rows — and word for word what the controller
    printed when the board reached these by spawning it: `phrase_stop`
    (ignis-ctl.py:1837) and `do_focus_id` (:1871).

    Copied rather than imported, and deliberately. `ignis-ctl.py` is the
    system python's and this is the venv's; the boundary between them is a
    subprocess and stays one until that is revisited on purpose
    (docs/command-protocol.md §0). Phase 4's phrase layer is what deletes the
    second copy — it is the half of `do_*` that has not moved yet."""
    if op == "focus":
        if not r["ok"]:
            return "There is no task %s on record." % asked
        d = r["data"]
        return "Focus is on %s." % ignis_ops.job_label(
            {"id": d["job_id"], "name": d.get("name")})
    if r["ok"]:
        d = r["data"]
        return "Done. %s has been stopped." % ignis_ops.job_label(
            {"id": d["job_id"], "name": d.get("name")})
    e = r["error"]
    if e["code"] == "not_running":
        return "%s is not running — nothing to stop." % ignis_ops.job_label(
            {"id": e["job_id"], "name": e.get("name")})
    if e["code"] in ("no_such_job", "bad_args"):
        return "There is no task %s on record." % asked
    # `detail` and never `message`: a spoken or rendered reply is composed
    # from the code and the structured fields (docs/command-protocol.md §1.2).
    return "I could not stop task %s: %s" % (e.get("job_id", asked),
                                             e.get("detail") or e["message"])


def phrase_agent_op(op, ident, env):
    return (_phrase_job_op(op, ident, env) if AGENT_OPS[op][1] == "job"
            else _phrase_session_op(op, ident, env))


async def run_agent_op(sess, op, kind, ident, label, confirm=None):
    """`{"t":"agent-op"}` — the legacy row-action message, now an ALIAS over
    `{"t":"op"}`'s machinery. It stays for one release, because the page still
    sends it until Phase 3b (docs/web-protocol.md §3.2).

    Everything below the translation is `run_op`: the same thread pool, the
    same `cmd_lock`, the same one confirm store. What survives here is only
    what the page can still see — the `{"t":"agent-confirm"}` message, the
    `{"t":"error"}` refusals, and the sentences in the log."""
    name, args = _agent_op_args(op, kind, ident)
    if name is None:
        sess.send({"t": "error", "msg": args})
        return None
    env = await run_op(sess, _NO_RID, name, args, confirm,
                       announce=lambda e: phrase_agent_op(op, ident, e))
    if op_gated(env):
        code = env["error"]["code"]
        if code == "needs_confirm":
            # Nothing has happened: the op layer armed a token bound to this
            # op and these args, and the row asks the question in place.
            block = env["confirm"]
            sess.send({"t": "agent-confirm", "id": block["id"], "op": op,
                       "kind": kind, "target": ident,
                       "summary": AGENT_OPS[op][2] % label,
                       "ttl": int(block["ttl"])})
            return env
        # The two sentences the page has always shown. `mismatch` is refused
        # WITHOUT consuming the record (ignis_ops.take), so a stale click
        # cannot disarm a confirmation the user is still holding; an unknown
        # id reads as "expired" because from the button's point of view that
        # is what it is.
        sess.send({"t": "error",
                   "msg": "that confirmation was for something else"
                          if code == "mismatch"
                          else "that confirmation has expired"})
        return env
    log("agent-op %s on %s-%s: %s"
        % (op, kind, ident[:12], phrase_agent_op(op, ident, env)[:120]))
    return env


async def run_command(text, conf=None, sig=None, source="stt"):
    """Transcript -> controller -> reply. The controller speaks its own reply
    through agentspeak -> _speak_raw -> POST /speak on this server, so this
    function only surfaces the text for the page's log."""
    # Outside the lock: what was heard should appear in the page the instant
    # it is known, even if a previous command is still with the controller.
    hub.broadcast({"t": "transcript", "text": text, "conf": conf,
                   "source": source})
    async with hub.cmd_lock:
        hub.thinking = True
        hub.state()
        try:
            reply = await hub.loop.run_in_executor(
                CTL_POOL, _ctl_handle, text, conf, sig)
        finally:
            hub.thinking = False
            hub.state()
        if reply:
            hub.broadcast({"t": "reply", "text": reply, "final": True})
        else:
            # Empty stdout means a gate swallowed it (noise, clarify-noise)
            # — deliberate silence, not an error. Say so in the UI log so it
            # doesn't look like a hang.
            hub.broadcast({"t": "log", "level": "info",
                           "msg": "no reply (filtered as noise or handled "
                                  "silently)"})
        announce_pending(reply[:200] if reply else "")
        # A command is the most likely reason the board changed (dispatch,
        # stop, relay), and waiting out the poll tick to show it would make
        # the panel look slower than the reply that just arrived.
        wake_agents()
        return reply


async def run_confirm(pending_id):
    """The clicked Confirm button, end to end.

    Shares `cmd_lock` with run_command so a confirmation cannot execute
    interleaved with a command that is still being routed, and reports the
    outcome into the page's log exactly as a reply would."""
    async with hub.cmd_lock:
        hub.thinking = True
        hub.state()
        try:
            reply = await hub.loop.run_in_executor(
                CTL_POOL, _ctl_confirm, pending_id)
        finally:
            hub.thinking = False
            hub.state()
        if reply:
            hub.broadcast({"t": "reply", "text": reply, "final": True})
        # The record is gone (or was refused) — re-read so a superseded
        # button is not left on screen looking live.
        hub.pending_id = None
        announce_pending()
        wake_agents()      # a confirmed elevation/undo changes a job's state
        return reply


async def on_segment(samples, duration):
    """A VAD-bounded speech segment: transcribe it, then route it."""
    async with hub.cmd_lock:
        hub.thinking = True
        hub.state()
        try:
            text, conf, sig = await hub.loop.run_in_executor(
                STT_POOL, _transcribe_blocking, samples)
        finally:
            hub.thinking = False
            hub.state()
    if not text:
        log("segment %.1fs transcribed to nothing" % duration)
        hub.broadcast({"t": "log", "level": "info",
                       "msg": "nothing intelligible in %.1fs of audio"
                              % duration})
        return
    log("heard (%.1fs, conf %s): %r" % (duration, conf, text[:100]))
    # No wake-word handling and no noise gate here on purpose: ignis-ctl's
    # handle() already runs the shared ignis_noise heuristic on everything
    # (it covers the hotkey/CLI entry points too), and a second copy of
    # WAKE_RE is exactly the drift ignis_noise.py's docstring warns about.
    await run_command(text, conf, sig, source="stt")


# ------------------------------------------------------------------ mic pump

def _feed(seg, chunk):
    return seg.feed(chunk)


async def mic_pump(sess):
    """Drain this session's mic frames into the segmenter and act on events.

    The VAD runs in its own single thread: silero on 8x512 samples is fast,
    but 31 inferences a second on the event loop would add jitter to
    everything else (and the pacing of outgoing TTS is measured in tens of
    milliseconds).

    This task is the SOLE driver of the segmenter's state machine — feed,
    reset and the push-to-talk flush all happen here, in queue order. The
    receive loop hands work over as markers on `audio_in` (see
    Session.queue_mic) instead of calling into the segmenter itself, which
    is what makes a release land after exactly the frames that preceded it
    no matter how far behind this task has fallen."""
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
                    await cancel_speech("user spoke over Ignis")
            elif ev["event"] == "segment":
                asyncio.create_task(on_segment(ev["samples"], ev["duration"]))


async def flush_ptt(sess):
    """Push-to-talk release: close whatever segment is open.

    The segmenter has no explicit "end of turn" — it closes on silence. So
    feed it silence, exactly as the mic would have, and let the unchanged
    state machine (including the min-segment retry) decide. This keeps the
    tuned constants honest instead of adding a second code path.

    Called ONLY from `mic_pump`, when the release marker `on_text` queued
    comes round. Both halves of that matter: the `in_speech` test below is
    only meaningful once every frame the user sent before releasing has been
    fed, and this silence is only end-of-turn silence if it cannot overtake
    speech still sitting in `audio_in`. Reaching in from the receive loop
    broke both — it dropped whole utterances when the pump was behind, and
    reordered their tails when it was not."""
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
                asyncio.create_task(on_segment(ev["samples"], ev["duration"]))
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
    # CMD_SIL_MS=1400: 900 ms cut users off mid-thought (akhil, 2026-07-18).
    sess.seg = Segmenter(sil_ms=1400, max_s=25.0, vad=vad)


# ------------------------------------------------------------------ the app

async def reaper():
    """Half-open sockets are the reason the presence flag needs a watchdog:
    a reloaded tab that never sent a close frame would otherwise keep
    voicemode enabled forever, and every hook in the system would keep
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
    # No page is open yet, by definition. Reclaim first so the log says
    # whether the flag we are about to remove was our predecessor's corpse.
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
        # A linger in flight must not outlive the server: shutting down IS
        # the departure the hold was waiting to rule out.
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
    """"Make the computer talk" — token-gated, because otherwise any local
    process (or any web page the user visits) could put words in Ignis's
    mouth. Returns immediately: synthesis happens on the speech queue."""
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
    hub.add(sess)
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
        # Hello BEFORE the segmenter: loading silero takes ~1.6s the first
        # time, and the page should not sit there looking dead for it.
        # The contract has the page send `hello` first and this is the
        # "accepted" reply to it — but sending one on accept too costs
        # nothing and removes the chance of a client that waits for the
        # server's hello deadlocking against a server that waits for the
        # client's. The second one carries the mode the client asked for.
        send_hello(sess)
        hub.state()
        # Whatever the watcher last saw, immediately — a tab that opens onto
        # an unchanged board would otherwise render an empty panel until the
        # next actual change, which could be hours.
        send_agents(sess)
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
        # Synchronous first: an await here can re-raise a pending
        # CancelledError (server shutdown) and skip everything after it,
        # which would strand the presence flag with no page open.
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
               # Which STT engine the daemon is running (whisper|parakeet);
               # the page shows it, and the two score confidence on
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
                # Barge-in is the one thing that must NOT wait its turn in
                # the mic queue: it is about the speakers, not the
                # segmenter, and the user wants silence now.
                await cancel_speech("push-to-talk pressed")
        else:
            # End of turn. Queued, not applied here: this marker has to
            # arrive at the segmenter behind every frame the client sent
            # before releasing, and `mic_pump` may still be several
            # seconds' worth of audio behind (AUDIO_Q_MAX is 6.4 s and
            # exists because that is expected).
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

    if kind == "confirm":
        pid = str(msg.get("id") or "")
        p = read_pending()
        if not p:
            sess.send({"t": "error", "msg": "nothing is awaiting confirmation"})
            return
        if pid != p["id"]:
            # The button the user clicked belonged to a different (expired,
            # or superseded) request. Refuse rather than confirm the wrong
            # thing — this path can elevate a job to bypassPermissions.
            log("confirm rejected: stale id %r (current %r)" % (pid, p["id"]))
            sess.send({"t": "error", "msg": "that confirmation has expired"})
            hub.pending_id = None
            return
        log("confirm clicked for %s" % p["id"])
        hub.pending_id = None
        # `confirm-id`, NOT `handle "confirm"`. Routing the click through the
        # controller's natural-language entry point is what made the button
        # and a spoken "go ahead" the same call; the controller now refuses
        # the phrase and honours only this id.
        asyncio.create_task(run_confirm(p["id"]))
        return

    if kind == "agents":
        # The refresh button. Answers from the last snapshot at once and
        # nudges the watcher; if that finds anything different, the fresh
        # one follows a moment later.
        send_agents(sess)
        return

    if kind == "ops":
        # The capability list, generated from the registry rather than
        # maintained in the page (docs/command-protocol.md §1.4). Filtered to
        # what a UI caller may invoke, which is the same filter that keeps
        # `confirm.redeem` out of the router's view — one function, not a
        # habit spread over two components. Pure dict-building over an
        # in-memory registry, so it is the one command-layer message that does
        # not need a thread.
        sess.send({"t": "ops", "catalog": ignis_ops.catalog("ui")})
        return

    if kind == "op":
        # The command layer's WS transport. Every refusal below is an
        # `op-result` carrying the §1.1 envelope, NOT a `{"t":"error"}`: a
        # page that has to parse two shapes to find out what happened will
        # eventually parse only one of them.
        rid = msg.get("rid")
        if not isinstance(rid, str) or not rid or len(rid) > RID_MAX:
            # Answered on rid:null rather than dropped, so a page with a bug
            # in its correlation ids finds out from the server instead of
            # waiting for a reply that is never coming.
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
        # Not awaited: an op can sit on `cmd_lock` behind a command that is
        # still with the model, and the receive loop must keep draining mic
        # frames and heartbeats while it does.
        asyncio.create_task(run_op(sess, rid, name, args, confirm))
        return

    if kind == "agent-op":
        # An alias over `{"t":"op"}` since Phase 3, kept for one release
        # because the page still sends it (docs/web-protocol.md §3.2). The
        # arming, the binding and the single-use rule are the op layer's now;
        # nothing here decides which direction is gated.
        op = str(msg.get("op") or "")
        target_kind = str(msg.get("kind") or "")
        ident = str(msg.get("id") or "")
        label = str(msg.get("label") or ident)[:80]
        given = msg.get("confirm")
        given = str(given) if isinstance(given, str) and given else None
        asyncio.create_task(run_agent_op(sess, op, target_kind, ident, label,
                                         given))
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
        # Not fatal (the Tailscale phase will want it), but it must be a
        # deliberate act: this server dispatches coding agents.
        log("WARNING: binding %s — not loopback. Token auth is the only "
            "thing between the LAN and your agents." % HOST)

    config = uvicorn.Config(
        app, host=HOST, port=PORT, log_level="warning",
        # websockets (not wsproto — wsproto isn't installed) and protocol
        # level ping/pong, the first line of defence against half-open
        # sockets; the app-level reaper is the second.
        ws="websockets", ws_ping_interval=20.0, ws_ping_timeout=20.0,
        timeout_graceful_shutdown=5, access_log=False)
    uvicorn.Server(config).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
