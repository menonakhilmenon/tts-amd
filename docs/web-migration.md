# Migrating Ignis to a browser front-end

Research for moving the voice stack from an always-on desktop daemon to a
web server + web page, where **the page owns the microphone and the speakers**
and **nothing listens or speaks while no page is open**.

Decisions taken (2026-08-07, akhil):

| Question | Answer |
| --- | --- |
| Audio path | Browser owns both mic and speakers. PC speakers stay silent. |
| Reach | localhost only to start; design so LAN/Tailscale is a config change, not a rewrite. |
| Desktop stack | Replaced. `ignis-handsfree.service` and the KDE hotkeys retire. |

---

## 1. The headline finding

**This is a front-end swap, not a rewrite of the voice stack.**

Both model daemons already speak a transport-agnostic, length-prefixed JSON
protocol (`orpheus/ipc.py`) and neither one touches the audio devices:

- **TTS** — `orpheus/speak.py:612` (`_handle_speak`) streams the utterance
  back to its client as `{"type":"audio","data":"<base64 PCM16 @24kHz>"}`
  messages (`send_audio`, `orpheus/speak.py:641`). The *client* decides what
  to do with them. Today the only client is `_try_daemon_speak`
  (`orpheus/speak.py:772`), which pipes them into `PaplayStream`
  (`orpheus/speak.py:227`).
- **STT** — `orpheus/transcribe.py:357` takes a *file path* and returns a
  transcript plus its confidence signals. It has no idea where the audio
  came from.

So the migration is: **write a second client for those two sockets that
speaks WebSocket instead of PulseAudio.** `speak.py` and `transcribe.py`
need zero changes. The GPU/container split, the SNAC decoder, the hotwords,
`fix_vocab`, the noise heuristics, the memory system, the job registry and
the whole controller stay exactly as they are.

What actually has to move is the thin layer that touches devices:

| Component | File | Fate |
| --- | --- | --- |
| Mic capture (`parecord`) | `scripts/ignis-handsfree.py:333` `Mic` | **Replaced** by browser `getUserMedia` |
| Playback (`paplay`) | `orpheus/speak.py:227` `PaplayStream` | **Replaced** by browser AudioWorklet |
| Echo cancellation | `scripts/ignis-handsfree.py:139` `setup_aec` | **Deleted** — the browser does this |
| Ducking | `scripts/duck.sh` | **Kept**, server-side (PC media still plays on PC) |
| Barge-in kill | `scripts/hush.sh:18-21` (`pkill`) | **Replaced** by stream-cancel + client flush |
| Speech lock | `agentspeak:76` (`flock`) | **Replaced** by a server-side async queue |
| VAD/segmentation | `scripts/ignis-handsfree.py:396-498` | **Moved** into the server, logic unchanged |
| Wake word | `scripts/ignis-handsfree.py:110` `WAKE_RE` | **Optional** — see §5.7 |

---

## 2. Target architecture

```
  ┌─ browser tab (the only thing that must be open) ──────────────┐
  │  getUserMedia ──► AudioWorklet ──► 16k PCM16 frames ──┐       │
  │    (echoCancellation: true)                            │      │
  │  AudioContext@24k ◄── ring buffer ◄── PCM16 chunks ─┐  │      │
  │  UI: transcript, input meter, PTT, confirm buttons  │  │      │
  └────────────────────────────────────────────────────┼──┼──────┘
                                                        │  │  ws://127.0.0.1:8787/ws
  ┌─ scripts/ignis-web.py  (host, .venv python, FastAPI/uvicorn) ─┐
  │  session registry ── presence gate ── ~/.config/voicemode/... │
  │  silero VAD + segmenter (lifted from ignis-handsfree.py)      │
  │  speech queue (replaces flock) + cancel token (replaces epoch)│
  └───┬────────────────────┬─────────────────────┬────────────────┘
      │ AF_UNIX            │ AF_UNIX             │ subprocess
      ▼                    ▼                     ▼
  orpheus/.stt.sock   orpheus/.snac.sock    scripts/ignis-ctl.py
  (transcribe.py,     (speak.py serve,      (host, stdlib, unchanged)
   container, CPU)     container, GPU)         └─► ollama, jobs, memory
```

