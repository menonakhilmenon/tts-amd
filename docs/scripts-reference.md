# Scripts reference

Everything in `scripts/` that is not one of the top-level commands documented in
[cli-reference.md](cli-reference.md). The root commands are the surface you speak and
type at; `scripts/` is the machinery underneath them — the controller that decides what
a spoken sentence means, the hooks that let a coding agent talk back, the installers
that put units and hotkeys on your host, and the evaluation harnesses used to tune the
speech stack.

Forty-seven files live here, in four categories:

- **User-facing command** — you run these yourself, from a shell.
- **Internal helper** — invoked by other scripts, systemd units, or agent hooks. You
  will read them when debugging, but rarely call them by hand.
- **Installer** — writes files outside the repo. Everything these create is enumerated
  below, because on someone else's machine that is the part that matters.
- **Dev and eval tool** — validation suites, benchmarks, and the speech-to-text
  evaluation harness. None of them are needed to *run* Ignis.

Almost every script resolves the repository through a `REPO_DIR` constant baked in at
the top of the file rather than deriving it from `$0`. If you cloned this repo anywhere
other than the original location, see
[installation.md § path relocation](installation.md#path-relocation) — that is a
one-time rewrite you must do before anything works. The three exceptions are
`bench-voice.sh` (`IGNIS_REPO_DIR`), `stt-eval-engines.py` (`IGNIS_REPO`), and
`record-eval-set.sh`, which is the only script that derives the repo root from its own
path.

Configuration values referenced throughout are catalogued in
[configuration.md](configuration.md); when something is installed but silent, start at
[troubleshooting.md](troubleshooting.md).

---

## Index

| Script | Category | Purpose |
|---|---|---|
| [`ignis-ctl.py`](#ignis-ctlpy) | User-facing / helper | The controller core: route a spoken command to an op, bind it, execute it, speak the reply |
| [`ignis_ops.py`](#ignis_opspy) | Helper | **The command layer**: the twenty ops every caller executes, their argument schemas, guards and confirmations (importable library, stdlib only) |
| [`ignis_agents.py`](#ignis_agentspy) | Helper | The one reader for the job and registry records, and the browser board's snapshot (importable library) |
| [`ignis_memory.py`](#ignis_memorypy) | User-facing / helper | Working, long-term and archival memory, plus the nightly consolidation "dream" |
| [`dbox.sh`](#dboxsh) | User-facing | Lifecycle of the `tts-amd` distrobox container |
| [`ollama.sh`](#ollamash) | User-facing | Install and supervise Ollama |
| [`ignis-gamemode.sh`](#ignis-gamemodesh) | User-facing | Hand the GPU to a game, then hand it back |
| [`fix-blue-mic.sh`](#fix-blue-micsh) | User-facing | Revive a wedged Blue USB microphone without replugging it |
| [`ignis-handsfree.py`](#ignis-handsfreepy) | Helper | Always-on wake-word and VAD conversation daemon |
| [`ignis-web.py`](#ignis-webpy) | Helper | Browser front-end server — session registry, presence gate, VAD segmentation, speech queue |
| [`ignis_segment.py`](#ignis_segmentpy) | Helper | VAD hysteresis segmenter, shared by `ignis-web.py` (importable library) |
| [`ignis-job.sh`](#ignis-jobsh) | Helper | Run one dispatched agent job to completion |
| [`ignis-remind.sh`](#ignis-remindsh) | Helper | Fire one scheduled reminder |
| [`ignis_noise.py`](#ignis_noisepy) | Helper | Shared media and hallucination heuristic (importable library) |
| [`agent-registry.sh`](#agent-registrysh) | Helper | Machine-wide JSON registry of coding-agent sessions |
| [`claude-stop-hook.sh`](#claude-stop-hooksh) | Helper | Claude Code `Stop` hook: speak the reply, update the registry, relay the inbox |
| [`claude-notification-hook.sh`](#claude-notification-hooksh) | Helper | Claude Code `Notification` hook: mark the session as blocked and speak the prompt |
| [`claude-session-hook.sh`](#claude-session-hooksh) | Helper | Claude Code `SessionStart`/`SessionEnd` hook: registry bookkeeping |
| [`llm.sh`](#llmsh) | Helper | Sourced library: one cloud LLM call, one local LLM call |
| [`duck.sh`](#ducksh) | Helper | Refcounted ducking of every other audio stream |
| [`hush.sh`](#hushsh) | Helper | Barge-in: kill the current utterance and bump the speech epoch |
| [`notify-phone.sh`](#notify-phonesh) | Helper | Push a notification to your phone via KDE Connect, falling back to ntfy |
| [`opencode-health.sh`](#opencode-healthsh) | Helper | Watchdog that restarts a slow or wedged OpenCode server |
| [`init-container.sh`](#init-containersh) | Installer | apt base layer inside the container |
| [`install-rocm.sh`](#install-rocmsh) | Installer | ROCm and ROCm PyTorch inside the container |
| [`install-voice.sh`](#install-voicesh) | Installer | Claude hooks, OpenCode plugin, ydotoold, KDE hotkeys, state directories |
| [`install-voicestack-service.sh`](#install-voicestack-servicesh) | Installer | `ignis-voicestack.service` — bring the model stack up at login |
| [`install-handsfree.sh`](#install-handsfreesh) | Installer | `ignis-handsfree.service` |
| [`install-web-service.sh`](#install-web-servicesh) | Installer | `ignis-web.service` — the browser front-end, installed by `install.sh` |
| [`install-opencode-service.sh`](#install-opencode-servicesh) | Installer | `opencode-server.service` plus its health timer |
| [`install-dream-timer.sh`](#install-dream-timersh) | Installer | `ignis-dream.timer` — nightly memory consolidation |
| [`install-bench-timer.sh`](#install-bench-timersh) | Installer | `ignis-bench.timer` — hourly latency benchmark |
| [`validate-voice.sh`](#validate-voicesh) | Dev and eval | End-to-end validation of the voice ↔ coding-agent pipeline |
| [`validate-ignis.sh`](#validate-ignissh) | Dev and eval | Automated validation of the Ignis controller |
| [`bench-voice.sh`](#bench-voicesh) | Dev and eval | Stage-by-stage latency benchmark of the whole pipeline |
| [`ignis-listen-eval.py`](#ignis-listen-evalpy) | Dev and eval | Speak generated commands at Ignis; assert the op he would run |
| [`ignis-speak-eval.py`](#ignis-speak-evalpy) | Dev and eval | Render Ignis's speech through the live daemon; judge words and loudness |
| [`stt-eval.py`](#stt-evalpy) | Dev and eval | Compare faster-whisper model sizes on this vocabulary |
| [`stt-eval-engines.py`](#stt-eval-enginespy) | Dev and eval | Compare whisper against sherpa-onnx Parakeet |
| [`stt-eval-sentences.txt`](#stt-eval-sentencestxt) | Dev and eval | The eval corpus, shared by the harnesses and the recorder |
| [`record-eval-set.sh`](#record-eval-setsh) | Dev and eval | Guided recording of the eval corpus in your own voice |
| [`stt-mine.py`](#stt-minepy) | Dev and eval | Mine transcription history for mishears and hotword candidates |
| [`run-v8-pipeline.sh`](#fine-tuning-pipelines) | Dev and eval | Voice fine-tune pipeline, v8 generations |
| [`run-v8-probe.sh`](#fine-tuning-pipelines) | Dev and eval | Prompt-format A/B probe for the v8 pipeline |
| [`run-v11-pipeline.sh`](#fine-tuning-pipelines) | Dev and eval | Voice fine-tune pipeline, v11 generation |

---

# User-facing commands

## `ignis-ctl.py`

The controller core, and by a wide margin the largest file in the directory. It takes a
freely phrased command — spoken or typed — decides which **op** of the command layer it
expresses, binds that op's exact arguments, executes it, and speaks the result. The
`ignis` command in the repo root is a thin shell around it; see
[`ignis`](cli-reference.md#ignis).

The shape of one command, and the line that matters is the arrow in the middle:

```
gates -> clarify -> route(op, spoken) -> bind(args) -> execute() -> phrase() -> speak
         \_____________ may guess _____________/       \____ decides nothing ____/
```

Routing runs as a cascade. A smart local model is asked first, a small local model is
the quick fallback, and a cloud model is the last resort. The point of the cascade is
that the common cases ("status report", "tell Claude to fix the tests") never leave the
machine, so they answer in the time it takes to speak them. What the model returns is an
**op name and a handful of spoken descriptions** — "task three", "in twenty minutes",
"tts amd" — never an identity. It cannot express one: the schema it answers is generated
from `ignis_ops.catalog("voice")` and the registry refuses at import to let a spoken slot
share a name with an exactly-typed argument. `bind()` turns "task three" into
`{"job_id": 42}` and is the only thing in the file that guesses; `execute()` is in
`scripts/ignis_ops.py` and guesses about nothing. Contract:
[`command-protocol.md`](command-protocol.md).

`INTENTS` survives as a **label** on the routed dict — status, dispatch, send, read,
stop, diff, reminder, reminders, undo, projects, voicemode, silence, chat and confirm —
so every existing reader of `route()`'s output keeps working. Nothing dispatches on it;
`INTENT_OPS` derives it from the op, so it cannot disagree with what actually ran.

**The subcommand table below is generated** — from `VERBS`, the same table `main()`
dispatches on and `usage()` renders. Do not hand-edit it; run `ignis-ctl.py help` and
copy, and `docs-name-every-verb-and-op` in `validate-ignis.sh` fails if a verb exists
that is not listed here. It was hand-maintained until 2026-08-07 and omitted eight of
twenty-two verbs while describing a ninth backwards (`command-protocol.md` §6, drift #12
and #14).

| Subcommand | What it does |
|---|---|
| `handle <command>` | route + execute + speak; prints the reply |
| `route <command>` | print the routed intent as JSON (no execution) |
| `op <name> [--json '{…}'\|--arg k=v] [--confirm <id>] [--speak]` | execute one op; prints the envelope. Exit 0 ok / 2 refused / 1 usage |
| `ops [--for=cli\|ui\|voice]` | the op catalogue as JSON, filtered to one caller's view |
| `plan <utterance>` | route and bind without executing; prints the exact invocation |
| `dispatch --agent A --project P --instruction I` | start a task directly (--elevated is unread here; use `op`) |
| `stop-job <target words>` | stop a task by FUZZY target — the spoken path, and it guesses |
| `diff <target>` | say what a task changed on disk (from git) |
| `undo <target>` | arm an undo of a task's working-tree changes |
| `send <target> <text>` | relay to a task or session directly |
| `read <target>` | read back what a task or session last said |
| `status-facts` | the facts a status report is composed from |
| `jobs` | every job record as JSON |
| `status` | print (and speak) the composed status report |

Debug and validation only — bind/phrase helpers, not ops, and they get a help section
rather than a catalogue entry:

| Subcommand | What it does |
|---|---|
| `parse-when <phrase>` | resolve a spoken delay to seconds, or -1 |
| `clarify <command>` | the clarifier's verdict as JSON |
| `clarify-prompt <command>` | exactly what clarify would send a cloud model, with no LLM call |
| `resolve [<target>]` | which task a fuzzy target resolves to |
| `ack <command>` | compose (and speak) an acknowledgement |

> `stop-job` takes a **fuzzy target, not an id**, and that is not a typo in the table.
> `ignis-ctl.py stop-job 7` with no task 7 on record stops whichever job scores highest,
> which is right for a spoken "stop the clock task" and catastrophic for a button. The
> exact route is `op job.stop --json '{"job_id":7}'`, which answers `no_such_job` and
> stops nothing. `validate-ignis.sh` asserts both halves, because the contrast is the
> guarantee.

Three verbs were **deleted** on 2026-08-07 after a machine-wide search found no caller
for any of them: `stop-job-id` and `focus-job` (the browser board reached them by
spawning this file and now executes `job.stop`/`job.focus` in its own process) and
`reminders`. Use `op job.stop`, `op job.focus`, and `op reminder.list` / `op
reminder.cancel`. Two more, `confirm-id` and `pending-id`, went with the `pending.json`
singleton earlier the same day.

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_AGENTS_DIR` | `<repo>/.voice/agents` | Redirects all mutable controller state — jobs, conversation context, focus, armed confirmations, memory, inbox. This is how the validation suite sandboxes itself. |
| `IGNIS_REGISTRY_ROOT` | `<repo>/.voice/agents` | Redirects the machine-wide session registry — records, privacy marks, locks, `retired/`, `inbox/`. Separate from `IGNIS_AGENTS_DIR` on purpose (see the note below), and read by `agent-registry.sh` itself rather than passed as a flag, so the Claude hooks inherit it through the environment. |
| `OLLAMA_URL` | `http://localhost:8000` | Base URL of the local Ollama instance |
| `LOCAL_LLM_MODEL` | `llama3.2:3b` | The quick local fallback router |
| `IGNIS_SMART_MODEL` | `hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:Q4_K_M` | The smart local model used for clarification, routing and prose |
| `IGNIS_SMART_NUM_GPU` | `24` | Ollama `num_gpu` for the smart model |
| `IGNIS_CLARIFY_MODEL` | `zai-coding-plan/glm-5.1` | Cloud fallback for clarify, status and chat |
| ~~`IGNIS_CONFIRM_CONF`~~ | — | **Removed 2026-08-07.** It set a confidence bar for a spoken "yes" to clear a pending elevated action. Confirmation is now button-only — voice is refused at any confidence — so the knob no longer exists, and re-adding one would be a second, weaker route into the redeem. There is exactly one such route now: re-running the armed op with its token (`op <name> --confirm <id>`, or `{"t":"op", …, "confirm": …}` from the page). Read the `CONFIRMISH` note at `ignis-ctl.py:101` before touching any of it. |
| `IGNIS_STT_CONF` | unset | This utterance's average log-probability; overrides what is on disk |
| `IGNIS_STT_COMP` | unset | This utterance's compression ratio |
| `IGNIS_STT_NO_SPEECH` | unset | This utterance's no-speech probability |
| `IGNIS_NO_SPEAK` | unset | Any truthy value suppresses speech entirely and logs instead |
| `IGNIS_DISPATCH_DEFAULT` | empty | Project used when a dispatch names none; empty means Ignis asks |

Because the controller imports `ignis_noise.py` and `ignis_memory.py`, it also inherits
every variable those read.

State it owns, all under `IGNIS_AGENTS_DIR` unless noted: `jobs/`, `context.jsonl`,
`clarify-pending.json`, `confirm/<id>.json` (one file per armed confirmation — the
`pending.json` singleton it replaced was deleted on 2026-08-07), `focus.json`,
`reminders.jsonl`, `inbox/`, and `memory/last-status.json`.
Every one of those writes goes through `scripts/ignis_ops.py`, tmp file plus
`os.replace`, never `O_TRUNC` — this disk is ntfs3 and two concurrent truncating writers
have wedged it. Outside that root it reads `<repo>/.voice/stt-last.json` and
`<repo>/.voice/speak-epoch`, writes `<repo>/.voice/ignis.log` (rotated by rename at
2 MB), and reads the project list from `~/.config/voicemode/projects`. It shells out to
`llm.sh`, `agentspeak`, `ignis-job.sh`, `agent-registry.sh`, `ignis-remind.sh`,
`voicemode`, `hush.sh`, **`git`** (`job.diff` and `job.undo` are built on it) and
**`systemctl --user`** (`reminder.cancel` stops the unit), and creates transient
`ignis-reminder-<ms>` timer and service units through `systemd-run --user --collect`.

> `IGNIS_SMART_NUM_GPU` here and `LOCAL_LLM_NUM_GPU` in `llm.sh` must hold the same
> value. They are separate variables that end up as the same Ollama parameter, and
> Ollama treats a differing `num_gpu` as a different model instance: mismatched, it
> reloads a nineteen-gigabyte model on every single call, and on a sixteen-gigabyte
> card that eviction takes the text-to-speech model with it.
>
> The agent registry directory is deliberately *not* redirected by
> `IGNIS_AGENTS_DIR`. The registry is machine-wide — it describes agent sessions that
> exist regardless of which Ignis instance is asking — so redirecting the controller's
> own state must not silently move it. **`IGNIS_REGISTRY_ROOT` is the variable that does
> redirect it**, read by `agent-registry.sh` itself so the Claude hooks inherit it
> through the environment. Both validation suites set it, and that is why they can write
> privacy marks and run the destructive registry cases (prune, private-reap, twenty-way
> concurrent upsert) at all. Until 2026-08-07 they wrote test records into the *live*
> registry and deleted them again by hand, so a suite that died in between left debris
> in the real panel.

## `ignis_ops.py`

**The command layer.** One module, imported by everyone, copied by no one: it is to
*mutation* what `ignis_agents.py` is to *reading*. Every state change on this machine —
from a click on the browser board, from a spoken sentence, from a shell — goes through
`ignis_ops.execute(op, args, ctx)`, and nothing else does. The full contract is
[`command-protocol.md`](command-protocol.md); the rationale is
[`command-layer.md`](command-layer.md). This is the summary.

It is a **library, not a command** — there is no `main()`. Reach it through
`ignis-ctl.py op <name>` from a shell, `{"t":"op"}` from the page, or an import.

**Stdlib only, and that is load-bearing.** `ignis-web.py` runs on the project venv and
`ignis-ctl.py` on the system python. A module with a dependency could not be imported by
both, and the boundary between those two processes would still be a subprocess spawn per
click. Do not add an import here that is not in the standard library.

Five properties define an op, and each one fixes something that used to be true:

1. **Exact identities only.** `job_id` is an integer, `session` is a `{kind, id}` pair,
   `project_dir` is a path. No free-text target crosses the boundary, an unknown id is
   an error rather than a fallback, and a job offered where a session is expected is
   refused. The fuzzy resolvers still exist — they have to, for speech — but they live
   in `bind()` in `ignis-ctl.py`, in *front* of `execute()`.
2. **A structured result, never prose.** `{"ok", "op", "data"|"error"}`. The page
   renders it, the CLI prints it, tests assert on it, `phrase()` speaks it.
3. **No speech, no printing, no LLM inside an op.** Speaking is the caller's decision.
4. **Guards live here**: privacy (failing closed), the permission class, the never-
   silently-default-the-project rule. One place, applying to voice and click alike.
5. **Introspectable.** The registry renders to JSON Schema, and the router's op
   catalogue, the page's controls, the CLI's help and this document's tables are all
   generated from it.

**The catalogue is generated** — `ignis-ctl.py ops` prints it as JSON, and this table is
that output. `docs-name-every-verb-and-op` in `validate-ignis.sh` fails if an op exists
that is not named here.

| Op | Required args | Optional | Mutates | Confirm | Callers |
|---|---|---|---|---|---|
| `agents.snapshot` | — | — | no | none | cli/ui |
| `confirm.redeem` | `id` | `args`, `op` | yes | none | cli/ui |
| `job.diff` | `job_id` | — | no | none | cli/ui/voice |
| `job.dispatch` | `instruction` | `agent`, `elevated`, `project_dir` | yes | token — when the task asks for full permissions | cli/ui/voice |
| `job.focus` | `job_id` | — | yes | none | cli/ui |
| `job.read` | `job_id` | — | no | none | cli/ui/voice |
| `job.send` | `instruction`, `job_id` | `elevated` | yes | token — when the follow-up asks for full permissions | cli/ui/voice |
| `job.stop` | `job_id` | — | yes | none at the op layer; the **board** arms one | cli/ui/voice |
| `job.undo` | `job_id` | — | yes | token, always | cli/ui/voice |
| `projects.list` | — | — | no | none | cli/ui/voice |
| `reminder.cancel` | `units` | — | yes | none | cli/ui/voice |
| `reminder.create` | `seconds` | `text` | yes | none | cli/ui/voice |
| `reminder.list` | — | — | no | none | cli/ui/voice |
| `session.dismiss` | `session` | — | yes | token, always | cli/ui |
| `session.private` | `on`, `session` | — | yes | token — when turning privacy off | cli/ui |
| `session.read` | `session` | — | no | none | cli/ui/voice |
| `session.send` | `instruction`, `session` | — | yes | none | cli/ui/voice |
| `speech.cancel` | — | — | yes | none | cli/ui/voice |
| `status.facts` | — | `project_dir` | no | none | cli/ui/voice |
| `voicemode.set` | `on` | — | yes | none | cli/ui/voice |

`confirm.redeem` is **`voice=False`**, and that is the invariant the whole confirmation
design rests on: the router's schema is generated from `catalog("voice")`, so the model
has no word for it, and `execute()` checks the same declaration, so a caller that never
read the catalogue is refused too. **Voice arms and never redeems.** Redeeming is
re-running the armed op with its token — the token is a hash of `(op, args, captured,
expires)`, which no utterance can produce. `confirm.redeem` exists for a caller holding
only an id, and it delegates to that same route rather than re-implementing it.

`agents.snapshot` has one documented exception: the browser server calls
`ignis_agents.snapshot()` directly on its 4-second poll rather than through the op
layer, because a passive render is not an execution and a process spawn per tick buys
nothing.

Confirm records live at `<IGNIS_AGENTS_DIR>/confirm/<id>.json`, one file per armed
confirmation, on disk so that a server restart cannot disarm one the user is holding.
Every write in this module is tmp file plus `os.replace`, and every lock open is
append-mode: the disk is ntfs3 and concurrent `O_TRUNC` has wedged it twice.

## `ignis_agents.py`

The one reader for the job records and the session registry, and the source of the
browser board's snapshot. `ignis-ctl.py`'s `load_registry`/`load_jobs` delegate here,
`ignis-web.py` imports it, and `ignis_ops.py` reads through it — an op never
re-implements a reader. `is_private()` lives here and **fails closed**: a session that
cannot be named is treated as private, because every caller is about to act on it.

A library, not a command. It reads `IGNIS_AGENTS_DIR` for jobs and `IGNIS_REGISTRY_ROOT`
for registry records, and writes nothing.

## `ignis_memory.py`

Three-tier memory plus the nightly consolidation pass. Working memory is the recent
conversation, long-term memory is a compact fact store kept under a character budget,
and the archive holds everything that aged out. The "dream" is the consolidation run: it
reads the day's context, asks a model what is worth keeping, rewrites long-term memory,
and files the rest. It is both a library imported by the controller and a command in its
own right.

| Subcommand | What it does |
|---|---|
| `dream` | Full consolidation pass — the nightly job |
| `render` | Print the memory block as the controller would inject it |
| `recall "<query>"` | Semantic search over long-term and archival facts |
| `compact` | Trim working memory without calling any model |
| `status` | Print sizes and timestamps as JSON |

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_AGENTS_DIR` | `<repo>/.voice/agents` | State root; memory lives in `<dir>/memory` |
| `IGNIS_DREAM_MODEL` | `zai-coding-plan/glm-5.1` | Cloud model that performs consolidation |
| `IGNIS_DREAM_TIMEOUT` | `300` | Seconds before the cloud call is abandoned |
| `IGNIS_DREAM_RETRIES` | `1` | Retries for the cloud call |
| `IGNIS_EMBED_MODEL` | `nomic-embed-text` | Ollama embedding model used by `recall` |
| `OLLAMA_URL` | `http://localhost:8000` | Embedding endpoint |

Under `<agents-dir>/memory` it maintains `long-term.json`, `state.json`,
`facts-emb.jsonl`, and an `archive/` holding `facts.jsonl`, one dated Markdown dream
report per run, and raw daily context under `archive/raw/`. It reads
`<agents-dir>/context.jsonl`, logs to `<repo>/.voice/ignis.log`, calls `llm.sh` for the
consolidation itself, and runs `stt-mine.py --days 1 --json` so that the day's mishears
feed into what it remembers.

The budgets are compiled-in constants rather than environment variables: long-term
memory is capped at 3500 characters, facts age out after 14 days, become stale at 45,
working memory keeps 30 entries, and the recent window is two hours.

> `recall` and `dream` both need `nomic-embed-text` pulled into Ollama. Without it,
> recall degrades to whatever non-semantic matching remains, which is much worse than it
> looks in casual testing.

## `dbox.sh`

Lifecycle management for `tts-amd`, the Ubuntu 22.04 distrobox container where the GPU
work happens. Model inference needs a ROCm userspace that is easier to pin in a
container than on the host, so text-to-speech, speech-to-text and the fine-tuning
pipelines all run inside it while the orchestration stays outside.

| Subcommand | What it does |
|---|---|
| `create` | Create the container if it does not exist |
| `enter` | Interactive shell inside it — also the default with no arguments |
| `run <cmd...>` | Run one command inside it and exit |
| `stop` | Stop the container |
| `rm` | Remove it |
| `rebuild` | Remove and recreate |
| `status` | Report whether it exists and is running |

`create`, `enter` and `run` all auto-create and auto-start the container, so you rarely
need `create` explicitly. The container is given `--device=/dev/kfd` and
`--device=/dev/dri` for GPU access, the repository is bind-mounted at the same path it
occupies on the host, and `--init-hooks` runs [`init-container.sh`](#init-containersh)
on first creation. It reads no environment variables and needs `distrobox` and `podman`
on the host.

> The repo is mounted at an identical path inside and outside the container. That is
> what lets a host script pass an absolute path straight into a container command
> without translation, and it is why relocating the repo means editing the path in one
> place per script rather than maintaining a mapping.

## `ollama.sh`

Installs and supervises Ollama, which runs on the host — not in the container — and
listens on port 8000.

| Subcommand | What it does |
|---|---|
| `install` | Download and install the Ollama binary and its ROCm libraries into `$HOME` |
| `pull <model>` | Pull an Ollama model; the argument is required |
| `fix-torch` | Reinstall the ROCm PyTorch wheels into the project virtualenv |
| `start` / `stop` / `restart` | Bring the server up, down, or round |
| `status` | Report whether it is up, on which port, and which device it inferences on |
| `start-ollama` / `stop-ollama` | The same, without the surrounding banner |
| `unload` | Evict loaded models from VRAM without stopping the server |
| `logs ollama` | Tail the Ollama log |

It reads no environment variables, but it sets several for every Ollama invocation:
`OLLAMA_HOST` pointing at port 8000, `OLLAMA_KEEP_ALIVE=24h` so models stay resident,
and `env -u HSA_OVERRIDE_GFX_VERSION -u HIP_VISIBLE_DEVICES` to strip two overrides that
other ROCm tooling on the same machine wants but that confuse this Ollama build's
runtime.

`install` downloads the standard and ROCm Ollama tarballs from GitHub, extracts both
into `~/.ollama`, copies the binary to `~/.local/bin/ollama`, and creates a
`~/.local/lib/ollama/ollama` symlink pointing back into `~/.ollama`. The server logs to
`/tmp/ollama-server.log`.

> Ollama listens on **8000**, not its default 11434. Everything in this repo assumes
> that, so a stock Ollama started by some other means will not be found.
>
> `OLLAMA_KEEP_ALIVE=24h` is what makes spoken replies fast, and also what makes the GPU
> unavailable to anything else. That trade is exactly what
> [`ignis-gamemode.sh`](#ignis-gamemodesh) exists to flip.

## `ignis-gamemode.sh`

Pauses Ignis and frees VRAM for a game, then restores precisely the state that was there
before. Without this you get two problems at once: every model is resident so the game
gets a starved GPU, and game audio through the room microphone is exactly the kind of
media chatter the noise gates were built to reject.

| Subcommand | What it does |
|---|---|
| `on` | Record current state, then tear the stack down |
| `off` | Restore the recorded state and warm the smart model back up |
| `toggle` | `off` if game mode is active, `on` otherwise |
| `status` | Report whether game mode is active — the default with no arguments |

Turning it on writes `<repo>/.voice/gamemode.state` containing a timestamp and whether
the hands-free service and voicemode were enabled, stops `ignis-handsfree.service`, runs
`voicemode off`, stops every loaded Ollama model, and kills the SNAC decoder daemon.
Turning it off reverses each of those and warms the smart model through `llm.sh` so the
first spoken command afterwards is not a cold load. Like `ollama.sh`, it unsets
`HSA_OVERRIDE_GFX_VERSION` and `HIP_VISIBLE_DEVICES` and pins `OLLAMA_HOST` for every
Ollama call.

> `ignis-bench.service` carries an `ExecCondition` that skips the run whenever
> `gamemode.state` exists, so the hourly benchmark does not fight your game for the GPU.
> If you tear down game mode by hand instead of through this script, delete that file or
> the benchmark stays permanently skipped.

## `fix-blue-mic.sh`

Revives a Blue USB microphone (`046d:0ab7`) that has enumerated cleanly but is
delivering digital silence. The device comes up looking healthy after a warm boot while
its converter produces nothing but zeros, and the only cure is re-enumeration. This
script tries re-enumeration methods from gentlest to strongest, verifying live capture
after each one, and reports the first that worked. It must be run as root.

```bash
sudo scripts/fix-blue-mic.sh            # try every method in order, stop at the first success
sudo scripts/fix-blue-mic.sh portcycle  # try exactly one method
```

The methods, in the order the default run attempts them, are `portcycle`, `uhubctl`,
`rebind`, `authorized`, `ioctl` and `reenumerate`; `longcycle` is also accepted but only
when named explicitly. `longcycle` and `uhubctl` need the `uhubctl` binary installed;
the rest use only sysfs and ioctls.

| Variable | Default | Effect |
|---|---|---|
| `SUDO_USER` | a hardcoded username | The desktop user whose PipeWire session is used to verify capture. `sudo` sets this for you; the fallback is the original author's login name and is worth editing. |

It manipulates `/sys/bus/usb/devices`, the bind and unbind files of the `snd-usb-audio`
and `usb` drivers, and `/dev/bus/usb`, reads capture state from
`/proc/asound/card*/pcm0c/sub0/status`, and records a short test WAV under `/tmp`.
Verification runs as the desktop user through `runuser` so it can reach that user's
PipeWire socket in `/run/user/<uid>`.

> An `EXIT` trap re-enables any hub port the script disabled, so an interrupted run does
> not leave a USB port switched off. Interrupting it is safe; killing it with `SIGKILL`
> is not.
>
> The permanent fix is firmware-side, not software-side — see
> [troubleshooting.md](troubleshooting.md). This script is the workaround you run when
> the microphone is dead and you do not want to crawl behind the desk.

---

# Internal helpers

## `ignis-handsfree.py`

The always-on listener, formerly running as `ignis-handsfree.service` — retired
2026-08-07 (`disable`d and stopped) in favor of the browser front-end; the script,
install path and this description remain for reference. Silero voice
activity detection segments the microphone stream, each segment goes to the
speech-to-text daemon, a fuzzy match looks for "Ignis" (optionally followed directly by a
command), and a match opens a hot-microphone conversation loop with follow-up windows,
media-noise gates and acoustic barge-in.

It takes no arguments; run it through `ignis --handsfree` or the unit. It needs the
project virtualenv at `.venv` for its Python, because it depends on numpy and on the
Silero model that ships with faster-whisper.

| Variable | Default | Effect |
|---|---|---|
| `HANDSFREE_DEVICE` | the echo-cancel source when AEC is up, otherwise the default PulseAudio source | Capture device passed to `parecord` |
| `HANDSFREE_LOG` | `<repo>/.voice/handsfree.log` | Log path, rotated by rename at 2 MB |
| `HANDSFREE_NO_ACK` | unset | `1` suppresses the spoken acknowledgement after a wake |
| `IGNIS_AEC` | unset | `0` skips loading echo cancellation, which also disables voice barge-in |
| `IGNIS_CMD_SIL_MS` | `1400` | Milliseconds of silence that close a command segment |
| `IGNIS_CONV_IDLE_S` | `90` | Seconds of idleness that end a conversation |
| `IGNIS_NOISE_STREAK` | `3` | Consecutive noise segments that end a conversation |
| `IGNIS_MEDIA_WAKE_CONF` | `-0.6` | Confidence ceiling below which a wake is demoted rather than honoured |
| `IGNIS_MEDIA_WINDOW` | `120` | Seconds over which media chatter is counted |
| `IGNIS_MEDIA_CHATTER_MIN` | `3` | Chatter events within the window that mean media is playing |
| `IGNIS_AGENTS_DIR` | inherited | Passed straight through to the controller |

For each command it dispatches, it sets `IGNIS_STT_CONF`, `IGNIS_STT_COMP` and
`IGNIS_STT_NO_SPEECH` in the controller's environment, so the controller judges
confidence on this specific utterance rather than on whatever was last written to disk.
When echo cancellation loads it also exports `PULSE_SINK=ignis_aec_sink`.

Barge-in works by loading PipeWire's `module-echo-cancel` at runtime with the source and
sink named `ignis_aec_source` and `ignis_aec_sink`, and with
`analog_gain_control=0 digital_gain_control=0 extended_filter=1 delay_agnostic=1`.
`delay_agnostic` is there because output routed to a television arrives back at the
microphone with a latency the canceller cannot assume is fixed.

It reads acknowledgement WAVs and writes temporary segment WAVs under
`<repo>/.voice/handsfree/`, talks to the speech-to-text daemon on
`<repo>/orpheus/.stt.sock`, probes `<repo>/.voice/speak.lock` to know when Ignis is
talking, and shells out to `transcribe`, `ignis-ctl.py`, `hush.sh`, `duck.sh` and
`notify-phone.sh`.

> The echo-cancel module is loaded into the running PipeWire graph. Restarting PipeWire
> without also restarting WirePlumber leaves the graph silent, and the canceller has to
> be reloaded either way — restart the service, not the audio stack.

## `ignis-web.py`

The server behind the browser front-end (`docs/web-migration.md`, `docs/web-protocol.md`)
— a FastAPI/uvicorn app that gives a web page the microphone and speakers instead of
PipeWire and the desktop listener. It is a **front-end swap, not a rewrite**: it talks to
the same two daemon sockets `orpheus/speak.py` and `orpheus/transcribe.py` already expose,
and reuses the hands-free listener's VAD state machine via
[`ignis_segment.py`](#ignis_segmentpy) rather than reimplementing it.

**Status: acoustically validated (2026-08-07).** Mic in, transcript out, reply audible in
a tab, and — the biggest open risk going in — the browser's own echo cancellation was
confirmed with a real talk-over-him test in the room to correctly replace PipeWire's
hand-tuned `module-echo-cancel`, with no double-processing regression (`docs/web-migration.md`
§5.1). The mechanism: the browser captures the **raw** Blue mic, not `ignis_aec_source`,
so only the browser's own AEC touches the signal. `ignis-handsfree.service` has been
retired — `disable`d and stopped — and PipeWire's `module-echo-cancel` is now orphaned
(nothing reloads it after a reboot; it is not in this path).

```bash
.venv/bin/python scripts/ignis-web.py                  # foreground, 127.0.0.1:8787
.venv/bin/python scripts/ignis-web.py --print-token     # print the session token, exit
scripts/install-web-service.sh                          # install as ignis-web.service
```

It runs on the **host**, under the project `.venv` — the same arrangement
`ignis-handsfree.py` already uses — because it needs numpy and silero for the VAD and must
reach both Unix sockets directly. `python3` alone will not work; it depends on `fastapi`,
`uvicorn` and `websockets` (`requirements/runtime.txt`).

| Flag | Effect | Default |
|---|---|---|
| `--host` | Bind address | `127.0.0.1` (`IGNIS_WEB_HOST`) |
| `--port` | Bind port | `8787` (`IGNIS_WEB_PORT`) |
| `--print-token` | Print the session token from `~/.config/voicemode/web-token` and exit | — |

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_WEB_HOST` / `IGNIS_WEB_PORT` | `127.0.0.1` / `8787` | Bind address. Binding anything other than loopback logs a warning at startup rather than refusing — this server can dispatch coding agents, so leaving loopback is meant to be a deliberate act, not an accident |
| `IGNIS_WEB_ORIGINS` | unset | Comma-separated extra allowed `Origin` values, on top of `http://localhost:8787` / `http://127.0.0.1:8787` |
| `IGNIS_WEB_HOSTS` | unset | Comma-separated extra allowed `Host` header values, same idea |
| `IGNIS_WEB_LOG` | `.voice/web.log` | Log path, rotated by rename at 2 MB |
| `IGNIS_WEB_LEAD` | `0.25` | Seconds of playback lead the server paces TTS sends to, keeping the client's ring buffer near the 150 ms barge-in target |
| `IGNIS_WEB_DUCK` | `1` | Set `0` to stop ducking other PC audio while the browser speaks |
| `IGNIS_WEB_IDLE_DEAD` | `75` | Seconds of client silence (no ping, no audio) before the reaper closes a session |
| `IGNIS_AGENTS_DIR` | `<repo>/.voice/agents` | Job/registry root; `confirm/` under it is the armed-confirmation store the page renders and redeems |
| `STT_ENGINE` | `whisper` | Reported to the page in the `hello` message so it can label confidence correctly |

What it owns, in brief (full contract in `docs/web-protocol.md`): a session registry
keyed by connection, newest-tab-owns-the-mic semantics, an `asyncio.Queue` speech worker
that replaces `agentspeak`'s `flock` for anything routed through it, and the presence flag
(`~/.config/voicemode/enabled`) it creates on first connect and removes on last
disconnect. It writes STT scratch WAVs to `/dev/shm/ignis-web/` — tmpfs, deliberately never
this disk, for the same ntfs3 reason logs here rotate by rename (see
[design rule 1](architecture.md#11-design-rules-that-are-load-bearing)) — and unlinks each
one immediately after the STT round-trip. It starts the SNAC and STT daemons on demand
exactly the way `_speak_raw` and `transcribe` already do, and shells out to
`scripts/ignis-ctl.py handle` in a thread pool, never on the event loop — the controller
speaks its own reply by POSTing back to this same server's `/speak`, so awaiting it inline
would deadlock the server against its own child.

> `POST /speak` answers `200 {"queued":false}` when nobody is connected — it does not wait
> for a tab. That is *why* `_speak_raw`'s web-sink probe (see
> [cli-reference.md](cli-reference.md#_speak_raw)) can silently swallow speech: the server
> being up is not the same thing as anyone being able to hear it.
>
> The three known, documented gaps (`docs/web-protocol.md` §8): a demoted (read-only) tab
> in a multi-tab session has no state field telling it to grey itself out; an
> announcement or reminder with no tab open is dropped, not queued for the next connect;
> and closing the last tab does not free the ~14 GB of VRAM the voice models hold — no
> unload-on-disconnect yet.

## `ignis_segment.py`

A library, not an executable — the VAD hysteresis state machine, extracted verbatim from
`ignis-handsfree.py`'s `Listener.capture_segment` so `ignis-web.py` can drive it from
pushed WebSocket chunks instead of a pulled `parecord` stream, without a second
implementation of tuning that cost real evenings to get right (preroll length, silence
hysteresis, the min-segment retry). It knows nothing about mics, sockets, AEC or barge-in
policy — the caller feeds it 512-sample int16 chunks and reacts to the events it returns.

```python
from ignis_segment import Segmenter, SR, CHUNK   # SR=16000, CHUNK=512 (32 ms)
seg = Segmenter(sil_ms=1400, max_s=25.0, vad=preloaded_silero_or_None)
for event in seg.feed(chunk):        # chunk: int16 ndarray of exactly CHUNK samples
    ...                              # {"event": "speech_start"} | {"event": "segment", "samples": ..., "duration": ...}
seg.reset()                          # drop buffered state, e.g. on barge-in flush
```

Constants (`SPEECH_ON=0.60`, `SPEECH_OFF=0.35`, `PREROLL_FRAMES=16` — 512 ms,
`MIN_SEG_S=0.35`) are copied verbatim from `ignis-handsfree.py` and must not drift between
the two call sites — see [`ignis_noise.py`](#ignis_noisepy) for the same rule applied to
the noise heuristic. `speech_start` fires on the onset frame, not when the segment closes,
because it is what drives barge-in on the web path. Full contract: `docs/web-protocol.md`
§4.

## `ignis-job.sh`

Runs exactly one dispatched agent job to completion. The controller writes a job JSON
file and hands the path here; this script invokes the agent, updates the job record,
appends a task event to the conversation context, sets focus to the new job, updates the
registry and pushes a phone notification.

```bash
scripts/ignis-job.sh <jobfile.json>
scripts/ignis-job.sh <jobfile.json> continue "follow-up instruction"
```

It reads `IGNIS_AGENTS_DIR` (defaulting to `<repo>/.voice/agents`) and extends `PATH`
with `~/.local/bin`, `~/.opencode/bin` and the Linuxbrew prefix, because a job launched
from a systemd unit does not inherit a login shell's `PATH`. Job output is captured
beside the job file with a `.log` extension.

Claude jobs run with `--permission-mode acceptEdits`, upgraded to `bypassPermissions`
only when the job record carries `perm=full` — which the controller sets only after you
have confirmed an elevated dispatch out loud.

> It speaks only on failure. A job that succeeds notifies your phone and updates the
> registry silently, on the theory that you asked for work to happen, not for a
> narration of it.

## `ignis-remind.sh`

Fires a single scheduled reminder. It speaks the text with `--force`, so a reminder
still reaches you when voicemode is off, and pushes the same text to your phone. It is
spawned by the transient `ignis-reminder-<ms>` timer that `ignis-ctl.py` creates when
you ask for a reminder; you would only run it by hand to test that path.

```bash
scripts/ignis-remind.sh "the pasta is done"
```

It reads no environment variables and calls only `agentspeak` and `notify-phone.sh`.

## `ignis_noise.py`

The single shared heuristic for "that was probably the television, not you". It is a
library, not an executable, and deliberately depends on nothing outside the standard
library so that it can be imported by the hands-free daemon (running under the project
virtualenv), by the controller, and by the history miner (running on the host
Python) without any of them agreeing on an interpreter.

The whole surface is one function:
`looks_like_noise(text, conf, comp=None, no_speech=None)`.

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_NOISE_CONF` | `-0.9` | Confidence floor; below this, treat as noise |
| `IGNIS_NOISE_COMP` | `2.4` | Compression-ratio ceiling; above this, the transcript is repetitive in the way hallucinations are |
| `IGNIS_NOISE_NO_SPEECH` | `0.6` | No-speech-probability ceiling, applied only when confidence is already at or below −0.5 |

> Every gate here is confidence-based, so an engine that reports no confidence makes all
> of them fail open. That is the concrete cost of switching the transcription engine to
> Parakeet — see [`transcribe`](cli-reference.md#transcribe).

## `agent-registry.sh`

A machine-wide registry of coding-agent sessions: one JSON file per session, written by
the Claude Code hooks and the OpenCode plugin, read by the controller when you ask for a
status report. Values are stored as strings; `kind`, `session_id` and `updated` are
managed for you.

| Subcommand | What it does |
|---|---|
| `upsert <kind> <session_id> [key=value ...]` | Create or update a record |
| `list` | Print every record as a JSON array |
| `prune` | Retire records not updated in seven days into `retired/`; quarantine unreadable ones; reap stray `.tmp` and orphaned locks |
| `sweep` | Move stale `running`/`needs_input`/`idle` records to `status=ended`, tagged `swept="stale-<previous>"` |
| `retire <kind> <session_id>` | Set one record aside by hand (what the panel's *dismiss* does) |
| `retired` | Print everything in `retired/` as a JSON array |
| `maintain` | **The one entry point a scheduler calls.** `sweep` every run; `prune` + `private-reap` hourly, gated by a stamp file |
| `doctor` | Report debris — unreadable records, stray `.tmp`, orphaned locks and marks — and change nothing |
| `private <kind> <session_id> [on\|off]` | Query (prints `1` or nothing) or set the hands-off mark for one session |
| `private-list` | Every mark as JSON, joined to its record (`record: null` = the record has been retired out from under it) |
| `private-reap` | Retire marks whose session no longer exists anywhere |

| Variable | Default | Effect |
|---|---|---|
| `SWEEP_H` | `12` | Age in hours after which `sweep` considers an active record a zombie |
| `SWEEP_IDLE_H` | `24` | Same, for `idle` — a longer clock, because an idle record is not obviously a zombie |
| `PRUNE_D` | `7` | Age in days after which `prune` retires a record |
| `RETIRE_D` | `90` | Age in days after which a retired record is finally deleted |
| `PRUNE_EVERY_S` | `3600` | How often `maintain` is willing to run the expensive `prune` |
| `PRIV_KEEP_D` | `90` | How old an orphaned privacy mark must be before `private-reap` will touch it |
| `REG_LOCK_W` | `2` | Seconds `upsert` waits for the record lock before writing anyway |
| `REG_LOCK_W_MAINT` | `10` | Same, for maintenance passes, which give up instead |
| `IGNIS_REGISTRY_ROOT` | `<repo>/.voice/agents` | Moves the whole machine-wide half — registry, marks, locks, retired. For the validation suite; a hook must never set it |

Records live in `<repo>/.voice/agents/registry/` as `<kind>-<session_id>.json`, with
slashes in the session id replaced by underscores. This path is machine-wide and is not
redirected by `IGNIS_AGENTS_DIR` (`IGNIS_REGISTRY_ROOT` moves it, for tests only).
Siblings: `private/` (marks), `locks/` (one lock file per record), `retired/` (aged out),
`registry-bad/` (quarantined), `registry.log` (why any of that happened).

**This script is the sole writer.** `ignis_agents.py` and everything importing it are
pure readers and take no lock: every write here is tmp+rename and rename is atomic, so a
reader sees the old record whole or the new one whole. Anything that wants to write goes
through this script. `ignis_agents.record_lock()` documents the protocol in Python for a
future writer; nothing uses it today.

### Locking, and two rules that are not the same rule

Every read-modify-write takes a `flock` on a sidecar in `locks/`, named exactly like the
record. **The lock cannot live on the record file itself**: `flock` binds to the *inode*,
and every write here replaces the inode by rename, so a writer arriving after a rename
would lock a different inode than the writer still holding the old one — mutual exclusion
that silently isn't. The sidecar is never renamed, and is unlinked only when no record for
it exists in either `registry/` or `retired/`.

The lock only prevents **lost updates**. ntfs3 safety comes from the *other* rule —
every temporary file is `<path>.$$.tmp`, unique per process. Those are independent, and
keeping them independent is what lets `upsert` write **anyway** when the lock times out
(`REG_LOCK_W`, 2 s): it runs inside `claude-stop-hook.sh` on every agent turn, and a hook
that blocks blocks a Claude Code session. A lost update is worse than no lock; a hung
session is worse than both. Maintenance passes take the lock per record inside their
loops — never once around the whole scan — and give up rather than wait.

> Both defects were real. Twenty parallel `upsert`s against the pre-2026-08-07 code
> landed **2 of 20** keys and printed a screenful of `mv: cannot stat` as they clobbered
> a shared `<record>.tmp`. That shared temp path is also the ntfs3 concurrent-truncate
> pattern, and it had already destroyed two sessions: `registry/` held 155- and 158-byte
> **all-NUL** `.tmp` files dated 2026-07-19 and 2026-07-30 whose target records never
> appeared. `validate-ignis.sh` now pins both rules by grepping the script itself.

Privacy marks live *beside* the registry, in `<repo>/.voice/agents/private/` as
`<kind>-<session_id>` (empty files, same naming). They are deliberately **not** part of
the record they describe: `prune` deletes records after seven days and `sweep` rewrites
them, and a mark that says "never speak for this session" must not be able to evaporate
as a side effect of either. Only `private ... off` removes one. `private ... on` is
also retroactive — it strips `last_message`/`last_reply` from the existing record and
deletes any undelivered inbox message for that session, because "leave this one alone"
plainly covers what it already said. The user-facing form is
[`ignis private`](cli-reference.md#ignis-private--keeping-a-session-to-yourself).

> `sweep` exists because a status report is only as honest as its inputs. A session whose
> terminal was closed or whose process was killed leaves a record stuck at `running`
> forever, since the hook that would have retired it never fires. Sweeping preserves the
> original `updated` timestamp so `prune` still retires the record on its original clock.
> [`opencode-health.sh`](#opencode-healthsh) runs `maintain` on every pass, which is what
> keeps this maintenance happening without a timer of its own.
>
> It said `sweep` until 2026-08-07, and so **`prune` had never run once** in the
> registry's life: 116 records on disk, the oldest 23 days past a 7-day cutoff, plus the
> two NUL `.tmp` files nothing was looking for. That is why `prune` now *retires* rather
> than deletes — a cutoff nobody has ever exercised is not one to hand three weeks of
> history to — and why `validate-ignis.sh` asserts both that this call exists
> (`registry-maintenance-scheduled`) and that the live registry has no record older than
> the cutoff (`registry-no-ancient-records`). A scheduler that dies now fails the suite
> instead of rotting unnoticed. The weakness that remains: `opencode-health.timer` is
> installed by `install-opencode-service.sh`, so a machine that retires OpenCode loses
> registry maintenance — at which point move the `maintain` call into a timer of its own.

## `claude-stop-hook.sh`

The Claude Code `Stop` hook, and the most load-bearing of the three. On every turn
completion it logs the firing, extracts the last assistant message from the hook payload
(falling back to parsing the transcript file when the payload does not carry it), upserts
the registry to `status=idle` with truncated copies of the message and reply, speaks the
reply through a detached `agentspeak --source "claude code"`, and — if the Ignis inbox
holds a queued message for this session — emits `{"decision":"block","reason":...}` to
inject it into the conversation.

If the session carries a privacy mark it does none of that except the lifecycle upsert:
no message text is stored, nothing is spoken, and a queued inbox message is **dropped**
rather than delivered. The check is an inlined `[ -e ... ]` on the mark file rather than
a call to `agent-registry.sh`, because this hook runs on every turn of every session and
is fast-path-only.

It reads its payload from standard input and no environment variables. It writes
`<repo>/.voice/claude-hook.log` (rotated by rename), reads and clears
`<repo>/.voice/agents/inbox/claude-<session-id>.json`, and calls `agent-registry.sh` and
`agentspeak`.

> This hook must be registered **synchronously**. Claude Code discards the output of
> async hooks, and the inbox relay is delivered *through* that output — register it async
> and the relay silently stops working while everything else still appears to function.
> The hook stays fast anyway because speech is detached with `setsid -f` rather than
> awaited.
>
> Hooks are snapshotted when a session starts. Editing them does nothing to sessions that
> are already open.

## `claude-notification-hook.sh`

The Claude Code `Notification` hook. It marks the session `needs_input` in the registry
and speaks the notification verbatim through `agentspeak --raw`, detached. It always
exits 0, so a broken speech stack can never block a permission prompt. The installer
registers it against the matcher `permission_prompt|idle_prompt|agent_needs_input`, so it
fires for the notifications that mean an agent is waiting on you and not for the rest.

## `claude-session-hook.sh`

The same script is registered for both `SessionStart` and `SessionEnd`; it reads
`hook_event_name` from the payload and upserts the registry to `status=running` or
`status=ended` accordingly. That is its entire job — it is what makes "what are my agents
doing" answerable at all.

## `llm.sh`

A sourced library, not an executable. It provides the two LLM calls the rest of the
system is built on, and it is mode 644 on purpose so that running it directly fails
loudly rather than doing nothing quietly.

| Function | What it does |
|---|---|
| `ensure_opencode` | Make sure an OpenCode server is listening — preferring `systemctl --user start opencode-server.service` when that unit exists, and falling back to a `nohup`'d server otherwise |
| `llm_run "<prompt>"` | One cloud call through the OpenCode server, using the tool-less `oneshot` agent |
| `llm_run_local "<prompt>" [temp] [max-time]` | One local call to Ollama's chat endpoint with an 8192-token context |

| Variable | Default | Effect |
|---|---|---|
| `OPENCODE_PORT` | `4096` | Port the OpenCode server listens on |
| `LLM_MODEL` | `zai-coding-plan/glm-5.1` | Cloud model used by `llm_run` |
| `OPENCODE_LOG` | `<repo>/.opencode-serve.log` | Log for an unsupervised fallback server |
| `OLLAMA_URL` | `http://localhost:8000` | Local endpoint |
| `LOCAL_LLM_MODEL` | `hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:Q4_K_M` | Local model used by `llm_run_local` |
| `LOCAL_LLM_NUM_GPU` | `24` | Layers offloaded to the GPU |

It exports `OPENCODE_TTS_DISABLE=1` when it spawns a server, so the voice plugin running
inside that server does not speak the internal calls this repo makes through it.

> `LOCAL_LLM_MODEL` means two different things depending on who reads it. Here it
> defaults to the 30B Qwen; in `ignis-ctl.py` the same name defaults to `llama3.2:3b`,
> because there it names the *quick fallback* router rather than the main local model.
> Exporting it globally therefore changes both, which is almost certainly not what you
> want.
>
> `llm_run` requires a tool-less agent named `oneshot` in
> `~/.config/opencode/opencode.jsonc`. This is an out-of-repo configuration dependency
> that no installer creates for you. Without it the default agent has bash available and
> has been observed running `./speak` itself, server-side, turning a summarization call
> into an unexpected utterance. See
> [configuration.md § opencode](configuration.md#configopencodeopencodejsonc).

## `duck.sh`

Refcounted volume ducking of every other PulseAudio stream while Ignis speaks or the
microphone records. Refcounting matters because speech nests inside a hands-free
conversation, and a naive on/off pair would un-duck halfway through.

| Subcommand | What it does |
|---|---|
| `on` | Duck all other streams, or increment the refcount if already ducked |
| `off` | Decrement; restore original volumes when the count reaches zero |
| `reset` | Force everything back, including streams that PulseAudio persisted at the ducked level |

| Variable | Default | Effect |
|---|---|---|
| `DUCK_PCT` | `30` | Volume percentage other streams are lowered to |
| `DUCK_EXCLUDE` | `paplay` | Application name never ducked — Ignis's own playback on the local path |
| `DUCK_EXCLUDE_RE` | `firefox\|chrom\|brave\|…` | Case-insensitive regex of application names never ducked. Set it to `''` for the pre-browser behaviour |

> **Browsers are never ducked** (2026-11-26). Since the browser front-end, Ignis's voice
> *is* a browser stream. Ducking it lowered the tab to 30% (about −31 dB, since the
> volume scale is cubic) while he spoke. `ignis-web.py` then lifted the duck when the last
> slice was *sent*, about 150 ms before it was *played*. The result was "quiet while
> talking, then real loud towards the end". A video in another tab is no longer ducked;
> that is the price. The first `on` also resets an excluded stream sitting at exactly
> `DUCK_PCT`, which clears a leaked duck that stream-restore persisted. Chromium was
> found saved at 0.027 = 0.3³.

State lives in `<repo>/.voice/duck-state` (one stream id and original volume per line)
and `<repo>/.voice/duck-count`, serialized with `flock` on `<repo>/.voice/duck.lock`
with a five-second timeout.

> State older than five minutes is treated as a leak from a killed process and
> reinitialized rather than trusted. Without that self-heal, one crash during speech
> would leave your music at 30% until you noticed and went looking.
>
> PulseAudio's `stream-restore` module remembers per-application volumes, so an
> application that was killed while ducked comes back *already* at 30% — which no
> subsequent `off` will fix, because the duck bookkeeping is long gone. That is exactly
> what `reset` is for: it un-sticks any stream sitting at precisely `DUCK_PCT`.

## `hush.sh`

Barge-in. It writes a new nanosecond timestamp to `<repo>/.voice/speak-epoch` and kills
the currently playing utterance. Speakers queued behind the speech lock — and in-flight
acknowledgement and reply composition inside the controller — captured the epoch
when they enqueued, so a bumped epoch makes them discard themselves instead of speaking
into a conversation that has moved on.

It takes no arguments and reads no environment variables. It is called by `listen` on
every recording start (pressing the talk key means you are talking now), by the
controller's silence intent, by the hands-free daemon's acoustic barge-in, and by the
validation suite.

> The kill patterns are narrow on purpose. `speak.py --text` is matched rather than
> `speak.py`, because the latter would also match the long-lived SNAC decoder daemon
> (`speak.py serve`) and take the entire text-to-speech stack down every time you spoke
> over a sentence. `paplay` is matched with `pkill -x` on the process *name*, because a
> full command-line match once killed an innocent shell whose command line merely
> mentioned `paplay`.

## `notify-phone.sh`

Pushes a notification to your phone. It tries KDE Connect first, sending to every
reachable paired device, and falls back to ntfy. With neither configured it is a silent
no-op, so nothing in the pipeline depends on phone notifications working.

```bash
scripts/notify-phone.sh "Ignis" "the build finished"
```

The title defaults to `Ignis`, and an invocation with no message exits 0 without doing
anything.

| Variable | Default | Effect |
|---|---|---|
| `NTFY_SERVER` | `https://ntfy.sh` | Base URL of the ntfy server |

The ntfy topic is read from `~/.config/voicemode/ntfy-topic`, a one-time manual setup no
installer performs — the file's absence is what makes the ntfy path inert by default.
Activity is logged to `<repo>/.voice/notify-phone.log`, rotated by rename at 2 MB.

## `opencode-health.sh`

A watchdog for the shared OpenCode server, run every ten minutes by
`opencode-health.timer`. It restarts `opencode-server.service` when the health endpoint
is unreachable, when it answers more slowly than two seconds, or when the unit has been
running for more than twenty-four hours. It also runs `agent-registry.sh sweep` on every
pass.

It takes no arguments and reads `OPENCODE_PORT` (default `4096`). It logs to
`<repo>/.voice/opencode-health.log`.

> The age-based restart is not paranoia about crashes but about slow degradation: a
> server that has been up for a day answers measurably slower than a fresh one, and since
> every spoken reply waits on it, that latency is audible. The thresholds are compiled-in
> constants rather than environment variables.

---

# Installers

These are the scripts that write outside the repository. Each is idempotent and safe to
re-run. Uninstall support exists for exactly one of them
(`install-dream-timer.sh --uninstall`); everything else must be torn down by hand with
`systemctl --user disable --now <unit>` and by deleting the files listed below.

For the full walkthrough, including the prerequisites these scripts assume, see
[installation.md](installation.md).

## Ordering

The installers have real dependencies on each other, and running them out of order
produces failures that look like unrelated bugs.

| Step | Script | Why here |
|---|---|---|
| 1 | `dbox.sh create` | Creates the container; its init hook runs `init-container.sh` automatically |
| 2 | `install-rocm.sh` | Inside the container, as root; needs the apt base layer from step 1 |
| 3 | *(the project virtualenv at `.venv`, and the voice models)* | Outside the scope of these scripts, but required by steps 4, 7, 9 and 10 |
| 4 | `ollama.sh install`, then optionally `ollama.sh pull` | Puts the Ollama binary and ROCm libraries in `$HOME` |
| 5 | `install-voicestack-service.sh` | Its unit calls `ollama.sh start`, which calls `dbox.sh` — so both must already work |
| 6 | `install-opencode-service.sh` | Must precede anything that calls `llm.sh` |
| 7 | `install-voice.sh` | Hooks, plugin, hotkeys, state directories, voicemode |
| 8 | `install-handsfree.sh` | Its unit wants `ignis-voicestack.service` from step 5, and it assumes the state layout from step 7 |
| 9 | `install-dream-timer.sh` | Consolidation reaches the cloud through step 6 and falls back to Ollama from step 4 |
| 10 | `install-bench-timer.sh` | Last, because the benchmark exercises everything above; installed earlier it just produces failing hourly runs |

Then verify with `validate-voice.sh` and `validate-ignis.sh`.

`install-web-service.sh` is deliberately **not** in this sequence. The browser front-end
is opt-in and additive — it wants steps 4 and 5 up (it starts Ollama and the SNAC daemon
the same way `_speak_raw` does) but nothing else depends on it, and nothing above depends
on it either. Run it whenever you want the browser path; skip it and everything above
still works exactly as documented.

Three constraints are worth stating separately because they are easy to get wrong:

- **Install the OpenCode service before the first use of `llm.sh`.** `ensure_opencode`
  prefers the systemd unit when it exists but will otherwise `nohup` an unsupervised
  server, and that twin then fights the unit for port 4096. The `pkill` inside
  `install-opencode-service.sh` exists precisely to clean up that situation.
- **Install the Claude hooks before starting any Claude session you care about.** Hooks
  are snapshotted at session start, so already-running sessions keep the old behaviour.
- **`jq` is a hard prerequisite** of `install-voice.sh` and of all three Claude hooks.

## `init-container.sh`

Runs as root *inside* the container, and is invoked automatically by `dbox.sh create`
through `--init-hooks`. It runs an apt update and upgrade, installs the base layer, and
cleans the apt lists afterwards to keep the image small.

Installed packages: `build-essential`, `python3`, `python3-pip`, `python3-venv`,
`python3-dev`, `git`, `wget`, `curl`, `ca-certificates`, `gnupg`, `portaudio19-dev`,
`pulseaudio-utils`, and `ffmpeg`.

It touches only container state; nothing on the host changes.

## `install-rocm.sh`

Runs as root inside the container, after `init-container.sh`. It installs ROCm 7.2.3 and
a matching PyTorch build.

What it changes in the container filesystem:

| Path or action | Content |
|---|---|
| `/tmp/amdgpu-install_7.2.3.70203-1_all.deb` | Downloaded installer package |
| `apt-get install -y rocm` | The ROCm stack itself |
| `/etc/ld.so.conf.d/rocm.conf` | `/opt/rocm/lib` and `/opt/rocm/lib64`, followed by `ldconfig` |
| `/etc/profile.d/rocm.sh` | Appends `/opt/rocm/bin` to `PATH` |
| `pip3 install torch torchvision torchaudio` | From the `rocm7.2` PyTorch wheel index |

It takes no arguments and reads no environment variables.

> The ROCm version and the PyTorch wheel index are pinned together. Changing one without
> the other gives you a PyTorch that imports fine and then fails to see the GPU.

## `install-voice.sh`

The main host installer, and the one to read closely before running: it is the script
that puts things in your home directory. It is idempotent and safe to re-run.

| Artifact | What lands there |
|---|---|
| `~/.claude/settings.json` | Created as `{}` if absent, then `jq` merges four hook registrations into `.hooks` |
| `~/.claude/settings.json.bak-voice` | A copy of the settings file as it was before this run |
| `~/.config/opencode/plugin/voice.js` | Symlink to `<repo>/opencode-plugin/voice.js` |
| `~/.config/systemd/user/ydotoold.service` | `ExecStart=/usr/bin/ydotoold`, `Restart=on-failure`, wanted by `default.target`; enabled and started |
| `~/.local/share/applications/net.local.voice-listen.desktop` | `Exec=<repo>/listen --toggle --type --notify`, `X-KDE-Shortcuts=Meta+Alt+V`, `NoDisplay=true` |
| `~/.local/share/applications/net.local.ignis.desktop` | `Exec=<repo>/ignis --toggle`, `X-KDE-Shortcuts=Meta+Alt+I`, `NoDisplay=true` |
| `~/.config/voicemode/` | Created; if `projects` is absent it is seeded with one line, `tts-amd<TAB><repo>` |
| `~/.config/voicemode/enabled` | Created by the final `voicemode on` |
| `<repo>/.voice/agents/registry`, `<repo>/.voice/agents/jobs` | Controller state directories |

The four hook registrations are:

| Event | Script | Registration |
|---|---|---|
| `Stop` | `claude-stop-hook.sh` | `timeout: 20`, **synchronous** |
| `Notification` | `claude-notification-hook.sh` | matcher `permission_prompt\|idle_prompt\|agent_needs_input`, `async: true`, `timeout: 120` |
| `SessionStart` | `claude-session-hook.sh` | `async: true`, `timeout: 30` |
| `SessionEnd` | `claude-session-hook.sh` | `async: true`, `timeout: 30` |

The settings file is rewritten through a temporary file and a rename rather than being
truncated in place, and `kbuildsycoca6` is run after each desktop file so the KDE
shortcut registers without a logout.

> The merge **replaces** those four hook arrays wholesale. If you already have your own
> `Stop` or `SessionStart` hooks in the global Claude settings, they are gone after this
> runs — recover them from `settings.json.bak-voice` and merge by hand.
>
> The two desktop files are written without a preceding `mkdir -p
> ~/.local/share/applications`. On a system where that directory does not yet exist, the
> installer fails at that line. Create it first.
>
> The seeded `projects` file uses a literal tab between the project name and its
> directory. Editing it in an editor that converts tabs to spaces breaks project
> resolution for every dispatch.

## `install-voicestack-service.sh`

Creates `~/.config/systemd/user/ignis-voicestack.service`, which brings the model stack
up at login so the first spoken command of the day is not a cold start.

The unit is `Type=oneshot` with `RemainAfterExit=yes` and `TimeoutStartSec=300`. Its
`ExecStart` loops up to twelve times, each iteration running `<repo>/scripts/ollama.sh
start` and then probing `http://localhost:8000/api/version`, sleeping ten seconds between
attempts and exiting non-zero if none succeed. The installer enables the unit and starts
it only if port 8000 is not already answering.

> This file is mode 644, so invoke it as `bash scripts/install-voicestack-service.sh`
> rather than executing it directly.
>
> The retry loop is not defensive padding. The unit starts at login, and the container,
> the GPU driver and PipeWire are all still settling at that moment; a single attempt
> fails often enough to be useless.

## `install-handsfree.sh`

Creates `~/.config/systemd/user/ignis-handsfree.service`, then reloads the daemon and
enables and starts it.

The unit declares `After=pipewire.service ignis-voicestack.service` and
`Wants=ignis-voicestack.service`, runs `ExecStart=<repo>/ignis --handsfree`, restarts on
failure after five seconds, and is wanted by `default.target`. Install
`install-voicestack-service.sh` first or the dependency points at a unit that does not
exist.

Uninstall instructions exist only as a comment in the script's header; there is no
`--uninstall` flag.

## `install-web-service.sh`

Creates `~/.config/systemd/user/ignis-web.service` for the browser front-end, then
reloads the daemon and enables and starts it. Run by `install.sh`'s `services` stage,
in the slot that used to install `ignis-handsfree.service`. It was an opt-in step you
ran by hand while the desktop listener was still the primary path; it became part of
the default install once the browser replaced it.

This script does **not** touch or disable `ignis-handsfree.service` — retiring that was
a separate, deliberate step (`docs/web-migration.md` phase 6), taken 2026-08-07 once the
browser's echo cancellation had been validated acoustically:
`systemctl --user disable --now ignis-handsfree`. What changed on the installer side is
only that the retirement now *survives* a re-run: `install.sh` no longer reinstalls and
re-enables the listener behind your back. Rolling back is the manual step —
`scripts/install-handsfree.sh`.

```bash
scripts/install-web-service.sh
systemctl --user stop ignis-web              # stop without disabling
systemctl --user disable --now ignis-web     # stop and disable
```

The unit declares `After=pipewire.service ignis-voicestack.service` and
`Wants=ignis-voicestack.service`, runs `ExecStart=<repo>/.venv/bin/python
<repo>/scripts/ignis-web.py`, restarts on failure after five seconds, and is wanted by
`default.target`. Idempotent — re-running it rewrites the unit file and reloads.

## `install-opencode-service.sh`

Supervises the shared OpenCode server and installs a watchdog. It requires `opencode` on
`PATH` — it resolves the binary with `command -v` and fails hard if it cannot.

| Variable | Default | Effect |
|---|---|---|
| `OPENCODE_PORT` | `4096` | Port for the server and every health probe |

| Unit | Key directives |
|---|---|
| `opencode-server.service` | `Environment=OPENCODE_TTS_DISABLE=1`, `WorkingDirectory=<repo>`, `ExecStart=/usr/bin/bash -lc 'exec <opencode-binary> serve --port <PORT>'`, `Restart=always`, `RestartSec=3` |
| `opencode-health.service` | `Type=oneshot`, runs `<repo>/scripts/opencode-health.sh` |
| `opencode-health.timer` | `OnCalendar=*:0/10`, `Persistent=false` |

Before enabling anything it runs `pkill -f "opencode serve --port <PORT>"` to evict any
unsupervised server left behind by `llm.sh`'s fallback path, then reloads the daemon,
enables and starts both units, and probes `http://localhost:<PORT>/global/health`.

> `WorkingDirectory=<repo>` is load-bearing rather than cosmetic — OpenCode resolves
> project context from its working directory, and a server started elsewhere answers
> about the wrong project.
>
> `OPENCODE_TTS_DISABLE=1` stops the voice plugin inside the server from speaking the
> repo's own internal summarization calls, which would otherwise produce an infinite
> speak-summarize-speak loop.

## `install-dream-timer.sh`

Installs the nightly memory consolidation job. This is the only installer with an
uninstall path: `--uninstall` disables and stops the timer, removes both unit files, and
reloads the daemon.

| Unit | Key directives |
|---|---|
| `ignis-dream.service` | `Type=oneshot`, explicit `Environment="PATH=..."` covering `/usr/local/bin`, `/usr/bin`, `/bin`, `%h/.local/bin`, `%h/.opencode/bin` and the Linuxbrew prefix; `ExecStart=/usr/bin/python3 <repo>/scripts/ignis_memory.py dream` |
| `ignis-dream.timer` | `OnCalendar=*-*-* 03:30:00`, `Persistent=true`, `RandomizedDelaySec=300` |

> The explicit `PATH` is required. Consolidation shells out to `llm.sh`, which needs
> `opencode` — and a systemd user unit inherits a minimal environment in which
> `~/.local/bin` is not on the path, so without this the dream fails every night with a
> command-not-found buried in the journal.
>
> `Persistent=true` means a machine that was asleep at 03:30 runs the dream at the next
> boot instead of skipping the day.

## `install-bench-timer.sh`

Installs the hourly latency benchmark.

| Unit | Key directives |
|---|---|
| `ignis-bench.service` | `Type=oneshot`, `ExecCondition=/bin/sh -c '! test -f <repo>/.voice/gamemode.state'`, `ExecStart=/usr/bin/bash <repo>/scripts/bench-voice.sh` |
| `ignis-bench.timer` | `OnCalendar=*-*-* *:20:00` (hourly, at twenty past), `Persistent=false` |

The `ExecCondition` is what keeps the benchmark from competing with a game for the GPU;
see [`ignis-gamemode.sh`](#ignis-gamemodesh). `Persistent=false` means a missed hour is
simply skipped rather than caught up on, which is correct for a benchmark whose whole
value is a regular sampling interval.

---

# Dev and eval tools

None of these are needed to run Ignis. They are how you find out whether a change made
things better.

## `validate-voice.sh`

End-to-end validation of the voice ↔ coding-agent pipeline, covering more than a dozen
checks. Run it after `install-voice.sh`.

| Flag | Effect |
|---|---|
| *(none)* | Full suite |
| `--quick` | Skip the slow agent round-trips |

It checks Ollama on port 8000, the `ydotoold` unit, text-to-speech rendering to a WAV,
that WAV transcribing back, a PulseAudio null-sink loopback through `listen`, the
physical microphone's peak level, `agentspeak`, the voicemode gate, simulated `Stop` and
`Notification` hook firings, a real `claude -p` call, a real `opencode run` call, the
plugin's recursion guard, `voice --once` against both agents, and the KDE global
shortcut registration.

It sets `MIC_PULSE_DEVICE=voiceloop.monitor` for the loopback checks, because recording a
sink monitor is the one case where `listen` must use `parecord` rather than `pw-record`.
It reads `<repo>/.voice/agentspeak.log` and `<repo>/.voice/claude-hook.log` to confirm
that speech and hooks actually happened, and writes a scratch WAV under `<repo>/.voice`.

## `validate-ignis.sh`

Automated validation of the controller: thirty-six checks covering routing, the registry,
hook behaviour, stopping jobs, focus tracking, elevated-dispatch confirmation, undo,
reminder parsing and the full reminder cycle, diffs, clarification, the media-noise
gates, vocabulary correction, wake demotion, all three memory tiers, the dream (including
its local fallback), barge-in, the speech-to-text daemon, a real dispatch, and
real speech.

| Flag | Effect |
|---|---|
| *(none)* | Full suite |
| `--quick` | Skip the slow agent, dream and transcription round-trips |

It exports `IGNIS_AGENTS_DIR` pointing at a fresh temporary directory, removed on exit,
and `IGNIS_NO_SPEAK=1` for the bulk of the run; the final check deliberately drops
`IGNIS_NO_SPEAK` so that real speech is exercised once. Individual checks set
`IGNIS_STT_CONF`, the three `IGNIS_DREAM_*` variables, and
`VOICEMODE_TEST=1`. Some checks need numpy and therefore run under the project
virtualenv's Python rather than the host's.

> The sandbox is not total. The agent registry and the Claude inbox are not
> `IGNIS_AGENTS_DIR`-aware, so a validation run does touch your real registry; the suite
> compensates by deleting the records it created. If a run is interrupted partway, check
> `<repo>/.voice/agents/registry/` for leftover test records before trusting the next
> status report.

## `bench-voice.sh`

Stage-by-stage latency measurement of the whole pipeline, run hourly by
`ignis-bench.timer`. It is completely silent — text-to-speech renders to a file rather
than to a sink — and it sandboxes its own state, so it can run while you are working.

It takes no arguments.

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_REPO_DIR` | the repo path | Which checkout's scripts are benchmarked |

It exports `IGNIS_AGENTS_DIR` pointing at a temporary sandbox and `IGNIS_NO_SPEAK=1` for
the run. Timed stages are warm transcription, the controller's `clarify`, `route`, `ack`,
`handle status` and `handle chat`, a memory `recall`, direct synthesis through
`orpheus/speak.py`, and one cloud `llm_run`. Every run appends a line to
`<repo>/.voice/bench-history.log`, which is the actual output — a single run tells you
little, the trend tells you when something regressed.

> `IGNIS_REPO_DIR` selects the checkout whose *scripts* are benchmarked, but the runtime
> paths — the test WAV, the history log, the virtual environment — still resolve against
> the primary repo path. Benchmarking a second checkout compares its code against the
> primary checkout's models and data.

## `stt-eval.py`

Compares faster-whisper model sizes on this system's actual vocabulary, reporting corpus
word error rate, recall of the production hotword list, and seconds per clip on CPU int8.
The hotword recall number is the one that matters: a model with a better general error
rate that mishears "Ignis" is useless here.

| Flag | Effect |
|---|---|
| `--render` | Generate any missing clips through `orpheus/speak.py` first |
| `--dir DIR` | Score a different clip directory, such as `.voice/stt-eval-real` |

It compares `small`, `small.en`, `base.en` and `distil-small.en`; reads its corpus from
`scripts/stt-eval-sentences.txt`; keeps clips in `<repo>/.voice/stt-eval`; and imports
the production hotword builder directly from `orpheus/transcribe.py` so the evaluation
uses exactly the list the daemon uses. It runs under the project virtualenv's Python.

## `ignis-listen-eval.py`

Speaks commands at Ignis with generated audio and checks what he would **do**. Each
scenario in `scripts/ignis_eval_scenarios.py` seeds a throwaway sandbox (tasks, focus,
recent conversation, sessions) and lists turns with the op and arguments each must bind
to. Every turn is rendered by piper in a voice that is not Ignis's, resampled to the
16 kHz the browser sends, transcribed in-process exactly as the STT daemon does for the
web path (same model, `vad: false`, hotwords built from the sandbox's codenames, then
`fix_vocab`), and run through the real `handle()` by `scripts/ignis_eval_driver.py`.
That covers the noise gates, the clarifier and its pending-question merge, `route()`, and
`bind()`. It records the bound op and executes nothing.

It runs `handle()` and not `ignis-ctl.py plan` on purpose. `plan` is route plus bind
only, and the delegation failures this was built for happened in the clarifier.

| Flag | Effect |
|---|---|
| `-s NAME` | Run only the scenarios matching this glob (repeatable) |
| `--oracle` | Also run on the written text. Fails on text = the brain; passes on text but fails on audio = STT |
| `--text-only` | Skip audio, brain only |
| `--repeat N` | Run each scenario N times and report the pass rate (the clarifier and router are LLMs) |
| `--voices a,b` / `all` | piper voices: `lessac` (installed), `ryan`, `alan`, `joe` (fetched on first use) |
| `--snr DB`, `--gain DB` | Add pink noise / scale the level |
| `--json FILE` | Every turn's transcript, STT scores, clarifier rewrite and bound op |
| `-v` | Print the transcript, clarifier rewrite and bound op per turn |

Output is one `RESULT <name>[<mode>] PASS|FAIL|XFAIL|XPASS <n>/<m> <bound op>` line per
scenario turn, then a routing pass rate and STT WER per mode. Scenarios marked `gap`
document a known limit and never fail the run. Needs ollama on :8000, since the clarifier
and router run on the smart local model. Writes nothing under `.voice/`. Audio is cached
in `$XDG_RUNTIME_DIR/ignis-eval`. The driver refuses to run if `IGNIS_AGENTS_DIR` or
`IGNIS_REGISTRY_ROOT` points at the live state. Run it under the project virtualenv's
Python, which carries `piper-tts` (installed `--no-deps` so the ROCm torch is never
re-resolved).

## `ignis-speak-eval.py`

Measures Ignis's own speech. Each sentence is sent to `orpheus/.snac.sock` exactly as
`ignis-web.py` sends it, and the streamed PCM is kept: the bytes the page plays. Per clip
it reports:

- **intelligibility:** word error rate from faster-whisper `small.en` with no hotwords
  and no vocab fix, because biasing would hide a mispronunciation;
- **level:** RMS over voiced 250 ms windows, the drift from the first third to the last,
  and clipping;
- **pace and latency:** duration against word count, and time to first audio.

The built-in set is short vocabulary-heavy sentences plus real long replies. `--text`
(repeatable) compares candidate spellings. `--raw` asks the daemon for no normalisation
and no sentence splitting, for A/B on the same daemon. `--only short|long`, `--repeat N`,
`--save DIR` and `--curve` also exist.

The fixes it drove live in `orpheus/pronounce.py` and `orpheus/speak.py`. Text is
normalised for the ear: tts-amd → "TTS AMD", Qwen → "Kwen", codenames, file paths read
by name, markdown stripped. Long text is then generated one sentence at a time and
streamed back to back, so one Orpheus generation never runs the length of a paragraph.
Every pronunciation entry was picked by judge score over several renders, not by guess.
Re-run with `--text` before adding one.

## `stt-eval-engines.py`

The same metrics, but engine-aware: faster-whisper with hotwords against sherpa-onnx
Parakeet TDT, which has no hotword mechanism at all and must be run bare. It also scores
`+fix` variants that apply the fuzzy vocabulary correction on top, which is the only way
to compare the two engines fairly given that only one of them can be biased toward the
vocabulary up front.

| Flag | Effect |
|---|---|
| `--dir DIR` | Clip directory; clips must already exist, as this harness does not render |

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_REPO` | the repo path | Repository root |

Candidates are `whisper-small`, `whisper-base.en`, `parakeet-tdt-0.6b-v2`,
`parakeet-tdt-0.6b-v2+fix` and `whisper-small+fix`. Parakeet model directories live under
`<repo>/models/stt` and must contain `encoder.int8.onnx`, `decoder.int8.onnx`,
`joiner.int8.onnx` and `tokens.txt`. It imports both the hotword builder and the
vocabulary fixer from `orpheus/transcribe.py`, and needs `faster_whisper`, `sherpa_onnx`
and `soundfile`.

## `stt-eval-sentences.txt`

The evaluation corpus: eighteen sentences, one per non-comment line. Clip `clipNN.wav`
corresponds to the Nth non-comment line, counting from zero. All three of `stt-eval.py`,
`stt-eval-engines.py` and `record-eval-set.sh` read this file, so adding a sentence
invalidates every previously recorded clip whose index shifts. Append rather than insert.

## `record-eval-set.sh`

Interactive, guided recording of the evaluation corpus in your own voice. Synthesized
clips measure how well a model handles this vocabulary; real recordings measure how well
it handles your voice, your microphone and your room, which is what actually determines
whether the system works for you.

It takes no arguments and is driven from the keyboard: Enter records the next sentence,
`p` plays back, `r` redoes, `s` skips and `q` quits. Levels are checked automatically and
a clip below 2% or above 97% peak is refused and offered for a retake. Progress is
resumable, so you can record half the set and come back.

Clips land in `<repo>/.voice/stt-eval-real/clipNN.wav`, ready to be passed to either
harness with `--dir`. This is the one script in the directory that derives the repository
root from its own location rather than a baked-in constant.

## `stt-mine.py`

Mines the transcription history for things worth fixing: suspected mishears (by edit
distance against a vocabulary list, plus a curated table of known mishears),
low-confidence commands, candidate hotwords, and the ratio of wake scans to real
commands. Media noise is excluded through `ignis_noise.looks_like_noise`, and replays
with an empty source tag are excluded as test traffic rather than real dictation.

| Flag | Effect |
|---|---|
| `--days N` | Window to mine, default 7 |
| `--json` | Machine-readable output |

It reads `<repo>/.voice/stt-history.jsonl` and its rotated `.1`, and optionally
`/usr/share/dict/words` when present. It inherits the `IGNIS_NOISE_*` variables through
the shared heuristic but reads none of its own. It deliberately uses only the standard
library so it runs on the host Python without the project virtualenv.
`ignis_memory.py` invokes it as `--days 1 --json` during the nightly dream, which is how
yesterday's mishears become tomorrow's vocabulary fixes.

## Fine-tuning pipelines

Three scripts drive the voice fine-tuning generations. All of them run inside the
container — invoke them through `dbox.sh run` — and all of them change into
`<repo>/orpheus` and use the project virtualenv's Python directly. None take
arguments or read environment variables.

| Script | What it runs |
|---|---|
| `run-v8-pipeline.sh` | Phases two through six: `generate_synthetic_v8.py --retry-count 3 --bare` (up to six retries), `filter_v8_asr.py --model medium`, an inline promotion of survivors into `training_data_v8/final_clean`, `assemble_dataset_v8.py`, then `train_v8.py` |
| `run-v8-probe.sh` | An A/B comparison of prefixed against bare prompt formats over `probe.csv` |
| `run-v11-pipeline.sh` | `assemble_dataset_v11.py` (up to three retries) followed by `train_v11.py` |

> The retry counts are structural, not cosmetic. Synthetic generation and dataset
> assembly both fail intermittently on long GPU runs, and a pipeline that aborted on the
> first failure would never finish a full generation.

---

# Cross-cutting facts

## Ports and sockets

| Port | Service |
|---|---|
| 8000 | Ollama — **not** its default 11434 |
| 4096 | OpenCode server |
| 8787 | `ignis-web.py`, the browser front-end — `127.0.0.1` only |

| Socket | Purpose |
|---|---|
| `<repo>/orpheus/.stt.sock` | Speech-to-text daemon |
| `<repo>/orpheus/.snac.sock` | SNAC audio decoder daemon |
| `<repo>/.voice/duck.lock` | Serializes ducking |
| `<repo>/.voice/speak.lock` | One utterance at a time |

## Logs

Every log in `<repo>/.voice` rotates the same way: when it exceeds 2 MB it is *renamed*
to `<name>.1` and a fresh file is started. The set is `ignis.log`, `claude-hook.log`,
`handsfree.log`, `notify-phone.log`, `opencode-health.log`, `bench-history.log`,
`agentspeak.log`, `speak-debug.log` and `web.log` (`ignis-web.py`). Ollama's service log
lives in `/tmp` instead, and the unsupervised OpenCode fallback logs to
`<repo>/.opencode-serve.log`.

> Rotation by rename, and the tmp-file-plus-rename pattern used for every shared state
> file, are both deliberate. Truncating a file in place on this filesystem can wedge the
> writing process in uninterruptible sleep; see
> [troubleshooting.md § ntfs3](troubleshooting.md#processes-are-stuck-in-uninterruptible-d-state-or-the-disk-wedges). If you add a
> script here, never open a shared file for truncating writes.

## Files outside the repository

| Path | Written by |
|---|---|
| `~/.claude/settings.json` and `.bak-voice` | `install-voice.sh` |
| `~/.config/opencode/plugin/voice.js` | `install-voice.sh` (symlink into the repo) |
| `~/.config/opencode/opencode.jsonc` | **You** — must define the tool-less `oneshot` agent |
| `~/.config/voicemode/projects` | `install-voice.sh`, seeded once |
| `~/.config/voicemode/enabled` | `voicemode on` — and now also `ignis-web.py`, automatically, on first/last browser session |
| `~/.config/voicemode/web-token` | `ignis-web.py`, on first start (0600, 32 hex chars) |
| `~/.config/voicemode/ntfy-topic` | **You**, if you want ntfy notifications |
| `~/.local/share/applications/net.local.voice-listen.desktop` | `install-voice.sh` |
| `~/.local/share/applications/net.local.ignis.desktop` | `install-voice.sh` |
| `~/.config/systemd/user/*.service`, `*.timer` | The five unit installers, plus `install-web-service.sh` if you've run it |
| `~/.ollama/`, `~/.local/bin/ollama`, `~/.local/lib/ollama/ollama` | `ollama.sh install` |

For how these pieces fit together at runtime, see
[architecture.md](architecture.md).
