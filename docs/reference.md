# Reference

Commands, scripts, configuration, state files and troubleshooting in one place. For how
the pieces fit together see [architecture.md](architecture.md); for setup see the
[README](../README.md). Interface contracts: [command-protocol.md](command-protocol.md)
(the op layer) and [web-protocol.md](web-protocol.md) (the browser front-end).

Every script resolves the repo through a `REPO_DIR` constant (`/home/akhil/tts-amd`)
baked in at the top of the file; `./install.sh --stage relocate` rewrites it after a
clone elsewhere. `<repo>` below means that path.

| Port / socket | What |
|---|---|
| `:8000` | Ollama — **not** the default 11434 |
| `:4096` | OpenCode server (cloud LLM; used only by the nightly dream) |
| `127.0.0.1:8787` | `ignis-web.py`, the browser front-end |
| `orpheus/.snac.sock` | SNAC audio decoder daemon (`speak.py serve`) |
| `orpheus/.stt.sock` | Speech-to-text daemon (`transcribe.py serve`) |

## 1. CLI commands

All repo-root commands are bash with `set -euo pipefail`.

### `speak`

`speak "text"` or `echo text | speak`. `-i/--ignis` rewrite via `ignisify`; `-s/--silent` (the **default**) hides child output;
`-v/--verbose` shows it — debug with `-v`; `--` ends options. Flags must precede the text.

### `_speak_raw`

`_speak_raw [--ttl N] "text"` — the bottom of the TTS stack; everything that speaks
ends here.

1. **Web sink** (unless `IGNIS_WEB_SINK=0`): if `~/.config/voicemode/web-token` exists
   and `GET /healthz` answers, POST `{"text","ttl","source"}` to `/speak` with
   `X-Ignis-Token`. Returns three-way: `0` queued → exit 0; `2` server up but **no tab
   connected** → drop on purpose, log to `.voice/speak-debug.log`, exit 0; `1` server
   unreachable → fall through. `IGNIS_SPEAK_SOURCE` tags the utterance (default `cli`);
   `IGNIS_WEB_BASE` retargets the sink (tests).
2. **Local path**: start Ollama if `:8000/api/tags` does not answer
   (`scripts/ollama.sh start-ollama`); spawn the SNAC daemon if its socket is missing
   (log `orpheus/.snac-daemon.log`, waits 30 s); base64 the text into `orpheus/speak.py`
   in the container, which streams to `paplay`.

`--ttl` is forwarded to the web sink only. Whitespace-only input exits 0.

### `ignisify`

`ignisify "the tests are green"` — rewrites text in Ignis's voice with one call to the
local Qwen (`llm_run_local`), then execs `_speak_raw`. No flags. An empty model reply
(Qwen down) is `ERROR: Empty response from model`, exit 1.

### `listen`

Records the mic, transcribes locally, delivers the text. Bare `listen` is push-to-talk
(Enter stops) and prints; `ignis --toggle` runs
`listen --toggle --notify --exec "ignis --handle"`.

| Flag | Effect |
|---|---|
| `--toggle` | First call starts recording, second stops and delivers |
| `--copy` / `--notify` / `--stdout` | `wl-copy` / `notify-send` / print (default when nothing else is given) |
| `--exec "<cmd>"` | Run `<cmd> "<transcript>"` detached (`setsid -f`); its errors go to `/dev/null` |

Each recording start runs `scripts/hush.sh` (barge-in) and `duck.sh on`. A WAV whose peak
sample is ≤ 5 is refused as a dead mic. Env: `LISTEN_NAME` (default `record`; namespaces
the pidfile/WAV, `ignis` sets `ignis`), `MIC_TARGET` (numeric PipeWire node id; default
from `wpctl inspect @DEFAULT_AUDIO_SOURCE@`), `MIC_PULSE_DEVICE` (capture with `parecord`
instead — the only way to record a sink monitor).

### `transcribe`

`transcribe clip.wav [--json]` starts the STT daemon in the container if needed (one spawner via `flock -n` on
`.voice/stt-spawn.lock`; waits up to 120 s on a cold start), then execs
`orpheus/transcribe.py`: `path`, `--socket`, `--model` (`$STT_MODEL`/`small`),
`--language en`, `--json`, `--hotwords a,b,c` (added to the live vocabulary),
`--source` (`cli` = real dictation, mined by `stt-mine.py`; empty = test traffic).
Daemon: `transcribe.py serve [--socket] [--model] [--engine whisper|parakeet]`.

### `voicemode`

`voicemode on|off|status` — the existence of `~/.config/voicemode/enabled` is the whole
state. Honoured by `agentspeak` (and so every hook and the OpenCode plugin);
`agentspeak --force` bypasses it, and most of Ignis's own speech (status, chat, acks,
reminders) uses `--force`. While `ignis-web` runs, the server owns this flag: it creates it
when the first tab connects and removes it `IGNIS_WEB_PRESENCE_LINGER` (20 s) after the
last tab leaves.

### `ignis`

The master controller; hotkey **Meta+Alt+I** (`ignis --toggle`). The browser page calls
the same controller.

| Invocation | Effect |
|---|---|
| `ignis` / `ignis --type` | Voice / typed REPL; `dismissed`, `quit`, `exit`, `goodbye` end it |
| `ignis --once "<text>"` | One command, end to end — the fastest test |
| `ignis --route "<text>"` | Print the routing decision, do nothing |
| `ignis --toggle` | Hotkey mode (`LISTEN_NAME=ignis listen --toggle --notify --exec "ignis --handle"`) |
| `ignis --handle "<text>"` | Internal: handle, log stderr to `.voice/ignis.log`, notify, exit 0 |
| `ignis --dream` / `--memory` / `--recall "<q>"` | Memory consolidation / print injected block / semantic recall |
| `ignis --handsfree` | Retired wake-word loop in the foreground (kept for rollback) |
| `ignis private [on\|off\|list] [kind] [session-id]` | Mark a session hands-off (below) |

**`ignis private`** — run inside a Claude Code session (it reads
`CLAUDE_CODE_SESSION_ID`), or name one: `ignis private on claude <sid>`. Start one marked
with `IGNIS_PRIVATE=1 claude` / `IGNIS_PRIVATE=1 opencode`. A marked session keeps only
its lifecycle (dir, status) in the registry; nothing it says is stored or spoken, relays
into it are refused or dropped, and status reports skip it. Marking is retroactive and
the mark lives outside the record, so only `private off` clears it (`private-reap`
retires orphans older than `PRIV_KEEP_D`). `ignis private list` shows every mark. The
board's row actions toggle it too.

### `agentspeak`

`agentspeak [flags] "reply"` condenses an agent reply to 1–3 spoken sentences and
speaks it; what every hook calls.

| Flag | Effect |
|---|---|
| `--plain` | Neutral summary, no persona |
| `--raw` | No LLM, speak as-is |
| `--force` | Ignore voicemode |
| `--ttl N` | Drop if it waited > N s for the speech lock; forwarded to `_speak_raw --ttl` so the web queue honours the same deadline |
| `--source <name>` | Names the agent in prompt and log |

Summarizes with `llm_run_local` (Qwen); if that fails it speaks *"The agent has finished
its task. Do have a look when you can."* Input over 6000 chars is cut head+tail. Silent
exit 0 when voicemode is off and no `--force`. Serialized by `.voice/speak.lock` (120 s
max wait, holder in `.voice/speak-lock-holder`); captures `.voice/speak-epoch` at
enqueue and discards itself if a barge-in bumped it. Calls `_speak_raw` with `9>&-` so
auto-started daemons never inherit the lock fd.

## 2. Scripts

### Controller and libraries

