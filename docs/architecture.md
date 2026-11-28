# Architecture

How Ignis is put together and why. For every command, env var and file location see
[reference.md](reference.md); for the op contract, [command-protocol.md](command-protocol.md);
for the browser wire contract, [web-protocol.md](web-protocol.md); for the voice model,
[../orpheus/README.md](../orpheus/README.md).

---

## 1. What Ignis is

An offline-first voice assistant that drives coding agents: it dispatches work to Claude
Code or OpenCode, relays into sessions you started yourself, reports what everything is
doing, and answers in character (Ignis Scientia, FFXV) in a fine-tuned Orpheus voice.

The local boundary: text-to-speech (`ignis-orpheus` on Ollama plus a resident SNAC decoder),
speech-to-text (faster-whisper on CPU, so the GPU stays free), clarification, routing,
spoken composition and summaries (Qwen3-30B-A3B on Ollama), and memory embeddings
(`qwen3-embedding:0.6b`) all run on this machine. Two things do not: the coding agents' own
inference, and the nightly memory consolidation, which uses a cloud model through the
OpenCode server and falls back to local Qwen. Pull the network and Ignis still hears, talks,
remembers and routes; it just cannot dispatch a coding job.

There is one live model for thinking. When Qwen is down each caller degrades to a template,
not a second model: clarify fails open, routing falls to chat, status speaks plain facts,
chat and `agentspeak` speak canned lines. Small fallback models invented events; a template
is honest.

---

## 2. Components and data flow

```
  browser tab  http://127.0.0.1:8787   (web/index.html, app.js, worklet-*.js)
   getUserMedia 16 kHz (echoCancellation, noiseSuppression, AGC off) ──┐   ▲ PCM16 24 kHz
                                                          WebSocket   │   │ + JSON events
  ┌─ scripts/ignis-web.py (host, .venv python, FastAPI/uvicorn) ──────▼───┴───────────┐
  │ sessions · presence flag · ignis_segment VAD · speech queue · agent board poll    │
  │ ops executed in-process (ignis_ops is stdlib-only)                                │
  └──┬────────────────────────┬──────────────────────────┬──────────────────────────┘
     │ /dev/shm WAV           │ {"cmd":"speak"}          │ subprocess (thread pool)
     ▼                        ▼                          ▼
  orpheus/.stt.sock       orpheus/.snac.sock        python3 scripts/ignis-ctl.py handle
  transcribe.py serve     speak.py serve            gates → clarify → route → bind
  (container, CPU int8)   (container, GPU)          → ignis_ops.execute → phrase → speak
                              │ tokens from                  │
                              ▼                              ▼
                        Ollama :8000 (host)          jobs · registry · relay inbox ·
                        ignis-orpheus + Qwen         memory · reminders (.voice/agents/)

  Claude Stop/Notification hooks, OpenCode plugin, job runner, reminders
       └─► agentspeak ─► _speak_raw ─► POST :8787/speak  (or local paplay fallback)
```

