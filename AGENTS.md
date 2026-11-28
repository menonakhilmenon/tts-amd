# TTS-AMD: Ignis, a local voice assistant that drives coding agents

Ignis listens through a browser tab, works out what you meant, drives Claude Code and
OpenCode (dispatches jobs, relays into running sessions, reports status, undoes work) and
answers in Ignis's voice (Pocket TTS on the CPU, cloning game lines; the fine-tuned Orpheus
and Qwen3-TTS voices remain selectable). Everything except the coding agents' own inference
runs locally, the models on an AMD GPU (ROCm). The persona is Ignis Scientia (FFXV).

Docs: [architecture](docs/architecture.md) (how and why) ·
[reference](docs/reference.md) (CLI, scripts, env vars, files, troubleshooting by symptom) ·
[command-protocol](docs/command-protocol.md) (op layer contract) ·
[web-protocol](docs/web-protocol.md) (browser wire contract) ·
[orpheus/README.md](orpheus/README.md) (TTS model, fine-tuning).

## Pipeline

```
browser tab http://127.0.0.1:8787  (getUserMedia mic w/ browser AEC, AudioContext speakers)
   │ mic = ignis_aec_source: PipeWire AEC minus everything the PC plays (ignis-aec unit)
   │ WebSocket: 16 kHz PCM frames / JSON control (PTT, open-mic, typed text, ops)
   ▼
scripts/ignis-web.py  (host, .venv python)  VAD segmenter scripts/ignis_segment.py
   │ open mic: voiceprint gate scripts/ignis_voiceprint.py (ECAPA, CPU) drops voices
   │ that aren't the user's (the TV) and decides barge-in; push-to-talk enrols it
   │ segment WAV in /dev/shm
   ▼
orpheus/.stt.sock  STT daemon (faster-whisper small, CPU int8, hotwords, fix_vocab)
   │ text + avg_logprob / compression_ratio / no_speech_prob (IGNIS_STT_* env)
   ▼
scripts/ignis-ctl.py handle()   (host python3, stdlib only, one process per utterance)
   gates (ignis_noise) → clarify (Qwen) → route (Qwen → op + spoken slots)
   → bind (fuzzy → exact ids) → ignis_ops.execute() → phrase() → speak
   ▲ page buttons / `ignis-ctl.py op …` call execute() directly — no model in that path
   │ brain.ask (anything needing judgement) → scripts/ignis-brain.py: headless Claude,
   │ no tools but scripts/ignis-mcp.py (ops, caller "brain", learned authority) →
   │ speaks its own reply; a task it follows wakes it when it ends

speech: agentspeak/controller → _speak_raw ─┬─ web sink: POST :8787/speak → voice daemon
                                            │   (orpheus/.snac.sock) → PCM to the tab
                                            └─ fallback: same daemon → paplay
voice daemon (IGNIS_TTS_ENGINE): pocket (default; orpheus/pocket.py, CPU, no VRAM)
  | orpheus (Ollama ignis-orpheus + SNAC in the container) | qwen3tts (orpheus/qtts.py)
  text → pronounce.normalize(text, voice) with orpheus/lexicon.toml first
```

The smart local model is Qwen3-30B-A3B (`IGNIS_SMART_MODEL`) on Ollama :8000, resident
beside the embedder; the default voice runs on the CPU. The only other live LLM is the
brain: Claude (`claude -p`) behind Qwen for planning and driving agents, reached only via
`brain.ask` and task wake-ups — an escalation, never a fallback. Each caller degrades to a
template when Qwen is down: clarify fails open (raw text passes), route → chat, status →
plain facts, chat → template, agentspeak → a generic line. Cloud GLM
(`scripts/llm.sh llm_run`, the opencode `oneshot` agent on :4096) is used only by the
nightly dream, which itself falls back to local Qwen. ignis-web warms Qwen in the
background when the first tab connects (`IGNIS_WEB_WARM=0` disables) and releases the
models when the last tab closes (`IGNIS_WEB_RELEASE_GPU=0` keeps them).

## What Ignis does (voice ops)

The router picks one op and copies the user's words into spoken slots; `bind()` resolves
them to exact ids. `ignis-ctl.py ops` prints the catalogue.

