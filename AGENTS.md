# TTS-AMD: Ignis Voice via Orpheus TTS + Voice ↔ Coding-Agent Pipeline

## Pipeline Overview

```
User text
   |
   v
speak [--ignis] "some text"
   |
   +-- with --ignis --> ignisify (LLM rewrites in Ignis's voice) --> _speak_raw
   |
   +-- no flag -------> _speak_raw
                           |
                           +--> WEB SINK (tried first): token file + :8787/healthz up?
                           |      --> POST 127.0.0.1:8787/speak, exit 0 (browser tab
                           |          does synthesis + playback; PC speakers silent)
                           |
                           +-- (else, unchanged local path) -->
                           +--> Ensures Ollama is running (scripts/ollama.sh)
                           +--> Ensures SNAC daemon is running (orpheus/.snac.sock)
                           +--> Calls orpheus/speak.py (via .venv Python)
                                    |
                                    +--> Ollama (port 8000) generates audio tokens
                                           using ignis-orpheus GGUF model (AMD GPU)
                                    +--> SNAC decoder decodes tokens to 24kHz PCM
                                    +--> paplay streams audio to speakers
```

The web sink is new (2026-08-07, `docs/web-migration.md`): every path above that ends in
`_speak_raw` — `speak`, `agentspeak`, hooks, reminders, jobs — now goes to a connected
browser tab first if `scripts/ignis-web.py` is up, and only falls back to the local
`paplay` path when it isn't. See "Browser front-end" below.

## Voice ↔ Coding-Agent Pipeline

Everything runs locally except the coding-agent LLM inference (cloud).

```
Your voice ──(hotkey Meta+Alt+V, or `listen`)──> pw-record 16kHz WAV
    │
    v
orpheus/transcribe.py daemon (faster-whisper "small", CPU int8, .stt.sock)
    │
    v transcript
    ├── typed into focused window (ydotool) ── hotkey mode
    ├── printed to stdout ─────────────────── `listen`
    └── sent to agent ─────────────────────── `voice` REPL
                             │
                             v
        claude -p / opencode run  (cloud inference)
                             │
                             v reply
        agentspeak: one LLM call condenses reply to 1-3 spoken
        sentences in Ignis voice, then _speak_raw speaks it
        (summarizer runs LOCALLY on Ollama — Qwen3-30B-A3B beside
         Orpheus on the GPU; cloud GLM only as fallback)
```

Spoken-reply integrations (all gated by `voicemode on|off`, and — since the web
migration — implicitly by whether a browser tab is connected; see "Browser front-end"
below):

| Integration | Mechanism |
|---|---|
| Claude Code | Global `Stop` + `Notification` hooks in `~/.claude/settings.json` → `scripts/claude-stop-hook.sh` / `claude-notification-hook.sh` → `agentspeak` |
| OpenCode | Plugin `opencode-plugin/voice.js` (symlinked to `~/.config/opencode/plugin/`) fires on completed assistant messages → `agentspeak` |
| Any terminal | Global hotkey Meta+Alt+V toggles `listen --toggle --type --notify`: records, transcribes, types the text into the focused window |
| Standalone | `voice` — full voice REPL against claude or opencode with session continuity |
| Hands-free (retired) | `ignis-handsfree` systemd user service: always-on wake word ("Ignis[, command]") + VAD auto-stop + follow-up conversation window — no hotkey at all. Disabled and stopped 2026-08-07, superseded by the browser front-end (see below); code and install script still present |
| Browser tab | `scripts/ignis-web.py` + `web/`: push-to-talk or open-mic in a page at `http://127.0.0.1:8787/`, mic and speakers owned by the browser, nothing live while no tab is open (see "Browser front-end" below) |

The browser is now the primary path; `ignis-handsfree.service` (the always-on wake-word
listener) has been retired — disabled and stopped 2026-08-07 — but the other routes above
were not removed and still function: the hotkeys, `listen`/`speak`/`ignis --toggle`, and
the REPLs. See "Browser front-end" for the retirement detail.

### Voice commands

```bash
voice                      # voice REPL with Claude Code (say "quit" to exit)
voice --agent opencode     # ... with OpenCode
voice --type               # typed input, spoken replies (mic-less)
ignis                      # Ignis master-controller REPL (see below)
ignis --once "<command>"   # one controller command (great for testing)
ignis --handsfree          # hands-free daemon in the foreground (debug)
scripts/install-handsfree.sh  # install/enable the ignis-handsfree service
listen                     # record until Enter, print transcript
listen --toggle --type     # hotkey mode: toggle recording, type transcript
transcribe file.wav        # STT any audio file
agentspeak "long reply"    # summarize in Ignis voice + speak
voicemode on|off|status    # global mute for all agent-speech integrations
ignis private [on|off]     # run INSIDE a session: keep Ignis's hands off it
scripts/install-voice.sh   # (re)install hooks, plugin, hotkeys, ydotoold
scripts/validate-voice.sh  # automated end-to-end validation of voice flows
scripts/validate-ignis.sh  # automated validation of the Ignis controller
```

### Ignis master controller

`ignis` (hotkey **Meta+Alt+I**, or the `ignis` REPL) is a voice-driven
controller for every coding agent on the machine. Commands are freely
phrased; the smart local LLM (Qwen3-30B-A3B; llama3.2:3b then cloud as
fallbacks) picks one **op** from the command layer and copies the user's
own words into its spoken fields — it is never asked for a task number, and
the schema it answers is generated from the op registry so it cannot produce
one (`docs/command-protocol.md` §4.4). `bind()` turns "the clock task" into
task 42; the op executes; `phrase()` says what happened:

