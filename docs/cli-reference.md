# CLI reference

Every command in the repo root, in the order you are likely to meet them.
For the helper scripts under `scripts/`, see [scripts-reference.md](scripts-reference.md).

All of these are bash, run `set -euo pipefail`, and resolve the repo through a
`REPO_DIR` constant baked in at install time (see
[installation.md § path relocation](installation.md#path-relocation)).
`voicemode` is the only one that does not touch the repo at all.

| Command | One line |
|---|---|
| [`speak`](#speak) | Say text aloud, optionally rewritten in the Ignis persona |
| [`_speak_raw`](#_speak_raw) | Lowest-level TTS driver — text straight to audio |
| [`ignisify`](#ignisify) | Rewrite text in Ignis's voice, then speak it |
| [`listen`](#listen) | Record the mic, transcribe locally, deliver the text |
| [`transcribe`](#transcribe) | Transcribe an audio file via the local STT daemon |
| [`voice`](#voice) | Voice REPL against Claude Code or OpenCode |
| [`voicemode`](#voicemode) | Global on/off switch for spoken agent replies |
| [`ignis`](#ignis) | The master controller — routes spoken commands to intents |
| [`agentspeak`](#agentspeak) | Condense an agent reply to 1–3 sentences and speak it |

---

## `speak`

Front door for text-to-speech.

```bash
speak "Dinner is ready."                 # neutral synthesis
speak --ignis "the build passed"         # rewritten in character first
echo "some text" | speak                 # stdin also works
```

| Flag | Effect | Default |
|---|---|---|
| `-i`, `--ignis` | Rewrite through [`ignisify`](#ignisify) before synthesis | off |
| `-s`, `--silent` | Send child stdout/stderr to `/dev/null` | **on** |
| `-v`, `--verbose` | Show child output (execs the child, inherits its streams) | off |
| `-h`, `--help` | Usage | — |
| `--` | End of options | — |

Text comes from the positional arguments (joined with spaces), or from stdin when
there are no arguments and stdin is not a TTY. No arguments and a TTY prints usage
and exits 1.

Flags must come **before** the text — the parse loop breaks on the first non-flag token.

Reads no environment variables.

> Because `--silent` is the default, a broken TTS stack looks exactly like "nothing
> happened". Reach for `-v` first when debugging.
> `--ignis` adds a full LLM round-trip before any audio plays.

---

## `_speak_raw`

The bottom of the TTS stack. `speak` and `agentspeak` both end here, and — since the
browser front-end migration — so does every browser reply: this is the one place that
decides whether an utterance goes to a connected tab or to the PC speakers. You rarely
call it directly, but it is the right place to test when synthesis is broken.

```bash
_speak_raw "testing one two three"
_speak_raw --ttl 10 "only worth hearing right now"
```

| Flag | Effect |
|---|---|
| `--ttl <seconds>` | Forwarded to the web sink as the utterance's TTL; ignored on the local path (the local TTL check lives in `agentspeak`, not here) |
| `--` | End of options |

Text from arguments or stdin; whitespace-only input exits 0 silently.

What it does, in order:

0. **Web sink** (`docs/web-migration.md` §4, phase 3; contract in
   `docs/web-protocol.md`). If `~/.config/voicemode/web-token` exists and
   `http://127.0.0.1:8787/healthz` answers, it POSTs `{"text","ttl","source"}` to
   `ignis-web.py`'s `POST /speak` with the token in `X-Ignis-Token` and **exits
   immediately** — synthesis and playback happen in the browser tab, not on the PC, and
   nothing below this step runs. `IGNIS_SPEAK_SOURCE` (default `cli`; `agentspeak` sets
   it to its own `--source`) tags the utterance in `ignis-web.py`'s log. Set
   `IGNIS_WEB_SINK=0` to skip this step unconditionally and always use the local path.
   The JSON body is built by `python3 -c` reading `TEXT` from stdin, never
   string-interpolated, so quotes/backticks/`$()`/newlines in spoken text cannot inject
   anything.
1. Probes `http://localhost:8000/api/tags`; if Ollama is not answering, runs
   `scripts/ollama.sh start-ollama`.
2. If `orpheus/.snac.sock` is absent, spawns the SNAC decoder daemon via
   `scripts/dbox.sh run … speak.py serve`, logging to `orpheus/.snac-daemon.log`,
   and waits for the socket for up to 30 s (60 × 0.5 s).
3. Base64-encodes the text and hands it to `orpheus/speak.py` in the container,
   which streams PCM to `paplay`.

The base64 hop in step 3 is deliberate: the text crosses two `sh -c` layers, where
quoting used to be mangled and `$(...)` was a command-injection seam.

> **With the server up and no tab open, speech is dropped on purpose.** That is
> page-gating working as designed — the alternative is the machine talking to an empty
> room. The sink returns three-way (`0` queued, `2` server up but no tab, `1` server
> unreachable) and only `1` falls through to `paplay`, so a real outage still reaches the
> speakers while an empty room does not. Drops are logged to `.voice/speak-debug.log`.
> `IGNIS_WEB_SINK=0` forces the local path when you want the PC speakers back without
> stopping the service, and `IGNIS_WEB_BASE` points the sink at a different server (used
> by the tests to avoid colliding with a live one).

Tunables live in `orpheus/speak.py`, not here — `ORPHEUS_FIRST_FRAMES` (3),
`ORPHEUS_CTX_FRAMES` (4), `ORPHEUS_FADE_MS` (5), `ORPHEUS_STREAM_DUMP` (unset).
See [configuration.md](configuration.md).

**Requires (local path):** the `tts-amd` container, `.venv`, the `ignis-orpheus`
Ollama model, and a default sink that is actually draining — `speak.py` drops audio
if the sink stalls (an unplugged HDMI output will do it). **Requires (web path):**
`ignis-web.py` up and reachable at `127.0.0.1:8787` — see
[scripts-reference.md](scripts-reference.md#ignis-webpy).

---

## `ignisify`

Rewrites arbitrary text into Ignis Scientia's speaking style with one LLM call, then
execs `_speak_raw` on the result. This is what `speak --ignis` calls.

```bash
ignisify "the tests are green"
```

No flags at all, not even `-h`. Text from arguments or stdin.

Uses the cloud path in `scripts/llm.sh` (OpenCode server on port 4096, model
`LLM_MODEL`, default `zai-coding-plan/glm-5.1`). An empty model response is a hard
error: `ERROR: Empty response from model`, exit 1.

**Requires** a tool-less `oneshot` agent in `~/.config/opencode/opencode.jsonc`.
Without it the default agent has bash available and has been observed running
`./speak` itself, server-side. See
[configuration.md § opencode](configuration.md#configopencodeopencodejsonc).

---

## `listen`

Records the microphone, transcribes it locally, and delivers the transcript however
you ask. This is the input half of every voice flow.

```bash
listen                                   # push-to-talk: record until Enter, print
listen --toggle --type --notify          # what the Meta+Alt+V hotkey runs
listen --copy                            # transcript onto the clipboard
listen --exec "ignis --handle"           # hand the transcript to a command
```

| Flag | Effect |
|---|---|
| `--toggle` | Hotkey mode: first call starts recording, second stops and delivers |
| `--type` | Type the transcript as keystrokes (`ydotool type`) |
| `--copy` | Copy to the Wayland clipboard (`wl-copy`) |
| `--notify` | Show it via `notify-send -a listen` |
| `--stdout` | Print it — the implicit default when no other delivery flag is given |
| `--exec "<cmd>"` | Run `<cmd> "<transcript>"` **detached** via `setsid -f` |
| `-h`, `--help` | Usage |

Delivery flags combine. Without `--toggle` it is interactive push-to-talk: it prints
`🎙 Recording... press Enter to stop.` and blocks on `/dev/tty`.

| Variable | Default | Effect |
|---|---|---|
| `LISTEN_NAME` | `record` | Namespaces the pidfile and WAV so two hotkeys do not trample each other. `record` → `.voice/last-recording.wav`; anything else → `.voice/<name>-recording.wav`. `ignis` sets this to `ignis`. |
| `MIC_TARGET` | resolved via `wpctl inspect @DEFAULT_AUDIO_SOURCE@` | Numeric PipeWire node id for `pw-record --target` |
| `MIC_PULSE_DEVICE` | unset | Capture with `parecord --device=` instead — the only way to record a sink monitor |
| `YDOTOOL_SOCKET` | `/run/user/$(id -u)/.ydotool_socket` | Exported before `ydotool type` |

Side effects on each recording start: `scripts/hush.sh` (barge-in — kills any active
utterance and bumps `.voice/speak-epoch`) and `scripts/duck.sh on` (ducks other
streams), with `duck.sh off` at the end.

> **PipeWire capture needs a numeric node id.** Targeting by name, or letting the
> stream autoconnect, records perfect silence with no error. This is why `listen`
> resolves the id through `wpctl` first.
>
> **Dead-mic guard:** if the recorded WAV's peak sample is ≤ 5, `listen` refuses to
> transcribe and tells you to replug the mic. This catches the Blue-mic firmware
> wedge, and will occasionally false-positive on a genuinely very quiet recording.
>
> Stopping sends `SIGINT`, waits 2 s, then `SIGKILL` — a killed recorder can leave a
> truncated WAV. `--exec` detaches, so errors in the handler go to `/dev/null` and
> are invisible.

---

## `transcribe`

Transcribes an audio file through the local STT daemon, starting the daemon in the
container if it is not already up.

```bash
transcribe recording.wav
transcribe recording.wav --json          # full response incl. confidence
```

The wrapper only checks that it got at least one argument, then execs
`orpheus/transcribe.py`, which owns the real argument surface:

| Argument | Effect | Default |
|---|---|---|
| `path` | Audio file to transcribe (required) | — |
| `--socket` | Daemon socket | `orpheus/.stt.sock` |
| `--model` | Whisper model size | `$STT_MODEL` or `small` |
| `--language` | Language code | `en` |
| `--json` | Print the whole JSON response, not just the text | off |
| `--hotwords` | Extra comma-separated hotwords for this request | `""` |
| `--source` | History tag. `cli` marks real dictation (mined for mishears); empty means test/eval replay and is excluded | `""` |
| `serve` | Subcommand — run the daemon in the foreground: `serve [--socket] [--model] [--engine whisper\|parakeet]` | — |

| Variable | Default | Effect |
|---|---|---|
| `STT_MODEL` | `small` | Whisper model size, passed into the daemon's environment at spawn |
| `STT_ENGINE` | `whisper` | `whisper` (faster-whisper) or `parakeet` (sherpa-onnx) |
| `STT_PARAKEET_DIR` | `models/stt/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8` | Where the Parakeet export lives |
| `IGNIS_STT_FIX` | `1` | Set `0` to disable fuzzy vocabulary correction |

Concurrency is handled with `flock -n` on `.voice/stt-spawn.lock`, so parallel
`transcribe` calls cannot stack daemons that unlink each other's sockets. The daemon
socket is polled for up to **120 s** on a cold start — the first call after boot
loads the model and genuinely can take that long.

> The daemon log lives in `.voice/stt-daemon.log`, is **append-only**, and is rotated
> by `mv` rather than truncation. That is an ntfs3 workaround, not a style choice —
> see [troubleshooting.md § ntfs3](troubleshooting.md#processes-are-stuck-in-uninterruptible-d-state-or-the-disk-wedges).
>
> The `parakeet` engine emits no per-word confidence, so every confidence-based noise
> gate downstream fails open. Keep `whisper` unless you have measured otherwise.

---

## `voice`

A voice REPL against a coding agent: you speak, the agent works, you hear a summary.

```bash
voice                                    # Claude Code, mic in, speech out
voice --agent opencode
voice --type                             # typed input, spoken replies
voice --once "what changed in this repo"
```

| Flag | Effect | Default |
|---|---|---|
| `--agent <claude\|opencode>` | Backend | `claude` |
| `--model <model>` | Model override, in the agent's own format | unset |
| `--plain` | Neutral summaries instead of the Ignis persona | persona on |
| `--no-speak` | Print replies, never speak | speaking on |
| `--type` | Typed input instead of the mic | mic |
| `--once "<text>"` | Handle one input and exit | unset |
| `-h`, `--help` | Usage | — |

Say or type `quit`, `exit`, or `goodbye` to leave.

Session continuity is kept in memory for the life of the REPL: Claude sessions come
back via `--resume <session_id>`, OpenCode sessions are recovered by filtering
`opencode session list` on the `voice-repl` title.

> Claude is invoked with `--settings '{"disableAllHooks":true}'` and OpenCode with
> `--pure`. Both are load-bearing: without them the machine's global Stop hook would
> speak every reply a second time.
>
> Agent stderr is discarded, so an authentication failure surfaces only as
> `(claude call failed)`.

---

## `voicemode`

The global kill switch for spoken agent replies. Honoured by `agentspeak` and every
hook and plugin integration.

```bash
voicemode on
voicemode off
voicemode status      # also the default with no argument
```

State is a single zero-byte file, `~/.config/voicemode/enabled` — its *existence* is
the entire state. The file does not exist until something creates it, so a manual or
partial install starts **off**. A full `./install.sh` run turns it on for you as the
last step of its host-integration stage.

Note that this gates less than the name suggests. `agentspeak --force` bypasses it, and
most of Ignis's own speech uses `--force` — status reports, chat replies, dispatch
acknowledgements, job completions and reminders all still speak with voicemode off. What
it silences is the hook-and-plugin path: Claude Code and OpenCode replies reading
themselves aloud.

The only command here that does not depend on the repo path.

---

## `ignis`

The master controller. Routes freely-phrased spoken commands to intents — status
reports, dispatching work to coding agents, follow-ups, reminders, memory. Bound to
**Meta+Alt+I** by the installer. Normally it is reached through the browser
front-end, which calls the same controller; the REPL and `--once` below are the
direct routes.

```bash
ignis                                    # voice REPL
ignis --once "status report"             # one command — best for testing
ignis --route "have claude fix the tests" # show the routing decision, do nothing
ignis --handsfree                        # wake-word daemon (RETIRED — see below)
```

Only `$1` is inspected, so these are mutually exclusive:

| Flag | Effect |
|---|---|
| *(none)* | Voice REPL; `dismissed`/`quit`/`exit`/`goodbye` ends it |
| `--type` | Typed REPL, mic-less |
| `--once "<text>"` | Handle one command and exit |
| `--route "<text>"` | Print the routing decision without acting |
| `--toggle` | Hotkey mode — `listen --toggle --notify --exec "ignis --handle"` |
| `--handle "<text>"` | Internal: handle text, log to `.voice/ignis.log`, notify, always exit 0 |
| `--handsfree` | Run the wake-word + VAD loop in the foreground — **retired 2026-08-07**, superseded by the browser front-end. `install.sh` no longer installs `ignis-handsfree.service`; the code and `scripts/install-handsfree.sh` remain for a manual rollback |
| `--dream` | Nightly memory consolidation pass |
| `--memory` | Print the current memory block |
| `--recall "<query>"` | Query long-term memory |
| `private [on\|off]` | Mark the *calling* session hands-off (see below); no argument reports the current state |
| `-h`, `--help` | Usage |

### `ignis private` — keeping a session to yourself

Run inside a Claude Code session, this tells Ignis to leave that session alone. He
stops storing and speaking anything it says, refuses to relay instructions into it,
and leaves it out of spoken status reports — but the browser panel still lists it,
tagged `private`, so your own board stays complete.

```bash
ignis private on       # from inside the session — no arguments needed
ignis private          # report the current state
ignis private off      # hand it back to him
ignis private list     # every marked session on the machine, from anywhere
IGNIS_PRIVATE=1 claude # or start marked, from the first turn
```

Claude Code exports `CLAUDE_CODE_SESSION_ID` into every tool subprocess, which is how
the no-argument form knows which session it is in. From anywhere else, name the
session: `ignis private on claude <session-id>` (or `opencode`). OpenCode sessions are
marked by launching with `IGNIS_PRIVATE=1`, which the voice plugin picks up.

Marking is **retroactive**: whatever the session already said is deleted from its
registry record, and any instruction queued for it but not yet delivered is withdrawn.
Since 2026-08-07 it is also enforced in the *writer*: `agent-registry.sh upsert` keeps
an allowlist (`dir`, `status`) for a marked session, so a hook that checked the mark a
microsecond before it appeared cannot put the text back afterwards — and a field added
next year is private-safe without anyone remembering to think about it.

The mark itself is durable — it lives outside the record, so neither `prune` nor
`sweep` can clear it, and only `private off` will. `private-reap` eventually retires a
mark whose session is gone, but only when two independent clocks agree: no record in
`registry/` **or** `retired/`, and the mark itself older than `PRIV_KEEP_D` (90 days).
Getting that wrong is the worst bug this could have — a mark dropped a moment early
turns a session you asked him to leave alone back into one he speaks for — and the
asymmetry is total, since an extra empty file costs nothing.

`ignis private list` was added because the marks were otherwise **write-only**: you
could set one from inside a session and read it back from nowhere. You can also toggle
privacy from the browser panel's row actions, which is where you usually think of it.

It sets `LISTEN_NAME=ignis` for its own recordings so they do not collide with plain
dictation. Routing, binding and phrasing live in `scripts/ignis-ctl.py`; **what the
commands actually do lives in `scripts/ignis_ops.py`**, the command layer, which is also
what the browser board and `ignis-ctl.py op <name>` execute — one implementation, three
front doors ([command-protocol.md](command-protocol.md)). Memory is in
`scripts/ignis_memory.py`; the hands-free loop in `scripts/ignis-handsfree.py`. All
their tunables are catalogued in [configuration.md](configuration.md).

> `--once` is the fastest way to test a change without speaking to the machine.
>
> `--dream` and `--recall` need `nomic-embed-text` pulled in Ollama.
>
> The REPL's error message points at `.voice/ignis.log`, but only `--handle`
> actually redirects stderr there.

---

## `agentspeak`

Takes an agent's reply, condenses it to 1–3 spoken sentences with one LLM call, and
speaks it. Serialized behind a lock, gated by `voicemode`. This is what every hook
and plugin calls.

```bash
agentspeak "long agent reply text"
agentspeak --raw "speak this verbatim"
agentspeak --force --ttl 10 --source claude "…"
```

| Flag | Effect | Default |
|---|---|---|
| `--plain` | Neutral professional summary, no persona | persona on |
| `--raw` | Skip the LLM, speak verbatim | off |
| `--force` | Ignore the `voicemode` kill switch | off |
| `--ttl <seconds>` | Discard if it waited longer than N seconds for the lock — and, forwarded to `_speak_raw --ttl`, in the web sink's server-side speech queue too | `0` (never expire) |
| `--source <name>` | Names the agent in the prompt and the log | `the agent` |
| `-h`, `--help` | Usage | — |
| `--` | End of options | — |

Summarization tries the **local** model first (`LOCAL_LLM_MODEL`, Qwen3-30B on
Ollama) and falls back to the cloud model (`LLM_MODEL`) only if that fails. If both
fail it still speaks a canned line — *"The agent has finished its task. Do have a
look when you can."* — rather than going silent.

Input over 6000 characters is truncated head+tail with a `[... middle truncated ...]`
marker. Leading and trailing double quotes are stripped from the summary, because
small local models like to wrap their answers in them.

State it owns:

| Path | Role |
|---|---|
| `.voice/speak.lock` | One utterance at a time; 120 s maximum wait |
| `.voice/speak-lock-holder` | Timestamp, pid and first 80 chars of the holder, so a lock timeout can name the culprit |
| `.voice/speak-epoch` | Barge-in epoch — captured at enqueue, re-checked under the lock |
| `.voice/speak-debug.log` | `_speak_raw` output, return codes, discard reasons |
| `.voice/agentspeak.log` | Every spoken summary |

> Silent no-op when voicemode is off and `--force` is not passed — exit 0, no
> message. This is the single most common "why is it not talking" cause. Note that
> the controller passes `--force` on nearly every reply, so this bites hook-driven
> speech far more often than it bites Ignis himself.
>
> The `9>&-` when calling `_speak_raw` is load-bearing: daemons auto-started
> downstream used to inherit the lock file descriptor and hold the speech lock
> forever.
>
> `--ttl` exists because the 120 s lock wait can otherwise stall a hook. Acks and
> murmurs, which are only worth hearing *now*, always pass one.
>
> Since the web sink (`_speak_raw`, above), there are two queues an utterance can go
> stale in, not one: the local `flock` wait covered by this flag, and — if `_speak_raw`
> routes to the browser — `ignis-web.py`'s own `asyncio.Queue`, which independently drops
> anything past its TTL before it ever reaches the speech worker. `agentspeak` forwards
> `--ttl` to `_speak_raw` so both queues honour the same deadline.

---

## How they fit together

```
speak ──┬─► ignisify ──► llm.sh (opencode :4096) ──┐
        └──────────────────────────────────────────┴─► _speak_raw ─┬─► POST 127.0.0.1:8787/speak (web sink, tried first)
                                                                    └─► orpheus/speak.py ──► paplay (fallback)

listen ──► hush.sh, duck.sh ──► transcribe ──► orpheus/transcribe.py (daemon)

voice  ──► listen ──► claude | opencode ──► agentspeak
ignis  ──► listen ──► ignis-ctl.py ─┬─► ignis_ops.py ──► ignis-job.sh / agent-registry.sh
                                    └─► agentspeak / ignis_memory.py

agentspeak ──► llm.sh (ollama :8000, then opencode :4096) ──► duck.sh ──► _speak_raw
voicemode  ──► ~/.config/voicemode/enabled  (read by agentspeak and every hook;
                also written automatically by ignis-web.py on connect/disconnect)

browser tab ──ws:8787──┬─► {"t":"text"}  ──► ignis_segment.py ─► .stt.sock ─► ignis-ctl.py handle
                       └─► {"t":"op"}    ──► ignis_ops.py, IN PROCESS (no model, no spawn)
```

The two arrows out of the browser tab are the whole point of the command layer. Speech
goes the long way round, through the segmenter, the STT daemon and two model calls,
because a sentence has to be *interpreted*. A click does not: the row already holds the
task id, so it sends `{"t":"op","op":"job.stop","args":{"job_id":42}}` and the server
executes it in its own process — `ignis_ops.py` is stdlib-only, so the venv python can
import the same file the controller does. Until 2026-08-07 a click composed the English
sentence "tell Locke to …" and shipped it down the *first* arrow, where a fuzzy resolver
scored the word "Locke" against project names to recover the integer the clicker already
had.

The browser front-end (`scripts/ignis-web.py`, `web/`) is not a repo-root command — it has
no CLI surface of its own beyond `--host`/`--port`/`--print-token` — so it is documented in
[scripts-reference.md](scripts-reference.md#ignis-webpy), not here.

| Port | Service |
|---|---|
| 8000 | Ollama — note, **not** the default 11434 |
| 4096 | OpenCode server |
| 8787 | `ignis-web.py`, the browser front-end — bound to `127.0.0.1` only |

| Socket | Purpose |
|---|---|
| `orpheus/.snac.sock` | SNAC audio decoder daemon |
| `orpheus/.stt.sock` | Speech-to-text daemon |
| `/run/user/<uid>/.ydotool_socket` | Keystroke injection |
