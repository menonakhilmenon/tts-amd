# Architecture

This document explains how the system is put together and why it is put together that
way. It is aimed at someone who has just cloned the repo and wants to understand the
shape of the thing before changing any of it.

For the concrete surface of each command see [cli-reference.md](cli-reference.md) and
[scripts-reference.md](scripts-reference.md); for every tunable see
[configuration.md](configuration.md); for getting it running see
[installation.md](installation.md); for the failure modes that shaped the design see
[troubleshooting.md](troubleshooting.md); for the voice model itself see
[training.md](training.md); for the full interface contract and rationale of the browser
front-end covered in §6 below see
[web-protocol.md](web-protocol.md) and [web-migration.md](web-migration.md).

---

## 1. What Ignis is

Ignis is an offline-first voice assistant whose job is to drive coding agents. You
speak; it works out what you meant; it dispatches work to Claude Code or OpenCode,
relays instructions into sessions you started yourself, reports on what everything is
doing, and answers in character in a synthesized voice. The persona is Ignis Scientia
from Final Fantasy XV, and the voice is a LoRA fine-tune of Orpheus trained on game
audio — the personality is not decoration, it is the interface, because a status report
you can listen to while looking at something else is worth more than one you have to
read.

"Offline-first" is a precise claim, so here is the boundary. Everything in the sensory
and cognitive loop runs on this machine: text-to-speech (the `ignis-orpheus` model on
Ollama plus a resident SNAC decoder), speech-to-text (faster-whisper, or optionally
sherpa-onnx Parakeet, both on CPU so the GPU stays free), wake-word detection (Silero
VAD segmentation plus a fuzzy match over the local transcript), command routing and the
clarification layer (Qwen3-30B-A3B on Ollama, with a small `llama3.2:3b` as a fast
fallback), reply summarization for speech, and memory embeddings
(`nomic-embed-text`). Two things are not local. The **coding agents themselves** —
`claude` and `opencode` — are cloud inference by nature; that is the work you are
asking for, and Ignis is the local shell around it. And **one cloud LLM**
(`zai-coding-plan/glm-5.1`, reached through the shared OpenCode server as a tool-less
one-shot agent) is used as a *fallback only*: when the local smart model is unreachable
or too slow for clarification, status composition or chat, and as the default author of
the nightly memory consolidation, which itself falls back to the local model if the
cloud call fails. Pull the network and Ignis still hears you, still talks, still
remembers, and still routes; it just cannot dispatch a coding job.

---

## 2. The three planes

The system separates cleanly into three planes. Each has its own failure domain, its
own latency budget, and its own process lifetime, and most of the load-bearing design
decisions are about the seams between them.

**The audio plane** is the transducer layer and knows nothing about intent. In one
direction: microphone to PipeWire capture to a WAV to the STT daemon to text. In the
other: text to the Orpheus token generator to the SNAC decoder to PCM to `paplay`. It
is deliberately dumb, deliberately serialized, and it owns all the real-time
constraints. Its interfaces are two Unix sockets and a handful of files under `.voice/`.

**The control plane** is the Ignis controller, and it is a pipeline of five stages:
*clarify* (repair the transcript against context), *route* (decide which **op** this
utterance names), *bind* (turn "the clock task" into `{"job_id": 42}`), *execute* (do
the thing, and return facts), *phrase* (say what happened). It is a short-lived process
— one invocation per utterance — and it is deliberately stdlib-only Python so it runs on
the host interpreter with no venv and no warm-up. All its durable state lives in files.

The seam that matters is inside this plane rather than at its edges. **Everything up to
and including `bind` may guess; nothing after it may.** `clarify` and `route` are model
calls and `bind` runs the fuzzy resolvers; `execute` is `scripts/ignis_ops.py`, takes
exact identities only, and is the single entry point for every state change on the
machine — the browser board and the shell reach it directly, with no model in the path
at all. A model's entire output is an op name and a handful of spoken descriptions;
it is never asked for a task number and the schema it answers cannot express one.

**The agent plane** is where coding work actually happens. It has three entry shapes:
*dispatched jobs* (Ignis starts an agent, owns its process group and its lifecycle),
*active-session relay* (Ignis injects an instruction into a Claude session it did not
start, through the Stop hook inbox), and the *registry* (a machine-wide directory of
every agent session, fed by hooks and the OpenCode plugin, which is what makes status
reports cover work you started by hand).

The planes interact only through narrow, file-or-socket interfaces, which is what lets
any one of them be down without taking the others with it:

```
                 ┌──────────────────────── AUDIO PLANE ────────────────────────┐
                 │                                                             │
   mic ──► PipeWire ──► listen / handsfree ──► .stt.sock ──► STT daemon        │
                 │                                     (container, CPU int8)   │
                 │                                              │              │
                 └──────────────────────────────────────────────┼──────────────┘
                                                    transcript  │  + confidence
                                                                ▼
                 ┌─────────────────────── CONTROL PLANE ───────────────────────┐
                 │                                                             │
                 │   clarify ─► route ─► bind ───╂─► execute() ─► phrase       │
                 │   Qwen3-30B local, GLM cloud  ┃  scripts/ignis_ops.py       │
                 │        may guess ───────────► ┃ ◄─── guesses nothing        │
                 │   browser click / CLI / hook ─┚  (no model in this path)    │
                 │        │                              │         │           │
                 └────────┼──────────────────────────────┼─────────┼───────────┘
                          │ memory read/write            │         │ reply text
                          ▼                              ▼         ▼
                 .voice/agents/memory/       ┌──── AGENT PLANE ────┐  agentspeak
                 (working/long-term/archive) │ jobs · relay ·      │       │
                                             │ registry            │       │
                                             └─────────┬───────────┘       │
                                                       │ hooks / plugin    │
                                                       └───────────────────┤
                 ┌──────────────────────── AUDIO PLANE ─────────────────────┼──┐
                 │                                                          ▼  │
                 │   _speak_raw ──► Ollama :8000 (ignis-orpheus) ──► .snac.sock │
                 │                                     │                        │
                 │                          SNAC decode (container, GPU)        │
                 │                                     ▼                        │
                 │                          paplay ──► speakers                 │
                 └──────────────────────────────────────────────────────────────┘
```