| You say | It does |
|---|---|
| "status report" / "what's everyone doing" | Spoken summary of running tasks, sessions awaiting input, recent replies |
| "how is the X work going" / "anything running in X" | The same report, **narrowed to one project**. A name it does not know is refused rather than widened back to the whole board |
| "have claude fix the tests in tts amd" | Dispatches a background `claude -p` job in that project |
| "start an opencode task in X to ..." | Same via `opencode run` |
| "tell task two to also update the docs" | Follow-up on that job's session |
| "tell the claude session in X to ..." | Relays into an ACTIVE session (any claude session, not just his jobs) via the Stop-hook inbox |
| "what did the claude task/session say" | Reads the last reply aloud (summarized) — works for active sessions too |
| "stop task three" | Kills the job's process group |
| "what did task three change" | Reads the job dir's git state aloud: files edited, brand-new files, commits since start — truthful template, no LLM numbers |
| "undo task three" | Two-step: reports what would be discarded, then the **Confirm button on the page** restores tracked files and deletes only the untracked paths recorded at arm time; refuses committed work and >50 files. Voice cannot confirm — see below |
| "remind me in 20 minutes to X" / "set a timer for 5 minutes" | Transient systemd-run timer → speaks (`--force`, outranks voicemode) + phone push; word-numbers and clock times parse (`parse_when`) |
| "what reminders do I have" / "cancel the X reminder" | Lists/cancels pending reminder units (records in `.voice/agents/reminders.jsonl`) |
| "list projects" | Known projects (`~/.config/voicemode/projects` + learned from sessions) |
| "voicemode off" / "be quiet" | Mute integrations / stop current speech |
| "focus on task three" | Makes a task the one vague references ("it", "him") resolve to. Clicking a row does the same — focus is "the task the user last acted on", not a property of the transport |
| "confirm" / "go ahead" | **Refused, at any confidence.** The only route that redeems an armed action is re-running its op with a token no utterance can produce; see below |
| anything else | Ignis answers in character |

Two more ops exist and are deliberately **not spoken** — `session.private` (keep
Ignis's hands off a session) and `session.dismiss` (take a row off the board).
They are `voice=False` in the registry, so the router's generated schema has no
word for them; they are reached from the board's rows, or from
`ignis-ctl.py op session.private …`. This table is a rendering of the `speech=`
strings in `scripts/ignis_ops.py`, which is also what the router prompt is
generated from, so a new op becomes speakable and documentable in one edit.

A dispatch that names NO project asks "Which project is that for?"
instead of silently defaulting to tts-amd (2026-07-20: three other-repo
tasks failed here and one agent invented a whole feature in the repo
root). `IGNIS_DISPATCH_DEFAULT=<project>` restores the old default.

**Every half-said command is one question, and the question remembers**
(2026-08-15). A missing instruction, a missing project, a missing relay
target, a reminder with no time — each is answered with a single question that
carries what Ignis already knew into the clarify-pending merge, so the answer
COMPLETES the command instead of starting a new one. It was not so until that
morning: a dispatch missing its instruction refused outright and remembered
nothing, so naming the project, then being asked for the instruction, then
answering, produced the same sentence three times over. `plan` prints what a
question would remember, which is how a forgetful one is caught now.
**Confirming a pending elevation or undo is button-only** (2026-08-07).
Voice cannot do it at any confidence: `do_confirm()` refuses spoken
confirmation and leaves the armed record intact, and a click redeems by
re-running the armed op WITH its token — `{"t":"op", …, "confirm": …}` from
the page, `op <name> --confirm <id>` from a shell — keyed on a content-derived
hash STT cannot produce. This replaced the old
`IGNIS_CONFIRM_CONF` (-0.6) confidence bar, which was only ever a
narrower filter on a category of key — a misheard word — that should
never have opened that door. Note the button was worthless until this
landed: it called the same `handle("confirm")` path as speech, so the
one control a TV cannot operate was not actually a separate route.
The media/hallucination noise heuristic lives ONCE in
`scripts/ignis_noise.py` (repetition, hotword salad, conf floor, and
Whisper's own compression_ratio/no_speech_prob signals — knobs
`IGNIS_NOISE_CONF/-COMP/-NO_SPEECH`); import it, never copy it.

Infrastructure:

- **Browser front-end** (2026-08-07, `scripts/ignis-web.py` + `web/`, systemd user
  service `ignis-web` via `scripts/install-web-service.sh` — installed by `install.sh`'s
  service stage since it took over the primary listen path; it was opt-in while the
  desktop listener still ran): a front-end swap, not a rewrite — both daemon sockets already spoke a
  transport-agnostic protocol, so this is a second client for them that talks WebSocket
  instead of PulseAudio. The page owns the mic (`getUserMedia`, browser echo cancellation)
  and the speakers (`AudioContext`); the server reuses the hands-free listener's exact VAD
  state machine, extracted into `scripts/ignis_segment.py`, and reuses the
  `~/.config/voicemode/enabled` presence flag so every existing speech producer becomes
  page-gated with zero code changes to any of them. **Status: acoustically validated by
  the user on 2026-08-07.** The browser captures the raw Blue mic (`alsa_input.usb-...
  Blue_Microphones...analog-stereo`), not `ignis_aec_source` — its own `getUserMedia` AEC
  is the only canceller in the path, one canceller, no double-processing, exactly the
  §5.1 design intent (`docs/web-migration.md`). `ignis-handsfree.service` has since been
  disabled and stopped; PipeWire's `module-echo-cancel` is now orphaned (its only loader
  was `ignis-handsfree.py:556`) and will not reload after the next reboot, which is
  expected — it is not in the browser's audio path. Live end-to-end measured 9.5% mean
  WER over 7 clips through the installed service. `_speak_raw` tries the browser first (POST
  `127.0.0.1:8787/speak`, token in `~/.config/voicemode/web-token`) and falls back to the
  local `paplay` path unchanged; `IGNIS_WEB_SINK=0` forces the local path. Three
  The page also carries an **agent overview** (2026-08-07): the same job and
  registry facts the controller reads aloud for a status report, as a live panel —
  dispatched tasks with codename, agent, project, age and a dead-runner flag, plus
  every tracked claude/opencode session folded the way the spoken report folds them
  (`needs_input` never folded). Readers live once in `scripts/ignis_agents.py`
  (`ignis-ctl.py` delegates to it); the server polls only while a tab is open
  (`IGNIS_WEB_AGENTS_POLL`, 4 s) and broadcasts only on change, so an idle machine
  costs no traffic. **The board is a control surface** (2026-08-07): a row carries
  focus/stop/read/diff/undo/send on a job and private/read/send/dismiss on a session,
  and the page also has a dispatch form, a reminders panel, a projects list and a
  voicemode toggle. Every one of them is a command-layer op with exact arguments —
  no sentence is composed for the server to re-parse — and the destructive direction
  is confirmed, bound to the op AND its arguments. A folded row offers nothing (it can
  name none of the sessions it stands for) and a private row offers only its own
  privacy. **The board is a hierarchy, and there is a map** (2026-08-14): rows hang
  under the project they work in, and a dispatched task's own session hangs under the
  task — the snapshot now carries that edge (`job.session_id` / `session.job`), where
  before one agent appeared twice, as a task row near the top and an unrelated-looking
  session row further down. The left column gained an **Agent map** tab beside the
  transcript: the same facts as a graph — Ignis, his projects, the tasks he dispatched,
  and the session each one runs as — drawn by hand into SVG (no build step, no
  dependencies), where a node click carries the same exact identity a row click does.
  Both views render one derived model, so they cannot disagree.
  Contract: `docs/web-protocol.md` §3.1-3.6. Three
  documented gaps: a demoted (observer) tab in a multi-tab session has no UI state for it;
  a reminder/announcement with no tab open is dropped, not queued; VRAM is not freed on
  last-tab-close. Full contract: `docs/web-protocol.md`. Rationale and design decisions:
  `docs/web-migration.md`.