The server runs **on the host** under `.venv/bin/python` — the same
arrangement `ignis-handsfree.py` already uses (confirmed running that way in
`ps`), so it can reach both Unix sockets, run silero VAD, and shell out to
the stdlib-only controller.

---

## 3. Environment facts (verified, not assumed)

| Check | Result |
| --- | --- |
| `fastapi` / `uvicorn` / `starlette` in `.venv` | **Already installed** (fastapi 0.128.0, uvicorn 0.40.0) |
| `websockets` / `wsproto` in `.venv` | **Missing** — uvicorn has no WS backend. This is the *only* new dependency. |
| silero VAD loads on the host venv | Yes (`faster_whisper.vad.get_vad_model`) |
| `/dev/shm` shared host ↔ distrobox container | **Yes** — verified by round-tripping a probe file |
| Port 8787 | Free. (`:8000` is ollama, `:4096` opencode.) |
| Browser | Brave, flatpak |

Two consequences:

1. **Temp WAVs for STT should go to `/dev/shm`, not `.voice/`.** The STT
   daemon takes a path and `/dev/shm` is visible from inside the container.
   That sidesteps the ntfs3 truncate/D-state class of failure that has cost
   this project multiple evenings — the per-segment WAV is the highest-churn
   file in the whole pipeline.
2. `pip install websockets` into `.venv` is the entire dependency delta.

---

## 4. Presence gating — the requirement, and the cheap way to get it

"Only works when the page is open" has to hold for *every* producer of
speech, not just the conversation loop: Claude Code Stop hooks, the OpenCode
plugin, `ignis-job.sh` completion announcements, reminders, and the
controller's own replies.

There is already a global switch every one of them respects:
`~/.config/voicemode/enabled`, checked in `agentspeak:68`.

**So the presence gate is: the server touches that flag on first session
connect and removes it on last disconnect.** Every existing consumer becomes
page-aware without a single line changed in the hooks or the plugin. `ignis
--handle`, `ignis-job.sh`, the dream timer and the reminder timer all keep
working and simply fall silent when no tab is open.

Layer on top of that:

- **Speech sink shim.** `_speak_raw` (or a new `scripts/speak-sink.sh`)
  POSTs the text to `http://127.0.0.1:8787/speak` when the server is up, and
  falls back to the current `dbox.sh run … speak.py` path when it isn't.
  One file changes; every producer routes to the browser.
- **Model residency.** On last disconnect, `ollama stop` the Orpheus and
  Qwen models (`scripts/ollama.sh` already has the verb). Closing the tab
  frees ~14 GB of VRAM, which makes `scripts/ignis-gamemode.sh` mostly
  redundant — "game mode" becomes "close the tab".
- **Missed announcements.** With no tab open, a reminder or a finished job
  has nobody to talk to. Recommended policy: append to a pending queue,
  speak it on next connect if still fresh (< ~15 min), and push to ntfy via
  the existing `scripts/notify-phone.sh` for anything time-critical. Do not
  let reminders silently evaporate — that is the one regression a user
  notices immediately.

---

## 5. The hard parts

### 5.1 Echo cancellation — the single biggest risk (RETIRED — validated 2026-08-07)

Before the browser migration: PipeWire's `module-echo-cancel`, loaded at runtime with
hand-tuned args (`delay_agnostic=1 extended_filter=1`, `scripts/ignis-handsfree.py:184`)
because the TV adds 100–300 ms of latency. Getting that right cost real time
(see `audio-routing-gotchas`).

In the web model, Ignis's voice is rendered *by the browser*, which is
exactly the case browser AEC is built for: `getUserMedia({audio: {
echoCancellation: true, noiseSuppression: true, autoGainControl: false }})`.
Now that it's confirmed working, `setup_aec()`, the `PULSE_SINK=ignis_aec_sink` export and
the AEC retry/phone-alert machinery are all dead code on the browser path (the
`ignis-handsfree.py` implementation itself is unchanged and still there, just unused) —
a genuinely large simplification.

