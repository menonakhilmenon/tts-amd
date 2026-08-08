# Configuration

There is no configuration file for the pipeline itself. Every tunable is an
environment variable, read once when a process starts, with the default compiled
into the script that reads it. Nothing is reloaded at runtime: change a variable
and you must restart whatever reads it.

Alongside that there are a handful of files under `$HOME` — the voicemode flag,
the project map, the phone topic, and the Claude Code and OpenCode integration
files. Those are listed in [Configuration files](#configuration-files) below.

Repo paths in this document are relative to the checkout, written `<repo>` where
an absolute path is needed. The checkout location itself is not configurable —
it is baked into every script as a `REPO_DIR` constant; see
[installation.md § path relocation](installation.md#path-relocation).

## Where to set environment variables

The daemons — the browser front-end, the OpenCode server, the dream timer, the
bench timer — are started by **systemd user units**. A systemd user service does
not read `~/.bashrc`, `~/.profile`, or anything else your shell sources, so
exporting a variable in your shell changes nothing for them. The same is true of
the KDE hotkeys, which are launched from `.desktop` files.

Use a systemd drop-in for the unit you actually want to affect:

```bash
systemctl --user edit ignis-web.service
```

which opens an override file where you add:

```ini
[Service]
Environment=IGNIS_CMD_SIL_MS=1800
Environment=IGNIS_MEDIA_CHATTER_MIN=5
```

then:

```bash
systemctl --user restart ignis-web.service
```

`systemctl --user edit` writes `~/.config/systemd/user/<unit>.d/override.conf`
and reloads the manager for you. Overrides survive re-running the installers,
which only rewrite the base unit file.

To set a variable for *everything* in the session — user units, hotkeys and
your terminals alike — use an environment generator file instead:

```bash
# ~/.config/environment.d/ignis.conf
IGNIS_SMART_NUM_GPU=20
LOCAL_LLM_NUM_GPU=20
```

These are read by the systemd user manager at login, so a full logout and login
is needed for a change to take effect. This is the right place for the settings
that [must agree](#settings-that-must-agree) across several processes, precisely
because it is one place.

For a one-off experiment, set the variable inline on a foreground command:

```bash
IGNIS_CMD_SIL_MS=2200 ignis --handsfree
STT_ENGINE=parakeet transcribe clip.wav
IGNIS_NO_SPEAK=1 ignis --once "status report"
```

> Interactive commands (`ignis`, `listen`, `speak`, `transcribe`) *do* inherit
> your shell environment, so a shell export works for them and not for the
> service. That asymmetry is the usual reason a tuning change "did nothing":
> the hands-free daemon never saw it.

---

## Configuration files

| File | Purpose | Format | Written by |
|---|---|---|---|
| `~/.config/voicemode/enabled` | Global kill switch for spoken agent replies | Zero-byte file — its **existence** is the entire value | `voicemode on` / `voicemode off`, **and** `scripts/ignis-web.py` automatically on first/last browser session |
| `~/.config/voicemode/web-token` | Session token the browser front-end's page and `_speak_raw`'s web sink authenticate with | Single line, 32 hex chars, mode 0600 | `scripts/ignis-web.py`, on first start |
| `~/.config/voicemode/projects` | Maps spoken project names to directories | One `name<TAB>/absolute/dir` per line | Seeded by `scripts/install-voice.sh`, edited by hand |
| `~/.config/voicemode/ntfy-topic` | Topic for phone push notifications | Single line, the topic name | By hand |
| `~/.claude/settings.json` | Registers four Claude Code hook events (`Stop`, `Notification`, `SessionStart`, `SessionEnd`) across three hook scripts | JSON | `scripts/install-voice.sh` (`jq` merge, backup at `.bak-voice`) |
| `~/.config/opencode/opencode.jsonc` | Defines the tool-less `oneshot` agent and the cloud provider | JSONC | By hand — **no installer creates it** |
| `~/.config/opencode/plugin/voice.js` | Makes OpenCode speak its replies | Symlink into the repo | `scripts/install-voice.sh` |

### `~/.config/voicemode/enabled`

Read by `agentspeak` before every utterance and by `scripts/ignis-gamemode.sh`
when it parks and restores state. `agentspeak --force` bypasses it, which is how
reminders and the `voice` REPL still speak while it is off.

**Since the browser front-end, this file has a second writer.** `scripts/ignis-web.py`
creates it when the first browser session connects and removes it when the last one
disconnects — including on an abrupt drop (a reaper watches for silent sockets) and on
server shutdown. This is deliberate: it is what makes every hook, the OpenCode plugin and
every reminder page-gated without a line changed in any of them (`docs/web-protocol.md`
§6). The practical effect is that `voicemode status` no longer purely reflects your last
manual toggle if `ignis-web.service` is installed and running: closing the last browser
tab silently turns it off again, even if you ran `voicemode on` yourself a minute earlier.

**Without it:** every hook-driven and plugin-driven reply is a silent exit 0 —
no error, no log line you would notice. This is the single most common "why is
it not talking". Run `voicemode status` first, always.

### `~/.config/voicemode/web-token`

Created by `scripts/ignis-web.py` on its first start (mode 0600, 32 hex chars,
written tmp-then-rename so it is never briefly world-readable). Two things read it: the
browser page, injected into `index.html` as `window.IGNIS_TOKEN` when the server serves
it, and `_speak_raw`'s web sink, which reads the file directly and sends it as
`X-Ignis-Token` on `POST /speak`. `127.0.0.1` is not a trust boundary in a browser — any
page you visit can attempt a request to this port — so every write path this server has
(`/speak`, the WebSocket) requires it. Contract: `docs/web-protocol.md` §2. Rationale:
`docs/web-migration.md` §5.9.

**Without it:** `ignis-web.py` creates it on first launch; there is nothing to configure.
Deleting it forces a new token on next start, which invalidates any page that has the old
one cached — reload the page.

### `~/.config/voicemode/projects`

Tab-separated, one project per line:

```
tts-amd	/path/to/tts-amd
notes	/home/you/src/notes
```

Read by `scripts/ignis-ctl.py` to resolve "dispatch to *notes*" into a working
directory, and by the STT daemon, which turns the project names into speech
hotwords so they transcribe correctly.

**Without it:** dispatch cannot resolve any project, and project names transcribe
as whatever they sound like. Note that the tab is load-bearing — spaces will not
parse.

### `~/.config/voicemode/ntfy-topic`

One line containing an ntfy topic name. Create it by hand with a long random
value, because public ntfy.sh topics are guessable by design:

```bash
echo "ignis-$(openssl rand -hex 8)" > ~/.config/voicemode/ntfy-topic
```

Read by `scripts/notify-phone.sh`, which tries KDE Connect first and falls back
to ntfy. Point `NTFY_SERVER` at a self-hosted instance if you would rather not
use the public one.

**Without it:** phone pushes fall back to KDE Connect only; if no paired device
is reachable, notification is a silent no-op.

### `~/.claude/settings.json`

The installer merges four hook registrations into `.hooks`, preserving anything
else in the file. Structurally each event maps to an array of matcher-groups,
each with an optional `matcher` regex and a `hooks` array.

Two details are load-bearing:

- The **`Stop` hook has no `"async"` key.** It is synchronous on purpose: it
  delivers queued Ignis messages back into a running Claude session by printing
  `{"decision":"block","reason":"…"}`, and the output of an async hook is
  discarded. Adding `"async": true` breaks the relay silently.
- Only `Notification` carries a matcher
  (`permission_prompt|idle_prompt|agent_needs_input`). The others fire on every
  occurrence.

**Without it:** Claude Code sessions never speak, never appear in the agent
registry, and never receive relayed instructions from Ignis.

> Claude Code snapshots hook configuration at session start. Sessions that were
> already running when the installer ran keep the old behaviour until restarted.

### `~/.config/opencode/opencode.jsonc`

**Required, and nothing installs it.** `scripts/llm.sh` runs every internal cloud
call as `opencode run --agent oneshot`, so that agent must exist. The minimum:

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

The `"tools": { "*": false }` is the whole point. The default agent has bash
available, and a model asked to summarize a status report has been observed
going agentic and running `./speak` itself, server-side — phantom speech and
minutes-long apparent stalls.

**Without it:** `ignisify`, `agentspeak`'s cloud fallback, the controller's
clarify path and the nightly dream all fail or misbehave. OpenCode must also be
authenticated with a provider; that credential state lives elsewhere under
`~/.config/opencode/` and is not in git.

> **Security.** If this file configures a custom provider, put the credential in
> as `"apiKey": "{env:YOUR_API_KEY_VAR}"` rather than a literal key. A literal
> key sits in plaintext in a dotfile that is on the backup list and gets copied
> to any machine you reproduce the setup on. The `{env:VAR}` form resolves at
> load time from the environment, so the secret lives wherever you keep secrets.

### `~/.config/opencode/plugin/voice.js`

A symlink to `<repo>/opencode-plugin/voice.js`, so repo edits take effect on the
next OpenCode start without reinstalling. The plugin speaks completed assistant
messages, skipping subagent sessions, sessions titled `voicemode-internal`, and
anything at all when `OPENCODE_TTS_DISABLE` is set.

**Without it:** OpenCode sessions are silent. Everything else still works.

---

## Environment variables

### Models and inference

| Variable | Default | Effect |
|---|---|---|
| `OLLAMA_URL` | `http://localhost:8000` | Base URL for local **chat and embedding** calls — the controller and the memory layer. Note this is **not** Ollama's default 11434. It does *not* move the Orpheus audio-token stream: `orpheus/speak.py` takes the endpoint as a `--ollama-url` argument with its own hardcoded default and never reads this variable, so setting it will not redirect speech synthesis. |
| `LOCAL_LLM_MODEL` | `llama3.2:3b` in the controller, `hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:Q4_K_M` in `scripts/llm.sh` | Two different defaults on purpose — see [Settings that must agree](#settings-that-must-agree) before overriding it. |
| `LOCAL_LLM_NUM_GPU` | `24` | Layers `scripts/llm.sh` asks Ollama to offload to the GPU. |
| `IGNIS_SMART_MODEL` | `hf.co/unsloth/Qwen3-30B-A3B-Instruct-2507-GGUF:Q4_K_M` | The "smart" local model the controller uses for clarification, routing, and composing spoken prose. |
| `IGNIS_SMART_NUM_GPU` | `24` | Layers the controller asks Ollama to offload for the smart model. Must equal `LOCAL_LLM_NUM_GPU`. |
| `IGNIS_CLARIFY_MODEL` | `zai-coding-plan/glm-5.1` | Cloud model the controller falls back to for clarify, status and chat when the local path fails. |
| `LLM_MODEL` | `zai-coding-plan/glm-5.1` | Cloud model for `llm_run` in `scripts/llm.sh` — `ignisify` and `agentspeak`'s last resort. The controller and the dream override it per call. |
| `OPENCODE_PORT` | `4096` | Port of the shared OpenCode server. Baked into the generated unit at install time, so changing it later means reinstalling the service. |
| `OPENCODE_LOG` | `<repo>/.opencode-serve.log` | Where an unsupervised, self-started OpenCode server logs. Unused on the supervised path. |
| `OPENCODE_TTS_DISABLE` | unset | Set to `1` in the OpenCode server's own environment so the voice plugin does not speak the pipeline's internal summarize and rewrite calls. Without it, a reply gets spoken, which produces a reply, forever. |
| `OLLAMA_HOST` | unset | Set to `localhost:8000` (or `0.0.0.0:8000` when serving) around every `ollama` invocation, so the CLI talks to this instance rather than the default port. |
| `OLLAMA_KEEP_ALIVE` | unset | Set to `24h` when starting the server, so a loaded model is not evicted between utterances. |
| `HSA_OVERRIDE_GFX_VERSION` | unset | Explicitly **unset** before every `ollama` call. The GPU is natively supported by the installed ROCm, and the override confuses this build. |
| `HIP_VISIBLE_DEVICES` | unset | Explicitly **unset** before every `ollama` call, for the same reason. |

### Speech synthesis

These are read by `orpheus/speak.py`, at the bottom of the TTS stack. They trade
first-audio latency against seam artefacts in the streamed audio.

| Variable | Default | Effect |
|---|---|---|
| `ORPHEUS_FIRST_FRAMES` | `3` | Frames buffered before the very first audio chunk is emitted. Lower means the voice starts sooner and sounds slightly rougher. |
| `ORPHEUS_CTX_FRAMES` | `4` | Frames of context each later chunk is decoded with. Set to `0` (together with raising `ORPHEUS_FIRST_FRAMES`) to restore plain non-overlapped decoding. |
| `ORPHEUS_FADE_MS` | `5` | Milliseconds held back at the end of each emission and cross-faded into the next, to hide chunk seams. |
| `ORPHEUS_STREAM_DUMP` | unset | Path to append every emitted PCM chunk to. Debugging only — it grows without bound. |

### Speech recognition

| Variable | Default | Effect |
|---|---|---|
| `STT_MODEL` | `small` | Whisper model size. Passed into the daemon's environment when it is spawned, so it only takes effect on a cold daemon. |
| `STT_ENGINE` | `whisper` | `whisper` (faster-whisper) or `parakeet` (sherpa-onnx). Parakeet is opt-in and emits no confidence fields. |
| `STT_PARAKEET_DIR` | `<repo>/models/stt/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8` | Where the Parakeet ONNX export lives. Only consulted when `STT_ENGINE=parakeet`. |
| `IGNIS_STT_FIX` | `1` | Fuzzy correction of near-miss vocabulary in the transcript. Set `0` to see the raw model output. |
| `LISTEN_NAME` | `record` | Namespaces `listen`'s pidfile and WAV so two hotkeys do not trample each other's toggle state. `ignis` sets this to `ignis`. |
| `MIC_TARGET` | resolved from `wpctl inspect @DEFAULT_AUDIO_SOURCE@` | **Numeric** PipeWire node id to capture from. Name targets and autoconnect record silence on this stack — see the recipe below. |
| `MIC_PULSE_DEVICE` | unset | Capture through `parecord --device=` instead of `pw-record`. The only way to record a sink monitor. |
| `YDOTOOL_SOCKET` | `/run/user/$(id -u)/.ydotool_socket` | Socket `ydotool type` talks to when `listen --type` injects the transcript as keystrokes. |

### The hands-free listener

> **Retired 2026-08-07** — superseded by the browser front-end below, and no longer
> installed by `install.sh`. These variables are only read by
> `scripts/ignis-handsfree.py`, which nothing starts unless you roll back with
> `scripts/install-handsfree.sh`. Kept for that rollback; see
> [architecture.md §6](architecture.md#6-the-listen-paths-hands-free-and-the-browser).

| Variable | Default | Effect |
|---|---|---|
| `HANDSFREE_DEVICE` | the echo-cancel source when AEC loaded, otherwise the default Pulse source | Capture device for the always-on stream, passed as `parecord --device`. |
| `HANDSFREE_LOG` | `<repo>/.voice/handsfree.log` | Listener log path. Rotates by rename at 2 MB. |
| `HANDSFREE_NO_ACK` | unset | Set `1` to suppress the short "Sir?" acknowledgement chimes on wake and dismiss. |
| `IGNIS_AEC` | unset | Set `0` to skip loading PipeWire's echo-cancel module. Doing so removes voice barge-in entirely — replies then block the mic for their whole duration. |
| `IGNIS_CMD_SIL_MS` | `1400` | Milliseconds of silence that close a command segment. Raise it if you get cut off mid-thought; lower it for snappier turnaround. |
| `IGNIS_CONV_IDLE_S` | `90` | Seconds of idle before an open conversation closes and the wake word is required again. |
| `PULSE_SINK` | unset | Set to `ignis_aec_sink` for child processes once echo cancellation is up, so Ignis's own speech becomes the cancellation reference. |

### The browser front-end

Read by `scripts/ignis-web.py` (the server) and, for the sink-selection variables, by
`_speak_raw` (the client every other speech producer already goes through). Full
contract: [docs/web-protocol.md](web-protocol.md). Status: acoustically validated
(2026-08-07) — see
[architecture.md §6](architecture.md#6-the-listen-paths-hands-free-and-the-browser).

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_WEB_HOST` | `127.0.0.1` | Bind address. Anything other than loopback logs a startup warning rather than refusing — this server can dispatch coding agents, so leaving loopback has to be a deliberate choice |
| `IGNIS_WEB_PORT` | `8787` | Bind port |
| `IGNIS_WEB_ORIGINS` | unset | Comma-separated extra allowed `Origin` header values, beyond `http://localhost:8787` / `http://127.0.0.1:8787` |
| `IGNIS_WEB_HOSTS` | unset | Comma-separated extra allowed `Host` header values, same idea — the DNS-rebinding defence |
| `IGNIS_WEB_LOG` | `<repo>/.voice/web.log` | Server log, rotated by rename at 2 MB |
| `IGNIS_WEB_LEAD` | `0.25` | Seconds of playback lead the server paces TTS sends to, so a barge-in throws away as little already-streamed audio as possible |
| `IGNIS_WEB_DUCK` | `1` | Set `0` to stop ducking other PC audio while the browser speaks |
| `IGNIS_WEB_IDLE_DEAD` | `75` | Seconds of client silence (no ping, no audio, no anything) before the reaper closes a session and, if it was the last one, clears the presence flag |
| `IGNIS_WEB_SINK` | `1` | Read by `_speak_raw`, not the server. Set `0` to skip the web-sink probe unconditionally and always use the local `paplay` path, even if `ignis-web.py` is up |
| `IGNIS_SPEAK_SOURCE` | `cli` | Read by `_speak_raw`'s web sink; tags the utterance's origin in `ignis-web.py`'s queue and log. `agentspeak` sets it to its own `--source` |

> `IGNIS_WEB_SINK=0` is the practical escape hatch when `ignis-web.service` is running
> with no browser tab open: without it, every speech producer on the machine — hooks,
> reminders, `agentspeak`, everything — silently drops into the server's empty speech
> queue instead of falling back to the PC speakers, because `POST /speak` still answers
> `200` with zero sessions connected (`docs/web-protocol.md` §6). See
> [troubleshooting.md](troubleshooting.md) if speech has gone quiet after installing this.

### Noise and confidence gating

The listener will not act on everything it hears. Two families of setting decide
what gets through: absolute quality floors on the transcript, and a media gate
that tightens those floors while the room is noisy.

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_NOISE_CONF` | `-0.9` | Confidence floor. A transcript below this average log-probability is treated as noise or hallucination and dropped. Less negative means stricter. |
| `IGNIS_NOISE_COMP` | `2.4` | Compression-ratio ceiling. Above it the text is repetitive enough to be a hallucination loop. |
| `IGNIS_NOISE_NO_SPEECH` | `0.6` | Ceiling on the model's own "no speech here" probability. Only applied when confidence is already at or below `-0.5`. |
| `IGNIS_NOISE_STREAK` | `3` | Consecutive noise segments that close an open conversation, so a television cannot hold the mic open indefinitely. |
| `IGNIS_MEDIA_WAKE_CONF` | `-0.6` | Ceiling of the gray band. While media is judged to be playing, a wake word between `IGNIS_NOISE_CONF` and this value is demoted to a bare confirmation prompt instead of being obeyed. |
| `IGNIS_MEDIA_WINDOW` | `120` | Seconds of transcript history the media detector looks back over. |
| `IGNIS_MEDIA_CHATTER_MIN` | `3` | Non-wake speech events within that window before the room counts as "media playing". Raise it to make the gray-band demotion rarer. |
| ~~`IGNIS_CONFIRM_CONF`~~ | — | **Removed 2026-08-07.** It set a confidence bar for a spoken "yes" to clear a pending elevated action. Confirmation is now **button-only** — voice is refused at any confidence, and the only executing route is re-running the armed op with a content-derived token no utterance can produce — so the knob no longer exists, and adding one back would be a second, weaker door. See [architecture.md](architecture.md), [command-protocol.md](command-protocol.md) §3.4, and the controller's `CONFIRMISH` note. |
| `IGNIS_STT_CONF` | unset | This utterance's average log-probability, injected by the listener into the controller's environment. Overrides whatever is on disk in `stt-last.json`. |
| `IGNIS_STT_COMP` | unset | This utterance's compression ratio, injected the same way. |
| `IGNIS_STT_NO_SPEECH` | unset | This utterance's no-speech probability, injected the same way. |

> The three `IGNIS_STT_*` variables are a plumbing detail rather than a tuning
> knob: they let the controller judge the exact utterance it was handed instead
> of reading a shared file that may be stale. Set them by hand only to reproduce
> a gating decision.

### The controller

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_MURMUR_DELAYS` | `6,14` | Comma-separated seconds at which Ignis murmurs something while a long call is still running, so a wait does not sound like a hang. Empty disables the murmurs. |
| `IGNIS_DISPATCH_DEFAULT` | `""` (empty) | Project name to assume when a dispatch command names none. Empty means Ignis asks which project instead of guessing. |
| `SWEEP_H` | `12` | Hours after which an agent session still marked `running` or `needs_input` is reconciled to `ended` by the registry sweep. Stale records otherwise pollute every status report. |

### Memory and the nightly dream

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_DREAM_MODEL` | `zai-coding-plan/glm-5.1` | Cloud model that consolidates working memory into long-term memory overnight. |
| `IGNIS_DREAM_TIMEOUT` | `300` | Seconds to wait for the cloud consolidator before killing its whole process group. The generous default is deliberate — this model's reasoning time is high-variance and a killed-too-early call leaves an orphan burning a provider slot. |
| `IGNIS_DREAM_RETRIES` | `1` | Retries after a failed or empty cloud dream, each preceded by a 30 s cooldown. After the last one, the local model consolidates instead. |
| `IGNIS_EMBED_MODEL` | `nomic-embed-text` | Ollama embedding model backing semantic recall. Must be pulled, or `ignis --recall` degrades to literal matching. |

### Audio ducking and notifications

| Variable | Default | Effect |
|---|---|---|
| `DUCK_PCT` | `30` | Volume percent that every other audio stream is dropped to while Ignis speaks or the mic records. |
| `DUCK_EXCLUDE` | `paplay` | Application name never ducked — otherwise the pipeline would duck its own playback. |
| `NTFY_SERVER` | `https://ntfy.sh` | Base URL for phone pushes. Point it at a self-hosted ntfy instance to keep notifications off the public service. |

### Paths and test or sandbox overrides

| Variable | Default | Effect |
|---|---|---|
| `IGNIS_AGENTS_DIR` | `<repo>/.voice/agents` | Root of all mutable controller state — `jobs/`, conversation context, `focus.json`, `confirm/` (one file per armed confirmation), reminders, memory, inbox. Redirect it to a temporary directory to exercise the controller without touching live state. |
| `IGNIS_REGISTRY_ROOT` | `<repo>/.voice/agents` | Redirects the machine-wide half that `IGNIS_AGENTS_DIR` deliberately does not: the session registry, the privacy marks, the record locks, `retired/` and the Claude inbox. Read by `agent-registry.sh` itself rather than passed as a flag, so the Claude hooks inherit it through the environment. Both validation suites set it; a hook must never set it by hand. |
| `IGNIS_REPO_DIR` | `<repo>` | Which checkout the latency bench measures. Heavy runtime assets are always taken from the main checkout regardless, so a worktree can be benched against the installed stack. |
| `IGNIS_REPO` | `<repo>` | Repo root for the STT engine comparison tool. Separate variable, separate tool. |
| `IGNIS_NO_SPEAK` | unset | Any truthy value makes the controller log what it would have said instead of speaking it. The bench and the validation suite both set it. |
| `VOICEMODE_TEST` | unset | Set to `1` by the validation suite when it feeds a synthetic payload to the Claude Stop hook, marking the run as a test. |
| `DESKTOP_USER` | falls back to `SUDO_USER` | The desktop user whose PipeWire session `scripts/fix-blue-mic.sh` uses to verify capture after a reset. Set it explicitly when you are not invoking that script through `sudo`. |
| `SUDO_USER` | set by `sudo` | Used as `DESKTOP_USER` when that is unset. If both are empty, `scripts/fix-blue-mic.sh` exits with an error rather than guessing a username. |
| `HOME` | — | Roots `~/.config/voicemode/`, the systemd user unit directory, and the Ollama install under `~/.local`. Never override it; a service with the wrong `HOME` finds no configuration and reports nothing wrong. |

> `IGNIS_AGENTS_DIR` does **not** redirect everything. The agent registry and the
> Claude inbox are deliberately machine-wide, because a coding agent's session state
> is shared by hooks that know nothing about your sandbox — so moving the controller's
> own state must not silently move theirs. **`IGNIS_REGISTRY_ROOT` is the variable that
> moves them**, and it exists for the validation suites: until 2026-08-07 a sandboxed
> run still wrote real registry records and deleted them again by hand, so a suite that
> died in between left debris in the live panel, and the destructive registry cases
> (prune, private-reap, twenty-way concurrent upsert) could not be written safely at all.

---

## Tuning recipes

### Use a different local model

Pull it first, then set **both** model variables to the same tag so the
controller and the summarizer share one resident copy:

```ini
# ~/.config/environment.d/ignis.conf
IGNIS_SMART_MODEL=hf.co/some/other-model-GGUF:Q4_K_M
LOCAL_LLM_MODEL=hf.co/some/other-model-GGUF:Q4_K_M
```

Log out and back in, then confirm with `ignis --once "status report"` that the
reply is coherent prose rather than a JSON fragment — a model that cannot follow
the prose prompt will fail here first.

The controller's `LOCAL_LLM_MODEL` default is a small routing model, not a prose
model. If you set `LOCAL_LLM_MODEL` globally you are also changing what the
summarizer speaks with, which is what you want here, but read
[Settings that must agree](#settings-that-must-agree) before assuming the reverse
is safe.

### Run on a card with more or less VRAM

Only two numbers matter, and they must move together:

```ini
IGNIS_SMART_NUM_GPU=16
LOCAL_LLM_NUM_GPU=16
```

Fewer layers on the GPU means slower generation but leaves room for the TTS
model to stay resident. On a card with headroom, raise both — but check with
`ollama ps` afterwards that the voice model is still loaded, not evicted. On a
card that cannot hold both, the honest answer is to lower these until the TTS
model survives; an evicted voice model costs far more latency than a few extra
offloaded layers save.

### Make the wake word more or less eager

More eager — you are in a quiet room and it keeps ignoring you:

```ini
IGNIS_NOISE_CONF=-1.1
IGNIS_MEDIA_CHATTER_MIN=6
IGNIS_CMD_SIL_MS=1800
```

The first loosens the quality floor, the second makes the media gate harder to
trigger, and the third stops it from cutting you off during a thinking pause.

Less eager — a television keeps waking it:

```ini
IGNIS_NOISE_CONF=-0.75
IGNIS_MEDIA_WAKE_CONF=-0.5
IGNIS_MEDIA_CHATTER_MIN=2
IGNIS_NOISE_STREAK=2
```

Widening the gap between `IGNIS_NOISE_CONF` and `IGNIS_MEDIA_WAKE_CONF` widens
the gray band in which a wake word is demoted to a confirmation prompt rather
than obeyed outright, which is usually a better trade than simply raising the
floor: you keep the recall, you only pay one extra "Sir?".

Restart `ignis-web.service` after any of these (or `ignis-handsfree.service` if you
have rolled back to the retired desktop listener — the noise heuristic is shared,
it lives once in `scripts/ignis_noise.py`).

### Disable the cloud fallback entirely

There is no single switch, because the cloud path is a fallback rather than a
mode. Three changes together take it out of the picture:

```bash
systemctl --user mask opencode-server.service
```

Masking is better than disabling: `scripts/llm.sh` starts the unit when it
exists, but nohups an unsupervised server of its own when it does not, so
removing the unit would achieve the opposite of what you want. With it masked,
the cloud call fails and each caller uses its local fallback — the controller
composes with the smart local model, `agentspeak` speaks its canned line, and
the nightly dream consolidates with the local model instead.

```ini
IGNIS_DREAM_RETRIES=0
```

Otherwise the dream spends two full `IGNIS_DREAM_TIMEOUT` windows plus a
cooldown failing before it reaches the local consolidator.

Make sure `IGNIS_SMART_MODEL` is a model you trust for prose, since it is now
the only thing composing speech. Note that `ignisify` and `speak --ignis` are
cloud-only and will simply error; use plain `speak` instead.

### Make Ignis quieter

| Want | Set |
|---|---|
| No wake and dismiss chimes | `HANDSFREE_NO_ACK=1` |
| No "still working on it" murmurs | `IGNIS_MURMUR_DELAYS=` (empty) |
| Other audio ducked less severely | `DUCK_PCT=60` |
| Nothing spoken at all, but still acted on | `IGNIS_NO_SPEAK=1` |
| Nothing spoken, nothing acted on | `voicemode off` |

`voicemode off` and `IGNIS_NO_SPEAK` are not the same thing. The former is a
runtime toggle honoured by `agentspeak`, so hooks and plugins go quiet while the
controller keeps working; reminders still speak, because they pass `--force`.
The latter is a process-start setting that makes the controller log its replies
instead of speaking them, and it is what the bench and validation runs use.

### Point the mic at a different device

Find the numeric node id first — this stack does not accept device names:

```bash
wpctl status                 # find the source you want
MIC_TARGET=58 listen         # test it interactively
```

Once you have a working id, set it for the daemon:

```ini
# drop-in for ignis-handsfree.service
HANDSFREE_DEVICE=alsa_input.usb-Blue_Microphones-00.analog-stereo
```

Note the asymmetry: `listen` captures with `pw-record` and needs the **numeric**
`MIC_TARGET`, while the hands-free listener captures with `parecord` and takes a
Pulse device **name** in `HANDSFREE_DEVICE`. To record a sink monitor with
`listen` — the loopback validation does this — you must use `MIC_PULSE_DEVICE`
instead, because `pw-record` cannot capture monitors reliably here.

If `HANDSFREE_DEVICE` is left unset and echo cancellation is up, the listener
uses the echo-cancel source, which is what gives you barge-in. Pinning it to a
raw device silently gives that up.

### Sandbox state for tests

```bash
export IGNIS_AGENTS_DIR=$(mktemp -d /tmp/ignis-test.XXXXXX)
mkdir -p "$IGNIS_AGENTS_DIR"/{jobs,registry,memory,inbox}
export IGNIS_NO_SPEAK=1
ignis --once "status report"
rm -rf "$IGNIS_AGENTS_DIR"
```

Jobs, context, focus, pending confirmations, reminders and memory all move into
the temporary directory, and nothing is spoken. The agent registry and the
Claude inbox do not move — see the note at the end of the
[paths section](#paths-and-test-or-sandbox-overrides) — so a test that creates
registry records should delete them itself.

---

## Settings that must agree

These are pairs that will not error when they drift. The system keeps working
and quietly gets worse, which makes them worth checking first when performance
degrades for no visible reason.

### `IGNIS_SMART_NUM_GPU` and `LOCAL_LLM_NUM_GPU`

**The important one.** Both default to `24`. The controller sends the first as
Ollama's `num_gpu`; `scripts/llm.sh` sends the second, for the same model, on the
same server.

Ollama keys its loaded-model cache on the request options. Ask for the same model
with a different `num_gpu` and it does not adjust — it unloads and reloads,
roughly 19 GB of weights, on every single call. On a 16 GB card the reload also
evicts whatever else was resident, which in practice means the voice model, so
the next utterance pays a cold TTS load on top. A one-digit mismatch turns a
sub-second reply into tens of seconds, with nothing in any log naming the cause.

Set them in the same file, at the same time, always. `ollama ps` between two
calls is the quickest confirmation: if the model's load timestamp moves, they
disagree.

### `IGNIS_SMART_MODEL` and `LOCAL_LLM_MODEL`

For the same reason, these should name the same tag. They are separate variables
because the controller and the summarizer are separate programs, but they share
one Ollama instance and one card. Two different large models means each call
evicts the other's weights.

### `LOCAL_LLM_MODEL` has two different defaults, deliberately

In `scripts/ignis-ctl.py` it defaults to `llama3.2:3b`. In `scripts/llm.sh` it
defaults to the 30B Qwen. This is not a bug and should not be "fixed" by making
them match downwards.

The controller uses its small model for **routing only**: deciding which of a
score of ops an utterance names, and copying the user's own words into the op's
spoken fields. That is a classification, which the 3B model does adequately and
fast, and it is all the model is trusted with — it never sees an exact identity,
because the schema it answers is generated from the op registry and has no field
for one. `scripts/llm.sh` uses the large model for **prose**: the sentences
`agentspeak` actually says out loud.

The 3B model must never be used to compose spoken prose. It inverts meanings —
it will report a failed build as a successful one, or an agent that is waiting
on you as an agent that has finished — while sounding perfectly fluent. Fluent
and wrong is the worst possible failure mode for something that speaks to you
while you are looking at something else. If you override `LOCAL_LLM_MODEL`
globally, override it *upward* to a capable model; never point the summarizer at
the router's default.

### `OPENCODE_PORT` across three places

`scripts/llm.sh` and `scripts/opencode-health.sh` read it at run time, but
`opencode-server.service` had the port **baked into its `ExecStart` at install
time**. Changing the variable alone leaves the server on the old port while the
clients and the watchdog look at the new one: every LLM call fails, and the
watchdog restarts a healthy server every ten minutes. Re-run
`scripts/install-opencode-service.sh` with the new value so the unit is
regenerated.

### `OLLAMA_URL` and the port Ollama actually serves

Ollama's port is a hardcoded constant in `scripts/ollama.sh`, with no
environment override. If you change `OLLAMA_URL`, you must change that constant
too, or the pipeline talks to nothing while `ollama ps` looks perfectly healthy.

### `IGNIS_NOISE_CONF` and `IGNIS_MEDIA_WAKE_CONF`

The media gate operates in the band between them. If you raise `IGNIS_NOISE_CONF`
to or above `IGNIS_MEDIA_WAKE_CONF`, the band closes and the gray-band
demotion — the mechanism that turns a doubtful wake into a harmless "Sir?" — stops
existing. You keep the stricter floor, but you lose the graceful middle, and
borderline utterances are dropped silently rather than confirmed. Move
`IGNIS_MEDIA_WAKE_CONF` up whenever you move `IGNIS_NOISE_CONF` up.

### `STT_ENGINE=parakeet` and every confidence gate

Parakeet emits no confidence, no compression ratio and no no-speech probability.
`IGNIS_NOISE_CONF`, `IGNIS_NOISE_COMP`, `IGNIS_NOISE_NO_SPEECH` and
`IGNIS_MEDIA_WAKE_CONF` all **fail open** with no values to compare
against. (Confirming an elevation is no longer among the things a
confidence gate protects — that is button-only now, so it is unaffected
by the engine choice.) The listener becomes considerably more credulous, and
the media gate stops working entirely. Keep `whisper` unless you have measured
the trade for your own room.

---

## See also

- [installation.md](installation.md) — what writes each of these files, and in what order
- [cli-reference.md](cli-reference.md) — the commands that read these variables
- [scripts-reference.md](scripts-reference.md) — per-script detail, including the units and timers
- [architecture.md](architecture.md) — why the local-first, cloud-fallback shape exists
- [troubleshooting.md](troubleshooting.md) — when a setting looks right and behaviour still does not
- [web-protocol.md](web-protocol.md) — the browser front-end's interface contract in full
- [web-migration.md](web-migration.md) — why the browser front-end is built the way it is