- **Hands-free mode — retired 2026-08-07** (`scripts/ignis-handsfree.py`, systemd user
  service `ignis-handsfree`, now `disable`d and stopped, superseded by the browser
  front-end above; code, install script and description below kept for reference and
  in case of rollback): always-on mic → silero VAD segments → quick local
  Whisper pass (STT daemon hotwords bias "Ignis") → fuzzy wake check.
  "Ignis, status report" runs immediately; bare "Ignis?" gets a spoken
  "Sir?" and an ack window; commands auto-stop on ~1.4s of silence
  (`IGNIS_CMD_SIL_MS`); after each interaction the conversation stays
  hot-mic for 90s (`IGNIS_CONV_IDLE_S` — no wake word needed for follow-ups);
  "dismissed" (or idle expiry) returns to wake watch. **Voice barge-in** (2026-07-17):
  the listener loads PipeWire's echo-cancel module at start (runtime
  `pactl load-module` — NEVER restart pipewire for this: a restart that
  misses wireplumber leaves the whole audio graph unscheduled/silent),
  captures from `ignis_aec_source`, and exports
  `PULSE_SINK=ignis_aec_sink` so all of Ignis's own speech plays into
  the cancellation reference. Talking over him hushes him instantly
  (replies run threaded so the mic stays open through them), and a wake
  word spoken over a job announcement works. If the module fails to
  load (or `IGNIS_AEC=0`), it falls back to the old
  discard-while-speaking rule. A **deafness watchdog** catches the mic
  delivering no frames at all (the Blue-mic wedge is invisible to
  zero-sample checks — reads just block) and parecord instant-death
  spins: both log, back off, and push a phone notification.
  Canned acks in `.voice/handsfree/` (regenerate with
  `speak.py --text ... --output`). Loopback-testable: null sink +
  `HANDSFREE_DEVICE=<sink>.monitor` + `IGNIS_AGENTS_DIR` sandbox — but
  keep the sink fed (play silence), an idle monitor suspends and clips
  segment starts.