The important asymmetry: the agent plane feeds *back* into the audio plane without going
through the controller. When a Claude session finishes a turn, its Stop hook calls
`agentspeak` directly. That is why speech has to be serialized with a lock and gated by
`voicemode` at the audio plane rather than at the controller — the controller is not on
that path at all.

---

## 3. Process and placement map

There is a persistent confusion in older notes about what runs where, so this table is
the authority. The short version: **Ollama runs on the host**, started by
`nohup "$HOME/.local/bin/ollama" serve` inside `scripts/ollama.sh`, with no container
wrapper anywhere on that path. The SNAC daemon and the STT daemon are the ones that run
**inside the `tts-amd` distrobox container**. Distrobox shares `$HOME`
between host and container, so the same `ollama` binary is reachable from both sides,
which is almost certainly how the confusion started.

| Process | What it is | Host / container | Port or socket | Started by | What breaks without it |
|---|---|---|---|---|---|
| `ollama serve` | Local LLM server: the voice model, the smart router/summarizer, the embedder | **host** | `0.0.0.0:8000` | `scripts/ollama.sh start-ollama` (plain `nohup`), normally via `ignis-voicestack.service` at login; also started lazily by `_speak_raw` | Everything cognitive and everything audible. No speech, no routing, no clarify, no recall |
| SNAC decoder daemon (`speak.py serve`) | Keeps the SNAC codec resident in VRAM and decodes audio tokens to PCM | **container** | `orpheus/.snac.sock` | lazily by `_speak_raw` via `scripts/dbox.sh run` | Nothing, immediately — it is respawned on demand — but every cold utterance then pays a full model load |
| STT daemon (`transcribe.py serve`) | faster-whisper or Parakeet, CPU int8, plus hotword biasing and vocabulary correction | **container** | `orpheus/.stt.sock` (mode 0777 so host and container both reach it) | lazily by `./transcribe`, serialized behind `flock` on `.voice/stt-spawn.lock` | All transcription. Cold start genuinely can take two minutes |
| `opencode serve` | Shared OpenCode server; the only route to the cloud fallback model | host, systemd user unit | `127.0.0.1:4096` | `opencode-server.service` | Cloud fallback for clarify/status/chat, `ignisify`, and the nightly dream's primary author |
| `ignis --handsfree` | Always-on VAD + wake-word + conversation loop | host (runs the container-built venv python) | none; client of `.stt.sock` | `ignis-handsfree.service` | Hands-free entirely. The Meta+Alt+I push-to-talk hotkey still works |
| `ignis-web.py` | Browser front-end server: session registry, presence gate, VAD segmentation (`scripts/ignis_segment.py`), speech queue, and the client for both daemon sockets that the browser actually talks to | **host** (runs the same container-built venv python `ignis-handsfree.py` uses) | `127.0.0.1:8787` — never `0.0.0.0` | `scripts/install-web-service.sh` → `ignis-web.service`, run by `install.sh`'s service stage | The browser front-end entirely. The hotkeys and every CLI path are unaffected — see [§6](#6-the-listen-paths-hands-free-and-the-browser) |
| `ydotoold` | uinput virtual keyboard daemon | host, systemd user unit | `/run/user/<uid>/.ydotool_socket` | `ydotoold.service` | `listen --type`, i.e. the Meta+Alt+V dictation hotkey, silently does nothing |
| `tts-amd` container | Ubuntu 22.04 distrobox with `/dev/kfd` and `/dev/dri` passed through and the repo bind-mounted at the same path | podman | — | `scripts/dbox.sh` (auto-creates and auto-starts) | Both audio daemons; anything GPU-side in Python |
| `ignis-voicestack.service` | One-shot bring-up: retries `ollama.sh start` twelve times while podman and the network settle | host, systemd user unit | — | enabled at login | The stack needs a manual `scripts/ollama.sh start` after every reboot |
| `opencode-health.timer` | Every ten minutes: restart the OpenCode server if unreachable, slower than 2 s, or older than 24 h; also sweeps the agent registry for zombies | host, systemd user timer | — | `opencode-health.service` | The OpenCode server degrades over days into multi-second call latency |
| `ignis-dream.timer` | Nightly memory consolidation at 03:30 | host, systemd user timer | — | `ignis-dream.service` | Memory never consolidates; long-term memory stops growing |
| `ignis-bench.timer` | Hourly stage-by-stage latency benchmark, sandboxed and silent, skipped while game mode holds the GPU | host, systemd user timer | — | `ignis-bench.service` | Latency regressions go unnoticed |
| `ignis-reminder-<id>` | Transient one-shot timer per scheduled reminder | host, systemd user (transient) | — | `systemd-run --user` from the controller | Reminders never fire |

Two placement notes worth internalising. The STT and TTS daemons live in the container
because they need ROCm and a specific Python 3.12 venv; the controller lives on the host
because it must start instantly and therefore must import nothing but the standard
library. And the hands-free loop is the odd one out — it runs on the **host** but uses
the **container-built venv interpreter**, because it needs numpy and the Silero VAD that
ships inside the faster-whisper wheel, while also needing to load PipeWire modules into
the host's audio graph. `ignis-web.py` sits in the same odd spot for the same reason
(numpy, silero, and it needs to reach both Unix sockets), minus the PipeWire modules —
the browser does its own echo cancellation instead.

---

## 4. The speak path

Speech is the most latency-sensitive thing the system does and the most contended: hooks,
the controller, reminders and jobs can all want to talk at once. The path is therefore
one narrow funnel with three coordination mechanisms bolted to it.