| Script | Purpose |
|---|---|
| `ignis-ctl.py` | The controller: `gates → clarify → route → bind → execute → phrase → speak`. Only `route()` (Qwen) and `bind()` guess; execution is `ignis_ops.py` |
| `ignis_ops.py` | **The command layer**: the twenty ops, schemas, guards, confirmations. Stdlib only — imported by both the system python and the venv. Library, no `main()` |
| `ignis_agents.py` | The one reader of job and registry records; the board snapshot; `is_private()` (fails closed). Writes nothing |
| `ignis_memory.py` | Working/long-term/archival memory and the nightly dream: `dream`, `render`, `recall "<q>"`, `compact`, `status` |
| `ignis_noise.py` | The one media/hallucination heuristic, `looks_like_noise(text, conf, comp, no_speech)`. Import it, never copy it |
| `ignis_segment.py` | VAD hysteresis segmenter (`Segmenter(sil_ms, max_s, vad).feed(chunk)` on 512-sample int16 chunks at 16 kHz; `current()` peeks at the open segment) shared by `ignis-web.py` |
| `ignis-brain.py ask -- TEXT\|wake --job N\|worker\|run -- TEXT\|status\|reset` | Ignis's planning mind: a headless Claude (`claude -p`, no built-in tools, no hooks) consulted for anything needing thought (`brain.ask`) and woken when a task it follows ends. Acts only through `ignis-mcp.py`; one request at a time (queue in `agents/brain/queue/`); speaks its reply and shows it on the page. `run` is one request in the foreground, nothing spoken; `reset` starts a fresh session |
| `ignis-mcp.py [tools]` | The brain's MCP server (stdio): `catalog("brain")` as tools, executed with caller `brain`; mutating tools take a `reason`. `tools` prints the list |
| `ignis_authority.py` | Learned authority: per-kind approval streaks, grants and revokes (`agents/authority.json`); imported by `ignis_ops` |
| `ignis_voiceprint.py status\|record [--seconds N]\|enroll WAV…\|score WAV…\|calibrate\|reset` | Voiceprint gate (.venv; ECAPA on the CPU, loaded by ignis-web): open-mic speech that doesn't sound like the user is dropped before STT, and only the user's voice stops Ignis mid-sentence. Push-to-talk is never gated and enrols itself. `record` enrols you from a minute of reading; `calibrate` prints the score spread from real use. Profile `agents/voiceprint/profile.npz` |
| `ignis-web.py` | Browser front-end server (FastAPI, host, `.venv`): sessions, presence flag, segmentation, speech queue, board. `--host`, `--port`, `--print-token` |
| `ignis-handsfree.py` | Retired always-on wake-word listener (service disabled; code kept) |
| `llm.sh` | Sourced library (mode 644): `llm_run_local "<prompt>" [temp] [max-time]` (Qwen, `num_ctx` 8192), `llm_run "<prompt>"` (cloud via OpenCode `--agent oneshot`; dream only), `ensure_opencode` |

**`ignis-ctl.py` verbs** (generated from `VERBS`; `ignis-ctl.py help` prints them):

| Verb | What it does |
|---|---|
| `handle <command>` | route + execute + speak; prints the reply |
| `route <command>` | print the routed intent as JSON (no execution) |
| `op <name> [--json '{…}'\|--arg k=v] [--confirm <id>] [--speak]` | execute one op; prints the envelope. Exit 0 ok / 2 refused / 1 usage |
| `ops [--for=cli\|ui\|voice]` | the op catalogue as JSON, filtered to one caller's view |
| `plan <utterance>` | route and bind without executing; prints the exact invocation |
| `dispatch --agent A --project P --instruction I` | start a task directly (`--elevated` is unread here; use `op`) |
| `stop-job <target words>` | stop a task by **fuzzy** target — the spoken path; it guesses. Exact: `op job.stop --json '{"job_id":7}'` |
| `diff <target>` | say what a task changed on disk (from git) |
| `undo <target>` | arm an undo of a task's working-tree changes |
| `send <target> <text>` | relay to a task or session |
| `read <target>` | read back what a task or session last said |
| `status-facts` | the facts a status report is composed from |
| `jobs` | every job record as JSON |
| `status` | print (and speak) the composed status report |
| `parse-when <phrase>` | debug: spoken delay → seconds, or -1 |
| `clarify <command>` | debug: the clarifier's verdict as JSON |
| `clarify-prompt <command>` | debug: the prompt clarify would send, no LLM call |
| `resolve [<target>]` | debug: which task a fuzzy target resolves to |
| `ack <command>` | debug: compose (and speak) an acknowledgement |

**Ops** (`ignis-ctl.py ops`; contract in [command-protocol.md](command-protocol.md)):

| Op | Required args | Optional | Mutates | Confirm | Callers |
|---|---|---|---|---|---|
| `agents.snapshot` | — | — | no | none | cli/ui/brain |
| `authority.list` | — | — | no | none | cli/ui/voice/brain |
| `authority.revoke` | `kind` | — | yes | none | cli/ui |
| `brain.ask` | `request` | — | yes | none | cli/ui/voice |
| `confirm.decline` | `id` | — | yes | none | cli/ui |
| `confirm.redeem` | `id` | `args`, `op` | yes | none | cli/ui |
| `job.diff` | `job_id` | — | no | none | cli/ui/voice/brain |
| `job.dispatch` | `instruction` | `agent`, `elevated`, `project_dir` | yes | token — when the task asks for full permissions | cli/ui/voice/brain (gated) |
| `job.focus` | `job_id` | — | yes | none | cli/ui |
| `job.read` | `job_id` | — | no | none | cli/ui/voice/brain |
| `job.send` | `instruction`, `job_id` | `elevated` | yes | token — when the follow-up asks for full permissions | cli/ui/voice/brain (gated) |
| `job.stop` | `job_id` | — | yes | none at the op layer; the board arms one | cli/ui/voice/brain (gated) |
| `job.undo` | `job_id` | — | yes | token, always | cli/ui/voice/brain (gated) |
| `projects.list` | — | — | no | none | cli/ui/voice/brain |
| `reminder.cancel` | `units` | — | yes | none | cli/ui/voice/brain (gated) |
| `reminder.create` | `seconds` | `text` | yes | none | cli/ui/voice/brain (gated) |
| `reminder.list` | — | — | no | none | cli/ui/voice/brain |
| `session.dismiss` | `session` | — | yes | token, always | cli/ui |
| `session.private` | `on`, `session` | — | yes | token — when turning privacy off | cli/ui |
| `session.read` | `session` | — | no | none | cli/ui/voice/brain |
| `session.send` | `instruction`, `session` | — | yes | none | cli/ui/voice/brain (gated) |
| `speech.cancel` | — | — | yes | none | cli/ui/voice |
| `status.facts` | — | `project_dir` | no | none | cli/ui/voice/brain |
| `voicemode.set` | `on` | — | yes | none | cli/ui/voice |

`brain` is Ignis's planning mind (`ignis-brain.py` through `ignis-mcp.py`); "(gated)"
means a brain call runs only within learned authority, otherwise it arms an approval
card ([command-protocol.md §8](command-protocol.md)).

Voice arms and never redeems: `confirm.redeem` is not in the voice catalogue, and the
only executing route is re-running the armed op with its token
(`op <name> --confirm <id>`, or `{"t":"op", …, "confirm": …}` from the page). Armed
records live in `<IGNIS_AGENTS_DIR>/confirm/<id>.json`.

### Speech, audio and notification helpers