- **Clarification layer** (smart local model first, cloud
  `IGNIS_CLARIFY_MODEL` fallback): every non-trivial command is first
  repaired against context (known projects/agents, current tasks,
  long-term memory, and today's working memory) — STT damage like "clod"
  → claude, "tee tee es a m d" → tts-amd. If something essential is
  garbled or missing, Ignis asks ONE clarifying question and treats the
  next utterance as the answer (state in
  `.voice/agents/clarify-pending.json`, 3 min expiry). It never invents
  specifics (file/feature names), and references to knowledge it lacks
  ("the feature bob suggested at lunch") MUST trigger the question rather
  than pass through to an agent. Fails open: if both models are
  slow/unreachable, the raw text passes through. Short stereotyped
  commands ("confirm", "status report", "be quiet") and greetings skip
  it entirely — as does any transcript the STT daemon scored confidently
  (`.voice/stt-last.json`, avg_logprob ≥ -0.30) that contains no vague
  references ("tell him", "that task") for the clarifier to resolve.
- **No pre-emptive ack** (removed 2026-07-17, user feedback): the spoken
  "let me consider that" filler predates the local-first brain — the real
  reply now lands in 2-5s, faster than an ack finishes speaking, and the
  filler produced weird sequences (an ack, then "Sorry — could you repeat
  that?"). The ack machinery (`ack_base` template + smart-model rephrase
  behind validation gates, `ignis-ctl.py ack "<text>"`) remains for
  dispatch confirmations composed in the reply itself. llama3.2:3b
  remains banned here — it inverted meanings.
- **Greeting reflex** (spoken rhythm): greetings, thanks
  and "how are you" match `GREETING` and get a template reflex spoken in
  under a second — time-of-day aware, never an LLM; the composed GLM
  continuation queues behind it on the speech lock and is told not to
  re-greet. Bare "thank you" is reflex-only (0.03s, no cloud). The
  mid-wait murmur ("Bear with me a moment" spoken into a slow reply's
  silence, `IGNIS_MURMUR_DELAYS`) was removed 2026-11-26 at the user's
  request: a slow reply is now silent until it is ready.
- **Barge-in**: starting to talk interrupts him. Every `listen` recording
  start runs `scripts/hush.sh`, which kills the active utterance (paplay +
  its `speak.py --text` driver — never the SNAC daemon) and bumps
  `.voice/speak-epoch`. Everything queued on the speech lock or still
  composing (agentspeak enqueue, ignis-ctl replies, acks)
  captured the old epoch and discards itself instead of speaking — a
  reply to a conversation the user moved past never plays over their new
  recording (text is still logged/answerable). "Be quiet" uses the same
  full hush.
- **Supervised opencode server** (2026-07-17): the shared server (port
  4096) runs as the `opencode-server` systemd user service
  (`scripts/install-opencode-service.sh`) with `Restart=always` and an
  `opencode-health.timer` watchdog every 10 min
  (`scripts/opencode-health.sh`: restart when unreachable, >2s health
  latency, or >24h old — preventive refresh for the event-listener
  leak). `ensure_opencode` starts the unit when installed; the nohup
  path remains only as a fallback. GOTCHA: `WorkingDirectory=` must be
  the repo — opencode is project-scoped and served from \$HOME it
  silently returns EMPTY turns for every request, no error anywhere.
  Logs: `journalctl --user -u opencode-server`,
  `.voice/opencode-health.log`.
- **Active-session relay** (2026-07-17): Ignis can read and instruct ANY
  claude session, not just his dispatched jobs. Read: the Stop hook
  stores each reply as `last_reply` in the registry. Relay: `do_send`
  queues the instruction in `.voice/agents/inbox/claude-<sid>.json`; the
  global Stop hook (registered SYNCHRONOUSLY — async output is
  discarded) consumes it exactly once and returns
  `{"decision":"block","reason":<relay>}`, which the session receives
  as feedback and acts on before finishing its turn. Delivery is at
  turn boundaries only: idle sessions hold the message until they next
  run (Ignis says so). Sessions started before the hook-config change
  keep the old async snapshot — restart them to enable relay. Verified
  e2e: queued relay → resumed session obeyed mid-stop.
- **Local-first brain** (latency pass, 2026-07-17): clarify, routing,
  acks, status, chat, and the agentspeak summarizer all run on the smart
  local model first — `IGNIS_SMART_MODEL`, default Qwen3-30B-A3B Q4_K_M
  via ollama at `num_gpu=24` so it coexists with the resident Orpheus
  TTS model on the 16GB card (~53 tok/s; check `ollama ps` shows BOTH
  models after a speak before changing it, and keep num_ctx=8192
  identical at every call site or ollama reloads per call). Cloud GLM
  (`IGNIS_CLARIFY_MODEL`, now default glm-5.1 — turbo spent an evening
  at 90s/call) is fallback only. Status and chat replies STREAM:
  sentences speak as they compose (`speak_stream`), with per-sentence
  barge-in epoch checks. Typical end-to-end: status ~2s, chat ~4s,
  dispatch ~4s, confident "stop task N" ~1.3s (was 60-86s on the
  degraded cloud).
- **Composition rules** (feel-human pass, 2026-07-16): user-facing prose
  is NEVER authored by the local 3B — it invents events ("you've caught
  me in the midst of a task review"); acks, status, and chat each learned
  this independently. Chat composes on the smart local model grounded in
  the memory block, with safe templates as the offline fallback (the 3B
  ban stands — Qwen3-30B is not the 3B). Prompts carry the
  local clock and a greeting rule ("Good morning" was once spoken at
  21:20; never re-greet mid-conversation). Status reports are delta-aware
  (`memory/last-status.json` — repeat asks report only what changed),
  ages are rounded like a human ("about 25 minutes ago", never
  "twenty-three minutes prior"), duplicate registry sessions aggregate to
  counts, job endings read finished/failed/was stopped, "read" uses
  reported speech ("Locke reports: ..."), and stock error lines are
  varied so nothing repeats verbatim thrice in an evening. `llm_cloud`
  retries once on a stalled request (clarify/ack stay single-shot —
  latency beats completeness there; see "One-shot LLM calls" below for
  the stall root causes and their fixes); recollection questions ("do
  you remember ...") route to chat, where archival recall answers them.
- **Task codenames**: every dispatched task gets a Final Fantasy character
  name ("Very well. Locke takes it — task 4 on tts-amd"), reused only
  after 48h of inactivity. Users can say "what did Locke say" / "stop
  Prompto"; the resolver matches names directly and the clarifier fixes
  STT-mangled ones ("lock" -> Locke -> task 4). "Cloud" is deliberately
  not in the pool (collides with "claude"). Numbers remain canonical.
- **Conversation memory & focus**: `.voice/agents/context.jsonl` is a
  unified history — user utterances, Ignis's replies, AND task events
  (ignis-job.sh appends "task N finished/FAILED: ..." lines). The task
  most recently dispatched/read/stopped/completed becomes the *focus*
  (`.voice/agents/focus.json`, 45 min), so vague references resolve:
  "tell him to add tests" → "tell task 11 to add tests", "what did it
  say" reads the focused task. Untargeted commands prefer the focused
  task over merely-latest.
- **Three-tier memory + nightly dream** (`scripts/ignis_memory.py`, state in
  `.voice/agents/memory/`): *working* memory is the day's context.jsonl
  records since the last dream; *long-term* memory (`long-term.json`) is a
  size-capped (3500 chars) durable store; both are injected into the
  clarifier and chat prompts, so Ignis always knows the day so far and the
  lasting background. Each night at 03:30 (systemd user timer, installed by
  `scripts/install-dream-timer.sh`; manually: `ignis --dream`) Ignis
  *dreams*: cloud GLM (`IGNIS_DREAM_MODEL`, default glm-5.1 — never the
  local 3B, it invents facts) summarizes the day, writes durable items to
  long-term memory and key details to *archival* memory
  (`memory/archive/`: per-day dream reports, searchable `facts.jsonl`,
  rotated raw context). Long-term entries age: after 14 days they are
  condensed together; when stale (45 d, low importance) or over budget they
  are evicted INTO the archive — memory fades, it is never destroyed.
  The dream also *tunes* existing entries (≤4/night, ids validated): when
  the day contradicts, supersedes, or duplicates one it may update, drop,
  or reweight it — grounded in a stated reason, with retired/superseded
  text archived to the facts ledger and every revision listed in the
  dream report.
  "Do you remember ..." chat questions trigger semantic recall over the
  archive (`ignis --recall "<q>"`): nomic-embed-text via ollama, cosine ≥0.5
  with the `search_query:`/`search_document:` prefixes (without them nomic
  cannot separate related from unrelated), vectors cached in
  `facts-emb.jsonl` (bump `EMB_VER` when the format changes); falls back to
  keyword scoring when ollama is down. `ignis --memory` shows the injected
  block. A failed dream aborts cleanly and retries the next night.
- **Agent registry** (`.voice/agents/registry/`): every Claude Code session
  (SessionStart/Stop/Notification/SessionEnd hooks) and OpenCode session
  (voice plugin) is tracked with status running/idle/needs_input/ended, its
  directory, and last message — Ignis's status reports cover agents you
  started manually, not just dispatched jobs. `agent-registry.sh` is the SOLE
  WRITER (readers take no lock — tmp+rename is atomic). 2026-08-07 hardening:
  every write takes a `flock` on a sidecar in `locks/` (never on the record —
  flock binds to the inode and every write replaces it), every temp file is
  `.$$.tmp` (a shared `<record>.tmp` is the ntfs3 truncate hazard, and it had
  already left two all-NUL files and lost two sessions, 07-19 and 07-30), and
  `upsert` writes anyway if the lock times out because it runs in the Stop
  hook on every turn. `prune` RETIRES to `retired/` rather than deleting, and
  quarantines what will not parse into `registry-bad/` — the old prune deleted
  unreadable records first, since `jq || echo 0` made them look infinitely
  old. `opencode-health.sh` calls `maintain`, not `sweep`: it said `sweep`
  until 2026-08-07 and prune had therefore NEVER run — 116 records, oldest 23
  days past a 7-day cutoff.
- **Private sessions** (2026-08-07, `.voice/agents/private/`): `ignis private
  on` inside a session — or `IGNIS_PRIVATE=1 claude` / `IGNIS_PRIVATE=1
  opencode` at launch — tells Ignis to keep his hands off it. The three claude
  hooks and the opencode plugin then record the LIFECYCLE only (dir, status,
  updated): nothing it says is stored or spoken, a queued inbox relay is
  dropped rather than delivered, `do_send`/`do_read` refuse by name, and
  `gather_status_facts` skips it. It stays on the browser panel, tagged and
  inert — the report is what goes quiet, not the user's own board. Marking is
  retroactive (scrubs `last_message`/`last_reply`, withdraws a queued relay).
  Enforced in the WRITER since 2026-08-07: `upsert` keeps an allowlist
  (dir/status) for a marked session, so a hook that read the mark microseconds
  before it appeared cannot put the text back, and a field added next year is
  private-safe by default. `is_private` fails CLOSED — a session that cannot
  be NAMED is treated as private, because every caller is about to act ON it.
  Two leaks closed the same day: `clarify()` built the routing prompt from
  `load_registry()` with no filter, so a marked session's project and status
  went to the cloud model on EVERY voice command, and `load_projects()` leaked
  the name of a project seen only in a private session (filtered for the
  prompt only — `resolve_project` still sees it, or marking a session private
  would silently break dispatching to that project).
  Two rules worth keeping: the mark lives OUTSIDE the registry record so
  `prune`/`sweep` cannot clear it, and a *named* private session is answered
  BEFORE any fuzzy match is tried (`private_session_named`) — filtering it out
  of the candidate list is what makes it hands-off, but that same filtering is
  what would otherwise let "tell the session in X to …" fall through to a
  different session, which is the one failure the mark exists to prevent.
- **Jobs** (`.voice/agents/jobs/job-N.json` + `.log`): dispatched tasks with
  pid, session id, status; sessions are resumable via "tell task N ...".
- **Permissions** (akhil's policy): dispatched claude jobs run with
  `--permission-mode acceptEdits` (edits autonomous, commands denied). Full
  permissions require saying "with full permissions" AND pressing **Confirm on
  the page** within two minutes (two-step; the pending request lapses
  otherwise). Voice arms; only a click clears. A spoken confirmation is refused
  at any confidence: `do_confirm()` in `scripts/ignis-ctl.py` is a dead end that
  says so out loud and leaves the armed record intact. **The only executing
  route is re-running the armed op with its token** — `{"t":"op", …, "confirm":
  …}` from the page, `ignis-ctl.py op <name> --confirm <id>` from a shell — and
  that token is a hash of the op, its arguments, what was captured at arm time
  and the expiry, which STT cannot produce. `confirm.redeem` is the generic
  route for a caller holding only an id; it is `voice=False`, so the router's
  generated schema cannot even name it. There is no `do_confirm_id` any more —
  it was deleted on 2026-08-07 with the `pending.json` singleton it read
  (`docs/command-protocol.md` §3.4).
- Completion/failure of dispatched jobs is announced by the existing Stop
  hook / plugin speech path; failures are spoken by `ignis-job.sh` itself.

### Voice pipeline notes

- **Loop prevention**: `agentspeak` summarization goes through the shared
  OpenCode server (port 4096) started with `OPENCODE_TTS_DISABLE=1`, and its
  sessions are titled `voicemode-internal` — the voice plugin skips both.
  The `voice` REPL passes `--pure` (opencode) / `disableAllHooks` (claude)
  because it speaks replies itself.
- **Speech is serialized** via a lock (`.voice/speak.lock`) so concurrent
  hooks queue instead of talking over each other. Spoken summaries are
  logged to `.voice/agentspeak.log`. **This is the local path only** — once
  `_speak_raw`'s web sink routes an utterance to the browser, it queues on
  `ignis-web.py`'s own `asyncio.Queue` instead, which is why `--ttl` is now
  forwarded from `agentspeak` through `_speak_raw` to the server: two independent
  queues, one deadline, honoured in both.
- **The web sink returns three-way, deliberately**: `0` = the server queued it,
  `2` = server up but **no tab connected** → drop on purpose (page-gating is the
  point; speaking to an empty room is the behaviour being removed), `1` = server
  unreachable → fall back to `paplay`. Only `1` falls back. The distinction is
  load-bearing: `POST /speak` answers `200 {"queued":false}` when no tab is
  connected and `curl -sf` calls that success, so collapsing `2` into `0` would
  make the local fallback unreachable the moment `ignis-web.service` is installed,
  and every producer on the machine would go quiet by accident rather than by
  decision. Drops are logged to `.voice/speak-debug.log`; `IGNIS_WEB_SINK=0`
  forces the local path, `IGNIS_WEB_BASE` retargets the sink for tests. See
  `docs/troubleshooting.md § Nothing is spoken at all` (cause 8).
- **One-shot LLM calls (llm.sh) — stall postmortem 2026-07-16**: a day of
  intermittent "server stalls" (clarify/status/dream timeouts while a
  fresh `pong` answered in 3s) had TWO root causes, both fixed. (1) The
  default opencode agent has bash: GLM sometimes went agentic on
  task-shaped prompts and literally ran `./speak` itself server-side —
  phantom speech and minutes-long hangs. `llm_run` now passes `--agent
  oneshot`, a tool-less agent defined in
  `~/.config/opencode/opencode.jsonc` (`"tools": {"*": false}`); if that
  config is missing, every internal LLM call errors, so keep it when
  reinstalling. (2) On timeout, `subprocess.run` killed only the bash
  wrapper; the orphaned `opencode run` client kept the request burning
  the provider's concurrency slot and held the stdout pipe past the
  timeout — orphans piled up and cascaded into more stalls. Both
  `llm_cloud`s now spawn with `start_new_session` and `killpg` the whole
  tree on timeout (dream: 300s per attempt, 30s cooldown, one retry).
  Diagnostic tell for recurrence: session part histograms via
  `curl :4096/session/<id>/message | jq '[.[].parts[]?.type]'` — a
  `"tool"` part in a `voicemode-internal` session means the agent config
  regressed. Unrelated but real: the server itself degrades after days up
  (event-listener overflow warnings in `.opencode-serve.log`); killing it
  is safe — `ensure_opencode` relaunches lazily.
- **Volume ducking**: `scripts/duck.sh on|off|reset` lowers every other
  sink-input to 30% while Ignis speaks (`agentspeak`) or the mic records
  (`listen`, hands-free conversations). Refcounted + flock'd so nested
  speech inside a conversation works; state >5 min old is treated as a
  leak and self-heals. paplay (Ignis's own voice) is never ducked, and
  since 2026-11-26 neither is any browser (`DUCK_EXCLUDE_RE`): on the web
  path the tab IS his voice, and ducking it made him "quiet while talking,
  then real loud at the end" (duck lifted when the last slice was sent,
  ~150 ms before it played; Chromium was found persisted at 0.3³).
- **Phone notify**: `scripts/notify-phone.sh "<title>" "<msg>"` — KDE
  Connect ping first, ntfy fallback (topic in
  `~/.config/voicemode/ntfy-topic`), silent no-op when neither is set up.
  Called by `ignis-job.sh` on job completion and failure.
- **Latency benchmark**: `scripts/bench-voice.sh` times each stage
  (STT/clarify/route/ack/status/chat/recall/TTS/cloud-ref) sandboxed and
  silent. `IGNIS_REPO_DIR=<worktree>` benches worktree scripts; heavy
  runtime assets (STT daemon, TTS venv) always come from the main checkout.
- **STT daemon herd postmortem 2026-07-17**: the daemon used to unlink the
  socket at startup *before* its slow CPU model load, so two concurrent
  `transcribe` calls unlinked each other's sockets, ping never succeeded,
  and the hands-free loop stacked ~29 daemons thrashing the CPU. Fixed
  three ways: the daemon binds+listens BEFORE loading (claims the path
  atomically; a loser exits without touching a live socket — it only
  unlinks when connect() is refused), clients get a 30s socket timeout so
  a half-open connection can't wedge the single-threaded accept loop, and
  the `transcribe` wrapper takes `.voice/stt-spawn.lock` (flock -n) so
  only one caller spawns while the rest just wait for ping.
  Sequel: the herd's concurrent truncates of `orpheus/.stt-daemon.log`
  wedged that inode at the **ntfs3** driver level (this whole disk is
  ntfs3, `/dev/sda2`) — any O_TRUNC open froze in unkillable D-state, and
  a later unlink attempt convoyed the whole `orpheus/` directory (readdir
  hangs too) until reboot. Hence: daemon log+lock live in `.voice/`, the
  log is append-only, and NOTHING should open files on this disk with
  O_TRUNC from concurrent processes. The dead inode is left in place —
  do not touch `orpheus/.stt-daemon.log`.
  **Round 2 (2026-07-18)**: the rule covers LOCK FILES too — every
  `exec 8>lock` / `) 9>lock` is an O_TRUNC on every invocation, and
  locks exist because invocations are concurrent. A transcribe retry
  loop racing on `.voice/stt-spawn.lock` froze five daemons at
  `wchan=do_truncate` until reboot. All lock opens are now append-mode
  (`8>>`/`9>>` — flock semantics identical; commit cc29152), and
  shared JSON files are written tmp + `os.replace`, never `open("w")`.
  Diagnosis signature: daemons piling up + `/proc/<pid>/wchan` =
  `do_truncate`; stop the spawner first, never test-truncate a
  candidate file (it wedges your shell too).
- **PipeWire quirk**: capture streams only deliver frames with an explicit
  *numeric* node-id target (`listen` resolves it via wpctl); default-target
  and by-name capture silently record nothing. Sink monitors additionally
  only work through the pulse layer (`parecord`, see `MIC_PULSE_DEVICE`).
- **STT daemon**: `orpheus/transcribe.py serve` mirrors the SNAC daemon
  pattern (Unix socket in `orpheus/`, auto-started by `transcribe`).
  Model via `STT_MODEL` (default `small`). Every request is biased
  toward the live vocabulary via faster-whisper hotwords (static agent
  terms + active task codenames + project names, rebuilt per request
  from `.voice/agents/` — fixes "clod session in Tatsum" at the
  source). Callers can append more via `--hotwords` / the socket
  `hotwords` field.
- **STT flywheel (2026-07-17)**: the daemon appends every transcription
  to `.voice/stt-history.jsonl` ({ts, text, avg_logprob, duration,
  elapsed, source} — hands-free tags wake-scan/followup/converse;
  rotation is rename-based, never truncate). `scripts/stt-mine.py`
  mines it for suspected mishears, low-confidence commands, and
  candidate hotwords — feed confirmed findings into STATIC_HOTWORDS
  and `scripts/stt-eval-sentences.txt`. Model comparisons:
  `scripts/stt-eval.py` (TTS-rendered clips; 2026-07-17: base.en 9.3%
  WER/0.35s vs small 10.1%/0.79s) and `scripts/record-eval-set.sh`
  (guided real-voice capture into `.voice/stt-eval-real/`, scored with
  `stt-eval.py --dir` — the deciding run before any STT_MODEL flip;
  synthetic audio can flatter small models).
- **Dream fallback (2026-07-17)**: when the cloud consolidation model
  fails, `ignis_memory.py dream` retries with the resident Qwen at
  temperature 0.2 and notes the provenance in the archive report; only
  a double failure leaves the night unconsolidated.
- **Blue mic wedge** (root cause experimentally verified 2026-07-15):
  the mic's firmware wedges when it has been enumerated and the xHCI
  controller then resets underneath it while power stays on — exactly
  what happens at every boot (BIOS enumerates it during POST, then the
  kernel's controller takeover resets the bus). Device-level USB resets
  are harmless, and a mic that powers up on a dead bus and gets its
  first enumeration afterwards works fine. Once wedged, only real power
  loss revives it; the ASM1074 hub claims per-port power switching but
  never cuts VBUS, so `scripts/fix-blue-mic.sh` documents that no
  software reset works. Permanent fix: BIOS ErP Ready (S4+S5) — cuts
  power at shutdown — **plus** Fast Boot with USB Support disabled (or
  partial) so the BIOS never enumerates the mic during POST. Warm
  reboots still wedge it (no power cut). Stopgap: replug the cable at
  the mic end. `listen` detects the wedge and warns instead of typing
  nothing.

## Distrobox Setup

This repo runs inside an Ubuntu 22.04 distrobox container named `tts-amd`.

```bash
./scripts/dbox.sh create    # Create & start the container (first time)
./scripts/dbox.sh enter     # Enter the container shell (cd's into repo dir)
./scripts/dbox.sh run <cmd> # Run a command inside the container
./scripts/dbox.sh status    # Check container status
./scripts/dbox.sh stop      # Stop the container
./scripts/dbox.sh rebuild   # Destroy & recreate from scratch
```

- **Container:** ubuntu:22.04, bind-mounted at `/home/akhil/tts-amd`
- Edit `scripts/init-container.sh` to add system packages, then `./scripts/dbox.sh rebuild`

## First-Time Setup

```bash
# 1. Create the distrobox container
./scripts/dbox.sh create

# 2. Install Ollama with ROCm support
./scripts/ollama.sh install

# 3. Fix PyTorch in the venv to use ROCm instead of CUDA
./scripts/ollama.sh fix-torch

# 4. Install SNAC in the venv
./scripts/dbox.sh run "/home/akhil/tts-amd/.venv/bin/python -m pip install snac"

# 5. Create the ignis-orpheus model in Ollama
./scripts/ollama.sh start-ollama
cd orpheus && ollama create ignis-orpheus -f Modelfile.ignis

# 6. Voice pipeline extras
.venv/bin/python -m pip install faster-whisper   # STT (in container)
OLLAMA_HOST=localhost:8000 ollama pull llama3.2:3b                # small local fallback
OLLAMA_HOST=localhost:8000 ollama pull \
    hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:Q4_K_M         # smart local model
./scripts/install-voice.sh   # hooks, plugin, hotkey, ydotoold (host)
```

## Daily Usage

```bash
# Speak as Ignis
./speak --ignis "Shall we prepare a recipe?"

# Speak with raw text (no Ignis persona)
./speak "Hello world!"

# Alternative: batch generation to WAV
./scripts/dbox.sh run "cd /home/akhil/tts-amd && .venv/bin/python orpheus/run_orpheus.py \
    --text 'Hello world!' --voice ignis --output output.wav"
```

## Service Management

```bash
./scripts/ollama.sh start    # Start Ollama
./scripts/ollama.sh stop     # Stop Ollama
./scripts/ollama.sh status   # Check what's running
./scripts/ollama.sh logs ollama   # Tail Ollama log

# Browser front-end (optional — not installed by install.sh; see docs/web-migration.md)
scripts/install-web-service.sh              # install + enable ignis-web.service
systemctl --user status ignis-web
systemctl --user stop ignis-web             # stop without disabling
systemctl --user disable --now ignis-web    # stop and disable (does not touch handsfree)
curl -s localhost:8787/healthz              # {"ok":true,"sessions":N,"speaking":bool}
```

## GPU Notes

- **GPU:** AMD Radeon RX 9070 XT (RDNA4 / gfx1201) — natively supported by ROCm 7.2
- No `HSA_OVERRIDE_GFX_VERSION` needed
- The script unsets `HSA_OVERRIDE_GFX_VERSION` and `HIP_VISIBLE_DEVICES` before starting Ollama
- The project venv (`.venv`) uses ROCm PyTorch (`torch==2.12.0+rocm7.2`) — if anything re-resolves dependencies and replaces it with CUDA, run `./scripts/ollama.sh fix-torch`
- **Qwen+Orpheus coexistence**: the smart model's `num_gpu` is 24
  (`IGNIS_SMART_NUM_GPU` / `LOCAL_LLM_NUM_GPU`); 26 stopped fitting
  2026-07-17 and made the two models evict each other on every
  clarify↔speak alternation. After changing it, verify `ollama ps`
  shows BOTH models after a speak and second-call `load_duration` ≈ 0.

## Key Files

| File | Purpose |
|---|---|
| `speak` | Main CLI entry point (`--ignis` flag for Ignis persona) |
| `ignisify` | Rewrites text in Ignis Scientia's voice via LLM |
| `_speak_raw` | Low-level TTS orchestrator (starts Ollama + SNAC daemon) |
| `voice` | Voice REPL against Claude Code or OpenCode |
| `ignis` | Voice master controller for all agents (REPL / `--toggle` hotkey) |
| `scripts/ignis-ctl.py` | Controller brain: routes an utterance to an op, binds its arguments, phrases the reply |
| `scripts/ignis_ops.py` | **The command layer** — the twenty ops every caller executes, their schemas, guards and confirmations. Stdlib only: the venv python and the system python both import it |
| `scripts/ignis-job.sh` | Detached runner for dispatched agent jobs |
| `scripts/agent-registry.sh` | Machine-wide session registry (fed by hooks/plugin) |
| `scripts/claude-session-hook.sh` | SessionStart/End hook → registry |
| `listen` | Mic recording + transcription (interactive / `--toggle` hotkey mode) |
| `transcribe` | STT wrapper (auto-starts the faster-whisper daemon) |
| `agentspeak` | Summarize an agent reply in Ignis voice + speak it |
| `voicemode` | Global on/off toggle for all spoken-reply integrations |
| `orpheus/speak.py` | Core TTS engine with streaming real-time synthesis |
| `orpheus/transcribe.py` | Local STT daemon (faster-whisper, `.stt.sock`) |
| `orpheus/ipc.py` | Shared Unix-socket JSON protocol helpers |
| `orpheus/run_orpheus.py` | Alternative one-shot WAV generation |
| `orpheus/Modelfile.ignis` | Ollama model definition for ignis-orpheus |
| `scripts/ignis-web.py` | Browser front-end server: session registry, presence gate, VAD segmentation, speech queue (`127.0.0.1:8787`) |
| `scripts/ignis_segment.py` | VAD hysteresis segmenter shared by the browser server, extracted from `ignis-handsfree.py` |
| `scripts/ignis_agents.py` | The one reader for the job + registry records, and the page's agent-overview snapshot (import it, never copy it) |
| `scripts/install-web-service.sh` | Installs `ignis-web.service` — run by `install.sh`'s service stage |
| `web/index.html`, `web/app.js`, `web/worklet-*.js` | The browser page: transcript log, PTT/open-mic, confirm buttons, agent overview, agent map |
| `docs/web-migration.md`, `docs/web-protocol.md` | Rationale/design decisions and the full interface contract for the browser front-end |
| `opencode-plugin/voice.js` | OpenCode plugin: speak completed replies |
| `scripts/llm.sh` | Shared one-shot LLM helper (persistent OpenCode server) |
| `scripts/claude-stop-hook.sh` | Claude Code Stop hook → agentspeak |
| `scripts/claude-notification-hook.sh` | Claude Code Notification hook → agentspeak |
| `scripts/install-voice.sh` | Idempotent installer for hooks/plugin/hotkey/ydotoold |
| `scripts/validate-voice.sh` | Automated end-to-end validation |
| `scripts/ignis-listen-eval.py` | Generated-audio eval of the ear+brain: piper voices → STT → real `handle()` (clarify/route/bind, nothing executed) → asserted op. Scenarios in `scripts/ignis_eval_scenarios.py`; add one for every live misroute |
| `scripts/ignis-speak-eval.py` | Generated-audio eval of the mouth: live SNAC daemon → Whisper judge (WER, missed vocab) + loudness envelope + latency |
| `orpheus/pronounce.py` | TTS text normalisation (tts-amd → "TTS AMD", Qwen → "Kwen", paths, markdown); every entry chosen by `ignis-speak-eval.py --text` A/B |
| `scripts/ollama.sh` | Manages the Ollama service |
| `scripts/dbox.sh` | Manages the distrobox container |
| `.venv/` | Python runtime (torch+ROCm, snac, faster-whisper) |