```
  text
   │
   ├─(speak --ignis)──► ignisify ─────► llm.sh cloud one-shot (:4096) ──┐  persona rewrite
   ├─(agentspeak)─────► summarize ────► local Qwen (:8000), cloud fallback ─┤  1-3 sentences
   └─(everything else)──────────────────────────────────────────────────────┤  verbatim
                                                                            ▼
                                                    ┌─── flock .voice/speak.lock ───┐
                                                    │  re-check .voice/speak-epoch  │
                                                    │  duck.sh on (others → 30%)    │
                                                    └───────────────┬───────────────┘
                                                                    ▼
                                                             _speak_raw
                                       ┌─ web sink: token file + /healthz up? ─┐
                                       │  POST 127.0.0.1:8787/speak, exit 0    │──yes──► queued on ignis-web's
                                       │  (docs/web-protocol.md §2)            │         speech queue; done —
                                       └────────────────┬───────────────────────┘         see §6 below
                                                        │ no (down, no token, or IGNIS_WEB_SINK=0)
                                                        ▼
                                          (ensure ollama :8000 · ensure .snac.sock)
                                                                    │ base64 across two sh -c layers
                                                                    ▼
                                              dbox.sh run → orpheus/speak.py (container)
                                                                    │
                                             POST :8000/api/chat  stream, keep_alive 24h
                                                                    ▼
                                                   ignis-orpheus  (Orpheus 3B, Q4_K_M)
                                                                    │ "<custom_token_NNN>" stream
                                                                    ▼
                                       7 tokens = 1 frame → deinterleave into 3 codebooks
                                                                    │ over .snac.sock
                                                                    ▼
                                                     SNAC decode on GPU → 24 kHz PCM
                                                                    │ base64 chunks back
                                                                    ▼
                                       paplay --raw --rate=24000 --channels=1 --format=s16le
                                                                    │
                                                          duck.sh off, release lock
```

The **optional persona rewrite** happens at the top and is one of two shapes.
`speak --ignis` calls `ignisify`, which asks the cloud one-shot agent to restate the text
in character. `agentspeak` — which is what every hook, plugin and controller reply
actually uses — does something more aggressive: it condenses a whole agent reply to one
to three spoken sentences, trying the local Qwen first and the cloud model only if that
fails, and if both fail it still speaks a canned line rather than going silent. A voice
assistant that goes quiet on error is indistinguishable from a broken one.