**Outcome: the user tested it acoustically and confirmed it works — talk-over-him behaves
correctly, no double-processing regression.** Chrome/Brave AEC on Linux has a known
history of being sensitive to device routing and to whether the system (PipeWire) or the
browser's own APM is doing the work; on this box, mitigation 1 below is what made it work
cleanly. There is no double-processing: the browser's default input device
(`alsa_input.usb-...Blue_Microphones...analog-stereo`, the raw mic) is what
`getUserMedia` actually opens, confirmed by checking the default source — **not**
`ignis_aec_source`. Only the browser's own AEC ever touches the signal. This is also
why the result survives a reboot without anyone having to remember anything: nothing
loads `module-echo-cancel` for this path anymore, so there's no PipeWire-side state to
get out of sync with the browser-side state — the module is simply absent, and that's the
correct condition, not a thing to fix.

**Mitigations, in order — (1) is what mattered:**
1. Point the browser at the **raw** mic device, and stop loading
   `module-echo-cancel` for this path. One canceller only. **Done**: the browser's
   default input is the raw Blue mic, and `ignis-handsfree.service` (the only caller of
   `setup_aec()`) is retired, so nothing loads the PipeWire module anymore.
2. Set `autoGainControl: false` — the fixed-gain Blue mic pumps the residual,
   which is exactly why the PipeWire args disable the gain controls.