Two asymmetries matter. The agent side feeds speech back without going through the
controller (a finishing Claude session's Stop hook calls `agentspeak` directly), so speech
gating and serialization live on the speech path, not in the controller. And clicks on the
page reach the op layer directly, with no model in the path.

| Process | Where | Port / socket | Started by |
|---|---|---|---|
| `ollama serve` (voice model, Qwen, embedder) | host | `localhost:8000` | `ignis-voicestack.service` at login (`scripts/ollama.sh start`), lazily by `_speak_raw` |
| SNAC decoder daemon `orpheus/speak.py serve` | container | `orpheus/.snac.sock` | lazily by `_speak_raw` or `ignis-web.py` |
| STT daemon `orpheus/transcribe.py serve` | container | `orpheus/.stt.sock` | lazily by `transcribe` / `ignis-web.py`, spawn serialized by `.voice/stt-spawn.lock` |
| `scripts/ignis-web.py` | host, `.venv` python | `127.0.0.1:8787` only | `ignis-web.service` |
| `opencode serve` | host | `127.0.0.1:4096` | `opencode-server.service` + `opencode-health.timer` |
| `tts-amd` container | podman (ubuntu:22.04, `/dev/kfd` + `/dev/dri`, repo bind-mounted) | — | `scripts/dbox.sh` |

The daemons live in the container because they need ROCm and the Python 3.12 venv; the
controller is stdlib-only host `python3` because it runs once per utterance and must start
instantly; `ignis-web.py` uses the venv interpreter for numpy and Silero VAD.

---

## 3. The browser front-end

### 3.1 Why a browser front-end

Both daemons already spoke a transport-agnostic JSON protocol (`orpheus/ipc.py`) and
neither touches an audio device, so the page is a second client for two sockets, not a
rewrite. It buys browser echo cancellation, push-to-talk instead of guessing at a wake word
in a room with a TV, a confirm button that cannot be misheard, and silence while no tab is
open. It replaced the always-on desktop listener (§11).

### 3.2 Echo cancellation: the browser's, behind the system's

The page captures the default mic with `getUserMedia({echoCancellation: true,
noiseSuppression: true, autoGainControl: false})`, and Ignis's voice is rendered by the same
browser, which is exactly the case browser AEC is built for. AGC stays off because a
fixed-gain mic pumps the AEC residual. Validated acoustically in the room (browser AEC
alone): talking over him hushes him, and his own voice does not open a segment.

Browser AEC only knows the browser's own output, so a game or video playing on the PC
reached Ignis as speech. Since 2026-11-27 the `ignis-aec` unit (`scripts/ignis-aec.py`)
puts PipeWire's `module-echo-cancel` (WebRTC AEC3) between every app and the real
speakers and mic and makes that pair the defaults, so the page's mic is already the room
minus everything the PC plays, Ignis included; the browser's canceller then works on the
remainder. Measured: 25 s of loud speech played by the PC went from a word-perfect
transcript to no recognisable words (20-40 dB down), while sound the PC does not play
passes. A TV running its own apps is not PC audio and stays audible: the voiceprint
gate (§3.5a) handles that. The unit owns the PipeWire-side state: it re-applies
itself when devices change or come back after a reboot, and reloads on a new real
speaker/mic chosen in the desktop (`systemctl --user disable --now ignis-aec` reverts to
browser AEC alone).

### 3.3 Presence gating

Every speech producer (hooks, plugin, jobs, reminders, controller) already honoured
`~/.config/voicemode/enabled`, so the server creates it when the first tab connects and
removes it after the last leaves: the whole machine is page-gated with no producer changed.
Removal waits `IGNIS_WEB_PRESENCE_LINGER` (20 s), because a reload looks like leaving and
going quiet early loses words; a reaper drops half-open sockets (`IGNIS_WEB_IDLE_DEAD`). So
`voicemode status` means "is a tab open", and a manual `voicemode on` lasts until the last tab
closes.

Model residency follows the page: the first connect warms Qwen in the background
(`IGNIS_WEB_WARM=0` disables) so the first command does not time out into chat; the last
disconnect releases the GPU at once (`ollama.sh unload`, then the SNAC daemon;
`IGNIS_WEB_RELEASE_GPU=0` keeps them), re-checking for a reconnect before each step.

### 3.4 Audio plumbing

- **VAD lives server-side.** `scripts/ignis_segment.py` is the hands-free listener's tuned
  state machine (hysteresis 0.60/0.35, 512 ms preroll so soft first syllables survive, ~1.4 s
  end silence, min-segment retry), shared, not reimplemented in JS. 32 kB/s on loopback is free.
- **Two AudioContexts, no hand-written resampler.** Capture runs a 16 kHz context (the
  browser resamples the device properly) and ships 512-sample Int16 frames; playback runs a
  24 kHz context fed SNAC PCM unconverted.
- **WebSocket, not WebRTC.** On loopback there is no jitter to buffer or bandwidth to save,
  and browser AEC is a `getUserMedia` constraint, not a peer-connection feature.
- **Scratch WAVs go to `/dev/shm/ignis-web/`**, which the container shares, so the
  highest-churn file in the pipeline never touches a disk.
- **PTT and open mic.** In PTT mode the segment is bounded by the button. In open-mic mode
  every segment passes the voiceprint gate (§3.5a) and then goes to the controller, whose
  noise gates (§4, §10.2) reject the rest of the media. There is no wake word on this path.

### 3.5 Barge-in and the speech queue

One server owns playback, so the cross-process speech lock becomes an `asyncio.Queue` with
per-utterance TTL. Speech onset while speaking cancels the utterance, drains the queue, bumps
`.voice/speak-epoch` for CLI producers, and sends `{"t":"flush"}` so the page drops its buffer
within one render quantum; sends are paced near real time (`IGNIS_WEB_LEAD`) so a flush loses
little. `duck.sh` lowers other PC audio meanwhile (`IGNIS_WEB_DUCK=0`). The controller
subprocess is never awaited on the event loop: it speaks by POSTing back to this server.

### 3.5a The voiceprint gate

Echo cancellation cannot remove a sound source the PC never sees, and on the evening it
shipped the offender was exactly that: the TV running its own apps. `scripts/ignis_voiceprint.py`
embeds each open-mic segment with ECAPA-TDNN (speechbrain, 192-d, CPU, ~50 ms, silence
trimmed) and scores its cosine to the centroid of the user's enrolled embeddings. Below
`IGNIS_VOICEPRINT_MIN` (0.30) the segment is never routed; it is still transcribed so the
page shows it struck through ("ignored — not your voice") and a wrong drop is visible.
A TV that never pauses merges the user's words and its own into one segment, so the score
is the best of the whole segment and its 1.5 s windows (hop 0.25 s); a segment that passes
only on windows is cropped to them before STT, so the TV's words stay out of the command.
A segment the gate vouches for (PTT, or a match) reaches the controller with
`IGNIS_VOICE=you`, and the clarifier's "overheard media" verdict is overruled for it: on the
first live evening "I have something playing in the background, can you hear that?" was
discarded as media.
Push-to-talk is the user by construction (holding the button proves it), so it is never
gated and each transcribed PTT turn enrols itself; `ignis_voiceprint.py record` enrols from
a minute of reading. `auto` mode only logs until 20 s / 5 pieces are enrolled.

Measured 2026-11-27 (Blue mic, after `ignis-aec`, user's 45 s enrolment): user 0.50–0.77
leave-one-out, TV segments ≤ 0.24, nine synthetic voices played through the room ≤ 0.29.
Short speech is the weak spot: at 1 s the user's own clips scored under 0.40 half the time,
at 2 s almost never. So speech under 2 s is dropped only below 0.10 and under 1 s never;
short TV fragments still meet the noise gates. Barge-in is the same trade with the costs
reversed (a false stop loses a sentence, a missed one talks over the user): open-mic
speech over Ignis stops him once 1 s, or else 2 s, of it scores ≥ 0.25, a whole accepted
segment stops him, and PTT stops him at once. Every scored segment goes to
`agents/voiceprint/scores.jsonl`; `calibrate` reads the spread from real use. If the model
cannot load, every voice passes (the gate fails open; going deaf is worse than hearing
the TV).

### 3.6 The board and the map

The page shows the facts a spoken status report reads: tasks (codename, agent, project,
age, dead-runner flag) and sessions, folded as the spoken report folds them (`needs_input`
never folded). Rows hang under their project, and a task's own session under the task
(`job.session_id` / `session.job`); the **Agent map** tab draws the same derived model as a
hand-built SVG graph, so the two views cannot disagree. The server polls
`scripts/ignis_agents.py` only while a tab is open (`IGNIS_WEB_AGENTS_POLL`, 4 s) and
broadcasts only on change. Every control (row actions, dispatch form, reminders, projects,
voicemode) is an op with exact arguments, built from the catalogue the server sends, so the
page holds no schema copy. A folded row offers nothing; a private row only its privacy.

### 3.7 Security

`127.0.0.1` is not a trust boundary in a browser: any page you visit can try to reach it,
and this server can dispatch agents with elevated permissions. So it binds `127.0.0.1` only,
rejects any `Host` or `Origin` that is not itself (anti-DNS-rebinding), and requires the
token in `~/.config/voicemode/web-token` (0600) on the WebSocket handshake and on
`POST /speak` — otherwise any local process could put words in Ignis's mouth. The same token
is what a later LAN/Tailscale phase would need.

### 3.8 Known gaps

A demoted tab (the newest tab owns mic and speakers) has no UI saying it is an observer, and
an announcement that fires with no tab open is dropped, not queued (logged; jobs also push to
the phone). See [web-protocol.md](web-protocol.md).

---

## 4. The controller pipeline

`scripts/ignis-ctl.py handle "<text>"` runs once per utterance:

```
gates → clarify → route → bind ═╪═ execute (ignis_ops) → phrase → speak
       may guess ───────────────╪──── guesses nothing
```

**Gates.** `scripts/ignis_noise.py` rejects repetition loops, hotword salad, and Whisper's
own hallucination signals (`compression_ratio`, `no_speech_prob`) before any model sees the
text, plus a raw confidence floor that exempts the short stereotyped `FAST_PATH` phrases.
STT scores arrive as `IGNIS_STT_CONF/_COMP/_NO_SPEECH` from the caller, or from
`.voice/stt-last.json`.

**Reflexes.** Greetings, thanks and "how are you" get a time-of-day template in under a
second, never a model (a composed continuation may follow; bare thanks is reflex-only). There
is no "let me think" filler or murmur: a slow reply stays silent until ready.

**Clarify.** Every non-trivial command is repaired against context (projects, agents,
tasks, memory): "clod session in tee tee es a m d" → "claude session in tts-amd". It never
invents specifics; a reference to knowledge Ignis lacks ("the feature bob suggested") must
become a question; a missing essential gets **one** question whose answer is merged into the
original command (`.voice/agents/clarify-pending.json`, 3 min). It may judge a transcript to
be overheard media (discarded silently), and fails open. Skipped for `FAST_PATH` phrases and
for confident transcripts (`avg_logprob ≥ -0.30`) with no vague reference or codename.

**Route** is the only stochastic decision. The model picks one op (or `chat`, or `confirm`)
and copies the user's words into spoken slots against a schema generated from the voice
catalogue (§5.2). It never sees an exact identity.

**Bind** quarantines all remaining guesswork: fuzzy job and session resolvers, project
resolution, codenames, focus, `parse_when`, job-versus-session preference, the
named-private refusal, the "which project?" question. It is pure and returns a bound
invocation, a question, or a refusal *code* (a code, so rewording a spoken line can never
change a decision). `ignis-ctl.py plan "<text>"` prints exactly what would run, e.g.
`{"op":"job.stop","args":{"job_id":42}}`, and is the main routing test surface.

**Phrase.** Where truth matters the reply is a template (`phrase_diff` takes every number
from git); where warmth matters Qwen composes from the op's facts, with a digit guard. Status
is delta-aware (`memory/last-status.json`) and streams sentence by sentence with a barge-in
check per sentence. The phrase table also decides spoken, shown, or silent.

**Focus and codenames.** Tasks get Final Fantasy codenames, reusable after 48 h idle
("Cloud" is excluded: it collides with "claude"). The task last acted on becomes the focus
(`.voice/agents/focus.json`, 45 min), so "tell him to add tests" resolves.

---

## 5. The command layer

### 5.1 Ops

`scripts/ignis_ops.py` is the single entry point for every state change. Each op declares
exact-typed arguments, which callers may invoke it (`cli`, `ui`, `voice`), whether it
mutates, its confirmation class, and a `speech` line. An op takes exact identities only
(an unknown id is an error, never a fallback), returns a structured envelope
(`{"ok", "op", "data" | "error": {"code"}}`), and contains no prose, no speech and no model
call — speaking is the caller's decision. Guards (privacy, permission class, "never default
the dispatch project") live here once, for voice and click alike.

| Group | Ops |
|---|---|
| Read | `status.facts`, `agents.snapshot`, `projects.list`, `job.diff`, `job.read`, `session.read` |
| Jobs | `job.dispatch`, `job.send`, `job.stop`, `job.focus`, `job.undo` |
| Sessions | `session.send`, `session.private`, `session.dismiss` |
| System | `voicemode.set`, `speech.cancel`, `reminder.create`, `reminder.list`, `reminder.cancel` |
| Confirm | `confirm.redeem` |

`chat` is deliberately not an op: it is conversation, as are the status prose, the clarifier
and the summarizer. The model chooses the verb and arguments and never performs the verb.

### 5.2 Generated schemas

The registry renders to JSON Schema, and everything else is generated from it: the router's
prompt and schema (`ignis_ops.voice_schema`, from `catalog("voice")`), the page's controls
(`{"t":"ops"}`), `ignis-ctl.py ops` and its `--help`. A new `voice=True` op is speakable and
documented in one edit. The router schema's properties are spoken slots, never op
arguments, and the registry refuses at import to let a slot share a name with an
exact-typed argument — so there is no `job_id` field for a model to invent a number into.
`confirm.redeem`, `session.private`, `session.dismiss`, `job.focus` and `agents.snapshot` are
`voice=False`, so the router is never told they exist.

### 5.3 Transports

Voice: `handle()` → route → bind → `execute()` → phrase. Browser: WS
`{"t":"op","op":…,"args":{…},"confirm":…}` → `{"t":"op-result",…}`, executed inside
`ignis-web.py`. CLI, tests, hooks: `ignis-ctl.py op <name> --json '{…}' [--confirm <id>]`
(exit 0 ok, 2 refused, 1 usage), `ops`, `plan`.

### 5.4 Confirmations

An op with `confirm="token"` (elevated `job.dispatch` / `job.send`, `job.undo`, the board's
`session.dismiss` and un-private) does not execute on first call: it **arms** a record in
`.voice/agents/confirm/` and returns `needs_confirm` with an id derived from
`(op, args, captured, expires)`. Redeeming is re-running the same op with that token; the
page button and `op <name> --confirm <id>` both do exactly that. `confirm.redeem` looks a
record up by id and delegates to the same path. Load-bearing details:

- **Voice arms, never redeems.** "confirm" reaches `do_confirm()`, which refuses aloud at any
  confidence and leaves the record armed. STT cannot produce a content hash, so a television
  cannot clear anything; a confidence threshold would only have narrowed that hole.
- **`captured` is in the token**: an undo deletes exactly the untracked paths it saw when it
  asked. Undo refuses committed work and changesets over 50 files.
- **A mismatched token is refused without being consumed**, so a stale click cannot disarm a
  live confirmation. Elevation and undo expire after 120 s, row confirmations after 20 s.

---

## 6. Privacy

`ignis private on` inside a session (or `IGNIS_PRIVATE=1` at launch) marks it in
`.voice/agents/private/`. The Claude hooks and the OpenCode plugin then record lifecycle only
(dir, status, updated): nothing it says is stored or spoken, a queued relay is dropped, read
and send refuse by name, and status reports skip it. It stays on the board, tagged and inert.
Marking is retroactive (scrubs stored text, withdraws a queued relay).

- **Enforced in the writer**: `agent-registry.sh upsert` keeps an allowlist for a marked
  session, so a racing hook cannot write text back and a future field is private by default.
- **Fails closed**: a session that cannot be named is treated as private, because every
  caller is about to act on it. The mark lives outside the record, so pruning cannot clear it.
- **A named private session is refused before any fuzzy match** — otherwise filtering it out
  would let "tell the session in X to …" fall through to a different session.
- **Prompts never see it** (clarifier context and model-facing project list are filtered;
  `resolve_project` still sees the project, so dispatching there works).

---

## 7. Agents: registry, hooks, jobs, relay

**Registry** (`.voice/agents/registry/`): one record per Claude Code / OpenCode session
(running / idle / needs_input / ended, directory, last message, last reply), which is what
makes status cover sessions you started by hand. `agent-registry.sh` is the sole writer: a
`flock` on a sidecar in `locks/` (a lock on the record itself would bind to an inode every
write replaces), a per-process `.$$.tmp` + rename, and it writes anyway on lock timeout
because it runs in the Stop hook. `prune` retires to `retired/` and quarantines unparseable
records to `registry-bad/`; `opencode-health.sh` runs `maintain`. Readers use
`scripts/ignis_agents.py`.

**Claude Code hooks** (`~/.claude/settings.json`): `SessionStart`/`SessionEnd` maintain
lifecycle; `Notification` marks needs_input and speaks; `Stop` records the last assistant
message, speaks it via `agentspeak`, and delivers any queued relay. **Stop is synchronous**
(the relay is the JSON it prints; async output is discarded). Hook children use `setsid -f`
(Claude kills the hook's process group). Running sessions keep their old hooks until restarted.

**OpenCode plugin** (`opencode-plugin/voice.js`, symlinked into
`~/.config/opencode/plugin/`): speaks completed assistant messages and feeds the registry.
It skips `OPENCODE_TTS_DISABLE=1`, subagent sessions and `voicemode-internal` titles, dedupes
by message id, and catches everything: a voice error must never disturb a coding session.

**Jobs** (`.voice/agents/jobs/job-N.json` + `.log`): `job.dispatch` starts
`scripts/ignis-job.sh` detached; it owns the agent process group, updates the record, appends
"task N finished/FAILED" to `context.jsonl`, sets focus, announces, and pushes to the phone
(`scripts/notify-phone.sh`: KDE Connect, then ntfy). Claude jobs run with
`--permission-mode acceptEdits` (edits autonomous, commands denied); `elevated` means
`bypassPermissions` and needs a click (§5.4). A dispatch with no project asks
(`IGNIS_DISPATCH_DEFAULT` restores a default). "tell task N …" resumes the job's session.

**Active-session relay** (any Claude session, not only his jobs): `session.send` queues
`.voice/agents/inbox/claude-<sid>.json`; the Stop hook deletes it *before* emitting (no
re-delivery loop) and returns `{"decision":"block","reason":<relay>}`, which the session acts
on before finishing its turn. An idle session holds it until it next runs; Ignis says so.

**The brain** (`scripts/ignis-brain.py`; contract in command-protocol §8). Qwen is fast
and local but cannot plan; the user wanted Ignis to *drive* the agents — check on them,
start them, message them, follow work through — and chose a Claude behind Qwen for that.
The router hands anything needing judgement to `brain.ask` and acknowledges at once; the
brain runs `claude -p` on its own resumable session with **no built-in tools and no
hooks**, and its only MCP server, `scripts/ignis-mcp.py`, serves Ignis's ops with caller
`brain`. So every effect goes through `ignis_ops.execute()`, where privacy, confirm tokens
and **learned authority** are enforced in code: a mutating brain op runs only if that kind
(op + project) has been granted, otherwise an approval card is armed with the brain's
reason. Three approvals in a row grant a kind (announced); one Decline revokes it; the
page's Authority panel revokes by hand. Elevation and undo stay token-gated, never
learnable, and the brain can arm but never redeem. A task the brain starts or follows up
is `brain_watch`ed: it runs quiet and wakes the brain when it ends, which reviews the diff
and either follows up (three rounds at most) or reports. The user talks only to the page;
Ignis runs every agent himself, so no terminal-session injection is needed. One worker,
one request at a time, a fresh session every 30 turns or 12 h (memory re-injected); the
reply is spoken and shown, and recorded in working memory so Qwen's chat knows what the
brain did.

**Projects** come from `~/.config/voicemode/projects`, wherever agents have worked, and
git repos directly under `IGNIS_PROJECT_ROOTS` (home, `~/dev`, `~/src`, …), so a task can
start anywhere without configuration.

**Reminders** are transient `systemd-run --user --unit <name>` timers (argv passed straight
through), mirrored in `.voice/agents/reminders.jsonl`; `scripts/ignis-remind.sh` fires them
with `agentspeak --force` (outranks voicemode) plus a phone push.

---

## 8. Memory and the nightly dream

`scripts/ignis_memory.py`, state under `.voice/agents/memory/`. Memory fades; it is never
destroyed.

| Tier | Where | Holds |
|---|---|---|
| Working | `context.jsonl` since the last dream | The day: utterances, replies, task events |
| Long-term | `long-term.json` | Durable facts, capped at 3500 chars so it fits every prompt; entries condensed after 14 days, evicted into the archive when stale (45 days, low importance) or over budget |
| Archival | `archive/` | Per-day dream reports, `facts.jsonl` ledger, rotated raw context |

Working and long-term memory are injected into the clarifier and chat prompts, so no
retrieval step is needed for recent context. **The dream** (03:30, `ignis-dream.timer`, or
`ignis --dream`) has the cloud model (`IGNIS_DREAM_MODEL`, via `llm.sh llm_run` on the
tool-less `oneshot` agent) summarize the day into long-term and archival memory, and tune up
to four existing entries per night (update, drop or reweight, with a stated reason; the
retired text goes to the ledger and every revision is listed in the report). On cloud failure
it retries, then consolidates on local Qwen at temperature 0.2 and records the provenance;
only a double failure leaves the night unconsolidated. Cloud calls run in their own process
group and are `killpg`'d on timeout, so an orphaned client cannot hold the provider slot.

**Recall** ("do you remember …" routes to chat; `ignis --recall "<q>"`): `qwen3-embedding:0.6b`,
an `Instruct: … Query:` prefix on the question, cosine ≥ 0.52. Chosen 2026-11-26 on the live
archive: 14/14 paraphrased questions answered and 0/10 unanswerable near-misses leaked, where
`nomic-embed-text` at its 0.5 cutoff leaked all 10 into the chat prompt
(`IGNIS_EMBED_MODEL=nomic-embed-text` still works, with its own prefixes and cutoff). Vectors cached in `facts-emb.jsonl` under `EMB_VER`;
keyword scoring when Ollama is down.

---

## 9. The speech path

```
text ─┬─ speak --ignis ─► ignisify (Qwen persona rewrite) ─┐
      ├─ agentspeak ─► voicemode gate ─► Qwen summary ─────┤ (1-3 sentences, or generic line)
      └─ everything else ──────────────────────────────────┤
                         speech lock + epoch check (agentspeak)
                                                           ▼
                                                      _speak_raw
                         web sink: token + /healthz ─► POST :8787/speak
                           exit 0 queued │ 2 no tab: drop │ 1 down: fall through
                                                           ▼
           ensure Ollama :8000 + SNAC daemon → dbox.sh run orpheus/speak.py → paplay
```

**The web sink returns three ways, deliberately.** `0` queued. `2` server up, no tab: drop
on purpose (logged to `.voice/speak-debug.log`) — speaking to an empty room is what
page-gating removes. `1` server unreachable: fall back to local speakers. `POST /speak`
answers `200 {"queued":false}` with no tab, which `curl -sf` calls success, so collapsing 2
into 0 would silence every producer by accident the moment the service is installed.
`IGNIS_WEB_SINK=0` forces the local path. `--ttl` travels from `agentspeak` through
`_speak_raw` to the server, so both queues honour one deadline.

**Synthesis.** `orpheus/pronounce.py` normalises text first (tts-amd → "TTS AMD", Qwen →
"Kwen", paths, markdown) and splits it into sentence-sized generations; every entry was
chosen by A/B on the live voice. The respellings are data (`orpheus/lexicon.toml`, per voice
and optionally per context), re-read on change. The model streams `<custom_token_N>`; seven make
one SNAC frame. A generation guard caps length against the input and catches repeated frames
(the model's failure mode is runaway babble). The chunked decoder emits first audio after
three frames and crossfades later chunks with warm context — the biggest lever on perceived
latency. In the local path text crosses into the container base64-encoded (nested `sh -c`
layers mangled quotes and made `$(…)` live), and a stall detector kills playback into a sink
that stops draining instead of wedging every queued utterance.

**Local-path coordination** (the web path replaces all three with its queue, §3.5):

- **Speech lock** `.voice/speak.lock` (flock, 120 s): one utterance at a time; the holder
  is named in `speak-lock-holder`, and `agentspeak` closes the fd before `_speak_raw` so
  auto-started daemons cannot inherit it.
- **Barge-in epoch** `.voice/speak-epoch`: `scripts/hush.sh` (every `listen` start, and "be
  quiet") bumps it and kills `paplay` and its `speak.py --text` driver, never the SNAC daemon.
  Speakers capture the epoch at enqueue and discard themselves if it moved (text still logged).
- **Ducking** `scripts/duck.sh`: lowers other sink-inputs to 30% while Ignis speaks or the
  mic records. Refcounted and flock'd; state older than 5 min is a leak and self-heals
  (stream-restore would otherwise persist the low volume forever). It never ducks `paplay`
  or any browser (`DUCK_EXCLUDE_RE`): on the web path the tab *is* his voice, and ducking it
  made him quiet mid-sentence and loud at the end.

---

## 10. Speech-to-text

### 10.1 The daemon

`orpheus/transcribe.py serve` on `orpheus/.stt.sock`: faster-whisper (`STT_MODEL`, default
`small`, CPU int8). `STT_ENGINE=parakeet` is faster but emits no confidence signals, so every
confidence gate would fail open — hence Whisper stays default. The daemon binds *before*
loading the model, so a losing spawn race exits without touching a live socket; the
`transcribe` wrapper also serializes spawns on `.voice/stt-spawn.lock`. Web segments arrive
already VAD-cut, so the daemon's VAD is off for them.

### 10.2 Vocabulary and noise

Hotwords are rebuilt **per request** from static agent terms, live task codenames, registry
directories and `~/.config/voicemode/projects` (capped at 40, half the prompt window), so a
task dispatched seconds ago is already biased for. `fix_vocab` then repairs 1-3-word windows
whose squashed form closely matches a hotword (both edge words of a window must earn their
place); `IGNIS_STT_FIX=0` disables it.

**Noise gates.** The daemon returns `avg_logprob`, `compression_ratio` and `no_speech_prob` and writes the
latest result to `.voice/stt-last.json`. The controller uses them three ways: the shared
noise heuristic (`IGNIS_NOISE_CONF/_COMP/_NO_SPEECH`) decides speech versus television; a
confident, unambiguous transcript skips the clarifier; and the clarifier itself may judge
media. The heuristic lives only in `scripts/ignis_noise.py` and is imported everywhere —
copies drift, and drift means ignoring the user or obeying the TV.

### 10.3 The flywheel

Every transcription is appended to `.voice/stt-history.jsonl`; `scripts/stt-mine.py` mines it
for mishears and candidate hotwords, `scripts/stt-eval.py` compares models (with real
recordings from `scripts/record-eval-set.sh`). `scripts/ignis-listen-eval.py` checks ear plus
brain: piper renders each scenario turn, it is transcribed as the daemon would, and the real
`handle()` reports the op it would bind. Every live misroute becomes a scenario in
`scripts/ignis_eval_scenarios.py`.

### 10.4 Desktop capture

`listen` and the Meta+Alt+I hotkey record with `pw-record` targeted by **numeric** node id
(by-name records silence). A peak check refuses a silent recording: the Blue USB mic wedges
after a warm boot (fix: BIOS ErP + Fast Boot without USB enumeration; stopgap: replug at the
mic end). The page's watchdog detects the same wedge.

---

## 11. The hands-free listener (retired)

`scripts/ignis-handsfree.py` (`ignis --handsfree`, unit `ignis-handsfree`) was the
always-on predecessor of the browser: Silero VAD → Whisper → fuzzy "Ignis" wake match, a
canned "Sir?" (`.voice/handsfree/`), a 90 s follow-up window (`IGNIS_CONV_IDLE_S`), PipeWire
`module-echo-cancel` loaded at runtime for barge-in, and a deafness watchdog. It is disabled;
`install.sh` no longer installs it (re-running the installer would un-retire it). Its VAD
lives on in `scripts/ignis_segment.py`. Rollback: `scripts/install-handsfree.sh`.

---

## 12. The TTS model

`ignis-orpheus` is a LoRA fine-tune of Orpheus 3B (v11, game-file clips), Q4_K_M GGUF,
served by Ollama from `orpheus/Modelfile.ignis`; GGUFs are gitignored, older voices archived
per `orpheus/ARCHIVED.md`. Training and the A/B rule for replacing a voice:
[../orpheus/README.md](../orpheus/README.md).

---

## 13. State and rules

All mutable state is under `.voice/` (gitignored; per-path detail in
[reference.md](reference.md)); only `.voice/agents/memory/` is irreplaceable. The rules these
choices imply are in [AGENTS.md § Rules that bite](../AGENTS.md#rules-that-bite).