**The web sink** is the newest thing on this path (`docs/web-migration.md`) and it sits in
front of everything below it. `_speak_raw` now tries it first: if
`~/.config/voicemode/web-token` exists and `http://127.0.0.1:8787/healthz` answers, it
POSTs the text to `ignis-web.py`'s `/speak` endpoint with the token in an
`X-Ignis-Token` header and exits — synthesis and playback happen in the browser tab from
there, not on the PC. Everything downstream of `_speak_raw` in this diagram, including
`paplay` and the PC speakers, only runs when that probe fails: no token file, the server
unreachable, or `IGNIS_WEB_SINK=0` set explicitly. One consequence worth knowing: the
probe only checks that the *server* is up, not that a browser tab is *connected* — `POST
/speak` with zero open sessions still answers `200 {"queued":false}` (docs/web-protocol.md
§6), which `_speak_raw` treats as success. So if `ignis-web.service` is running with no
tab open, speech goes silently into that queue and is dropped there, and never falls back
to the PC speakers. See [§6](#6-the-listen-paths-hands-free-and-the-browser) for what the
server does with a queued utterance.

Below that, `_speak_raw` is the bottom of the local-speaker stack. It probes Ollama and
starts it if absent, probes the SNAC socket and spawns the daemon in the container if
absent, then base64-encodes the text before handing it across. The encoding is not
paranoia: the text crosses two nested `sh -c` layers on its way into the container, where
quoting used to be mangled and `$(...)` was a live command-injection seam.

Inside the container, `speak.py` streams from Ollama. The model emits
`<custom_token_NNN>` text tokens; seven of them make one SNAC frame, deinterleaved into
three codebooks. Two safety devices guard the generation: a **generation guard** that
caps total length against an estimate derived from the input text and watches for
repeated frames over several window sizes, because this model's characteristic failure
is runaway babble; and a **chunked decoder** that emits the first audio after only three
frames instead of waiting for a comfortable buffer, then decodes each later chunk with a
few already-played frames prepended as warm context and crossfades the seam. That
first-chunk figure is the single biggest lever on perceived latency. Playback also has a
stall detector: a sink that stops draining — an unplugged HDMI output will do it — used
to block a write forever and, through the speech lock, wedge every queued utterance
behind it; now the stalled playback is killed and the remainder of the utterance dropped.

Three coordination mechanisms wrap all of this, and each exists because of a specific
failure:

- **The speech lock** (`.voice/speak.lock`, an flock with a 120 s ceiling) makes speech
  strictly one-at-a-time. Without it, two hooks firing together talk over each other and
  you hear neither. The holder writes its timestamp, pid and the first eighty characters
  of what it is saying to `.voice/speak-lock-holder`, so a lock timeout can name the
  culprit instead of being a mystery. When `agentspeak` calls `_speak_raw` it explicitly
  closes the lock file descriptor, because daemons auto-started downstream inherited it
  and held the speech lock forever.
- **The barge-in epoch** (`.voice/speak-epoch`) is a monotonic counter bumped by
  `scripts/hush.sh`, which also kills the in-flight utterance — the `paplay` process and
  its `speak.py --text` driver, and never the SNAC daemon. Every speaker captures the
  epoch when it *enqueues* and re-checks it after acquiring the lock; if the epoch moved,
  it silently discards itself. This is what makes talking over Ignis work: the moment you
  start recording, everything queued or still composing behind him becomes stale and
  drops. The text is still logged and still answerable — only the audio is abandoned. A
  reply to a conversation you have already moved past never plays over your new
  recording.
- **Ducking** (`scripts/duck.sh`) drops every other audio stream to thirty percent while
  Ignis speaks or the mic records, excluding `paplay` so he never ducks himself. It is
  refcounted and flock'd so nested speech inside a conversation works, and a duck state
  older than five minutes is treated as a leak and healed. The leak-healing matters
  because PulseAudio's stream-restore persists per-application volumes forever: a speech
  process killed mid-duck leaves that application quiet permanently, long after Ignis is
  gone.

---

## 5. The listen path

```
  mic
   │  ┌── numeric PipeWire node id resolved via wpctl ──┐
   │  │   (by-name or autoconnect records SILENCE)      │
   ▼  ▼                                                 │
  pw-record ──► .voice/<name>-recording.wav             │  parecord --device=<monitor>
   │            (hush.sh at start: barge-in)            │  when MIC_PULSE_DEVICE is set
   │            (duck.sh on … off around it)            │
   ▼
  peak-sample guard  ── peak ≤ 5 ──► refuse, "replug the mic"   (Blue-mic wedge detector)
   │
   ▼
  transcribe  ──flock .voice/stt-spawn.lock──► spawn daemon in container if absent
   │
   ▼  length-prefixed JSON over orpheus/.stt.sock
  STT daemon
   ├─ engine chosen ONCE at daemon start: whisper (default) | parakeet (opt-in)
   ├─ build_hotwords()  — rebuilt per request from live job codenames,
   │                      registry dirs and ~/.config/voicemode/projects, capped at 40
   ├─ transcribe        — CPU int8, so the GPU stays free for Orpheus
   ├─ fix_vocab()       — fuzzy 1-3 word window correction against the hotword list
   └─ confidence        — avg_logprob · compression_ratio · no_speech_prob
   │
   ├──► .voice/stt-last.json      (latest, for the controller to read)
   ├──► .voice/stt-history.jsonl  (append-only corpus, mined for mishears)
   ▼
  text + confidence ──► IGNIS_STT_CONF / _COMP / _NO_SPEECH ──► controller
```

**Capture** has one non-obvious requirement that is baked into `listen`: PipeWire capture
streams only deliver frames when targeted by *numeric node id*. Targeting by name, or
letting the stream autoconnect, records a perfectly valid WAV full of silence, with no
error anywhere. `listen` therefore resolves the id through `wpctl` before recording.
Sink monitors are a second special case — `pw-record` cannot record them at all, so
`MIC_PULSE_DEVICE` switches capture to `parecord` through the pulse compatibility layer.
Every recording start also runs `hush.sh` (so starting to talk interrupts him) and
`duck.sh on` (so the mic is not fighting the media you were listening to).

**The daemon boundary** is a Unix socket with a four-byte length prefix and JSON bodies.
The wrapper spawns the daemon under `flock`, because concurrent transcribe calls used to
each spawn a daemon and unlink each other's sockets, at one point stacking dozens of them
thrashing the CPU. The daemon itself binds and listens *before* loading its model, so the
socket path is claimed atomically and a losing racer exits without disturbing a live
socket.

**Engine choice** is made once at daemon start and cannot be changed without killing it.
The default is faster-whisper, `small`, CPU int8. Parakeet via sherpa-onnx is available
and is faster and more accurate on synthetic evaluation, but it has a consequence that
propagates all the way up: it emits **no** `avg_logprob`, `compression_ratio` or
`no_speech_prob`. Every confidence-based gate downstream — the noise heuristic, the
confirmation floor, wake demotion — therefore *fails open* under Parakeet. That is why
whisper remains the default despite losing on raw accuracy: the confidence signals are
load-bearing, not decorative.

**Two correction layers** sit on top. Hotword biasing is rebuilt per request rather than
at daemon start, so a task dispatched thirty seconds ago is already in the vocabulary
without a restart; it draws from a static list of agent terms, active job codenames,
registry directories and the known projects file, capped at forty terms because
faster-whisper limits hotwords to half its prompt window. After transcription,
`fix_vocab` does fuzzy repair: one-to-three-word windows whose squashed form closely
matches a hotword are replaced, with a rule that both edge words of a multi-word window
must earn their place so a window merely *containing* the term does not swallow its
neighbours. For whisper this is a top-up on top of biasing; for Parakeet, which has no
biasing mechanism at all, it *is* the vocabulary layer.

**Confidence propagation** is the part that ties the audio plane to the control plane.
The daemon writes the latest result to `.voice/stt-last.json` and appends every
transcription to `.voice/stt-history.jsonl`. The hands-free loop passes the three
confidence numbers directly into the controller's environment for the utterance it is
handling. The controller uses them in three distinct places: the shared noise heuristic
decides whether this was speech at all or television; the clarification layer is skipped
entirely for transcripts scored confidently that contain no vague references; and
confirmation phrases like "go ahead" must clear a confidence floor before they can
elevate a job's permissions, so a line of television dialogue at grey confidence cannot
authorize anything.

Everything above this line describes the desktop capture path — `pw-record` or
`parecord` into a WAV, read by `transcribe`. There is a second capture path with the same
daemon boundary and the same confidence propagation, but no WAV and no PipeWire capture
device at all: the browser front-end streams mic frames over a WebSocket straight into a
segmenter, which hands 16 kHz int16 segments to `_transcribe_blocking` in `ignis-web.py`,
which writes them to `/dev/shm` (not `.voice/` — see [design rule 1](#11-design-rules-that-are-load-bearing))
and calls the same `.stt.sock` the same way. See
[§6](#6-the-listen-paths-hands-free-and-the-browser) for that path.

---

## 6. The listen paths: hands-free and the browser

Two independent things could put spoken words in front of the controller without a
hotkey press. Before 2026-08-07 there was exactly one — the hands-free loop below, a
single long-lived process that owned the microphone continuously. There is now a second,
newer one: a browser tab, and it has taken over as the primary path. The decision
recorded in `docs/web-migration.md` was to make the browser the primary way of talking to
Ignis and retire the desktop listener once its single biggest risk cleared — whether the
browser's own echo cancellation actually replaces PipeWire's hand-tuned
`module-echo-cancel` without a double-processing regression. **That check has now passed**:
confirmed acoustically by a real talk-over-him test in the room on 2026-08-07
(`docs/web-migration.md` §5.1). The mechanism is that the browser captures the **raw**
Blue mic (`alsa_input.usb-...Blue_Microphones...analog-stereo`), not `ignis_aec_source` —
so the browser's own AEC is the only canceller in the path, no double-processing. That is
also what makes this reproducible after a reboot: `ignis-handsfree.py:556` was the only
thing that ever loaded PipeWire's `module-echo-cancel`, and it no longer runs, so the
module — still resident in the live session from before the retirement — will simply be
absent once the machine restarts, and nothing needs to load it, because it is not in the
browser's path. `ignis-handsfree.service` has accordingly been retired: `disable`d and
stopped.

### The browser front-end

`scripts/ignis-web.py` (FastAPI/uvicorn, host, `.venv/bin/python`, `127.0.0.1:8787` only)
is the server; `web/index.html`, `web/app.js` and `web/worklet-*.js` are the page. Nothing
listens and nothing speaks unless a tab is connected — the server touches
`~/.config/voicemode/enabled` on first connect and removes it on last disconnect, which is
the same flag every hook, the OpenCode plugin, and every reminder already check (see
[§9](#9-integration-surface)), so the whole system becomes page-gated without one line
changed in any of them.

```
  browser tab                                      scripts/ignis-web.py (host, .venv)
  getUserMedia @16k ──ws (binary)──► mic frames ──► scripts/ignis_segment.py
     (echoCancellation:true,                        (Listener.capture_segment,
      autoGainControl:false)                         lifted verbatim) ──► orpheus/.stt.sock
  AudioContext @24k ◄──ws (binary)── TTS PCM ◄────── orpheus/.snac.sock ◄── POST /speak
```

`scripts/ignis_segment.py` is `ignis-handsfree.py`'s VAD state machine (hysteresis, 512 ms
preroll, min-segment retry) extracted so both paths share one tuned implementation instead
of two that drift apart — the exact concern [design rule 7](#11-design-rules-that-are-load-bearing)
raises about the noise heuristic applies here too. What's genuinely different from
hands-free: no acoustic wake word — the page has a push-to-talk button and an open-mic
toggle instead, so the wake/noise/media-gate heuristics are bypassed in PTT mode; no
PipeWire echo-cancel module — the browser's `getUserMedia` constraints on the raw mic do
that job now, validated acoustically 2026-08-07; and confirming an armed elevation or undo is a
button click that re-runs the armed op with its content-derived token
(`{"t":"op", …, "confirm": …}`) rather than a spoken phrase, closing the
mishearable-confirmation gap that motivated `IGNIS_CONFIRM_CONF` in the first place.

The full interface — WebSocket message shapes, HTTP endpoints, the security model (bind
`127.0.0.1` only, reject any `Host`/`Origin` that isn't this server, a token in
`~/.config/voicemode/web-token`), and the honest list of what isn't finished — is
`docs/web-protocol.md`. The rationale and the phased build plan are in
`docs/web-migration.md`. Three gaps are open and documented, not silently missing:
multi-tab handling has no way for a demoted (read-only) tab to show itself as such in the
UI; a reminder or job completion with no tab open is simply dropped, not queued for the
next connect; and closing the last tab does not free the ~14 GB of VRAM the voice models
hold, because model unload on disconnect isn't implemented. `scripts/install-web-service.sh`
installs `ignis-web.service` — idempotent, and it does not touch
`ignis-handsfree.service` either way. `install.sh`'s service stage runs it, so a fresh
clone gets the browser front-end; that slot used to install the hands-free listener,
which meant re-running the installer un-retired a daemon that had been deliberately
stopped. Rolling back to the desktop listener is now the manual step
(`scripts/install-handsfree.sh`), which is the right way round.

### The hands-free loop

Hands-free is what turns the system from a hotkey into an assistant. It is one long-lived
process that owns the microphone continuously and moves through a small state machine.

```
                    ┌──────────────── WAKE WATCH ────────────────┐
                    │  continuous capture → Silero VAD segments   │
                    │  each segment → STT → fuzzy "Ignis" match   │
                    └───────┬────────────────────────────┬────────┘
                            │ "Ignis, status report"     │ bare "Ignis?"
                            │ (wake + command in one)    ▼
                            │                     spoken "Sir?" ack
                            │                            │
                            ▼                            ▼
                    ┌──────────────── CONVERSATION ─────────────────┐
                    │  hot mic, no wake word needed                  │
                    │  segment closes after ~1.4 s of silence        │
                    │  each utterance → controller → spoken reply    │
                    │  replies run threaded: the mic stays OPEN      │
                    │  talking over him → hush.sh → he stops         │
                    └───────┬───────────────┬────────────┬──────────┘
                            │ "dismissed"   │ 90 s idle  │ 3 noise segments
                            ▼               ▼            ▼
                    ┌──────────────── back to WAKE WATCH ────────────┐
```

**Segmentation** uses the Silero VAD that ships inside the faster-whisper wheel, at
512-sample (32 ms) frames on a 16 kHz stream with a short context window so the first
syllable is not clipped. Segments are sent to the STT daemon with its own internal VAD
explicitly *disabled* — re-trimming an already-VAD-segmented clip was eating soft first
syllables.

**Wake-word matching** is a fuzzy match against the transcript rather than a dedicated
keyword-spotting model, which is why the STT hotword list always contains the agent's own
name. "Ignis, status report" is handled in one shot. A bare "Ignis?" gets a canned spoken
"Sir?" — a pre-rendered WAV, not a synthesis round-trip, because an acknowledgement that
takes two seconds to arrive is worse than none — and opens an acknowledgement window.

**The conversation window** is the ergonomic core. After any interaction the mic stays
hot for ninety seconds and follow-ups need no wake word, because saying the name before
every sentence is exhausting. The window closes on an explicit "dismissed", on idle
expiry, or on a streak of consecutive segments the noise heuristic rejected — the last of
which is what stops a television keeping a conversation alive indefinitely. Related
defences: a media-chatter counter that notices sustained background speech and demotes
grey-confidence wake matches during it.

**Echo-cancel barge-in** is why the mic can stay open while Ignis is speaking. At start
the loop loads PipeWire's echo-cancel module at runtime, creating a paired source and
sink, captures from that source, and exports the sink to every child so Ignis's own
speech plays into the cancellation reference and is subtracted from the microphone. The
module arguments are deliberately non-default — gain controls off, extended filter on,
delay-agnostic on — because the reply may be playing through a television whose DSP adds
one to three hundred milliseconds, and with default arguments his own delayed voice leaks
back in as "user speech" and hushes him mid-sentence. If the module fails to load, the
loop degrades to the older rule of discarding audio while speaking, which loses barge-in
but keeps working. The module is loaded at runtime and never by restarting PipeWire — a
restart that misses WirePlumber leaves the entire audio graph unscheduled and silent.

**The deafness watchdog** exists because the worst microphone failure mode is not noise,
it is nothing. The Blue USB microphone on this machine wedges at the firmware level after
a warm boot and then delivers no frames at all — reads simply block, so a zero-sample
check never fires. The watchdog catches both that and the opposite symptom, a capture
process dying instantly on repeat; both cases log, back off rather than spin, and push a
notification to the phone, because a silently deaf assistant looks exactly like an
assistant you are being ignored by.

---

## 7. The controller

The controller is one short-lived stdlib-only Python process per utterance. It runs four
stages.

**Clarification** comes first and is the reason freely-phrased speech works at all. Every
non-trivial command is repaired against context — the known projects and agents, the
tasks currently running, long-term memory, and the day's working memory — before anything
tries to interpret it. This is what turns "clod session in tee tee es a m d" into "claude
session in tts-amd". It runs on the smart local model first and the cloud model only as
fallback. Three rules keep it honest: it never invents specifics like file or feature
names; a reference to knowledge it does not have must produce a question rather than be
passed through to an agent; and if something essential is garbled or missing it asks
exactly *one* clarifying question and treats the next utterance as the answer, with the
pending state in `clarify-pending.json` and a three-minute expiry. It also **fails
open** — if both models are slow or unreachable the raw text passes through unmodified,
because a clarifier that blocks is worse than no clarifier. Short stereotyped commands
and greetings skip it entirely, as does any transcript the STT daemon scored confidently
that contains no vague reference for the clarifier to resolve.

**Routing** maps the clarified text to one **op** and a set of *spoken* descriptions,
again local-smart-model first, then the small local model, then cloud. The schema it
answers is generated from the op registry, and no exact identity appears in it: the
registry refuses at import to let a spoken slot share a name with an exactly-typed
argument, so there is no `job_id` field for a model to invent a number into.
`ignis --route "<text>"` prints the routing decision without acting on it, and
`ignis-ctl.py plan "<text>"` goes one step further — it routes *and binds* and prints the
exact invocation, `{"op":"job.stop","args":{"job_id":42}}`, without executing anything.
That is the fastest way to debug a misroute, and it is the surface most of the routing
tests assert against.

**Binding** is where every remaining piece of guesswork lives: the fuzzy job and session
resolvers, the project resolver, codename and focus resolution, `parse_when`, the
job-versus-session preference, the refusal to name a private session. It is pure — it
writes nothing and spawns nothing — and it returns one of three things: a bound
invocation, a clarifying question, or a refusal *code*. A code and not a sentence, so
that rewording the spoken line can never change what was decided.

**The intent table.** `INTENTS` survives as a *label* on the routed dict — every reader
of `route()`'s output has always keyed on it — and is derived from the op, so it cannot
disagree with what ran. Nothing dispatches on it any more; the op is the decision.

| Intent | What it does |
|---|---|
| `status` | Spoken summary of running tasks, sessions awaiting input and recent replies. Delta-aware: asking twice reports only what changed |
| `dispatch` | Starts a background agent job in a project. A dispatch that names no project asks which one rather than guessing |
| `send` | Follow-up to an existing job's session, or a relay into an active session Ignis did not start |
| `read` | Reads an agent's last reply aloud, summarized, in reported speech |
| `stop` | Kills a job's process group |
| `diff` | Reads a job directory's git state aloud — files edited, new files, commits since start — from a truthful template, never LLM-generated numbers |
| `undo` | Two-step: reports what would be discarded, then **on a click** restores tracked files and deletes only the untracked paths recorded when it was armed. Refuses committed work and very large changesets |
| `reminder` | Schedules a spoken reminder via a transient systemd timer |
| `reminders` | Lists or cancels pending reminders |
| `projects` | Lists known projects |
| `voicemode` | Toggles the global speech gate |
| `silence` | Full barge-in — stop talking now |
| `chat` | Everything else: Ignis answers in character, grounded in the memory block |
| `confirm` | Reaches **no op**, deliberately. It is a spoken refusal that points at the button — see *Confirmation* below. It is named in the router's enum anyway, because a model with no word for "the user said go ahead" reaches for the nearest real op instead |

**Job dispatch** hands off to a detached runner that owns the agent process to completion,
updates the job record, appends a task event to the conversation history, sets focus, and
pushes a phone notification. Every dispatched task gets a Final Fantasy character
codename, reusable only after 48 hours of inactivity, so you can say "what did Locke say"
instead of remembering a number; the numbers remain canonical and both work. Permissions
are deliberately asymmetric: dispatched Claude jobs run with edits autonomous and commands
denied, and full permissions require both saying so explicitly *and* a click within two
minutes.

**Confirmation is click-only, and voice arms but never redeems.** An op that needs one
returns `needs_confirm` with a single-use token derived from the op, its arguments, what
was captured at arm time and the expiry — a hash no utterance can produce. Redeeming is
re-running the same op with that token: `{"t":"op", …, "confirm": …}` from the page,
`ignis-ctl.py op <name> --confirm <id>` from a shell. Speaking "confirm" reaches a dead
end that says so out loud and leaves the armed record intact, so a television talking in
the next room cannot clear anything. This replaced a *confidence bar* on spoken
confirmation, which only ever narrowed a hole that should not have existed. Two details
are load-bearing and easy to lose in a refactor: `captured` is inside the token, so an
undo deletes exactly the untracked files it saw when it asked and not a file created
while you were deciding; and a **mismatched** token is refused *without being consumed*,
so a stale click cannot disarm a confirmation you are still holding.

**The active-session relay** is the most unusual piece. Ignis can instruct any Claude
session on the machine, not just the ones he started. Reading works because the Stop hook
stores each reply in the registry. Writing works by queueing the instruction as a file in
`.voice/agents/inbox/`; the global Stop hook consumes that file exactly once — deleting it
*before* emitting, so there is no re-delivery loop — and returns a block decision whose
reason is the relayed instruction, which the running session receives as feedback and acts
on before finishing its turn. Delivery is at turn boundaries only, so an idle session
holds the message until it next runs, and Ignis says so rather than pretending it landed.
This is the single reason the Stop hook must be registered synchronously.

**Reminders** are transient systemd timers created with an explicit unit name so they can
be listed and cancelled, with argv passed straight through and no shell layer in between.
A mirror record goes to `reminders.jsonl`. A firing reminder speaks with force, outranking
the voicemode gate, because a reminder you asked for is not the same thing as an agent
chattering at you.

Two things exist purely for conversational rhythm. Greetings, thanks and "how are you"
match a template reflex spoken in under a second — time-of-day aware, never an LLM — with
any composed continuation queued behind it and told not to greet again. And a reply still
composing after about six seconds gets a spoken murmur, with a second one later; neutral
fillers only, no progress claims, and a marker file cleared just before the real reply
speaks silences the watchdog so you never hear "bear with me" immediately followed by the
answer.

---

## 8. Memory

Memory is three tiers plus a nightly consolidation pass, all under
`.voice/agents/memory/`. The design goal is that memory *fades* but is never destroyed.

| Tier | Where | What it holds | Lifetime |
|---|---|---|---|
| Working | `context.jsonl` since the last dream | The day so far: user utterances, Ignis's replies, and task events appended by the job runner | Until the next dream; capped by count and age |
| Long-term | `long-term.json` | Durable background facts, size-capped at a few thousand characters so it can be injected into every prompt | Indefinite, but ages: entries older than two weeks are condensed together, and stale low-importance entries are evicted |
| Archival | `archive/` | Per-day dream reports, a searchable `facts.jsonl` ledger, and rotated raw context | Permanent |

Working and long-term memory are both injected into the clarifier and chat prompts, which
is why Ignis knows what you were doing an hour ago and what you told him last week without
any retrieval step. Archival memory is too large for that and is reached by search.

**The nightly dream** runs at 03:30 from a systemd timer, or on demand. The cloud model
summarizes the day, writes durable items into long-term memory and key details into the
archive. Crucially it also *tunes* existing entries — a small number per night, with
validated ids: when the day contradicts, supersedes or duplicates something already
stored, it may update, drop or reweight it, always with a stated reason, with the retired
text archived to the facts ledger and every revision listed in the dream report. Eviction
from long-term memory writes into the archive rather than deleting. The dream defaults to
the cloud model specifically because the small local model invents facts, and a
fact-inventing consolidator poisons the store permanently; if the cloud call fails it
retries on the resident local Qwen at low temperature and records the provenance in the
report, and only a double failure leaves a night unconsolidated.

**Recall** is embedding-based. "Do you remember…" questions route to chat, which searches
the archive: facts are embedded with `nomic-embed-text` through Ollama and matched by
cosine similarity above a threshold. The asymmetric `search_query:` / `search_document:`
prefixes are mandatory — without them this embedding model cannot separate related from
unrelated text and recall returns noise. Vectors are cached alongside the facts with a
format version so the cache invalidates when the scheme changes, and if Ollama is down
recall degrades to keyword scoring rather than failing.

---

## 9. Integration surface

Everything in this section lives *outside* the checkout and has to be installed onto the
host. See [installation.md](installation.md).

**Claude Code hooks.** Four events are wired in `~/.claude/settings.json`. `SessionStart`
and `SessionEnd` maintain registry lifecycle. `Notification`, matched to the
attention-needed events, marks the session as awaiting input and speaks the message.
`Stop` does the real work: it extracts the last assistant message (falling back to parsing
the transcript file), records it in the registry as both a short summary and a longer
durable copy, speaks it, and delivers any queued Ignis relay. **The Stop hook must be
registered synchronously** — with no async flag — because its whole relay mechanism is the
JSON it writes to stdout, and the output of an asynchronous hook is discarded. Adding an
`async` key there breaks the relay silently, with no error anywhere. The other three hooks
are async precisely because they have nothing to say back. Note also that Claude Code
snapshots hook configuration at session start, so sessions started before an install keep
the old behaviour until restarted.

**The OpenCode plugin** is a symlink into the repo, so repo edits take effect on the next
OpenCode start. It fires on completed assistant messages and speaks them. Because a voice
plugin that speaks the assistant's own output is a natural infinite loop, it carries four
recursion guards: an environment variable that disables it entirely, set on the shared
server so the server never speaks its own summarize and clarify calls; a skip for sessions
with a parent, so subagents are silent; a skip for sessions whose title marks them as
internal, which is what the shared LLM helper sets on every call it makes; and
deduplication by message id. On top of those, the speech it triggers still honours the
global voicemode gate. The whole handler is wrapped in a catch-everything, because a voice
error must never disturb a coding session.

**Global hotkeys** are two `.desktop` files carrying KDE's shortcut key, registered by
rebuilding the desktop cache. Meta+Alt+V runs `listen --toggle --type --notify` — dictate
into whatever window has focus. Meta+Alt+I runs `ignis --toggle` — same recording toggle,
but the transcript goes to the controller. This is the most desktop-locked part of the
system: the mechanism is KDE-specific, and because the cache rebuild is soft-failed, the
installer *succeeds while installing no hotkeys at all* on any other desktop. Porting
means binding the same two commands through whatever your compositor uses.

**Voicemode is the global gate.** It is a single zero-byte file whose *existence* is the
entire state, checked by `agentspeak` and therefore by every hook, plugin and controller
reply. The file is absent until something creates it, so a partial or manual install is
silent — `voicemode on` creates it, and the installer runs that as the last step of its
host-integration stage.

The gate is narrower than it looks. `agentspeak --force` bypasses it, and most of the
controller's own speech passes `--force`: status reports, chat replies, dispatch
acknowledgements, job completions, reminders, and the `voice` REPL. What `voicemode off`
actually silences is the *hook and plugin* path — Claude Code and OpenCode replies
speaking themselves at you. Ignis keeps answering when you address him directly. To stop
that too, use "be quiet", which hushes the current utterance, or stop the hands-free
service.

**The web front-end writes this same flag automatically.** `scripts/ignis-web.py`
(see [§6](#6-the-listen-paths-hands-free-and-the-browser)) creates
`~/.config/voicemode/enabled` when the first browser tab connects and removes it when the
last one disconnects — including on an abrupt drop, via a reaper that watches for silent
sockets, and on server shutdown. This is deliberate and is what makes every existing
integration in this section page-gated for free. It also means `voicemode status` no
longer only reflects your last manual toggle: with the web server installed and running,
it reflects "is a tab open" too, and a manual `voicemode on` can be silently undone the
next time the last tab closes.

---

## 10. State layout

All mutable runtime state lives under `<repo>/.voice/`, which is gitignored. The single
most important line in this table is the memory directory: it is the only part of this
tree that cannot be regenerated.

| Path | Holds | Lifetime |
|---|---|---|
| `.voice/agents/memory/` | **Long-term and archival memory, the dream reports and the fact ledger** | **Permanent and irreplaceable — back this up** |
| `.voice/agents/registry/` | One JSON record per agent session: kind, status, directory, last message and last reply | Long-lived; pruned after a week, stale entries swept to ended |
| `.voice/agents/jobs/` | `job-N.json` plus `job-N.log` for each dispatched task: pid, session id, status | Long-lived; the log is the transcript of that job |
| `.voice/agents/inbox/` | Queued relay instructions for active Claude sessions | Ephemeral — consumed exactly once by the Stop hook |
| `.voice/agents/context.jsonl` | Unified conversation history: utterances, replies and task events | Rolls into memory at each dream; raw copies archived |
| `.voice/agents/focus.json` | Which task vague references currently resolve to | 45 minutes |
| `.voice/agents/pending.json`, `clarify-pending.json` | Awaiting a spoken confirmation / awaiting an answer to a clarifying question | Minutes; both expire |
| `.voice/agents/reminders.jsonl` | Mirror of scheduled reminders (the timers themselves are systemd's) | Until fired |
| `.voice/speak.lock`, `speak-lock-holder` | Speech serialization and who holds it | Process lifetime |
| `.voice/speak-epoch` | Barge-in generation counter | Monotonic, permanent, tiny |
| `.voice/duck-state`, `duck-count`, `duck.lock` | Refcounted ducking state | Process lifetime; self-heals after five minutes |
| `.voice/stt-last.json` | Latest transcription with its confidence numbers | Overwritten per utterance |
| `.voice/stt-history.jsonl` | Append-only corpus of every transcription | Long-lived — this is the training corpus for vocabulary mining |
| `.voice/stt-spawn.lock` | Serializes STT daemon spawning | Process lifetime |
| `.voice/handsfree/` | Pre-rendered acknowledgement WAVs plus temporary segment files | Acks are durable (regenerate from the synthesizer); segments are scratch |
| `.voice/gamemode.state` | Game-mode flag plus the prior voicemode and hands-free state to restore | Until game mode is turned off |
| `.voice/*.log` | `ignis`, `claude-hook`, `handsfree`, `agentspeak`, `speak-debug`, `stt-daemon`, `opencode-health`, `notify-phone`, `bench-history`, **`web`** (`ignis-web.py`, `IGNIS_WEB_LOG`) | Rotated by rename at 2 MB; scratch, but useful scratch |
| `.voice/*-recording.wav`, `stt-test.wav`, `validate-tts.wav` | Working audio | Pure scratch, overwritten constantly |
| `orpheus/.snac.sock`, `orpheus/.stt.sock` | Daemon sockets | Process lifetime |
| `~/.config/voicemode/web-token` | Session token for the browser front-end (0600, 32 hex chars) — outside `.voice/`, alongside the `enabled` flag it also manages | Created once on first `ignis-web.py` start; permanent until deleted by hand |
| `/dev/shm/ignis-web/` | Per-segment scratch WAVs for the browser's STT calls — **tmpfs, not `.voice/`, and not this disk at all** | One file per segment, unlinked immediately after the STT round-trip |

Everything except `.voice/agents/memory/` is either regenerable or genuinely
disposable — the registry and job records will rebuild themselves as agents run, logs
rotate away, and locks and sockets are recreated on demand. Memory is the accumulated
result of every night's consolidation and exists nowhere else.

---

## 11. Design rules that are load-bearing

Each of these looks like a stylistic quirk and is not. Each was paid for.

1. **Append or rename; never truncate.** This disk is ntfs3, whose truncate path can wedge
   an inode in unkillable D-state when several processes hit it at once — and once wedged,
   a later unlink attempt convoys the whole directory until reboot. So logs rotate by
   rename, shared JSON is written to a temporary file and moved into place, and this covers
   **lock files too**: every lock is opened in append mode, because a truncating open on a
   lock file is an O_TRUNC on every single invocation, and locks exist precisely because
   invocations are concurrent. The diagnostic signature is processes piling up with a
   truncate wait channel; the response is to stop the spawner, and never to test-truncate a
   suspect file, which wedges your shell too. The browser front-end takes this one step
   further rather than just following the rule: its per-segment scratch WAV — the
   highest-churn file in that pipeline — is written to `/dev/shm/ignis-web/` (tmpfs) and
   never touches this disk at all (`docs/web-migration.md`).

2. **Anything spawned from a hook needs `setsid -f`.** Claude kills a hook's entire process
   group the moment the hook returns, and a twenty-second TTS pipeline must outlive it. The
   same applies to the OpenCode plugin, whose parent may be a short-lived `opencode run`,
   and to the STT daemon, which must survive the process group of whichever caller happened
   to start it. Without the detach the audio is simply cut off mid-word.

3. **`num_ctx` must be identical at every Ollama call site.** Ollama keys its loaded-model
   cache on the request parameters, so a single call site with a different context size
   causes a full reload of a multi-gigabyte model on every alternation between that call
   site and the others. The symptom is not an error — it is everything becoming
   inexplicably slow.

4. **`num_gpu` is sized so the summarizer and the voice model stay co-resident.** The card
   has 16 GB and has to hold both the quantized 30B smart model and the Orpheus voice model
   at once. The current layer count is the largest one where both fit; one step higher, they
   evict each other on every clarify-then-speak alternation, which turns a two-second reply
   into a model reload. After changing it, verify that `ollama ps` shows *both* models after
   a speak, and that a second call reports essentially zero load time.

5. **Internal LLM calls go through a tool-less `oneshot` agent.** The default OpenCode agent
   has bash, and the cloud model would sometimes go agentic on a task-shaped prompt — it once
   literally ran the speak command itself, server-side, producing phantom speech and
   minutes-long apparent stalls. The agent is defined in OpenCode's config, outside the repo;
   if it is missing, every internal LLM call errors. A `tool` part appearing in an internal
   session is the diagnostic tell that the config has regressed.

6. **The small 3B model is banned from composing user-facing prose.** It invents events —
   it will cheerfully tell you it has caught you in the middle of a task review that never
   happened, and it has been observed inverting the meaning of what it was asked to rephrase.
   It is fine as a routing fallback, where the output space is a fixed set of intent labels
   and a wrong answer is merely a wrong answer. It is not fine anywhere its output reaches
   your ears as fact. This is a ban on the small model specifically, not on local models.

7. **The media and hallucination noise heuristic lives in exactly one module.** Deciding
   whether a transcript is real speech or the television is used by the hands-free loop, the
   controller and the vocabulary miner, and its thresholds are tuned against real recorded
   history. Copies drift, and drift here means either an assistant that ignores you or one
   that takes orders from your television. Import it; never duplicate it.