| Script | Purpose |
|---|---|
| `hush.sh` | Barge-in: bump `.voice/speak-epoch`, kill `speak.py --text` and `paplay` (`pkill -x`) — never the SNAC daemon (`speak.py serve`) |
| `duck.sh on\|off\|reset` | Refcounted ducking of other sink-inputs to `DUCK_PCT`. Never ducks `paplay` or browsers. `reset` also un-sticks streams `stream-restore` saved at exactly `DUCK_PCT`. State >5 min old is treated as a leak |
| `notify-phone.sh "<title>" "<msg>"` | KDE Connect, then ntfy (`~/.config/voicemode/ntfy-topic`); silent no-op if neither. Logs `.voice/notify-phone.log` |
| `ignis-remind.sh "<text>"` | Fired by a transient `ignis-reminder-<ms>` systemd-run timer: `agentspeak --force --raw` + phone push |
| `ignis-job.sh <job.json> [continue "<text>"]` | Runs one dispatched job; claude runs `--permission-mode acceptEdits` (`bypassPermissions` only when the record has `perm=full`). Speaks only on failure; notifies the phone either way |
| `ignis-aec.py serve\|on\|off\|status` | System echo cancellation (unit `ignis-aec`): loads PipeWire `module-echo-cancel` between the real speakers/mic and every app, makes `ignis_aec_sink`/`ignis_aec_source` the defaults, and keeps them so (devices changing, a new real device chosen → reload on it). Streams with an explicit `target.object` are left alone. `status` exits 0 when in place. State `~/.local/state/ignis-aec.json`; `IGNIS_AEC_ARGS` overrides the WebRTC options |
| `ignis-gamemode.sh on\|off\|toggle\|status` | Free the GPU for a game: records state in `.voice/gamemode.state`, stops hands-free if active, parks voicemode, unloads Ollama models, kills SNAC; `off` restores and re-warms Qwen |
| `fix-blue-mic.sh [method]` | Root only. Tries `portcycle uhubctl rebind authorized ioctl reenumerate` (and explicit `longcycle`), verifying capture after each. `DESKTOP_USER` (else `SUDO_USER`) names whose PipeWire to test with |

### Hooks, registry, services

| Script | Purpose |
|---|---|
| `claude-stop-hook.sh` | `Stop` (**synchronous**): upsert registry `idle` with last message/reply, speak via detached `agentspeak`, deliver a queued inbox relay as `{"decision":"block","reason":…}`. Private sessions: lifecycle only, relay dropped |
| `claude-notification-hook.sh` | `Notification` (matcher `permission_prompt\|idle_prompt\|agent_needs_input`): mark `needs_input`, speak verbatim; always exits 0 |
| `claude-session-hook.sh` | `SessionStart`/`SessionEnd`: registry `running`/`ended`; marks private on start when `IGNIS_PRIVATE=1` |
| `agent-registry.sh` | **Sole writer** of the session registry (below) |
| `opencode-health.sh` | Every 10 min (timer): restart `opencode-server` when unreachable, >2 s, or up >24 h; runs `agent-registry.sh maintain` |
| `ollama.sh` | `install`, `pull <m>`, `fix-torch`, `start`/`stop`/`restart`/`status`, `start-ollama`/`stop-ollama`, `unload`, `logs ollama`. Pins `OLLAMA_HOST` to :8000, `OLLAMA_KEEP_ALIVE=24h`, unsets `HSA_OVERRIDE_GFX_VERSION`/`HIP_VISIBLE_DEVICES`. Log `/tmp/ollama-server.log` |
| `dbox.sh` | `create`, `enter` (default), `run <cmd>`, `stop`, `rm`, `rebuild`, `status` for the `tts-amd` container (repo bind-mounted at the same path) |

**`agent-registry.sh`** — records in `.voice/agents/registry/<kind>-<sid>.json`; siblings
`private/` (marks), `locks/` (flock sidecars — never lock the record, rename replaces its
inode), `retired/`, `registry-bad/` (quarantine), `registry.log`. Every temp file is
`<path>.$$.tmp`. Readers take no lock (tmp+rename is atomic).

