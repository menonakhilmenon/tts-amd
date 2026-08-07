# Troubleshooting

Organized by what you observe, not by which component failed. Find the symptom,
read why it happens, run the check.

Most of this stack fails *quietly* by design — speech is detached, hooks swallow
errors, and the soft-guarded desktop helpers turn a missing binary into a no-op.
That is deliberate (a broken voice pipeline must never break your coding session),
but it means almost every failure here presents as "nothing happened". The logs
under `.voice/` are where the truth is; see [Where the logs are](#where-the-logs-are).

For what each command does and which flags it takes, see
[cli-reference.md](cli-reference.md) and [scripts-reference.md](scripts-reference.md).
For every tunable named below, see [configuration.md](configuration.md). For how the
pieces connect, see [architecture.md](architecture.md).

---

## Nothing is spoken at all

You run something that should talk — an agent finishes, a hook fires, you type
`speak "hello"` — and the machine stays silent, with no error anywhere.

Work down this list; the causes are ordered by how often they are the answer.

**1. `voicemode` is off.** This is the single most common cause. `agentspeak` — which
every hook, the OpenCode plugin, and most of the Ignis controller route through —
checks for `~/.config/voicemode/enabled` and, if it is absent, exits 0 with no
message at all. The flag file is empty; its *existence* is the entire state, and
the default on a fresh machine is off.

```bash
voicemode status
voicemode on
```

Note that `scripts/ignis-gamemode.sh on` deliberately parks voicemode (and stops
hands-free) while a game holds the GPU, and restores it on `off`. If speech died
around the time you launched a game, see
[A game makes everything stutter](#a-game-makes-everything-stutter).

**2. `speak` is silent by default.** `--silent` is `speak`'s default, so a stack that
is failing loudly downstream still looks like nothing happened. Always debug with
`-v`, which execs the child and inherits its streams:

```bash
speak -v "testing one two three"
```

**3. The speech lock is held.** Speech is serialized through `.voice/speak.lock` so
concurrent hooks queue instead of talking over each other, with a 120 s maximum
wait. A holder that never releases stalls everything behind it. The holder writes
its timestamp, pid and the first 80 characters of its text to
`.voice/speak-lock-holder` precisely so a timeout can name the culprit:

```bash
cat <repo>/.voice/speak-lock-holder
```

Historically the classic wedge was a daemon auto-started downstream inheriting the
lock file descriptor and holding it forever; `agentspeak` closes fd 9 (`9>&-`) when
calling `_speak_raw` for exactly that reason. If you add a new call site into the
speech path, close the descriptor.

**4. The utterance was discarded by the barge-in epoch.** Every recording start runs
`scripts/hush.sh`, which bumps `.voice/speak-epoch`. Anything that captured the old
epoch — a queued `agentspeak`, an ack, a murmur, a streaming reply sentence —
re-checks it under the lock and discards itself rather than speaking over your new
recording. The text is still logged and still answerable; it just never plays.
Discard reasons are recorded in `.voice/speak-debug.log`.

**5. `--ttl` expired.** Acks and murmurs are only worth hearing *now*, so they pass a
TTL and are dropped if they waited longer than that for the lock. That is correct
behaviour, not a fault, but it does mean a busy speech queue eats short utterances.

**6. The sink is not draining.** `orpheus/speak.py` streams PCM into `paplay` and
drops audio if the sink stalls — an unplugged HDMI output is the classic case. Check
that the default sink is real and playing:

```bash
pactl info | grep 'Default Sink'
paplay /usr/share/sounds/freedesktop/stereo/complete.oga
```

**7. The TTS stack itself is down.** Test from the bottom up rather than the top:

```bash
_speak_raw "bottom of the stack"      # no LLM, no persona, no lock, no voicemode gate
curl -s localhost:8000/api/tags       # Ollama answering? (port 8000, not 11434)
ls -l <repo>/orpheus/.snac.sock       # SNAC decoder daemon socket
```

`_speak_raw` starts Ollama via `scripts/ollama.sh start-ollama` if it is not
answering, spawns the SNAC decoder daemon if `orpheus/.snac.sock` is missing, and
waits up to 30 s for that socket. If it never appears, read
`orpheus/.snac-daemon.log`. A missing `ignis-orpheus` Ollama model, a missing
`.venv`, or a stopped `tts-amd` container all surface here.

If both LLM summarizer paths fail, `agentspeak` still speaks a canned fallback line
rather than going silent — so total silence points at the gate, the lock, or the
audio path, not at the summarizer.

**8. The web server is running but no browser tab is open.** With
`ignis-web.service` installed (`install.sh`'s service stage, or
`scripts/install-web-service.sh` by hand), `_speak_raw` tries it before anything else: it POSTs to
`http://127.0.0.1:8787/speak` whenever the token file exists and the server answers its
health check. With the server up and **no tab connected**, the utterance is dropped on
purpose — page-gating is the point of the migration, and falling through to the PC
speakers would be the machine talking to an empty room, which is the behaviour being
removed. So every producer — hooks, reminders, `agentspeak`, everything — goes quiet,
and that is correct, not a fault.

It is a deliberate decision, not an accident of exit codes: `_speak_raw`'s sink returns
three-way (`0` queued, `2` server up but no tab, `1` unreachable), and only `1` falls
back to `paplay`. `POST /speak` answers `200 {"queued":false}` when no tab is connected
(`docs/web-protocol.md` §6), and `curl -sf` calls that success — collapsing it into
"delivered" is exactly the trap the three-way return exists to avoid, since it would make
the local fallback unreachable the moment the service is installed.

Every drop leaves a line, so this is never silent:

```bash
curl -s localhost:8787/healthz          # sessions:0 means no tab is listening
tail <repo>/.voice/speak-debug.log      # "dropped (no browser session): ..."
tail <repo>/.voice/web.log              # server side of the same story
```

Open a browser tab at `http://127.0.0.1:8787/` and click "Connect", or force the old
behaviour for one call with `IGNIS_WEB_SINK=0 _speak_raw "..."` — or globally by setting
`IGNIS_WEB_SINK=0` wherever the speaking process's environment comes from. See
[configuration.md § the browser front-end](configuration.md#the-browser-front-end).

---

## Speech is garbled, cuts off, or plays late

**Cut off mid-sentence.** Something called `scripts/hush.sh`. That is barge-in: it
kills the active utterance by pattern (`speak.py --text` and `paplay` by exact
name — never the SNAC daemon, which is `speak.py serve`) and bumps the epoch. Every
`listen` recording start does this, as does "be quiet" and the hands-free
echo-cancel barge-in. If it is firing when you did *not* speak, see
[Ignis talks over himself](#ignis-talks-over-himself-or-will-not-stop-when-you-speak).

**Clipped at the start.** In loopback or monitor setups an idle sink suspends and the
first fraction of a segment is lost. Keep the sink fed (play silence into it) while
testing against a null sink.

**Choppy or garbled audio.** The streaming synthesizer has frame tunables —
`ORPHEUS_FIRST_FRAMES`, `ORPHEUS_CTX_FRAMES`, `ORPHEUS_FADE_MS` — that trade
first-chunk latency against smoothness at chunk boundaries. `ORPHEUS_STREAM_DUMP`
writes the stream out for inspection. These live in `orpheus/speak.py`, not in the
wrappers.

**Plays much later than it should, or plays after you moved on.** Speech is
serialized: your utterance was queued behind another one for up to 120 s. A reply
that arrives after you have started talking again is supposed to be dropped by the
epoch check — if stale replies do play, verify `.voice/speak-epoch` is actually
being bumped:

```bash
cat <repo>/.voice/speak-epoch; bash <repo>/scripts/hush.sh; cat <repo>/.voice/speak-epoch
```

**Everything is slow before any audio starts.** `speak --ignis` and `agentspeak` both
make a full LLM round-trip before synthesis. `_speak_raw` does not. Use it to
separate "TTS is slow" from "the LLM is slow", and see
[Replies take minutes instead of seconds](#replies-take-minutes-instead-of-seconds).

---

## The microphone records silence

The WAV exists, has the right duration, and contains nothing.

**PipeWire capture needs a numeric node id.** This is the number-one cause and it
fails with no error whatsoever. A capture stream that autoconnects, or that targets
a device *by name*, records perfect digital silence. Only an explicit numeric
`--target` delivers frames. This is why `listen` resolves the id through `wpctl`
before recording:

```bash
wpctl inspect @DEFAULT_AUDIO_SOURCE@ | sed -n 's/^id \([0-9]*\),.*/\1/p'
MIC_TARGET=<that id> listen
```

**Sink monitors only work through the pulse layer.** `pw-record` cannot capture a
sink monitor. Set `MIC_PULSE_DEVICE` and `listen` switches to `parecord --device=`
instead — this is how the loopback checks in `scripts/validate-voice.sh` record
from a null sink's monitor.

```bash
MIC_PULSE_DEVICE=voiceloop.monitor listen
```

**The dead-mic peak guard fired.** If the recorded WAV's peak sample is 5 or lower,
`listen` refuses to transcribe and tells you to replug the mic instead of typing
nothing into your editor. That guard exists for the USB mic firmware wedge below.
It will occasionally false-positive on a genuinely very quiet recording — speak
closer to the mic and try again before assuming hardware.

**The recorder was killed.** Stopping sends `SIGINT`, waits 2 s, then `SIGKILL`; a
killed recorder can leave a truncated or empty WAV behind.

**Check the physical mic directly**, bypassing the whole stack:

```bash
sudo <repo>/scripts/fix-blue-mic.sh     # prints the baseline capture peak first
bash <repo>/scripts/validate-voice.sh   # includes a physical-mic peak check
```

---

## The mic delivers no frames after a reboot

The device enumerates, shows up in `wpctl`/`pactl`, and captures pure zeros — or
reads simply block forever and deliver nothing at all. Hands-free logs "mic delivers
NO frames" and pushes a phone notification; `listen` warns instead of typing
nothing.

**The mechanism.** The mic's firmware wedges when it has been enumerated and the xHCI
controller is then reset underneath it while power stays on. That is exactly what
happens at every boot: the BIOS enumerates the device during POST, then the kernel's
controller takeover resets the bus. Device-level USB resets are harmless, and a mic
that powers up on a dead bus and gets its *first* enumeration afterwards works fine
— so the wedge is specifically about enumerate-then-reset.

**No software reset fixes it.** Once wedged, only real power loss revives it. The
recovery script tries six methods from gentlest to strongest, verifying live capture
after each, and it will report failure honestly:

```bash
sudo <repo>/scripts/fix-blue-mic.sh              # try all methods in order
sudo <repo>/scripts/fix-blue-mic.sh longcycle    # 15 s VBUS-off, needs uhubctl
```

The hub in the original setup advertises per-port power switching but never actually
cuts VBUS, so even `portcycle`/`uhubctl` do not help there. Your hub may differ,
which is why the script tries anyway.

**Stopgap:** replug the cable at the *mic* end (not the host end).

**Permanent fix, in the BIOS:** enable ErP Ready (S4+S5) so power is genuinely cut at
shutdown, **and** enable Fast Boot with USB Support disabled (try Partial first) so
the BIOS never enumerates the mic during POST — then the kernel's enumeration is the
first one, equivalent to a replug. Warm reboots still wedge it, because nothing cuts
power.

Note the guard's blind spot: a mic that delivers *no frames at all* is invisible to
zero-sample checks, because the read simply blocks. The hands-free deafness watchdog
exists for that case, and also catches `parecord` instant-death spins; both log,
back off, and notify the phone.

---

## Transcription is slow or times out

**The first call after boot is genuinely slow.** The STT daemon loads its model on
first use inside the container, and `transcribe` polls the socket for up to **120 s**
before giving up. That is not a hang. Warm the daemon deliberately after a reboot:

```bash
<repo>/transcribe <repo>/.voice/stt-test.wav
```

**Concurrent calls wait rather than stack.** `transcribe` takes `flock -n` on
`.voice/stt-spawn.lock`, so exactly one caller spawns the daemon and the rest wait
for its ping. This matters: the daemon binds and listens *before* loading the model,
claiming the socket path atomically, and a loser exits without touching a live
socket. Without that discipline, concurrent callers unlinked each other's sockets,
ping never succeeded, and the hands-free loop stacked dozens of daemons thrashing
the CPU. If you see many `transcribe.py serve` processes, stop the spawner first.

**The daemon is up but every request is slow.** Check the model size and engine.
`STT_MODEL` defaults to `small`; `base.en` is roughly twice as fast at slightly
better WER on this vocabulary, but decide with real recorded voice
(`scripts/record-eval-set.sh` then `scripts/stt-eval.py --dir`), not synthetic
clips — TTS-rendered audio flatters small models.

**Clients hang forever.** Clients use a 30 s socket timeout so a half-open connection
cannot wedge the single-threaded accept loop. If you wrote a new client, keep the
timeout.

Read `.voice/stt-daemon.log` for load times and per-request timings, and
`scripts/bench-voice.sh` for the whole-pipeline picture — a healthy warm transcribe
is well under a second.

---

## Transcription gets words wrong

Domain vocabulary is the usual problem: project names, agent names, and task
codenames are exactly the words a general model has never seen.

**Hotwords are rebuilt per request.** The daemon biases every request toward the live
vocabulary — static agent terms plus active task codenames plus project names, read
from `.voice/agents/` and `~/.config/voicemode/projects`. If a project is missing
from that file, its name will keep coming back mangled. Callers can add more for a
single request:

```bash
transcribe clip.wav --hotwords "tts-amd,Prompto,Locke"
```

**Fuzzy vocabulary correction runs after decoding.** A post-pass repairs known
mishears and phonetically close variants. It is on by default; set `IGNIS_STT_FIX=0`
to disable it when you want to see the raw model output.

**Above the STT layer, the clarifier repairs the rest.** Damage like "clod" → claude
or "tee tee es a m d" → tts-amd is fixed against context (known projects, agents,
current tasks, memory) before routing. It never invents specifics, and it asks one
clarifying question rather than guessing when something essential is missing. It is
skipped for short stereotyped commands and for transcripts the daemon already scored
confidently, so a confident-but-wrong transcript can slip through unrepaired.

**Mine your own history rather than guessing.** Every transcription is appended to
`.voice/stt-history.jsonl` with confidence and timing:

```bash
python3 <repo>/scripts/stt-mine.py --days 7
```

Feed confirmed findings into the static hotword list and into
`scripts/stt-eval-sentences.txt`.

> **The `parakeet` engine emits no per-word confidence.** Every confidence-based gate
> downstream — the media/noise heuristic, the confirm-phrase floor, the
> clarifier-skip rule — therefore fails *open* with `STT_ENGINE=parakeet`. Keep
> `whisper` unless you have measured the tradeoff and accepted it.

---

## Ignis mishears the TV, or responds to media

He wakes on dialogue from a film, or a line from a video elevates a pending
confirmation.

**Two independent defences exist.** The first is the shared noise heuristic in
`scripts/ignis_noise.py` — repetition, hotword salad, a confidence floor, and
Whisper's own `compression_ratio` and `no_speech_prob` signals. It lives in exactly
one place; import it, never copy it. Its knobs:

| Variable | Default | Meaning |
|---|---|---|
| `IGNIS_NOISE_CONF` | `-0.9` | Confidence floor below which a transcript is noise |
| `IGNIS_NOISE_COMP` | `2.4` | Compression-ratio ceiling (repetitive hallucination) |
| `IGNIS_NOISE_NO_SPEECH` | `0.6` | `no_speech_prob` ceiling, applied only when confidence is already low |

The second is media-presence tracking in the hands-free loop: a gray-band wake at
low confidence is demoted when chatter has been frequent recently.

| Variable | Default | Meaning |
|---|---|---|
| `IGNIS_MEDIA_WAKE_CONF` | `-0.6` | Gray-band ceiling for demoting a wake |
| `IGNIS_MEDIA_WINDOW` | `120` | Media-chatter window, seconds |
| `IGNIS_MEDIA_CHATTER_MIN` | `3` | Chatter events in the window that mean media is present |
| `IGNIS_NOISE_STREAK` | `3` | Consecutive noise segments that close a conversation |

**Confirmations are not gated by any of this — they are out of reach entirely.**
Confirm-shaped phrases ("go ahead", "do it") cannot clear a pending permission
elevation or an undo at *any* confidence: since 2026-08-07 the only executing route
is a click, which re-runs the armed op with its token
(`{"t":"op", …, "confirm": …}`), keyed on a content-derived hash STT cannot
produce. The old `IGNIS_CONFIRM_CONF` floor is gone
— a threshold narrows the window for a misheard "yes" but cannot close it, because
the exposure was confirming by voice at all. So if the TV is winning, no confirmation
is at risk; only the gates above are in play.

If the TV keeps winning, raise the floors before disabling anything, and confirm the
engine is `whisper` — with `parakeet` none of these gates have data to work with.

---

## Ignis talks over himself, or will not stop when you speak

**How barge-in is supposed to work.** Starting to talk interrupts him.
`scripts/hush.sh` kills the active utterance and bumps `.voice/speak-epoch`;
everything queued on the speech lock or still composing captured the old epoch and
discards itself. Replies run threaded so the mic stays open through them, and a wake
word spoken over a job announcement is heard.

**Voice barge-in needs echo cancellation.** The hands-free listener loads PipeWire's
`module-echo-cancel` at start, captures from `ignis_aec_source`, and exports
`PULSE_SINK=ignis_aec_sink` so Ignis's own speech plays into the cancellation
reference. If the module fails to load, or `IGNIS_AEC=0`, it falls back to the older
discard-while-speaking rule — which means talking over him does nothing until he
finishes.

```bash
pactl list short modules  | grep echo-cancel
pactl list short sources  | grep ignis_aec
```

**He hushes himself mid-sentence.** The echo-cancel arguments are deliberately
non-default: `analog_gain_control=0 digital_gain_control=0 extended_filter=1
delay_agnostic=1`. When the reply plays through a TV whose DSP adds 100–300 ms of
latency, default webrtc arguments let his own delayed voice leak back as "user
speech" and hush him. Keep `delay_agnostic=1` for any high-latency output path.

> **Never restart PipeWire to load the module.** It is loaded at runtime with
> `pactl load-module` for exactly this reason. See
> [Everything went silent after restarting PipeWire](#everything-went-silent-after-restarting-pipewire).

**Overlapping speech from two sources.** If a reply is spoken twice, a hook is
running that should have been disabled. The `voice` REPL passes
`--settings '{"disableAllHooks":true}'` to Claude and `--pure` to OpenCode because it
speaks replies itself; both are load-bearing. Internal LLM calls are titled
`voicemode-internal` and the OpenCode plugin skips those sessions, and the shared
server runs with `OPENCODE_TTS_DISABLE=1`. Losing any one of those guards produces
doubled or looping speech.

---

## The browser page won't connect, has no audio, or hears itself

This is the primary path (`scripts/ignis-web.py`, `web/`, `docs/web-protocol.md`,
`docs/web-migration.md`) — `ignis-handsfree.service` has been retired. It is built,
functionally verified, and **acoustically validated** (2026-08-07): the browser's own
echo cancellation was confirmed in the room to replace PipeWire's hand-tuned
`module-echo-cancel` correctly, because the browser captures the raw Blue mic rather than
`ignis_aec_source` — see `docs/web-migration.md` §5.1. Expect this section to grow with
whatever comes up in normal use.

**The page loads but nothing happens when you click Connect.** Browsers refuse to start
an `AudioContext` without a user gesture, so this is the intended entry point, not a bug —
if it does nothing at all, open devtools and look for a mic-permission denial (per-origin,
persists once granted) or a WebSocket that never opens.

**`403` on the page, or the WebSocket closes immediately (code 1008).** The server rejects
any request whose `Host` header isn't `localhost:8787` / `127.0.0.1:8787`, and any
`Origin` that isn't one of those two — deliberately, because `127.0.0.1` is not a trust
boundary in a browser and this server can dispatch coding agents. Reaching it through a
different hostname, a reverse proxy, or a port forward that rewrites headers will trip
this. Check `.voice/web.log` for `rejected ... bad host` / `bad origin` and, if you have a
legitimate reason to reach it under another name, add it via `IGNIS_WEB_HOSTS` /
`IGNIS_WEB_ORIGINS` (see [configuration.md](configuration.md#the-browser-front-end))
rather than loosening the check itself.

```bash
tail <repo>/.voice/web.log | grep rejected
```

**The WebSocket closes with code 1008 and a token error.** The page reads its token from
`window.IGNIS_TOKEN`, injected server-side when it serves `index.html` — it should always
match. If you're hitting the server with something other than the served page (a
bookmarked URL with a stale `?token=`, a hand-rolled client), get the current value with:

```bash
.venv/bin/python <repo>/scripts/ignis-web.py --print-token
```

**Speech never arrives in the tab.** `curl -s localhost:8787/healthz` — `sessions` must be
at least 1 (your tab actually connected) for anything to be spoken there at all; see
[Nothing is spoken at all, cause 8](#nothing-is-spoken-at-all) for the mirror-image problem
of the server being up with nobody listening.

**He hears himself, hushes mid-sentence, or barges in on his own voice.** This was the
risk `docs/web-migration.md` §5.1 called out, and it tested clean on 2026-08-07 — talk-
over-him and a played reply both behaved correctly. `ignis-web.py` does **not** load
PipeWire's `module-echo-cancel`; the browser is the only echo canceller on this path. If
you still hit this (e.g. after a config change), check:

- The default input device is actually the **raw** Blue mic
  (`alsa_input.usb-...Blue_Microphones...analog-stereo`), not `ignis_aec_source`. That is
  what makes there be exactly one canceller in the path; capturing `ignis_aec_source`
  instead reintroduces the double-processing hazard §5.1 warned about.
- The mic constraints actually took (`echoCancellation:true, autoGainControl:false` —
  `autoGainControl` must stay off, same reason the PipeWire args disable gain control for
  the (retired) desktop path: it pumps the residual on the fixed-gain Blue mic).
- Since `ignis-handsfree.service` is retired, `module-echo-cancel` is no longer loaded by
  anything and will not survive a reboot — that is expected and correct, not a
  regression to chase.

**A second tab silently takes over.** Newest connection owns the mic and speakers; older
tabs downgrade to read-only observers and get one `{"t":"log","level":"warn"}` message,
with no persistent UI indicator that they are now observers (`docs/web-protocol.md` §8 —
a documented, open gap). If a tab that should be listening looks dead, check whether
another tab is open somewhere.

**A reminder or job completion never got spoken, and no tab was open at the time.**
Expected, currently. Announcements with no connected session are dropped, not queued for
the next connect (`docs/web-protocol.md` §8, §6 of `docs/web-migration.md`) — the phone
push via `scripts/notify-phone.sh` is the only notification that survives a closed tab.

**Closing the tab didn't free VRAM.** Also expected. `docs/web-migration.md` proposed
`ollama stop`-ing the voice and smart models on last disconnect; that is not implemented,
so `ollama ps` will still show them resident after every tab closes. `scripts/ignis-gamemode.sh`
is still the way to free the GPU deliberately.

---

## Replies take minutes instead of seconds

Healthy end-to-end figures on the reference machine: status ~2 s, chat ~4 s,
dispatch ~4 s, a confident "stop task N" ~1.3 s, TTS first chunk ~0.8 s with the
model resident. Minutes mean a model is being reloaded, evicted, or reached over a
degraded cloud path.

**`num_ctx` must be identical at every Ollama call site.** Any mismatch makes Ollama
reload the 30B model on *every* call — seconds become minutes. The shared value is
`8192`. This is the first thing to check after editing any prompt path.

**`num_gpu` must leave room for the TTS model.** The smart local model runs at
`num_gpu=24` (`IGNIS_SMART_NUM_GPU` in the controller, `LOCAL_LLM_NUM_GPU` in
`scripts/llm.sh` — **they must be equal**) so it coexists with the resident Orpheus
TTS model on a 16 GB card. Higher values fit until desktop and SNAC overhead grow,
at which point the two models evict each other on every clarify↔speak alternation
and you pay a full load on each turn. Verify after any change:

```bash
speak "checking"                                  # make the TTS model resident
OLLAMA_HOST=localhost:8000 ollama ps              # BOTH models must be listed
```

A second call's `load_duration` must be approximately zero. If it is not, lower
`num_gpu` further.

**The OpenCode server degrades over days.** The shared server on port 4096 leaks
event listeners; symptoms are intermittent multi-second-to-minute stalls on internal
LLM calls while a fresh `pong` still answers in 3 s. Killing it is safe — the health
watchdog and the lazy `ensure_opencode` both bring it back.

```bash
systemctl --user restart opencode-server
journalctl --user -u opencode-server -n 100
cat <repo>/.voice/opencode-health.log
```

The watchdog (`opencode-health.timer`, every 10 minutes) restarts the unit when the
health endpoint is unreachable, slower than 2 s, or the unit has been up more than
24 h. Age-based restarts only fire on the healthy path, so a busy server is never
yanked mid-request.

**Orphaned cloud clients pile up.** On a timeout, killing only the wrapper leaves the
`opencode run` client burning the provider's concurrency slot and holding the stdout
pipe. Both cloud helpers therefore spawn with a new session and kill the whole
process group on timeout. If you add a call site, do the same, or one stall will
cascade into many.

**Measure rather than guess:**

```bash
bash <repo>/scripts/bench-voice.sh     # per-stage: STT, clarify, route, ack, status, chat, recall, TTS, cloud
tail <repo>/.voice/bench-history.log
```

The hourly `ignis-bench.timer` records this automatically, and skips itself while
`.voice/gamemode.state` exists.

---

## OpenCode returns empty turns

Every request to the shared server comes back with an empty assistant turn. There is
no error — not in the client, not in the server log, nowhere.

**`WorkingDirectory=` on `opencode-server.service` must be the repo.** OpenCode is
project-scoped; served from `$HOME` it silently returns empty turns for everything.

```bash
systemctl --user cat opencode-server | grep WorkingDirectory
bash <repo>/scripts/install-opencode-service.sh    # regenerates the unit correctly
```

The installer also `pkill`s any unsupervised `opencode serve` on the same port
before taking over — two servers fighting for 4096 produce the same "sometimes
empty, sometimes fine" pattern. Install the service *before* anything first calls
`scripts/llm.sh`, or the lazy fallback path will nohup an unsupervised twin.

---

## The agent went agentic, or spoke by itself

You hear speech nobody asked for, or an internal call that should have been a
one-line answer hangs for minutes.

**Internal LLM calls must use the tool-less `oneshot` agent.** The default OpenCode
agent has bash. On task-shaped prompts — status summaries, dream consolidation — the
cloud model has been observed *going agentic* and literally running `./speak` itself,
server-side, producing phantom speech and long hangs. Every internal call therefore
passes `--agent oneshot`, defined by hand in `~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "agent": {
    "oneshot": {
      "description": "Tool-less one-shot answers for the voice pipeline",
      "tools": { "*": false }
    }
  }
}
```

No installer creates this file — recreate it after any reinstall or on any new
machine (see [installation.md](installation.md)). If it is missing, every internal
LLM call errors.

**Diagnostic for a regression.** Ask the server what parts an internal session
produced; a `"tool"` part inside a `voicemode-internal` session means the agent
configuration regressed:

```bash
curl -s localhost:4096/session/<id>/message | jq '[.[].parts[]?.type]'
```

---

## Claude Code hooks do nothing

No speech on reply, no registry entries, no relay into running sessions.

**Sessions snapshot their hooks at start.** Any Claude Code session started before
`scripts/install-voice.sh` ran keeps the old configuration until you restart it.
This is the answer surprisingly often.

**The `Stop` hook must be registered synchronously.** It is the only one without an
`"async"` key, and that is load-bearing: an async hook's stdout is discarded, and the
Stop hook delivers Ignis's relayed instruction by emitting
`{"decision":"block","reason":…}`. Add `"async": true` to `Stop` and speech still
works while the relay silently stops working.

```bash
jq '.hooks' ~/.claude/settings.json
bash <repo>/scripts/install-voice.sh          # rewrites the four hook entries
tail <repo>/.voice/claude-hook.log            # every firing is logged here
```

**Anything spawned from a hook needs `setsid -f`, not `nohup &`.** Claude tears down
the hook's process group as soon as it stops, so a backgrounded child dies before it
can speak. The hooks detach with `setsid -f` for that reason; so does the OpenCode
plugin, and so does `listen --exec`.

**`jq` is a hard dependency** of all three hook scripts and of the installer. There
is no preflight check anywhere in the repo — if `jq` is missing, hooks fail
invisibly.

**Relay delivery is at turn boundaries only.** An instruction queued into
`.voice/agents/inbox/claude-<sid>.json` is consumed exactly once, when that session
next finishes a turn. An idle session holds the message until it runs again — Ignis
says so when this happens; it is not a fault.

---

## Hotkeys do nothing

Meta+Alt+V and Meta+Alt+I are dead, and the installer reported success.

**The hotkeys are KDE-only.** `scripts/install-voice.sh` writes two `.desktop` files
into `~/.local/share/applications/` carrying `X-KDE-Shortcuts=`, then runs
`kbuildsycoca6` to rebuild the application cache so kglobalaccel picks them up. It
does not touch `kglobalshortcutsrc` and does not use khotkeys. Both the
`kbuildsycoca6` call and `notify-send` are soft-guarded, so **on GNOME, sway,
Hyprland, i3 or XFCE the installer succeeds while installing no hotkeys at all.**

Verify registration two ways:

```bash
busctl --user tree org.kde.kglobalaccel | grep net_local_voice_listen_desktop
grep X-KDE-Shortcuts ~/.local/share/applications/net.local.*.desktop
kbuildsycoca6            # after editing a .desktop file
```

**Non-KDE equivalents** — bind these commands yourself:

| Desktop | Binding |
|---|---|
| GNOME | `gsettings` custom keybinding: `binding` / `command` / `name` under `org.gnome.settings-daemon.plugins.media-keys custom-keybindings` |
| sway / i3 | `bindsym $mod+Mod1+v exec <repo>/listen --toggle --type --notify` |
| Hyprland | `bind = SUPER ALT, V, exec, <repo>/listen --toggle --type --notify` |
| XFCE | `xfconf-query -c xfce4-keyboard-shortcuts -p '/commands/custom/<Super><Alt>v' -n -t string -s '…'` |
| Any | `keyd`, `swhkd`, or an evdev hotkey daemon |

The two commands to bind are `<repo>/listen --toggle --type --notify` (dictation) and
`<repo>/ignis --toggle` (controller).

**The directory must exist.** `install-voice.sh` does not `mkdir -p
~/.local/share/applications` before writing into it. On a bare home directory,
create it first.

---

## Typing the transcript does nothing

Recording works, the notification shows the right text, but nothing is typed into the
focused window.

**`ydotoold` must be running.** Under Wayland there is no `xdotool` equivalent, so
`ydotool` synthesizes keystrokes through a kernel `uinput` virtual keyboard, and
`ydotoold` is the daemon that owns `/dev/uinput`. `listen` talks to it over
`YDOTOOL_SOCKET`, defaulting to `/run/user/<uid>/.ydotool_socket`.

```bash
systemctl --user status ydotoold
ls -l /run/user/$(id -u)/.ydotool_socket      # expect srw------- owned by you
YDOTOOL_SOCKET=/run/user/$(id -u)/.ydotool_socket ydotool type -- "hello"
```

**`/dev/uinput` permissions are the real gap.** The reference machine works only
because its base image ships udev rules that ACL `/dev/uinput` to the active seat
user. On a vanilla distro the daemon fails with `EACCES` and, under
`Restart=on-failure`, crash-loops quietly. Grant access explicitly:

```
# /etc/udev/rules.d/80-uinput.rules
KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"
```

```bash
sudo usermod -aG input "$USER"     # re-login required
```

Alternatives: run `ydotoold` as a system service under root, or pass its
`--socket-perm` / `--socket-own` flags.

> `scripts/validate-voice.sh` checks only that the unit is *active*, never that
> injection actually works — so a permissions failure can read as marginally
> healthy. Test with a literal `ydotool type` as above.

**Clipboard delivery is Wayland-only.** `listen --copy` uses `wl-copy`.
`listen --notify` needs any XDG notification daemon.

**`--exec` failures are invisible.** `listen --exec` detaches with `setsid -f` and
sends the handler's output to `/dev/null`. If the handler is broken you will see
nothing at all — run the handler by hand with the transcript to debug it.

---

## Processes are stuck in uninterruptible D-state, or the disk wedges

Daemons pile up, `ls` in a directory hangs, and nothing can be killed — not even with
`SIGKILL`. A reboot is the only exit.

**This is the ntfs3 truncate hazard.** If the repo lives on an ntfs3 filesystem, the
driver's truncate path can wedge an inode into unkillable D-state under concurrency.
Once wedged, any subsequent `O_TRUNC` open on that inode freezes, and an unlink
attempt convoys the *whole directory* — `readdir` hangs too — until reboot.

**Diagnosis signature:**

```bash
ps -eo pid,stat,wchan:24,cmd | awk '$2 ~ /D/'
cat /proc/<pid>/wchan          # "do_truncate" is the tell
```

Stop the spawner first. **Never test-truncate a candidate file to check** — that
wedges your shell too.

**The rules this repo follows, which you must preserve:**

- Logs are **append-only** and rotate by `mv`, never by truncation.
- Shared JSON state is written to a temporary file and `os.replace`d into position,
  never `open("w")`.
- **Lock files count.** Every `exec 8>lock` or `) 9>lock` is an `O_TRUNC` on every
  invocation, and locks exist precisely because invocations are concurrent. All lock
  opens use append mode (`8>>`, `9>>`); `flock` semantics are identical.
- The daemon log lives under `.voice/`, not beside the socket in `orpheus/`, because
  that is where the original wedge happened. The dead inode left behind by that
  incident is deliberately not touched; nothing references it.
- **Temp files count too, and this one had already bitten.** A fixed
  `<record>.tmp` shared by concurrent writers is the same pattern as a truncating
  lock. `agent-registry.sh` used one until 2026-08-07 and the registry held two
  155/158-byte **all-NUL** `.tmp` files, dated 2026-07-19 and 07-30, whose target
  records never appeared — the inode's size committed, the data blocks did not,
  and the `mv` never ran. Two sessions vanished, silently, weeks apart, with
  nothing looking for the debris. Every temp path is now `<path>.$$.tmp`, and
  `validate-ignis.sh` greps the script to keep it that way.

### The panel says "N records could not be read"

`ignis_agents.snapshot()` counts registry and job files that will not parse and
the browser panel shows the number. It is a real count of real files — before
2026-08-07 they were skipped in silence, which is how the two NUL files above
went unnoticed for weeks.

```bash
scripts/agent-registry.sh doctor     # names the files, changes nothing
cat .voice/agents/registry.log       # lock timeouts, quarantines, reaped marks
scripts/agent-registry.sh prune      # quarantines them into registry-bad/
```

`prune` **moves** them to `.voice/agents/registry-bad/` rather than deleting —
the broken file is the only evidence of how it got that way. The panel's count
returns to zero once it has run, so the warning is loud enough to notice and
clears itself. (The old `prune` deleted them: `jq -r '.updated // 0' || echo 0`
made an unreadable record look infinitely old, so the one file that could
explain a corruption was always the first thing destroyed.)

Do **not** test-truncate one to investigate — see the rule above.

**The real fix is to leave ntfs3.** See [MIGRATE-EXT4.md](../MIGRATE-EXT4.md): copy
the tree to an ext4 or btrfs volume and keep the old path alive with a bind mount, so
none of the hardcoded absolute paths change. Stop everything that writes to the tree
first, `rsync -aHAX` (trailing slashes matter), verify with `git fsck`, add the bind
mount to `/etc/fstab`, then restart the container so it sees the new mount, and run
`scripts/validate-ignis.sh`. Keep the old copy until you have had several good days.

---

## Audio apps are stuck quiet

A browser, a game, or a music player is permanently at 30 % volume and turning it up
does not stick.

**A duck leaked and `stream-restore` made it permanent.** `scripts/duck.sh` lowers
every other sink input to `DUCK_PCT` (30 %) while Ignis speaks or the mic records,
and raises them again afterwards. It is refcounted and flock'd so nested speech
inside a conversation works. But PulseAudio's `stream-restore` persists per-stream
volumes per application forever, so a speech process killed mid-duck leaves that app
at 30 % for good — including across restarts of the app.

```bash
bash <repo>/scripts/duck.sh reset
```

`reset` both clears the duck state and un-sticks streams that `stream-restore`
persisted at exactly `DUCK_PCT`. State older than 5 minutes is treated as a leak and
self-heals, and the hands-free loop heals leaked ducks back to 100 % at startup —
but a stream restored from `stream-restore` at 30 % needs the explicit reset.

`paplay` — Ignis's own voice — is never ducked (`DUCK_EXCLUDE`).

---

## Everything went silent after restarting PipeWire

No audio anywhere, no error, and restarting applications does not help.

Restarting `pipewire` without also restarting `wireplumber` leaves the entire graph
unscheduled: nodes exist, nothing is linked, everything is silent. The session
manager is what builds the links.

```bash
systemctl --user restart pipewire wireplumber pipewire-pulse
```

This is why the echo-cancel module for barge-in is loaded at *runtime* with
`pactl load-module` rather than by editing a PipeWire config and restarting the
daemon. Do not add a restart to any script in this repo.

---

## A game makes everything stutter

Frame drops in the game, multi-second pauses in Ignis, or both. The models and the
game are fighting over the same 16 GB of VRAM.

Use the interlock rather than killing things by hand:

```bash
bash <repo>/scripts/ignis-gamemode.sh on       # or: toggle
bash <repo>/scripts/ignis-gamemode.sh status
bash <repo>/scripts/ignis-gamemode.sh off      # restores exactly the prior state
```

`on` records the prior state to `.voice/gamemode.state`, stops
`ignis-handsfree.service`, turns voicemode off, unloads every model Ollama has
resident, and kills the SNAC decoder daemon. `off` restores what was recorded and
re-warms the local model. The hourly bench timer has an `ExecCondition` that skips
itself while `.voice/gamemode.state` exists, so it never warms models back up behind
your game.

Two consequences worth knowing:

- While game mode is on, **`voicemode` reads off and hands-free is stopped** — that is
  the interlock working, not a fault.
- If you reboot *into* game mode, `ignis-voicestack.service` will fail (nothing is
  listening on port 8000) and the stack stays down until `gamemode off`. See the next
  section.

---

## Nothing works after a reboot

The front-end is up but answers nothing; every LLM path fails; `speak` hangs
starting Ollama.

**Check the boot units first.** `ignis-voicestack.service` brings Ollama up at
login with a 12 × 10 s retry loop, and `ignis-web` orders itself after it:

```bash
systemctl --user status ignis-voicestack ignis-web opencode-server ydotoold
journalctl --user -u ignis-voicestack -n 50
curl -s localhost:8000/api/version
```

Note that `ignis-web` declares `Wants=` (not `Requires=`) the voicestack, so it starts
happily even when the stack failed — and then has no brain and no voice. A served page
proves nothing on its own. (The retired `ignis-handsfree.service` had the same ordering
and the same caveat.)

**If the voicestack failed**, the usual causes are game mode still being on (above),
the `tts-amd` container being stopped or exited, or podman not being ready yet at
login. Recover manually:

```bash
bash <repo>/scripts/dbox.sh status
bash <repo>/scripts/ollama.sh start
systemctl --user restart ignis-voicestack ignis-web
```

**And check the mic.** Warm reboots wedge the USB mic — see
[The mic delivers no frames after a reboot](#the-mic-delivers-no-frames-after-a-reboot).

---

## Every command fails right after cloning

`No such file or directory`, or scripts that appear to do nothing on a fresh clone.

**The repo path is load-bearing.** Every entry point bakes in an absolute `REPO_DIR`
constant; none of them resolve their own location. The path appears in roughly thirty
files, including the Ollama `Modelfile`, the generated systemd units, and the
container's bind mount. `voicemode` is the only command that does not touch the repo
at all — which is why it keeps working while everything else fails.

Either clone to the expected path, or rewrite the constant everywhere before first
run. See [installation.md § path relocation](installation.md#path-relocation).

The same class of failure appears after moving the tree: the container bind-mounts
the repo at the *same* path inside and out, so it must be restarted after any mount
change, and the host `python3` used for the STT liveness check must still be able to
import from `<repo>/orpheus` — a stale path breaks that check while the daemon itself
looks fine.

---

## `(null): No such file or directory`, and the daemons never start

A bare `(null): No such file or directory` with **no Python traceback**, printed
where you expected the SNAC or STT daemon to come up. `transcribe` sits for its full
two-minute wait and then reports that the daemon failed to start; speech produces
nothing at all.

That message does not come from Python. It comes from the dynamic loader failing to
resolve a shared library, which kills the interpreter before it can raise anything.
In practice it means **ROCm is missing inside the container**, so the ROCm-built
wheels have nothing to link against. `torch` (the SNAC decoder) and `ctranslate2`
(behind faster-whisper) both die this way, which takes out synthesis and recognition
together. Pure-Python packages keep importing fine, which is why the venv otherwise
looks healthy.

Confirm it:

```bash
scripts/dbox.sh run 'ls -d /opt/rocm/lib'                  # should exist
scripts/dbox.sh run '<repo>/.venv/bin/python -c "import torch"'
scripts/dbox.sh run '<repo>/.venv/bin/python -c "import ctranslate2"'
```

The fix is to reinstall ROCm into the container:

```bash
./install.sh --stage rocm
```

The usual way to arrive here is rebuilding the container — `dbox.sh rebuild`, or
recreating it for any other reason — and not re-running the ROCm install afterwards.
The repo lives on a bind mount, so the venv survives a rebuild while `/opt/rocm`,
which is inside the container, does not. The mismatch is silent: nothing warns you,
and the stack simply stops being able to hear or speak.

## The container exits immediately, or every `dbox.sh` command restarts it

`dbox.sh` prints `Starting container 'tts-amd'...` on *every* invocation, long
commands get cut off part-way, and `podman ps -a` shows the container `Exited (100)`.

Exit code 100 is apt's. The container runs `scripts/init-container.sh` as its init
hook, and distrobox tears the container down when an init hook exits non-zero. If
apt inside the container is in a broken state — most often an interrupted `dpkg`,
which happens if a package install is killed part-way — then the hook fails, the
container dies, and you cannot get a shell inside it long enough to repair the very
thing that is breaking it. Anything you do run gets killed mid-way when the container
goes down around you.

Check it:

```bash
podman logs --tail 20 tts-amd
podman exec -u root tts-amd apt-get check
podman exec -u root tts-amd dpkg --audit
```

`init-container.sh` now repairs this itself on start and never exits non-zero, so a
plain restart is usually enough:

```bash
podman stop tts-amd && podman start tts-amd
```

If you need to do it by hand, note that the `locales` package is the usual thing that
stalls: its post-install step regenerates every locale in `/etc/locale.gen`, which
takes long enough to be killed part-way, leaving dpkg interrupted again. Cut the list
down first, then configure:

```bash
podman start tts-amd
podman exec -u root tts-amd sh -c 'printf "en_US.UTF-8 UTF-8\n" > /etc/locale.gen'
podman exec -u root tts-amd sh -c 'DEBIAN_FRONTEND=noninteractive dpkg --configure -a'
podman exec -u root tts-amd apt-get check && echo repaired
```

---

## Ignis asks "Which project is that for?" every time

A dispatch that names no project deliberately asks instead of silently defaulting to
the repo you happen to be in. That default once sent several tasks to the wrong
repository and had an agent invent a whole feature in the repo root, so the question
is the safe behaviour.

If you genuinely want a default, set `IGNIS_DISPATCH_DEFAULT=<project>`. Add your
projects to `~/.config/voicemode/projects` (one `name<TAB>absolute_dir` per line) so
both the router and the STT hotword builder know their names.

Related: the clarifier asks one question when something essential is garbled or
missing, and treats your next utterance as the answer (state in
`.voice/agents/clarify-pending.json`, expiring after 3 minutes). It fails *open* — if
both models are slow or unreachable, the raw text passes straight through, which is
why a broken cloud path shows up as worse routing rather than as an error.

---

## Phone notifications never arrive

`scripts/notify-phone.sh` tries KDE Connect first (all reachable paired devices),
then falls back to ntfy, and is a **silent no-op when neither is configured** — it
exits 0 with no message, so job-completion and deafness alerts simply vanish.

```bash
kdeconnect-cli -l                                        # paired and reachable?
echo "ignis-$(openssl rand -hex 8)" > ~/.config/voicemode/ntfy-topic
bash <repo>/scripts/notify-phone.sh "Ignis" "test"
tail <repo>/.voice/notify-phone.log
```

Subscribe to that topic in the ntfy app. `NTFY_SERVER` points the fallback at a
self-hosted instance.

---

## Memory stops growing, or "do you remember…" finds nothing

**The nightly dream is what consolidates memory.** It runs at 03:30 via
`ignis-dream.timer` (`Persistent=true`, so a night the machine was off is caught up).
Without it, long-term memory never grows and recall has nothing to search.

```bash
systemctl --user list-timers ignis-dream.timer
systemctl --user start ignis-dream.service
journalctl --user -u ignis-dream -n 50
ignis --memory                    # the block actually injected into prompts
ignis --recall "some question"
```

The dream unit sets an explicit `PATH` because user services get a bare one and the
dream reaches the cloud model through `scripts/llm.sh`, which needs the `opencode`
binary. If you moved that binary, fix the unit's `PATH`. A failed dream aborts
cleanly and retries the next night; when the cloud model fails it retries with the
resident local model and records the provenance in the archive report, so only a
double failure leaves a night unconsolidated.

**Semantic recall needs an embedding model.** `ignis --recall` and `--dream` require
`nomic-embed-text` pulled in Ollama. Without it, recall silently degrades to keyword
scoring.

```bash
OLLAMA_HOST=localhost:8000 ollama pull nomic-embed-text
```

---

## Where the logs are

All paths are relative to the repo root. Every one of these rotates by rename at
2 MB to a `.1` suffix, and none are ever truncated — see
[the ntfs3 section](#processes-are-stuck-in-uninterruptible-d-state-or-the-disk-wedges).

| Path | What it records |
|---|---|
| `.voice/speak-debug.log` | Raw `_speak_raw` output, return codes, and every discard reason (epoch, TTL, lock) — the first place to look when nothing is spoken |
| `.voice/agentspeak.log` | Every summary that was actually spoken |
| `.voice/speak-lock-holder` | Current speech-lock holder: timestamp, pid, first 80 characters |
| `.voice/ignis.log` | Ignis controller stderr — routing, intents, errors from `--handle` |
| `.voice/handsfree.log` | Wake-word loop: segments, wake decisions, noise gates, AEC status, deafness watchdog |
| `.voice/stt-daemon.log` | STT daemon lifecycle, model load times, per-request timings |
| `.voice/stt-history.jsonl` | Every transcription with confidence, duration and source tag — the input to `stt-mine.py` |
| `.voice/stt-last.json` | Confidence scores for the most recent transcript, read by the clarifier-skip rule |
| `.voice/claude-hook.log` | Every Claude Code hook firing, including relay deliveries |
| `.voice/opencode-health.log` | Watchdog verdicts and restarts of the OpenCode server |
| `.voice/bench-history.log` | Per-stage latencies from every bench run, hourly by default |
| `.voice/notify-phone.log` | Phone push attempts and their outcomes |
| `.voice/web.log` | Browser front-end (`ignis-web.py`): sessions connecting/leaving, presence flag changes, rejected requests, barge-ins, speech drops |
| `.opencode-serve.log` | Unsupervised OpenCode server output (event-listener overflow warnings show up here) |
| `orpheus/.snac-daemon.log` | SNAC decoder daemon startup and errors |
| `/tmp/ollama-server.log` | The Ollama server, started by `scripts/ollama.sh` |

Service-level output is in the journal rather than in files:

```bash
journalctl --user -u opencode-server -n 100
journalctl --user -u ignis-handsfree -n 100
journalctl --user -u ignis-voicestack -n 50
journalctl --user -u ignis-dream -n 50
journalctl --user -u ydotoold -n 50
```

---

## Health checks

| Command | What it proves |
|---|---|
| `bash <repo>/scripts/validate-voice.sh` | End-to-end voice flows: Ollama on 8000, `ydotoold`, TTS to WAV, WAV to STT, a null-sink loopback through `listen`, physical mic peak, `agentspeak`, the voicemode gate, simulated Stop and Notification hooks, real agent round-trips, the plugin recursion guard, and hotkey registration. `--quick` skips the slow agent round-trips. |
| `bash <repo>/scripts/validate-ignis.sh` | The controller: routing, registry, hooks, job stop, focus, elevated-dispatch confirmation, undo, reminder parsing and firing, diff, clarification, media-noise gates, vocabulary fixing, wake demotion, memory tiers, dream with local fallback, murmurs, barge-in, the STT daemon, a real dispatch and real speech. Runs against a sandboxed agents directory. `--quick` skips the slow checks. |
| `bash <repo>/scripts/bench-voice.sh` | Per-stage latency, silent and sandboxed: STT, clarify, route, ack, status, chat, recall, TTS, and a cloud reference call. Appends to `.voice/bench-history.log`. |
| `<repo>/transcribe <repo>/.voice/stt-test.wav` | STT round-trip; also the way to warm the daemon after a reboot |
| `_speak_raw "testing"` | TTS only — no LLM, no lock, no voicemode gate |
| `ignis --once "status report"` | One controller command end to end, without speaking to the machine |
| `ignis --route "have claude fix the tests"` | The routing decision alone, with no action taken |
| `OLLAMA_HOST=localhost:8000 ollama ps` | Which models are resident; both the smart model and the TTS model must appear after a speak |
| `curl -s localhost:8000/api/tags` / `curl -s localhost:4096/global/health` | Ollama and the OpenCode server are answering |
| `systemctl --user status opencode-server ignis-web ignis-voicestack ydotoold` | The four units that must be up for normal operation. (`ignis-handsfree` was retired 2026-08-07 and is expected to be `disabled`/`inactive` — see below) |
| `sudo <repo>/scripts/fix-blue-mic.sh` | Prints the live capture peak before attempting anything — a fast hardware verdict |
| `curl -s localhost:8787/healthz` | Whether the browser front-end is up and, in `sessions`, whether any tab is actually connected — the second number is the one that determines whether `_speak_raw`'s web sink will actually be heard |

Two caveats on the validation suites: neither checks *prerequisites*, only behaviour
— a missing `jq`, `flock` or `setsid` is not reported — and the registry and inbox
paths are not redirected by the sandbox, so a validation run does touch live state
(the suite cleans up its own records).