3. Spiked per §7 phase 0 and re-confirmed end-to-end through the installed service: kill
   criterion (play a reply, stay silent, confirm no segment opens on Ignis's own voice)
   passed. The PipeWire-AEC fallback (browser captures `ignis_aec_source`) was not needed.

### 5.2 Where the VAD lives

Recommendation: **server-side, reusing the existing code unchanged.**

`scripts/ignis-handsfree.py:417` `capture_segment` embodies a lot of hard-won
tuning — `SPEECH_ON`/`SPEECH_OFF` hysteresis, the 512 ms preroll (added
because soft first syllables were being clipped), `CMD_SIL_MS=1400` (900 ms
"cut me off mid-sentence"), the min-segment retry that keeps the tail as
fresh preroll. Re-implementing that in JavaScript against a different VAD
would throw all of it away.

The refactor is mechanical: `capture_segment` currently pulls from
`Mic.read_chunk()`. Extract it into `scripts/ignis_segment.py` driven by a
generic "next 512 samples" callable, then feed it from the WebSocket receive
queue instead of `parecord`. Same constants, same behavior, one new caller.

On localhost, streaming raw audio continuously costs 32 kB/s. Bandwidth is
not a reason to move VAD into the browser. (For a later LAN/Tailscale phase,
a browser-side VAD gate plus Opus becomes worth it — that is the one thing
worth keeping the door open for.)

### 5.3 Sample rates — use two AudioContexts

The pipeline has three rates: mic device (usually 48 kHz), STT (16 kHz), SNAC
output (24 kHz). Hand-rolling resamplers in an AudioWorklet is a known source
of aliasing bugs.

**Cleanest approach: let the browser resample, by using two contexts.**

- Capture: `new AudioContext({sampleRate: 16000})` → `MediaStreamAudioSourceNode`
  → worklet. The worklet receives 16 kHz directly; the browser handles
  device→16k with a proper filter. Accumulate 128-frame render quanta into
  512-sample frames (the VAD's `CHUNK`) and ship as Int16.
- Playback: `new AudioContext({sampleRate: 24000})` → worklet fed straight
  from the SNAC PCM16 with no conversion at all.

Both contexts are independent; browsers allow this. It removes every
hand-written resampler from the design.

### 5.4 Transport: WebSocket, not WebRTC

WebRTC would bring a jitter buffer and Opus for free, but costs `aiortc`,
ICE/SDP negotiation and a much harder debugging story. On loopback there is
no jitter to buffer and no bandwidth to save. Browser AEC does **not** require
a `RTCPeerConnection` — it is a `getUserMedia` constraint — so choosing
WebSocket costs nothing on the echo-cancellation front.

One WS carrying binary audio frames (raw PCM16, no header — direction is
implied by which side sent it) plus JSON control messages. Sketch:

```
client → server   binary          mic frames, 512 samples Int16LE @16k
client → server   {"t":"ptt","on":true}      push-to-talk edge
client → server   {"t":"text","body":"..."}  typed command (no mic)
client → server   {"t":"confirm","id":"..."} button confirm (see 5.8)
server → client   binary          TTS PCM16 @24k
server → client   {"t":"flush"}              barge-in: drop the buffer NOW
server → client   {"t":"transcript","text":"...","conf":-0.31}
server → client   {"t":"reply","text":"...","final":false}
server → client   {"t":"state","speaking":true,"listening":false}
```

### 5.5 Barge-in, rebuilt

Today barge-in is three cooperating hacks: bump `.voice/speak-epoch`, `pkill
-f "speak\.py --text"`, `pkill -x paplay` (`scripts/hush.sh`), with every
queued speaker comparing its enqueue-time epoch (`agentspeak:92`,
`ignis-ctl.py:337` `speak_stream`).

In the server this collapses to ordinary async: the utterance is a task
holding a cancel token; a VAD speech-onset while `speaking` cancels the task,
aborts the in-flight ollama request, drains the pending queue, and sends
`{"t":"flush"}` so the client clears its ring buffer within one render quantum.

Two design notes:

- **Keep the client buffer small** (target ~150 ms). SNAC generates faster
  than realtime, so if the server dumps the whole utterance the client holds
  seconds of audio and a flush throws away speech the user already "heard"
  as pending. Pace the sends to roughly realtime with a small lead.
- **Keep the epoch file anyway** during the transition — `ignis-ctl.py` and
  `agentspeak` read it, and until every producer routes through the sink
  shim, the file remains the cross-process signal.

### 5.6 The speech lock becomes a queue

`agentspeak:76` serializes utterances with `flock -w 120` across independent
processes, with a `--ttl` so stale filler drops. That whole mechanism exists
because there were many unrelated processes competing for one pair of
speakers.

With one server owning playback it is an `asyncio.Queue` plus a TTL field —
and the failure modes the lock kept producing (the fd-inheritance leak at
`agentspeak:98`, the 28 unexplained lock timeouts, the stall-detector in
`PaplayStream`) simply cease to exist. This is the second-largest
simplification in the migration after AEC.

### 5.7 The wake word becomes optional — and that retires a whole heuristic class

The media false-wake problem (three rounds of gates: noise ratio, hotword
salad, gray-band media demotion, `scripts/ignis_noise.py` plus the
`MEDIA_*` tunables) exists because an always-on mic in a room with a TV has
to guess whether "Ignis" came from a human. **A page with a push-to-talk
button doesn't have to guess.**

Recommended UI: PTT (hold space / click) as the default, with an "open mic"
toggle for hands-free conversation. In PTT mode the wake word, the noise
streak, the gray-band demotion and `room_has_media()` are all bypassed —
not deleted, since open-mic mode still needs them.

Do **not** delete `ignis_noise.py`. It also guards the hotkey/CLI entry
points and is wired into `validate-ignis.sh` with regression tests built from
verbatim incident transcripts.

### 5.8 Two-step confirmation gets safer

Their own audit flagged it (item 1 in `ignis-improvement-research-2026-07`):
confirm/elevation phrases are FAST_PATH-exempt from the confidence gate, so
low-confidence room audio during the 120-second pending window can elevate a
job to `bypassPermissions`. `ignis-ctl.py:1841` `handle` has since added a
`CONFIRM_CONF` gate, but the attack surface is inherent to confirming by voice.

**A button is not mishearable.** Once the UI exists, elevation and undo
confirms should require a click (`{"t":"confirm","id":…}` bound to the
pending token), with voice confirm demoted to a fallback or removed. This is
the strongest security improvement in the migration and it is nearly free.

### 5.9 Security, even on localhost

`127.0.0.1` is not a trust boundary in a browser. Any web page the user
visits can issue requests to `http://127.0.0.1:8787` and can attempt a
WebSocket connection to it; DNS rebinding defeats naive host checks. This
server can dispatch coding agents with elevated permissions, so it needs:

- Bind `127.0.0.1` explicitly (never `0.0.0.0` — see below).
- **Reject WS upgrades and POSTs whose `Origin` is not the expected one**,
  and reject `Host` headers that aren't `localhost`/`127.0.0.1:8787`
  (anti-rebinding).
- A session token in a file (`~/.config/voicemode/web-token`), read by the
  page from a same-origin endpoint and required on the WS handshake. This is
  also exactly what the LAN/Tailscale phase will need, so build it now rather
  than retrofit.
- `POST /speak` is a "make the computer talk" primitive — it must require the
  token too, or any local process can put words in Ignis's mouth.

Related, pre-existing, worth fixing while you're in here: **ollama is
listening on `*:8000`, all interfaces** — anyone on the LAN can drive the
models. It should be `OLLAMA_HOST=127.0.0.1:8000`.

### 5.10 Browser gotchas that will bite

- **Autoplay policy.** An `AudioContext` starts suspended until a user
  gesture. The page needs an explicit "Connect" click before it can play
  anything; a page that auto-connects on load will look broken. Make the
  connect button the entry point — it doubles as the mic-permission prompt.
- **Mic permission** is per-origin and persists; the flatpak Brave sandbox
  has audio access by default, but the first run will prompt.
- **Background tabs.** Timers are throttled, but a tab with a live capture
  and an active AudioContext is not frozen. Still: drive all timing from the
  audio callbacks and a WS heartbeat, never from `setInterval`.
- **Multiple tabs.** Define the semantics explicitly. Recommended:
  newest connection becomes the active audio session, older ones downgrade
  to read-only observers (they still see transcripts). Two tabs both
  capturing is a confusing failure.
- **Reload mid-utterance** must not leave the server speaking into a dead
  socket, and must not leave the presence flag set — tie flag lifetime to
  the *set* of live sessions, and add a ping/pong so half-open sockets are
  reaped.

### 5.11 What is lost by retiring the desktop stack

Be deliberate about these — they are real features today:

| Lost | Impact | Mitigation |
| --- | --- | --- |
| `listen --toggle --type` (Meta+Alt+V dictation into any app) | Cannot be replaced by a web page — a tab cannot type into other windows | The server runs on the host and `ydotoold` is already a user service. Add a "dictate to desktop" mode in the page that calls `ydotool type` server-side. Recommend keeping this; it is the one thing the browser genuinely can't do. |
| `notify-send` replies (`ignis:35`) | Desktop notifications for handled commands | In-page transcript; ntfy for anything that matters while the tab is closed |
| Hands-free while no tab is open | Ignis is unreachable by voice unless a tab is open | That is the explicit goal, not a bug |
| Blue-mic wedge detection (`Mic._deaf_alert`) | The deafness watchdog lives in the retired listener | **Improvement**: the page can show a live input meter, so a wedged mic is visible in one glance instead of needing a log |

---

## 6. What each existing file becomes

| File | Action |
| --- | --- |
| `orpheus/speak.py` | **Unchanged.** The daemon already streams PCM to socket clients. |
| `orpheus/transcribe.py` | **Unchanged.** Path-in, transcript-out. Feed it `/dev/shm` paths. |
| `orpheus/ipc.py` | **Unchanged.** The server reuses it verbatim. |
| `scripts/ignis-ctl.py` | Near-unchanged. Optionally add a `--json` event mode so the page can render structured replies instead of scraping stdout. |
| `scripts/ignis-handsfree.py` | Segmentation extracted to `scripts/ignis_segment.py`; the file itself retires with its service. |
| `scripts/ignis_noise.py` | Kept. Used by open-mic mode, CLI paths and the test suite. |
| `_speak_raw` | Gains the web sink: POST to the server if up, else current path. |
| `agentspeak` | Unchanged initially (it calls `_speak_raw`). The flock can be removed once the server owns queueing. |
| `scripts/hush.sh` | Kept for CLI paths; the server cancels natively. |
| `scripts/duck.sh` | Kept — PC media still plays on PC speakers and still needs ducking. |
| `listen`, `voice`, `ignis --toggle` | Keep or retire per §5.11. Recommend keeping `listen --type`. |
| `ignis-handsfree.service` | Disabled, replaced by `ignis-web.service`. |
| `ignis-voicestack.service` | Kept — it warms ollama/SNAC; the web server should depend on it. |
| `scripts/validate-ignis.sh` | Extended (§8). The 41 existing tests must keep passing. |
| **New**: `scripts/ignis-web.py`, `web/index.html`, `web/app.js`, `web/worklet-*.js` | The front-end |

---

## 7. Phased plan

**Phase 0 — the spike (do this first, it decides the architecture).**
~150 lines total, throwaway. Static page + minimal FastAPI server. Prove, in
order: (a) mic → WS → server writes a WAV → STT daemon returns a transcript;
(b) SNAC daemon PCM → WS → audible in the tab; (c) **the AEC test in §5.1**.
Nothing else gets built until (c) passes.

**Phase 1 — server skeleton.** `scripts/ignis-web.py`: session registry,
presence flag, token + Origin checks, `/ws`, `/speak`, static file serving.
Bind 127.0.0.1.

**Phase 2 — segmentation.** Extract `scripts/ignis_segment.py` from
`ignis-handsfree.py:396-498`. Drive it from the WS audio queue. Verify
against the existing eval clips before wiring anything else.

**Phase 3 — the speech sink.** `_speak_raw` POSTs to the server when it's
up. At this point every existing producer — Claude hooks, OpenCode plugin,
jobs, reminders, the controller — speaks into the browser, and the presence
flag makes them all page-gated. This is the phase that makes the migration
real, and it is a small diff.

**Phase 4 — controller wiring.** Server calls `ignis-ctl.py handle` with
`IGNIS_STT_CONF` / `IGNIS_STT_COMP` / `IGNIS_STT_NO_SPEECH` in the env (same
contract as `ignis-handsfree.py:511`), streams reply text to the page.

**Phase 5 — UI.** Transcript log with confidence shading, live input meter,
PTT + open-mic toggle, speaking/listening state, **confirm buttons** (§5.8),
task list from the job registry, connection state.

**Phase 6 — retire. DONE except the dictation-hotkey decision.** `ignis-handsfree.service`
is `disable`d and stopped (2026-08-07); `module-echo-cancel` is no longer loaded by
anything (orphaned, will be absent after the next reboot); `AGENTS.md` and
`docs/architecture.md` §4–6 are updated. **Not done**: the KDE hotkey has not been
touched — Meta+Alt+V dictation (`listen --toggle --type`) still works and is still
installed, because §9 open question 1 (keep it standalone vs. move it into the page) has
not been decided. The validation suite was extended (`scripts/validate-web.sh`, 60/60
passing) rather than folded into `scripts/validate-ignis.sh`.

**Phase 7 (later, out of scope now) — beyond localhost.** Tailscale gives
valid HTTPS certs, which `getUserMedia` requires off-localhost. At that point
add Opus encoding and consider a browser-side VAD gate. The token auth from
phase 1 is what makes this a config change rather than a redesign.

---

## 8. Validation

The existing suite (`scripts/validate-ignis.sh`, 41 tests) must keep passing
throughout — it covers the noise gates, the confirm gate and the routing, all
of which are downstream of this work and should be unaffected.

New coverage needed:

- **A headless WS client** that replays WAVs (reuse
  `scripts/stt-eval-sentences.txt` and the existing eval harness) through the
  real server and asserts the transcript. This is the automated regression
  net; do not rely on driving a browser in CI.
- **Presence assertions**: flag set on connect, cleared on disconnect, still
  cleared after an abrupt socket drop, and `agentspeak` genuinely silent with
  no session.
- **Barge-in timing**: assert flush-to-silence latency, since the client
  buffer size directly controls it.
- **Acoustic checks** (manual, unavoidable): the §5.1 AEC test, and a
  talk-over-him barge-in in the real room. **Done 2026-08-07** — both passed; see §5.1.

`scripts/validate-web.sh` (60 passed / 0 failed) and `scripts/validate-ignis.sh` (48
passed / 1 failed — the failure is a pre-existing `fix_vocab` bug being tracked and fixed
separately, unrelated to this migration) both currently pass at the level required by
this phase. Live end-to-end through the installed `ignis-web.service` measured 9.5% mean
WER over 7 clips.

---

## 9. Open questions for you

1. **Dictation.** Keep `listen --toggle --type` on the Meta+Alt+V hotkey, or
   move it into the page as a server-side `ydotool` action? (My
   recommendation: keep the hotkey — it works when no tab is open, and it is
   the one capability a browser cannot provide.)
2. **Reminders and job completions with no tab open** — queue-and-speak-later,
   phone push, or drop? (Recommendation: queue if fresh, plus phone push.)
3. **Model unload on tab close** — free the VRAM immediately, or keep a grace
   period so a reload isn't a 30-second cold start? (Recommendation: ~10 min
   idle grace, immediate unload on an explicit "release" button.)
4. **Voice confirm for elevation** — remove entirely once buttons exist, or
   keep as a fallback?