| Subcommand | Effect |
|---|---|
| `upsert <kind> <sid> [k=v ...]` | Create/update; writes anyway if the lock times out (`REG_LOCK_W`, 2 s) because it runs in the Stop hook. A private session keeps only `dir`/`status` |
| `list` / `retired` | JSON array of live / retired records |
| `sweep` | Stale `running`/`needs_input` (>`SWEEP_H` 12 h) and `idle` (>`SWEEP_IDLE_H` 24 h) → `ended` |
| `prune` | Retire records older than `PRUNE_D` (7 d) to `retired/`; quarantine unparseable ones; delete retired after `RETIRE_D` (90 d) |
| `maintain` | What schedulers call: `sweep` always, `prune` + `private-reap` every `PRUNE_EVERY_S` (3600) |
| `retire <kind> <sid>` | Set one aside (the board's dismiss) |
| `doctor` | Report debris, change nothing |
| `private <kind> <sid> [on\|off]` / `private-list` / `private-reap` | Query/set a mark / list marks / retire marks whose session is gone and older than `PRIV_KEEP_D` (90 d) |

`REG_LOCK_W_MAINT` (10 s) is the maintenance-pass lock wait (gives up instead of writing).

### Installers

`./install.sh` runs stages `preflight relocate container rocm venv ollama opencode
services validate` (`--stage X`, `--from X`, `--skip X`, `--list-stages`). The pieces:

| Script | Installs |
|---|---|
| `init-container.sh` | apt base layer inside the container (its distrobox init hook; repairs interrupted dpkg, never exits non-zero) |
| `install-rocm.sh` | ROCm 7.2.3 + ROCm PyTorch inside the container (root) |
| `install-voice.sh` | Claude hooks into `~/.claude/settings.json` (backup `.bak-voice`; **replaces** the four hook arrays), OpenCode plugin symlink, KDE Meta+Alt+I desktop file, seeds `~/.config/voicemode/projects`, `voicemode on` |
| `install-voicestack-service.sh` | `ignis-voicestack.service` (oneshot, 12 × `ollama.sh start` + probe at login). Mode 644: run with `bash` |
| `install-aec-service.sh` | `ignis-aec.service` (`python3 scripts/ignis-aec.py serve`, `PartOf=pipewire-pulse`, `ExecStopPost=… off`) |
| `install-web-service.sh` | `ignis-web.service` (`.venv/bin/python scripts/ignis-web.py`, `Wants=ignis-voicestack`) |
| `install-opencode-service.sh` | `opencode-server.service` (`WorkingDirectory=<repo>`, `OPENCODE_TTS_DISABLE=1`, `Restart=always`) + `opencode-health.timer`; kills any unsupervised twin first |
| `install-dream-timer.sh [--uninstall]` | `ignis-dream.timer` 03:30 daily, `Persistent=true`, explicit `PATH` for `opencode` |
| `install-bench-timer.sh` | `ignis-bench.timer` hourly at :20; skipped while `.voice/gamemode.state` exists |
| `install-handsfree.sh` | The retired `ignis-handsfree.service` — rollback only |
| `fetch-stt-model.sh [--list]` | Downloads the optional Parakeet export into `models/stt/` |

### Validation and evals

| Script | What it checks |
|---|---|
| `validate-voice.sh [--quick]` | Daemons, TTS→WAV, WAV→STT, null-sink loopback through `listen`, physical mic peak, `agentspeak`, voicemode gate, simulated and real Claude hooks, real `opencode run`, plugin recursion guard |
| `validate-ignis.sh [--quick]` | The controller end to end in a sandbox (`IGNIS_AGENTS_DIR` + `IGNIS_REGISTRY_ROOT`): routing, registry, hooks, jobs, confirmations, undo, reminders, clarify, noise gates, memory, dream, barge-in, docs naming every verb and op |
| `validate-web.sh [--quick]` | The browser server: WebSocket transport, presence, segmentation, speech queue, barge-in, TTL (drives `web-eval.py` and `web-page-eval.js`) |
| `bench-voice.sh` | Per-stage latency, silent and sandboxed (STT, clarify, route, ack, status, chat, recall, TTS) → `.voice/bench-history.log`. `IGNIS_REPO_DIR` benches another checkout's scripts |
| `ignis-listen-eval.py` | Generated speech (piper) → STT → real `handle()` via `ignis_eval_driver.py`, asserting the bound op of each turn in `ignis_eval_scenarios.py`; executes nothing. `-s NAME`, `--oracle`, `--text-only`, `--repeat N`, `--voices`, `--snr`, `--gain`, `--stt-engine whisper\|parakeet`, `--json`, `--list`, `-v`. Add a scenario for every live misroute |
| `ignis-speak-eval.py` | Renders through the live SNAC daemon; Whisper `small.en` judge (WER, missed vocab), loudness drift, clipping, latency. `--text` (A/B spellings for `orpheus/pronounce.py`), `--raw`, `--only short\|long`, `--repeat`, `--save`, `--curve`, `--max-wer`, `--max-drift`. Cache: `IGNIS_SPEAK_EVAL_CACHE`. `IGNIS_SNAC_SOCK` judges a daemon on another socket (a candidate voice) |
| `ignis-lexicon.py` | The pronunciation dictionary `orpheus/lexicon.toml`: `list`, `show TEXT` (per voice), `ab WORD CAND…` (judge on the live voice, `--carrier`, `--repeat`, `--play`), `add WORD SAY [--voice] [--before RE] [--after RE] --why` (placed above the general entry) |
| `stt-daemon-pids.py` | PIDs of the STT daemon by exact argv; the validate suites stop a daemon only if they started it |
| `stt-eval.py [--render] [--dir D]` | Whisper sizes on `stt-eval-sentences.txt`: WER, hotword recall, s/clip |
| `stt-eval-engines.py [--dir D]` | Whisper vs Parakeet (± vocab fix). `IGNIS_REPO` = repo root |
| `record-eval-set.sh` | Guided real-voice recording of the corpus into `.voice/stt-eval-real/` |
| `stt-mine.py [--days N] [--json]` | Mines `.voice/stt-history.jsonl` for mishears, low-confidence commands, hotword candidates (the dream runs it nightly) |
| `stt-eval-sentences.txt` | The eval corpus; `clipNN` = Nth non-comment line. Append, never insert |
| `run-v11-pipeline.sh` | Voice fine-tune (see [orpheus/README.md](../orpheus/README.md)) |

## 3. Configuration

Every tunable is an environment variable read at process start. systemd user units do
not read your shell rc files: use `systemctl --user edit <unit>` (`[Service]
Environment=X=Y`, then restart) or, for everything in the session,
`~/.config/environment.d/ignis.conf` (needs re-login). Interactive commands inherit your
shell.

### Config files

| File | Purpose |
|---|---|
| `~/.config/voicemode/enabled` | Presence/voicemode flag; existence is the value. Written by `voicemode` and by `ignis-web.py` |
| `~/.config/voicemode/web-token` | 32-hex token (0600) created by `ignis-web.py`; the page and `_speak_raw` authenticate with it. Delete to rotate, then reload the page |
| `~/.config/voicemode/projects` | `name<TAB>/abs/dir` per line (a literal tab). Project resolution and STT hotwords |
| `~/.config/voicemode/ntfy-topic` | ntfy topic (make it random: `echo "ignis-$(openssl rand -hex 8)" > …`) |
| `~/.claude/settings.json` | The four hooks (`install-voice.sh`). `Stop` must have no `"async"` key. Sessions snapshot hooks at start |
| `~/.config/opencode/opencode.jsonc` | **Hand-made.** Must define the tool-less `oneshot` agent (below); keep provider keys as `{env:VAR}` |
| `~/.config/opencode/plugin/voice.js` | Symlink to `opencode-plugin/voice.js`; skips `voicemode-internal` sessions and everything when `OPENCODE_TTS_DISABLE` is set |

```jsonc
{ "agent": { "oneshot": {
    "description": "Tool-less one-shot answers for the voice pipeline",
    "tools": { "*": false } } } }
```

Without `oneshot`, `llm_run` (the dream) fails; with a tool-ful agent the model has run
`./speak` itself server-side.

### Environment variables

**Models and inference**

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_SMART_MODEL` | `hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:UD-Q3_K_XL` | The one live LLM (controller, `ignis-web` warm-up). No fallback model; each caller degrades to a template |
| `IGNIS_SMART_NUM_GPU` | `99` | Ollama `num_gpu` for it (controller, `ignis-web`). Must equal `LOCAL_LLM_NUM_GPU`. `auto` omits it |
| `IGNIS_N_CPU_MOE` | `21` | Read by `ollama.sh start`: becomes `LLAMA_ARG_N_CPU_MOE`, the number of layers whose MoE expert weights stay in RAM. Restart Ollama to change it. Lower = faster Qwen but more VRAM |
| `LOCAL_LLM_MODEL` | same Qwen tag | Model for `llm.sh llm_run_local` (agentspeak, ignisify, gamemode warm-up, dream fallback). Keep equal to `IGNIS_SMART_MODEL` |
| `LOCAL_LLM_NUM_GPU` | `99` | `num_gpu` for `llm_run_local` |
| `OLLAMA_URL` | `http://localhost:8000` | Chat/embedding endpoint. Does **not** move speech synthesis (`speak.py --ollama-url`) or `ollama.sh`'s hardcoded port |
| `LLM_MODEL` | `zai-coding-plan/glm-5.1` | Cloud model for `llm_run` |
| `IGNIS_DREAM_MODEL` | `zai-coding-plan/glm-5.1` | Cloud model for the dream |
| `IGNIS_DREAM_TIMEOUT` | `300` | Seconds per cloud dream attempt (process group killed on timeout) |
| `IGNIS_DREAM_RETRIES` | `1` | Cloud retries (30 s cooldown) before the local-Qwen fallback; `0` to skip straight to local |
| `IGNIS_EMBED_MODEL` | `qwen3-embedding:0.6b` | Recall embeddings; without it recall is keyword-only |
| `OPENCODE_PORT` | `4096` | OpenCode port; baked into the unit at install — re-run `install-opencode-service.sh` after changing |
| `OPENCODE_LOG` | `<repo>/.opencode-serve.log` | Log of an unsupervised fallback server |
| `OPENCODE_TTS_DISABLE` | unset | Set `1` in the server's env so the plugin never speaks internal calls |

`num_ctx` is `8192` at every call site; any mismatch, or a differing `num_gpu`, makes
Ollama reload Qwen per call and evict the TTS model.

**Speech synthesis** (`orpheus/speak.py`)

| Variable | Default | Effect |
|---|---|---|
| `ORPHEUS_FIRST_FRAMES` | `3` | Frames buffered before first audio (lower = sooner, rougher) |
| `ORPHEUS_CTX_FRAMES` | `4` | Context frames per later chunk; `0` = non-overlapped decoding |
| `ORPHEUS_FADE_MS` | `5` | Cross-fade at chunk seams |
| `ORPHEUS_STREAM_DUMP` | unset | Append every PCM chunk to this path (debug; unbounded) |

**Speech recognition**

| Variable | Default | Effect |
|---|---|---|
| `STT_MODEL` | `small` | Whisper size; applied when the daemon spawns |
| `STT_ENGINE` | `whisper` | or `parakeet` (no confidence → every confidence gate fails open) |
| `STT_PARAKEET_DIR` | `<repo>/models/stt/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8` | Parakeet export |
| `IGNIS_STT_FIX` | `1` | `0` disables fuzzy vocabulary correction |
| `LISTEN_NAME`, `MIC_TARGET`, `MIC_PULSE_DEVICE` | — | See [`listen`](#listen) |

**Browser front-end** (`ignis-web.py`, except where noted)

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_WEB_HOST` / `IGNIS_WEB_PORT` | `127.0.0.1` / `8787` | Bind; non-loopback logs a warning |
| `IGNIS_WEB_ORIGINS` / `IGNIS_WEB_HOSTS` | unset | Extra allowed `Origin` / `Host` values (comma-separated) |
| `IGNIS_WEB_LOG` | `<repo>/.voice/web.log` | Log, rotated by rename at 2 MB |
| `IGNIS_WEB_LEAD` | `0.25` | Seconds of playback lead TTS sends are paced to |
| `IGNIS_VOICEPRINT` | `auto` | `auto` (shadow until 20 s / 5 pieces are enrolled, then enforce), `enforce`, `shadow` (score and log only), `off` (no model) |
| `IGNIS_VOICEPRINT_MIN` | `0.30` | Open-mic segments with ≥ 2 s of speech scoring below this are not routed, shown struck through as "not your voice" (centroid cosine; user 0.41–0.77, TV ≤ 0.24 on 2026-11-27) |
| `IGNIS_VOICEPRINT_MIN_SPEECH` / `_SHORT_MIN` | `2.0` / `0.10` | Shorter speech is judged only against the lower floor (1–2 s) or not at all (< 1 s) — short clips score unreliably |
| `IGNIS_VOICEPRINT_BARGE_MIN` | `0.25` | Open-mic speech over Ignis stops him once it scores this (checked at 1 s and 2 s of speech) |
| `IGNIS_VOICEPRINT_THREADS` | `2` | Torch CPU threads for the embedding |
| `IGNIS_BRAIN` | `1` | `0` switches the brain off: `brain.ask` refuses, nothing is queued |
| `IGNIS_BRAIN_CMD` / `IGNIS_BRAIN_MODEL` | `claude` / CLI default | The brain's Claude binary and model |
| `IGNIS_BRAIN_TIMEOUT` | `900` | Seconds one brain request may take |
| `IGNIS_BRAIN_CWD` | `~/.local/state/ignis-brain` | Where the brain runs (outside the repo, so no CLAUDE.md/AGENTS.md is read) |
| `IGNIS_BRAIN_SESSION_TURNS` / `_HOURS` | `30` / `12` | When the brain starts a fresh session (memory is re-injected) |
| `IGNIS_BRAIN_ROUNDS` | `3` | Follow-ups the brain may give one task before it must report |
| `IGNIS_BRAIN_DISPATCH_MAX` | `3` | New tasks per brain request |
| `IGNIS_AUTHORITY_AFTER` | `3` | Approvals in a row that grant Ignis a kind of action |
| `IGNIS_APPROVAL_TTL` | `1800` | Seconds an approval card waits |
| `IGNIS_PROJECT_ROOTS` | `~:~/dev:~/Projects:~/projects:~/src:~/code` | Where git repos are discovered as projects (direct children only); empty disables |
| `IGNIS_QUIET` | set by ignis-job.sh | `1` on a task the brain follows: the Claude Stop hook does not narrate it (the brain reports instead) |
| `IGNIS_VOICE` | set by ignis-web | `you` when the speaker is vouched for (push-to-talk, or a voiceprint match): the controller then never discards the utterance as overheard media |
| `IGNIS_WEB_SLICE` | `0.04` | TTS forward slice, seconds |
| `IGNIS_WEB_DUCK` | `1` | `0` = don't duck other PC audio while the tab speaks |
| `IGNIS_WEB_IDLE_DEAD` | `75` | Seconds of client silence before the reaper drops a session |
| `IGNIS_WEB_PRESENCE_LINGER` | `20` | Seconds the presence flag survives the last tab closing |
| `IGNIS_WEB_RELEASE_GPU` | `1` | Unload Ollama models and stop SNAC when the last tab closes; `0` keeps them resident |
| `IGNIS_WEB_WARM` | `1` | Warm Qwen when the first tab connects; `0` disables |
| `IGNIS_LEXICON` | `orpheus/lexicon.toml` | Pronunciation dictionary read by `pronounce.normalize` (re-read when its mtime changes; a broken edit keeps the last good copy) |
| `IGNIS_TTS_ENGINE` | `pocket` | Voice daemon behind `orpheus/.snac.sock`: `pocket` (`orpheus/pocket.py`, CPU only, no VRAM; reference built from `orpheus/pocket-ref.clips`), `orpheus` (Ollama `ignis-orpheus` + SNAC) or `qwen3tts` (`orpheus/qtts.py`, opt-in; `./install.sh --stage qtts`). Read by ignis-web (replaces a daemon of another engine on next use), `_speak_raw`, validate-web and the speak eval; to change it, `systemctl --user edit ignis-web` → `Environment=IGNIS_TTS_ENGINE=orpheus`, then restart |
| `QTTS_MODEL` | `orpheus/ignis-qtts` | qtts.py: fine-tuned custom-voice checkpoint; if absent, Base model cloning `QTTS_REF` (`orpheus/qtts-ref.wav` + `.txt`) |
| `POCKET_REF` / `POCKET_THREADS` | `orpheus/pocket-ref.wav` / `4` | pocket.py: the Ignis clip it clones zero-shot; CPU threads |
| `QTTS_SCHED` | `3,4,6,8` | qtts.py: streaming chunk sizes in 80 ms frames, last repeats |
| `IGNIS_WEB_AGENTS_POLL` | `4` | Board poll interval while a tab is open |
| `IGNIS_WEB_SINK` | `1` | Read by `_speak_raw`: `0` always uses local `paplay` |
| `IGNIS_WEB_BASE` | `http://127.0.0.1:8787` | Read by `_speak_raw`: sink target (tests) |
| `IGNIS_SPEAK_SOURCE` | `cli` | Read by `_speak_raw`: utterance tag (`agentspeak` sets its `--source`) |

**Controller, noise gates, state**

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_DISPATCH_DEFAULT` | empty | Project assumed when a dispatch names none; empty = ask |
| `IGNIS_NOISE_CONF` | `-0.9` | avg_logprob floor; below = noise |
| `IGNIS_NOISE_COMP` | `2.4` | Compression-ratio ceiling |
| `IGNIS_NOISE_NO_SPEECH` | `0.6` | no_speech_prob ceiling (applied when conf ≤ -0.5) |
| `IGNIS_STT_CONF` / `_COMP` / `_NO_SPEECH` | unset | This utterance's scores, injected by the listener; override `.voice/stt-last.json` |
| `IGNIS_WEB` | unset | Set to `1` by `ignis-web.py` for the controller it spawns (enables gate-verdict lines on stderr) |
| `IGNIS_NO_SPEAK` | unset | Truthy: controller logs instead of speaking (bench, validation) |
| `IGNIS_AGENTS_DIR` | `<repo>/.voice/agents` | Controller state: `jobs/`, `context.jsonl`, `focus.json`, `confirm/`, `clarify-pending.json`, `reminders.jsonl`, `memory/` |
| `IGNIS_REGISTRY_ROOT` | `<repo>/.voice/agents` | The machine-wide half: `registry/`, `private/`, `locks/`, `retired/`, `inbox/`. Tests only — a hook must never set it |
| `IGNIS_PRIVATE` | unset | `1` at agent launch marks the session private |
| `SWEEP_H`, `SWEEP_IDLE_H`, `PRUNE_D`, `RETIRE_D`, `PRUNE_EVERY_S`, `PRIV_KEEP_D`, `REG_LOCK_W`, `REG_LOCK_W_MAINT` | see [registry](#hooks-registry-services) | `agent-registry.sh` tuning |
| `DUCK_PCT` | `30` | Duck level |
| `DUCK_EXCLUDE` | `paplay` | App name never ducked |
| `DUCK_EXCLUDE_RE` | `firefox\|chrom\|brave\|vivaldi\|msedge\|microsoft edge\|opera\|librewolf\|zen\|epiphany\|webkit` | Case-insensitive app regex never ducked; set empty to duck browsers again |
| `NTFY_SERVER` | `https://ntfy.sh` | ntfy base URL |

**Retired hands-free listener only** (`ignis-handsfree.py`): `HANDSFREE_DEVICE`, `HANDSFREE_LOG`,
`HANDSFREE_NO_ACK`, `IGNIS_AEC`, `IGNIS_CMD_SIL_MS` (1400), `IGNIS_CONV_IDLE_S` (90),
`IGNIS_NOISE_STREAK` (3), `IGNIS_MEDIA_WAKE_CONF` (-0.6), `IGNIS_MEDIA_WINDOW` (120),
`IGNIS_MEDIA_CHATTER_MIN` (3).

### Settings that must agree

`IGNIS_SMART_NUM_GPU` = `LOCAL_LLM_NUM_GPU` and `IGNIS_SMART_MODEL` = `LOCAL_LLM_MODEL`
(set both in `environment.d`; otherwise each alternation reloads Qwen and evicts Orpheus —
`ollama ps` must list both after a speak). Also: `OPENCODE_PORT` in env and unit;
`OLLAMA_URL` and the port constant in `scripts/ollama.sh`.

## 4. State and logs

All under `<repo>/.voice/`. Logs are append-only and rotate by rename to `.1` at 2 MB;
shared JSON is written tmp + `os.replace`; lock files are opened in append mode
(`8>>`). Keep it that way — see [the D-state section](#processes-are-stuck-in-uninterruptible-d-state-or-the-disk-wedges).

| Path | What |
|---|---|
| `speak-debug.log` | `_speak_raw` output, return codes, every drop/discard reason — look here first when nothing is spoken |
| `agentspeak.log` | Every spoken summary |
| `speak.lock`, `speak-lock-holder`, `speak-epoch` | Speech serialization, its holder, the barge-in epoch |
| `ignis.log` | Controller stderr (routing, gates, errors) |
| `web.log` | `ignis-web.py`: sessions, presence, rejections, barge-ins, drops, GPU release/warm |
| `stt-daemon.log` | STT daemon lifecycle and timings |
| `stt-history.jsonl` | Every transcription `{ts, text, avg_logprob, duration, elapsed, source}` |
| `stt-last.json`, `stt-spawn.lock` | Latest transcript's scores; the one-spawner lock |
| `claude-hook.log` | Every Claude hook firing, incl. relay deliveries |
| `opencode-health.log`, `notify-phone.log`, `bench-history.log` | Watchdog, phone pushes, bench trend |
| `duck-*`, `gamemode.state`, `*-recording.wav` | Ducking state; game mode on (bench skips); `listen` scratch |
| `agents/` | Controller state (`IGNIS_AGENTS_DIR`) and the registry (`IGNIS_REGISTRY_ROOT`); `agents/memory/` holds `long-term.json`, `state.json`, `last-status.json`, `facts-emb.jsonl`, `archive/` |
| `agents/inbox/claude-<sid>.json` | Queued relay, consumed once by the Stop hook |
| `agents/brain/` | `state.json` (thinking/idle, session id, last reply), `queue/`, `notes.jsonl` (decisions on its cards, read once), `mcp.json`, `brain.log` |
| `agents/authority.json` | Learned authority: per kind, approvals, rejections, streak, granted |
| `agents/voiceprint/` | `profile.npz` (the user's voice embeddings, newest 60; biometric, never leaves the machine), `scores.jsonl` (every scored segment: source, score, verdict, text), `enroll-last.wav` (the last `record`) |

Elsewhere: `orpheus/.snac-daemon.log`, `/tmp/ollama-server.log`,
`<repo>/.opencode-serve.log`, `/dev/shm/ignis-web/` (web STT scratch WAVs), and the
journal (`journalctl --user -u ignis-web|opencode-server|ignis-voicestack|ignis-dream`).

## 5. Troubleshooting

Most of the stack fails quietly by design, so "nothing happened" is the usual symptom.
Read `.voice/speak-debug.log`, `.voice/web.log` and `.voice/ignis.log` first.

### Nothing is spoken at all

Work down the list.

1. **voicemode is off.** `agentspeak` exits 0 silently without the flag.
   Check `voicemode status` → fix `voicemode on`. With `ignis-web` running the flag
   follows the tabs (cause 8); `ignis-gamemode.sh on` also parks it.
2. **`speak` hides errors.** `--silent` is the default. Check/fix: `speak -v "test"`.
3. **The speech lock is held.** Check `cat .voice/speak-lock-holder` (timestamp, pid,
   text). Fix: kill that pid. New call sites into the speech path must close fd 9.
4. **Discarded by the barge-in epoch.** A recording start (`hush.sh`) bumped
   `.voice/speak-epoch`; anything queued before it discards itself. Check
   `speak-debug.log` for the reason. Expected behaviour.
5. **`--ttl` expired.** Acks waited past their TTL for the lock. Check `speak-debug.log`
   (`discarded (ttl …)`). Expected behaviour.
6. **The sink is not draining** (local path). Check `pactl info | grep 'Default Sink'`;
   `paplay /usr/share/sounds/freedesktop/stereo/complete.oga`. Fix: pick a live sink
   (an unplugged HDMI output stalls it).
7. **The TTS stack is down.** Check bottom-up: `IGNIS_WEB_SINK=0 _speak_raw "test"`,
   `curl -s localhost:8000/api/tags`, `ls orpheus/.snac.sock`, then read
   `orpheus/.snac-daemon.log`. Fix: the missing piece — Ollama (`ollama.sh start`), the
   `ignis-orpheus` model, `.venv`, the container, or ROCm (see
   [`(null)`](#null-no-such-file-or-directory-and-the-daemons-never-start)). If Qwen is
   down, `agentspeak` still speaks a canned line, so total silence is the gate, lock or
   audio path.
8. **The web server is up but no tab is connected.** `_speak_raw` sends to
   `ignis-web` first, and with zero sessions the server answers
   `200 {"queued":false}`; the sink returns `2` and drops the utterance on purpose
   (page-gating — no talking to an empty room). Only `1` (server unreachable) falls
   back to `paplay`. Check: `curl -s localhost:8787/healthz` (`"sessions":0`),
   `tail .voice/speak-debug.log` (`dropped (no browser session)`). Fix: open
   `http://127.0.0.1:8787/` and click Connect, or `IGNIS_WEB_SINK=0` for the speaking
   process to force the local speakers.

### Speech is garbled, cuts off, or plays late

- **Cut off mid-sentence:** `hush.sh` ran (a recording start, "be quiet", or a
  browser barge-in). If nobody spoke, see the browser self-hearing entry below.
- **Clipped start in loopback tests:** an idle sink suspended; keep it fed with silence.
- **Choppy/rough:** tune `ORPHEUS_FIRST_FRAMES` / `ORPHEUS_CTX_FRAMES` /
  `ORPHEUS_FADE_MS`; dump with `ORPHEUS_STREAM_DUMP`.
- **Mispronounced words:** `scripts/ignis-lexicon.py ab WORD CAND1 CAND2` ear-tests the
  spellings on the live voice (add `--carrier "…{}…"` for the real sentence, `--play` to
  hear them) and prints the `add` command for a winner; entries live in
  `orpheus/lexicon.toml` and take effect on the next sentence. `show "text"` prints what
  each voice is told.
- **Plays after you moved on:** check the epoch moves:
  `cat .voice/speak-epoch; bash scripts/hush.sh; cat .voice/speak-epoch`.
- **Loud at the end, quiet while talking:** a browser was being ducked. Browsers are
  excluded by `DUCK_EXCLUDE_RE`; run `bash scripts/duck.sh reset` once to clear a
  persisted level.

### The microphone records silence

- **PipeWire needs a numeric node id**; name targets and autoconnect record zeros with no
  error. Check `wpctl inspect @DEFAULT_AUDIO_SOURCE@`; fix `MIC_TARGET=<id> listen`.
- **Sink monitors** only record via the pulse layer: `MIC_PULSE_DEVICE=x.monitor listen`.
- **Dead-mic guard** (peak ≤ 5) fired: speak closer, then suspect the wedge below.
- Hardware verdict: `sudo scripts/fix-blue-mic.sh` prints the live capture peak first.

### The mic delivers no frames after a reboot

The Blue mic's firmware wedges when it is enumerated and the xHCI controller then resets
under it with power on — every boot (BIOS POST enumerates it, the kernel resets the bus).
No software reset revives it. Check: zero peak, or reads that block. Fix now: replug at
the **mic** end, or try `sudo scripts/fix-blue-mic.sh`. Fix permanently in BIOS: ErP Ready
(S4+S5) **and** Fast Boot with USB support disabled/partial. Warm reboots still wedge it.

### Transcription is slow or times out

- **First call after boot** loads the model (up to 120 s). Warm it:
  `transcribe .voice/stt-test.wav`.
- **Many `transcribe.py serve` processes:** stop the spawner first; the spawn lock and
  bind-before-load normally prevent a herd.
- **Always slow:** check `STT_MODEL`/`STT_ENGINE`; decide changes with
  `record-eval-set.sh` + `stt-eval.py --dir .voice/stt-eval-real`, not synthetic clips.

### Transcription gets words wrong

- Hotwords are rebuilt per request from agent terms, task codenames and
  `~/.config/voicemode/projects`; a project missing there keeps coming back mangled.
  One-off: `transcribe clip.wav --hotwords "tts-amd,Locke"`.
- `IGNIS_STT_FIX=0` shows the raw output before fuzzy correction.
- The clarifier repairs the rest against context, but skips confident transcripts with
  no vague references.
- Mine real history: `python3 scripts/stt-mine.py --days 7`; feed findings into the
  static hotwords and `stt-eval-sentences.txt`.
- For a command that routes wrong, reproduce with `scripts/ignis-listen-eval.py
  --oracle` (fails on text = brain; fails only on audio = STT) and add a scenario.

### Ignis mishears the TV, or responds to media

Audio the **PC** plays (games, videos, music) is cancelled by `ignis-aec`:
`python3 scripts/ignis-aec.py status` must show the module, the real speakers and mic, and
`default: ignis_aec_sink / ignis_aec_source`. An app pinned to a real device bypasses it
(`pactl list sink-inputs`, `target.object`). A TV playing its own apps is not PC audio and
cannot be cancelled: the voiceprint gate drops it in open mic instead.
`.venv/bin/python scripts/ignis_voiceprint.py status` must say `enforcing`; if it says
shadow, enrol (`… record`, or hold push-to-talk for a few sentences). `web.log` names each
drop (`dropped 2.4s of open-mic speech: not the user's voice`); speech under 2 s is judged
leniently and under 1 s not at all, so short TV fragments still reach the gates below.
If your own open-mic commands get dropped, run `… calibrate`, then `… record` again
in your usual spot. The gates are `scripts/ignis_noise.py` (`IGNIS_NOISE_CONF/-COMP/-NO_SPEECH`); raise the
floors before disabling anything, and keep `STT_ENGINE=whisper`. Confirmations are not at
risk at any confidence: voice can arm an elevated dispatch or undo but only a click on
the page redeems it.

### Ignis talks over himself, or will not stop when you speak

On the browser path the system canceller (`ignis-aec`) removes everything the PC plays
and the page's echo cancellation works on the rest (docs/architecture.md §3.2). If talking
over him stopped working after it arrived, compare with it off:
`systemctl --user stop ignis-aec` (restores the real devices; `start` puts it back).
With the voiceprint enforcing, open-mic speech stops him only once it sounds like you
(after 1 s, or 2 s, of speech; `web.log`: `speech over Ignis doesn't sound like the
user`); push-to-talk always stops him at once. `IGNIS_VOICEPRINT=shadow` restores
instant barge-in.

**Doubled speech** means a guard is missing: internal sessions are titled
`voicemode-internal`, the OpenCode server runs with `OPENCODE_TTS_DISABLE=1`, and hooks
must not be registered twice (`jq '.hooks' ~/.claude/settings.json`).

### The browser page won't connect, has no audio, or hears itself

- **Connect does nothing:** the AudioContext needs the click; look in devtools for a mic
  permission denial or a WebSocket that never opens.
- **403, or WebSocket close 1008 "bad host/origin":** only `localhost:8787` /
  `127.0.0.1:8787` are accepted. Check `grep rejected .voice/web.log`; add names with
  `IGNIS_WEB_HOSTS` / `IGNIS_WEB_ORIGINS`.
- **Close 1008 token error:** a stale page or hand-rolled client. Reload the served page;
  `.venv/bin/python scripts/ignis-web.py --print-token` prints the current token.
- **No speech in the tab:** `curl -s localhost:8787/healthz` must show `sessions` ≥ 1.
- **He hears himself:** the browser's input must be the default (`ignis_aec_source`,
  "Ignis echo-cancelled mic", while `ignis-aec` runs; the raw Blue mic without it), his
  voice must play through the default output, and the capture constraints must keep
  `echoCancellation:true, autoGainControl:false`.
- **Another tab took over:** the newest connection owns mic and speakers; older tabs
  become observers with only a log warning.
- **A reminder or announcement with no tab open was not spoken:** dropped, not queued.
  The phone push from `notify-phone.sh` is what survives.
- **First command after opening the page is slow:** the last tab closing released the
  GPU (`IGNIS_WEB_RELEASE_GPU`); the first tab re-warms Qwen (`IGNIS_WEB_WARM`), and
  SNAC restarts on the first utterance. `web.log` shows `brain warm in …s`.

### Replies take minutes instead of seconds

Healthy warm figures: status ~2 s, chat ~4 s, dispatch ~4 s, "stop task N" ~1.3 s.

- **Model reloads:** `num_ctx` (8192) and `num_gpu` must match at every call site
  (`IGNIS_SMART_NUM_GPU` = `LOCAL_LLM_NUM_GPU`). Check `ollama ps` after a speak shows
  both Qwen and `ignis-orpheus`; if not, raise `IGNIS_N_CPU_MOE` and restart Ollama
  (`scripts/ollama.sh stop-ollama && scripts/ollama.sh start-ollama`). Orpheus loaded
  before Qwen gets evicted by it (Ollama predicts Qwen's full size), so reload Qwen
  first, then the voice.
- **Qwen not loaded at all:** with no fallback, a cold or unreachable Qwen makes routing
  time out into chat and replies fall back to templates. Check `curl -s
  localhost:8000/api/ps`.
- Measure: `bash scripts/bench-voice.sh; tail .voice/bench-history.log`.

### OpenCode returns empty turns

Affects only the nightly dream now. `opencode-server.service` must have
`WorkingDirectory=<repo>` (served from `$HOME` it returns empty turns silently), and only
one server may own `:4096`. Check `systemctl --user cat opencode-server | grep
WorkingDirectory`; fix `bash scripts/install-opencode-service.sh`. Days-old servers
degrade; the watchdog restarts them, and a manual `systemctl --user restart
opencode-server` is always safe.

### Ignis's brain does nothing, or keeps asking

`ignis-brain.py status` shows the last reply and `last_error`; `agents/brain/brain.log`
has each `claude` exit and its stderr. "My deliberations came to nothing" means the
`claude -p` call failed (auth, network, timeout). A stuck "thinking" clears itself after
20 minutes on the page; `ignis-brain.py reset` drops a confused session. It asks
before every change until you approve the same kind of request
`IGNIS_AUTHORITY_AFTER` times in a row; one Decline sets that kind back to zero. The
Authority panel on the page shows each kind's streak; `ignis-ctl.py op authority.list`
from a terminal.

### The agent went agentic, or spoke by itself

The `oneshot` agent is missing or has tools. Check for a `"tool"` part in an internal
session: `curl -s localhost:4096/session/<id>/message | jq '[.[].parts[]?.type]'`. Fix:
recreate `~/.config/opencode/opencode.jsonc` as in [Config files](#config-files).

### Claude Code hooks do nothing

- Sessions started before `install-voice.sh` keep their old hooks — restart them.
- `Stop` must be synchronous (no `"async"`), or relays silently stop.
- Anything a hook spawns must use `setsid -f`, not `nohup &`.
- `jq` is required by every hook and the installer.
- Relays are delivered at turn boundaries; an idle session holds the message.
- Check: `jq '.hooks' ~/.claude/settings.json`, `tail .voice/claude-hook.log`.

### Hotkeys do nothing

The only hotkey is **Meta+Alt+I** → `<repo>/ignis --toggle`, registered on KDE through
`~/.local/share/applications/net.local.ignis.desktop` (`X-KDE-Shortcuts=`) and
`kbuildsycoca6`. Check `grep X-KDE-Shortcuts ~/.local/share/applications/net.local.*`.
Elsewhere bind it yourself: sway/i3 `bindsym $mod+Mod1+i exec <repo>/ignis --toggle`;
Hyprland `bind = SUPER ALT, I, exec, <repo>/ignis --toggle`; GNOME a custom keybinding in
`org.gnome.settings-daemon.plugins.media-keys`; or `keyd`/`swhkd`.

### Processes are stuck in uninterruptible D-state, or the disk wedges

ntfs3's truncate path can wedge an inode under concurrent `O_TRUNC`; then every open of
it, and the directory, hangs until reboot. Nothing is on ntfs3 any more (the repo is on
btrfs, `/var/mnt/hdd` is ext4), but the rules are cheap and stay: append-only
logs rotated by `mv`, tmp + `os.replace` for shared files, append-mode lock opens,
per-process `<path>.$$.tmp` temp names. Check
`ps -eo pid,stat,wchan:24,cmd | awk '$2 ~ /D/'` (`do_truncate` is the tell). Stop the
spawner; never test-truncate a suspect file. Do not touch the dead
`orpheus/.stt-daemon.log` in the old tree.

**The panel says "N records could not be read":** `scripts/agent-registry.sh doctor`
names them; `prune` moves them to `.voice/agents/registry-bad/` and the count clears.

### Audio apps are stuck quiet

A duck leaked and `stream-restore` saved the app at 30 %. Fix:
`bash scripts/duck.sh reset`.

### Everything went silent after restarting PipeWire

Restarting `pipewire` without `wireplumber` leaves the graph unlinked. Fix:
`systemctl --user restart pipewire wireplumber pipewire-pulse`. No script here restarts
PipeWire.

### A game makes everything stutter

Models and game share 16 GB of VRAM. Use `bash scripts/ignis-gamemode.sh on` … `off`
(restores the recorded state). While on, voicemode reads off and the bench skips. Closing
every browser tab also frees the GPU (`IGNIS_WEB_RELEASE_GPU`). If speech is dead and
`.voice/gamemode.state` exists, game mode was never turned off.

### Nothing works after a reboot

Check `systemctl --user status ignis-voicestack ignis-web opencode-server`,
`journalctl --user -u ignis-voicestack -n 50`, `curl -s localhost:8000/api/version`.
`ignis-web` only `Wants=` the voicestack, so a served page proves nothing. Usual causes:
game mode still on, container stopped (`scripts/dbox.sh status`), podman not ready.
Fix: `bash scripts/ollama.sh start; systemctl --user restart ignis-voicestack ignis-web`.
Then check the mic (warm reboots wedge it).

### Every command fails right after cloning

`REPO_DIR` is hardcoded in ~30 files (scripts, units, `Modelfile`, container bind mount).
Fix: `./install.sh --stage relocate`, then restart the container. `voicemode` is the one
command that works regardless.

### `(null): No such file or directory`, and the daemons never start

The dynamic loader, not Python: ROCm is missing inside the container, so `torch` (SNAC)
and `ctranslate2` (Whisper) cannot load. Check `scripts/dbox.sh run 'ls -d /opt/rocm/lib'`
and `scripts/dbox.sh run '<repo>/.venv/bin/python -c "import torch"'`. Fix:
`./install.sh --stage rocm`. Cause: a container rebuild (`dbox.sh rebuild` wipes
`/opt/rocm`; the bind-mounted venv survives).

### The container exits immediately, or every `dbox.sh` command restarts it

`Exited (100)` = apt failed in the init hook (usually interrupted dpkg). Check
`podman logs --tail 20 tts-amd`, `podman exec -u root tts-amd dpkg --audit`. Fix:
`podman stop tts-amd && podman start tts-amd` (the hook self-repairs). By hand: set
`/etc/locale.gen` to `en_US.UTF-8 UTF-8`, then `dpkg --configure -a`.

### Ignis asks "Which project is that for?" every time

Intended for a dispatch that names no project. Set `IGNIS_DISPATCH_DEFAULT=<project>`
for a default, and list projects in `~/.config/voicemode/projects`. A pending question
lives in `.voice/agents/clarify-pending.json` for 3 minutes; the next utterance completes
it. If Qwen is unreachable the clarifier fails open and raw text passes through.

### Phone notifications never arrive

`notify-phone.sh` is a silent no-op with neither KDE Connect nor ntfy set up. Check
`kdeconnect-cli -l`, `bash scripts/notify-phone.sh Ignis test`,
`tail .voice/notify-phone.log`. Fix: create `~/.config/voicemode/ntfy-topic` and
subscribe to it.

### Memory stops growing, or "do you remember…" finds nothing

Check `systemctl --user list-timers ignis-dream.timer`,
`journalctl --user -u ignis-dream -n 50`, `ignis --memory`, `ignis --recall "q"`. Run now:
`systemctl --user start ignis-dream.service`. The dream needs `opencode` on the unit's
`PATH` for the cloud attempt and falls back to local Qwen; recall needs
`OLLAMA_HOST=localhost:8000 ollama pull qwen3-embedding:0.6b`.

### Health checks

| Command | Proves |
|---|---|
| `_speak_raw "test"` (with `IGNIS_WEB_SINK=0` for the speakers) | TTS alone: no LLM, lock or voicemode |
| `transcribe .voice/stt-test.wav` | STT round trip (and warms the daemon) |
| `ignis --once "status report"` / `ignis --route "…"` | One command end to end / routing only |
| `python3 scripts/ignis-ctl.py plan "<utterance>"` | The exact op and args an utterance binds to, nothing executed |
| `curl -s localhost:8787/healthz` | `{"ok":true,"sessions":N,"speaking":bool}` — `sessions` decides whether the web sink is heard |
| `OLLAMA_HOST=localhost:8000 ollama ps` | Both Qwen and `ignis-orpheus` resident |
| `systemctl --user status ignis-web ignis-voicestack opencode-server` | Units that should be up (`ignis-handsfree` is expected disabled) |
| `scripts/validate-ignis.sh`, `validate-voice.sh`, `validate-web.sh` | Behaviour suites (they do not check prerequisites like `jq`) |