| Say | Op |
|---|---|
| "status report", "how is the X work going" | `status.facts` (optionally narrowed to one project; unknown names are refused, not widened) |
| "have claude fix the tests in tts amd" | `job.dispatch` (no project named → asks; `IGNIS_DISPATCH_DEFAULT` restores a default) |
| "tell task two / Locke to …", "tell the claude session in X to …" | `job.send` / `session.send` (relay via the Stop-hook inbox) |
| "what did Locke say" | `job.read` / `session.read` |
| "stop task three" / "what did it change" / "undo it" | `job.stop` (process group) / `job.diff` (git template) / `job.undo` (arms; the page's Confirm fires) |
| "remind me in 20 minutes to …", "what reminders", "cancel the X reminder" | `reminder.create/list/cancel` |
| "list projects", "voicemode off", "be quiet" | `projects.list`, `voicemode.set`, `speech.cancel` |
| "check on the agents and get the stuck ones going", "keep at it until the tests pass" | `brain.ask` (acknowledged at once; the brain reports when done) |
| "what can you do without asking me" | `authority.list` |
| "confirm" / anything else | refused (button-only) / chat, in character, grounded in memory |

Page/CLI only (`voice=False`): `session.private`, `session.dismiss`, `job.focus`,
`agents.snapshot`, `confirm.redeem`, `confirm.decline`, `authority.revoke`. Projects
include git repos discovered under `IGNIS_PROJECT_ROOTS`. A half-said command gets one question that remembers
what was known (`clarify-pending.json`, 3 min). Tasks get Final Fantasy codenames (numbers
stay canonical); the focused task (last acted on, 45 min) resolves "it"/"him".

## Agent integrations

- **Claude Code hooks** (`~/.claude/settings.json`, installed by `scripts/install-voice.sh`):
  SessionStart/SessionEnd → `claude-session-hook.sh` (registry lifecycle); Notification →
  `claude-notification-hook.sh` (needs_input + speak); Stop → `claude-stop-hook.sh`
  (records `last_reply`, speaks via `agentspeak`, delivers a queued relay). Sessions keep
  the hook config they started with — restart them after reinstalling.
- **OpenCode plugin** `opencode-plugin/voice.js`, symlinked into
  `~/.config/opencode/plugin/`: speaks completed assistant messages, feeds the registry.
  Skips child sessions, `voicemode-internal` titles and `OPENCODE_TTS_DISABLE=1`.
- **Registry** `.voice/agents/registry/`: one record per session (running / idle /
  needs_input / ended). `scripts/agent-registry.sh` is the sole writer (flock on a sidecar
  in `locks/`); readers use `scripts/ignis_agents.py`. Pruning retires, never deletes.
- **Jobs** `.voice/agents/jobs/job-N.{json,log}`, run detached by `scripts/ignis-job.sh`
  with `--permission-mode acceptEdits`; `elevated` (full permissions, `bypassPermissions`)
  arms a confirmation that only a click redeems within 120 s. Completion/failure is
  announced and pushed to the phone (`scripts/notify-phone.sh`).
- **Relay inbox** `.voice/agents/inbox/claude-<sid>.json`: consumed once by the Stop hook as
  `{"decision":"block","reason":…}`; delivered at turn boundaries only.
- **Private sessions** (`ignis private on` inside a session, or `IGNIS_PRIVATE=1` at
  launch; marks in `.voice/agents/private/`): lifecycle only is recorded, nothing is
  stored, spoken, relayed or reported; the row stays on the board, inert.
- **The brain** (`scripts/ignis-brain.py`, `scripts/ignis-mcp.py`,
  `scripts/ignis_authority.py`; command-protocol §8): Claude driving the agents through
  ops only. Mutations need learned authority per kind (op + project): beyond it, an
  approval card with its reason; 3 approvals in a row grant (announced), a Decline
  revokes; Authority panel on the page. State in `.voice/agents/brain/` and
  `authority.json`. Tasks it starts/follows (`brain_watch`) run quiet (`IGNIS_QUIET`)
  and wake it when they end; ≤3 follow-ups per task, ≤3 new tasks per request.
- **voicemode** (`~/.config/voicemode/enabled`) gates hook/plugin speech. ignis-web
  creates it on first tab connect and removes it ~20 s after the last tab closes, so every
  producer is page-gated. `agentspeak --force` (controller replies, reminders) bypasses it.

## Memory and dream

`scripts/ignis_memory.py`, state in `.voice/agents/memory/` (irreplaceable — back it up).
Working memory = today's `.voice/agents/context.jsonl` (utterances, replies, task events);
long-term = `long-term.json` (3500-char budget, ages: condensed after 14 d, evicted into the
archive when stale); archival = `archive/` (dream reports, `facts.jsonl`, rotated context).
Working + long-term are injected into clarify and chat prompts. `ignis-dream.timer` runs
the dream at 03:30 (cloud GLM, `IGNIS_DREAM_MODEL`; local Qwen fallback). Recall: `ignis
--recall "<q>"`, qwen3-embedding:0.6b with an `Instruct:…Query:` query prefix, cutoff 0.52
(per-model styles in `_EMB_STYLES`; bump `EMB_VER` when the vector format changes); keyword
fallback when Ollama is down.

## Daily commands

```bash
# open http://127.0.0.1:8787/, click Connect, hold to talk (or toggle open mic)
./speak "Hello"                 # raw TTS;  ./speak --ignis "…" rewrites in persona first
./agentspeak "long reply"       # summarize in Ignis voice + speak (--raw, --force, --ttl)
./ignis --once "status report"  # one command (best for testing); bare `ignis` = voice REPL,
                                # --type typed REPL, --toggle = Meta+Alt+I, --route = route only
python3 scripts/ignis-ctl.py plan "stop task 4"   # route + bind, print {op,args}, run nothing
python3 scripts/ignis-ctl.py op job.stop --json '{"job_id":4}'   # execute one op
./ignis --dream | --memory | --recall "<q>";  ./ignis private [on|off|list]  (inside a session)
./listen [--toggle] [--copy] [--notify] [--exec CMD];  ./transcribe f.wav;  ./voicemode on|off|status
scripts/ignis-gamemode.sh on|off   # hand the GPU to a game and back
```

## Services

```bash
./install.sh [--dry-run] [--stage S | --from S | --skip S]   # idempotent; re-run to repair
systemctl --user status|restart ignis-web   # also ignis-voicestack, opencode-server
curl -s localhost:8787/healthz          # {"ok":true,"sessions":N,"speaking":bool}
./scripts/ollama.sh start|stop|status|unload|logs ollama
./scripts/dbox.sh create|enter|run <cmd>|status|stop|rebuild   # ubuntu:22.04 "tts-amd"
journalctl --user -u ignis-web -f ; tail -f .voice/web.log .voice/ignis.log
```

Units: `ignis-voicestack` (Ollama at login), `ignis-aec` (system echo cancellation:
`scripts/ignis-aec.py status`), `ignis-web`, `opencode-server` +
`opencode-health.timer` (restart when unreachable, slow, or >24 h old),
`ignis-dream.timer`, `ignis-bench.timer` (hourly latency tripwire). `ignis-handsfree` is
retired (disabled; code kept). `dbox.sh rebuild` recreates the container without ROCm —
follow it with `./install.sh --from rocm`.

## GPU

AMD RX 9070 XT (gfx1201, 16 GB), ROCm 7.2 native — no `HSA_OVERRIDE_GFX_VERSION` (scripts
unset it). Ollama on the host at :8000 (not 11434); SNAC/STT daemons in the container;
`.venv` is Python 3.12 with ROCm torch (`torch==2.12.0+rocm7.2`).

## Rules that bite

- **Never restart PipeWire without WirePlumber** — the graph comes back silent.
- **Lock files open append-mode (`9>>lock`), shared JSON is written tmp + `os.replace`,
  logs rotate by rename** — readers never see a half-written file, and concurrent O_TRUNC
  wedged inodes in unkillable D-state when this lived on ntfs3. Nothing is on ntfs3 any
  more (repo on btrfs, `/var/mnt/hdd` on ext4), but keep the discipline: it is free.
- **`num_ctx=8192` and `num_gpu=99` identical at every Qwen call site** (`ignis-ctl.py
  _llm_body`, `scripts/llm.sh llm_run_local`, the `ignis-web.py` warm-up) — any
  mismatch reloads the model per call. Qwen (UD-Q3_K_XL) fits beside the voice because
  `ollama.sh start` sets `LLAMA_ARG_N_CPU_MOE` (`IGNIS_N_CPU_MOE`, 21): every layer on
  the GPU except 21 layers' expert weights, ~9.1 GB. Ollama doesn't know about that env
  var and predicts the full size, so a Qwen load evicts a resident Orpheus; load Qwen
  first (ignis-web's warm-up does). After any change, `ollama ps` after a speak must
  show Qwen and the embedder (plus ignis-orpheus when `IGNIS_TTS_ENGINE=orpheus`), with
  second-call `load_duration` ≈ 0.
- **Ollama ≥ 0.40 drops a Modelfile `TEMPLATE` on `/api/chat`, and `/api/chat` + `format`
  flips Qwen's slot choices.** Orpheus is called raw on `/api/generate`, the controller's
  Qwen calls use `/api/generate`, and `Modelfile.ignis` pins the sampler (0.40 dropped
  `repeat_penalty` to 1.0 and the voice looped). After any ollama upgrade, run
  `ignis-speak-eval.py --fresh`, `validate-ignis.sh` and the listen eval.
- **Keep `~/.config/opencode/opencode.jsonc`'s tool-less `oneshot` agent** — without it
  `llm_run` errors, and the default agent has bash and acts on prompts.
- **`opencode-server` `WorkingDirectory=` must be the repo** — served from `$HOME` it
  returns empty turns with no error.
- **ROCm torch only**: anything that re-resolves dependencies installs CUDA torch; run
  `./scripts/ollama.sh fix-torch` after it, and install extras with `pip install
  --no-deps` (e.g. `piper-tts`) so torch is never re-resolved.
- **Spoken confirmation is refused by design.** Voice may arm; only re-running the armed
  op with its content-derived token (page button, or `op <name> --confirm <id>`) redeems.
  Never add a confidence-gated voice confirm — a misheard word must not be a key.
- **The brain's authority is enforced in `ignis_ops.execute()`, never by its prompt.**
  It may arm, never redeem (a brain `confirm` is refused); approval never passes
  `captured`, so it can never grant `perm:"full"` or an undo; elevation and undo are
  never learnable. Its claude runs `--tools ""`, `--strict-mcp-config`, hooks off,
  outside the repo — never give it a shell or file tools.
- **Private sessions fail closed**: a session that cannot be named is treated as private,
  because every caller is about to act on it. A named private session is refused before
  any fuzzy match, so the request cannot fall through to a different session.
- **`ignis_noise.py`, `ignis_agents.py`, `ignis_ops.py`, `ignis_segment.py` are imported,
  never copied** — copies drift.
- **Stop hook stays synchronous** (async hook output is discarded, which kills the relay);
  anything a hook spawns needs `setsid -f` (Claude kills the hook's process group).
- **The web sink returns three ways**: 0 queued, 2 server up but no tab (drop on purpose),
  1 server down (fall back to `paplay`). Collapsing 2 into 0 silences every producer.
- **PipeWire capture needs a numeric node id** (by-name records silence).
- **The controller is stdlib-only host python3** (`ignis-ctl.py`, `ignis_ops.py`,
  `ignis_agents.py`, `ignis_noise.py`, `ignis_memory.py`) — it must start instantly.

## Tests

```bash
scripts/validate-ignis.sh [--quick]     # controller, ops, gates, routing (sandboxed state)
systemctl --user stop ignis-web && scripts/validate-web.sh [--quick]; \
  systemctl --user start ignis-web      # needs port 8787 free
scripts/validate-voice.sh [--quick]     # end-to-end voice flows
.venv/bin/python scripts/ignis-listen-eval.py [--text-only|--oracle] [-s NAME] [--repeat N]
.venv/bin/python scripts/ignis-speak-eval.py [--only short|long] [--text "…"]
scripts/bench-voice.sh                  # stage latencies
```

The listen eval renders turns with piper, transcribes like the daemon and asserts the op
`handle()` binds (nothing executes; `--oracle` splits ear from brain failures). **Add a
scenario to `scripts/ignis_eval_scenarios.py` for every live misroute.** The speak eval
judges the live voice (WER, missed vocab, loudness drift, latency). Mispronounced words go in
the pronunciation dictionary `orpheus/lexicon.toml` (per voice, optional before/after
context, live-reloaded), chosen with `scripts/ignis-lexicon.py ab WORD CAND…` on the live
voice — never by guessing.

## Key files

| File | Purpose |
|---|---|
| `speak`, `ignisify`, `_speak_raw` | TTS CLI, persona rewrite (Qwen), low-level speak with web sink + local fallback |
| `agentspeak`, `voicemode` | Summarize-and-speak (speech lock, barge-in epoch, TTL); global speech gate |
| `ignis`, `listen`, `transcribe` | Controller entry (REPL/--once/--toggle/--dream…), mic capture, STT wrapper |
| `install.sh` | Staged idempotent installer |
| `scripts/ignis-ctl.py` | Controller: gates, clarify, route, bind, phrase; `op`/`ops`/`plan` CLI |
| `scripts/ignis_ops.py` | The command layer: every op, its schema, guards, confirm tokens |
| `scripts/ignis_agents.py`, `scripts/ignis_noise.py`, `scripts/ignis_memory.py` | Job/registry reader + page snapshot; noise heuristic; memory, dream, recall |
| `scripts/ignis-web.py`, `scripts/ignis_segment.py`, `web/` | Browser front-end server, VAD segmenter, page (index.html, app.js, worklets) |
| `scripts/ignis-brain.py`, `scripts/ignis-mcp.py`, `scripts/ignis_authority.py` | The brain (queue, worker, resumable `claude -p`, wake on task end); its MCP server (ops as tools, caller `brain`); learned authority store |
| `scripts/ignis_voiceprint.py` | Voiceprint gate: ECAPA speaker check on open-mic segments and barge-in; `record`/`enroll`/`calibrate` CLI; profile in `.voice/agents/voiceprint/` (biometric, local only) |
| `scripts/ignis-job.sh`, `scripts/ignis-remind.sh` | Detached job runner; reminder firer (systemd-run timers) |
| `scripts/agent-registry.sh`, `scripts/claude-*-hook.sh`, `opencode-plugin/voice.js` | Registry writer and the agent integrations |
| `scripts/llm.sh` | `llm_run_local` (Qwen) and `llm_run` (cloud, dream only) |
| `scripts/ignis-aec.py` | System echo cancellation: PipeWire AEC between every app and the real speakers/mic, kept in place across device changes |
| `scripts/duck.sh`, `scripts/hush.sh`, `scripts/notify-phone.sh` | Ducking (never browsers), barge-in kill + epoch bump, phone push |
| `scripts/ollama.sh`, `scripts/dbox.sh`, `scripts/install-*.sh` | Ollama, container, service installers |
| `scripts/validate-*.sh`, `scripts/web-eval.py`, `scripts/ignis-listen-eval.py`, `scripts/ignis_eval_driver.py`, `scripts/ignis_eval_scenarios.py`, `scripts/ignis-speak-eval.py` | Test suites and generated-audio evals |
| `scripts/stt-mine.py`, `scripts/stt-eval.py`, `scripts/ignis-handsfree.py` | STT flywheel (mine `.voice/stt-history.jsonl`, compare models); retired wake-word listener |
| `orpheus/speak.py`, `transcribe.py`, `ipc.py`, `pronounce.py`, `Modelfile.ignis` | SNAC/TTS daemon, STT daemon, socket protocol, TTS text normalisation, `ignis-orpheus` model (v11 GGUF, gitignored) |
| `orpheus/lexicon.toml`, `scripts/ignis-lexicon.py` | Pronunciation dictionary (how each voice says a word, with context and evidence; re-read on change) and its list/show/ab/add tool |
| `orpheus/pocket.py`, `orpheus/pocket-ref.clips`, `orpheus/voiced.py` | The default voice: Pocket TTS on the CPU cloning a reference built from the listed game clips (`./install.sh --stage pocket`); the socket server it shares with qtts.py |
| `orpheus/qtts.py`, `orpheus/qtts_finetune/` | Opt-in Qwen3-TTS fine-tune voice (`IGNIS_TTS_ENGINE=qwen3tts`, `./install.sh --stage qtts`) and its recipe |
