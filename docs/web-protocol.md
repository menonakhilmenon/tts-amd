# Ignis web front-end — interface contract

Single source of truth for the browser ↔ server ↔ daemon interfaces introduced
by the migration in `docs/web-migration.md`. Every component is built against
this document; change it here first, never in one component only.

## 0. Placement

| Thing | Where |
| --- | --- |
| Server | `scripts/ignis-web.py`, runs **on the host** under `/var/mnt/hdd/tts-amd/.venv/bin/python` |
| Front-end | `web/index.html`, `web/app.js`, `web/worklet-capture.js`, `web/worklet-playback.js` |
| Segmenter | `scripts/ignis_segment.py` (host, needs `.venv` for numpy + silero) |
| Bind | `127.0.0.1:8787` — **never** `0.0.0.0` |
| Token | `~/.config/voicemode/web-token`, mode 0600, 32 hex chars, created on first start |
| Presence flag | `~/.config/voicemode/enabled` — created on first session, removed `IGNIS_WEB_PRESENCE_LINGER` seconds (default 20) after the last |
| STT scratch | `/dev/shm/ignis-web/` (tmpfs, shared with the container — **never** `.voice/`) |

## 1. Audio formats

| Direction | Format |
| --- | --- |
| Browser → server (mic) | PCM **s16le, mono, 16000 Hz**, binary WS frames, 512 samples (1024 bytes) per frame |
| Server → browser (TTS) | PCM **s16le, mono, 24000 Hz**, binary WS frames, arbitrary length |

The browser uses **two AudioContexts** so it never resamples by hand:
`new AudioContext({sampleRate: 16000})` for capture, `new AudioContext({sampleRate: 24000})`
for playback. 24000 is SNAC's native rate (`orpheus/speak.py:33`).

Mic constraints are fixed:
```js
getUserMedia({audio: {echoCancellation: true, noiseSuppression: true,
                      autoGainControl: false, channelCount: 1}})
```
`autoGainControl` must stay **false** — the fixed-gain Blue mic pumps the AEC
residual otherwise (same reason PipeWire's args disable the gain controls).

## 2. HTTP endpoints

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/` | Origin/Host check | Serves `web/index.html` with the token injected as `window.IGNIS_TOKEN` |
| GET | `/app.js`, `/worklet-*.js` | Origin/Host check | Static assets |
| GET | `/healthz` | none | `{"ok":true,"sessions":N,"speaking":bool}` — cheap probe for the `_speak_raw` shim |
| POST | `/speak` | `X-Ignis-Token` | `{"text":str,"ttl":int|null,"source":str}` → `202 {"queued":true}` when queued, or `200 {"queued":false,"reason":…}` when not (`no-session`, `empty`, `queue-full`). **Returns immediately** — never blocks on synthesis. |
| WS | `/ws?token=…` | token + Origin/Host | The session |

**Security rules (all mandatory, even on loopback):**
- Reject any request whose `Host` is not `localhost:8787` or `127.0.0.1:8787` (DNS-rebinding defence).
- Reject any WS upgrade or POST whose `Origin` is present and is not `http://localhost:8787` or `http://127.0.0.1:8787`.
- Constant-time token compare (`hmac.compare_digest`).

## 3. WebSocket messages

Text frames are JSON with a `"t"` discriminator. Binary frames are audio (§1).

### Client → server

| Message | Meaning |
| --- | --- |
| `{"t":"hello","mode":"ptt"\|"openmic"}` | First message after connect |
| `{"t":"mode","mode":"ptt"\|"openmic"}` | Switch input mode |
| `{"t":"ptt","on":true\|false}` | Push-to-talk edge. Audio frames outside an `on` window are **ignored** in ptt mode. |
| `{"t":"text","body":"…"}` | Typed command — skips STT, goes straight to the controller |
| `{"t":"confirm","id":"…"}` | Button confirmation of a pending elevation/undo |
| `{"t":"agents"}` | Refresh the agent overview now (§3.1). Answered from the last snapshot immediately; a changed one follows if the re-read finds anything |
| `{"t":"agent-op","op":"…","kind":"…","id":"…","label":"…","confirm":"…"}` | Act on one row of the agent overview (§3.2). `confirm` is omitted on the first click |
| `{"t":"cancel"}` | Barge-in / "be quiet" — stop speaking now |
| `{"t":"ping"}` | Heartbeat |

### Server → client

| Message | Meaning |
| --- | --- |
| `{"t":"hello","session":"…","mode":"…","engine":"whisper"}` | Accepted. **Sent twice**: once unprompted on accept, once in response to the client's `hello` (carrying the mode the client asked for). A client must not wait for it before sending its own `hello`, or both sides wait forever. |
| `{"t":"state","listening":bool,"speaking":bool,"thinking":bool,"mode":"…"}` | Any state change |
| `{"t":"transcript","text":"…","conf":float\|null,"source":"stt"\|"typed"}` | What was heard |
| `{"t":"reply","text":"…","final":bool}` | Controller reply text (for the log). The server currently only ever sends `final:true` with the complete reply — the controller returns its text in one piece. If partial replies are ever added, `text` is **cumulative**, not a delta. |
| `{"t":"flush"}` | **Drop the playback buffer immediately** (barge-in) |
| `{"t":"audio_end"}` | Current utterance finished streaming |
| `{"t":"pending","id":"…","kind":"elevation"\|"undo","summary":"…"}` | Show a confirm button |
| `{"t":"agents",…}` | The agent overview — what is running on this machine (§3.1) |
| `{"t":"agent-confirm","id":"…","op":"…","kind":"…","target":"…","summary":"…","ttl":20}` | A row action needs confirming before it will run (§3.2) |
| `{"t":"log","level":"info"\|"warn"\|"error","msg":"…"}` | Surface in the UI log |
| `{"t":"error","msg":"…"}` | Something failed |
| `{"t":"pong"}` | Heartbeat reply |

### 3.1 The agent overview

`{"t":"agents"}` carries the same facts the controller reads aloud for a status
report — dispatched jobs (`.voice/agents/jobs/`) and every tracked Claude Code /
OpenCode session (`.voice/agents/registry/`) — as data. Both sides read them
through **`scripts/ignis_agents.py`**, which is the one home for those readers
(`ignis-ctl.py`'s `load_registry`/`load_jobs` delegate to it), so the panel can
never disagree with what he says.

```jsonc
{"t": "agents", "ts": 1786106309,
 "jobs": [{"id": 42, "name": "Locke", "agent": "claude", "project": "tts-amd",
           "dir": "…", "status": "running", "live": true, "perm": "full",
           "prompt": "…", "last_message": "…",
           "started": 1786100000, "updated": 1786105000, "focus": true}],
 "sessions": [{"id": "<session-id>", "kind": "claude", "project": "tts-amd",
               "dir": "…", "status": "idle", "updated": 1786103148,
               "count": 4, "private": false, "last_message": "…",
               "members": [{"id": "<session-id>", "updated": 1786103148}]}],
 "counts": {"jobs_active": 1, "jobs_pending": 0, "needs_input": 0,
            "sessions_running": 1, "sessions_idle": 4},
 "hidden": {"jobs": 0, "sessions": 3},
 "invalid": 0}
```

- **`live`** is `os.kill(pid, 0)` on the job's runner, and only for a job whose
  record claims to be active: a "running" job whose process is gone died without
  `ignis-job.sh` writing the ending, and the page says so rather than showing a
  task that has been busy since Tuesday. PIDs recycle, so it is a hint — it
  never rewrites the record. `null` means "not applicable / unknown".
- **`count`** folds sessions of the same kind, project and status into one row,
  exactly as the spoken report does ("2 claude sessions in tts-amd are active").
  `needs_input` is **never** folded: each one is a separate person blocked. The
  row's `updated`, `id` and `last_message` belong to the newest of the group.
- **`private`** is a session the user has told Ignis to leave alone
  (`ignis private on`, or `IGNIS_PRIVATE=1` at launch). It is the one place the
  panel and the spoken report deliberately **disagree**: the report omits it
  entirely — being told about it is the noise the mark exists to escape — while
  the panel still lists it, because the board is the user's own and hiding a
  running session would make it lie. `last_message` is always empty for these
  (the hooks stop recording, and marking scrubs what was recorded before), and
  the row is never folded into a group, since that would put a session Ignis
  must not touch behind a row that invites you to address it. The page renders
  it inert: tagged `· private`, not clickable, out of the tab order.
- **`members`** is present on a folded row (`count` > 1): the session ids and
  timestamps behind the number, capped at 8, ids and timestamps only. Without
  it a group was a dead end — the panel said "×4" and there was no way, from
  anywhere, to reach the other three, so a row action on one of them could not
  be expressed. The page expands a group into individual rows on demand.
- **`invalid`** counts registry and job files that would not parse this tick.
  A NUMBER, never the contents and never a row each: the panel is glanceable,
  and a permanently broken record must not permanently shout. It sits inside
  the change digest, so corruption appearing or clearing broadcasts for free,
  and `agent-registry.sh prune` quarantines the file into
  `.voice/agents/registry-bad/` — so the count returns to zero on its own.
  `agent-registry.sh doctor` names the files. Before 2026-08-07 an unreadable
  record was silently skipped: two all-NUL `.tmp` files sat in the registry for
  weeks with their sessions simply absent and no signal anywhere.
- **Timestamps, never rendered ages.** The server hashes the payload minus `ts`
  and broadcasts only when it differs, so an idle machine produces no traffic at
  all; the page ages its own rows on a local timer. Rendering "12m ago"
  server-side would make every tick a change and defeat both.
- The snapshot is built only while a tab is open, on a poll
  (**`IGNIS_WEB_AGENTS_POLL`**, default 4 s — the registry is a directory of
  small JSON files with no change notification), and files whose mtime is
  outside the display window are never parsed. A completed command also wakes
  the watcher immediately, so a dispatch or a stop shows up with the reply
  rather than up to a tick later.
- Sent unprompted to a page the moment it connects (from the last snapshot, so
  a tab opening onto an unchanged board is not left with an empty panel), on
  every change, and on request.

### 3.2 Row actions

Until 2026-08-07 the board was read-only: the only thing a row could do was
pre-fill the composer with `tell the claude session in X to `, and marking a
session private was possible **only from inside that session** (`ignis
private`) — which is exactly when it does not occur to you. You think of it
while looking at the board.

`{"t":"agent-op"}` acts on one row. Five ops:

| `op` | Target | Confirmed | Runs |
| --- | --- | --- | --- |
| `private-on` | session | no | `agent-registry.sh private <kind> <id> on` |
| `private-off` | session | **yes** | `agent-registry.sh private <kind> <id> off` |
| `dismiss` | session | **yes** | `agent-registry.sh retire <kind> <id>` |
| `focus` | job (`kind:"job"`) | no | `ignis-ctl.py focus-job <id>` |
| `stop` | job (`kind:"job"`) | **yes** | `ignis-ctl.py stop-job-id <id>` |

Two rules shape the design.

**A click carries an exact identity.** Row actions use `stop-job-id` and
`focus-job`, not the spoken `stop-job`. The fuzzy resolvers
(`resolve_job_target`, `_match_session`) exist to interpret *speech* and
deliberately guess when unsure — `resolve_job_target("99")` with no task 99 on
record returns whichever job scores highest, which is right for a voice command
and catastrophic for a button labelled "stop task 99". The exact verbs refuse
instead.

**The destructive direction is confirmed, and the confirmation is bound to the
op AND the target.** A gated op sent without `confirm` changes nothing; the
server replies `{"t":"agent-confirm"}` with a single-use id (20 s) and the row
asks the question in place. Sending the op again with that id executes it. A
token armed for `stop`/task 7 cannot execute `dismiss`/task 7 — that binding,
not the timing, is what makes a second click safe on a board that redraws every
four seconds. A mismatch is refused **without consuming the token**, so a
malformed message cannot silently disarm a confirmation the user is holding.

Note which direction is gated. Turning privacy **on** only ever removes Ignis's
reach, so it happens on the first click; turning it **off** removes a
protection the user deliberately placed, so it asks. `dismiss` asks even though
it is reversible (the record moves to `.voice/agents/retired/`, it is never
deleted) because the row leaves the board either way.

There is deliberately **no per-row staleness token**. The obvious design — hash
each row's identity and `updated` into the snapshot and refuse on mismatch —
refuses far more often than it protects: a running session's `updated` changes
every turn, so "make this private" would fail precisely on the sessions most
worth marking. The page's click handler closes over the row's own data, so a
redraw cannot retarget it, and every op is either idempotent (`private-*`,
`focus`) or self-healing (`dismiss` — the session's next hook writes the record
straight back).

A folded row (`count` > 1) offers **no** actions: "make this private" on a
summary would mark exactly one of the four sessions it claims to stand for.
Expand it first (`members`), and act on the individual rows.

Every op runs as a subprocess in a thread pool (nothing blocking on the event
loop), broadcasts its outcome as a `log` message to every open page, and wakes
the overview watcher so the board reflects it immediately rather than up to a
poll tick later.

Windows and caps live in `ignis_agents.py`: ended jobs stay listed for an hour,
sessions for 4 h (`needs_input`) / 8 h (`running`) / 2 h (`idle`), 12 rows each,
and everything dropped is counted in `hidden`. They are deliberately looser than
the spoken report's — a status report is three sentences and every word is read
out, while a panel you glance at can afford a tail.

Client playback buffer depth is set by **`SPEAK_LEAD_S` / `IGNIS_WEB_LEAD`
(default 0.25 s)**, and nothing else: the server paces *before* each send and
forwards audio in `SPEAK_SLICE_S` (40 ms) slices, so peak buffer measures equal
to the lead. Measured 244 ms held / 250 ms peak at the default; `IGNIS_WEB_LEAD=0.15`
measures 123 ms / 151 ms with unchanged time-to-first-audio.

The default keeps 100 ms of jitter headroom over a 150 ms target because an
underrun is an audible glitch while the extra 100 ms costs only a little more
discarded audio on barge-in — and the flush itself is ~0.5 ms either way, so
the user hears silence immediately regardless.

This used to be broken in a way worth remembering: the loop paced only *after*
sending whole SNAC chunks, and one chunk at `frames_per_chunk=10` is up to
**853 ms** of audio, so a single chunk blew the entire budget (measured 456 ms
held, 975 ms peak). Slicing is what decoupled buffer depth from chunk size.
Do not regress `ORPHEUS_FIRST_FRAMES=3`'s small first chunk while tuning this —
time-to-first-audio matters more than buffer depth.

## 4. Segmenter API — `scripts/ignis_segment.py`

Lifted from `scripts/ignis-handsfree.py:396-498` with **the constants and
behaviour unchanged** (hysteresis, 512 ms preroll, min-segment retry that
keeps the tail as fresh preroll). Only the audio source changes: instead of
pulling from `parecord`, it is *pushed* chunks.

```python
SR = 16000
CHUNK = 512            # samples per VAD frame (32 ms)
VAD_WINDOW = 8         # frames of context per VAD call
SPEECH_ON = 0.60
SPEECH_OFF = 0.35
PREROLL_FRAMES = 16    # 512 ms kept from before speech onset
MIN_SEG_S = 0.35

class Segmenter:
    def __init__(self, sil_ms: int = 1400, max_s: float = 25.0,
                 vad=None): ...
    def feed(self, chunk: "np.ndarray") -> list[dict]:
        """chunk: int16 ndarray of exactly CHUNK samples.
        Returns zero or more events, in order:
          {"event": "speech_start"}
          {"event": "segment", "samples": ndarray, "duration": float}
        """
    def reset(self) -> None: ...
    @property
    def in_speech(self) -> bool: ...
```

`speech_start` is what drives barge-in, so it must fire on the **onset**
frame, not when the segment closes.

The silero model is loaded via `faster_whisper.vad.get_vad_model()`; the
caller may pass a preloaded one in `vad=` so the server loads it once.

## 5. Daemon calls the server makes

**STT** — `orpheus/.stt.sock`, protocol `orpheus/ipc.py`:
```python
{"cmd": "transcribe", "path": "/dev/shm/ignis-web/<uuid>.wav",
 "source": "web", "vad": False}
```
`vad: False` is required — segments are already VAD-bounded with preroll, and
whisper's internal re-trim clips soft onsets. Response carries `text`,
`avg_logprob`, `compression_ratio`, `no_speech_prob`. If the socket is
missing, start the daemon the way `scripts/ignis-handsfree.py:314` does
(`REPO/transcribe <path>`), then retry once.

**TTS** — `orpheus/.snac.sock`:
```python
{"cmd": "speak", "text": …, "voice": "ignis", "frames_per_chunk": 10}
```
Then read messages until `type == "done"`, forwarding every
`{"type":"audio","data":<base64 pcm16@24k>}` to the browser as a binary frame.
This is the same exchange `orpheus/speak.py:772` (`_try_daemon_speak`) makes —
the only difference is the sink. If the socket is missing, start the daemon
exactly as `_speak_raw:25-42` does (`scripts/dbox.sh run … speak.py serve`).

**Controller** — `python3 scripts/ignis-ctl.py handle <text>`, with these
env vars set from the STT response (same contract as
`scripts/ignis-handsfree.py:511`):
`IGNIS_STT_CONF`, `IGNIS_STT_COMP`, `IGNIS_STT_NO_SPEECH`, plus `IGNIS_WEB=1`.
stdout is the reply text.

> **Critical:** the controller speaks by shelling out to `agentspeak` →
> `_speak_raw` → `POST /speak` on this very server. The controller subprocess
> must therefore **never** be awaited on the event loop thread — run it in a
> thread/executor, or the server deadlocks against its own child.

## 6. Presence semantics

- First live session → create `~/.config/voicemode/enabled`.
- Last session gone (clean close, drop, or failed heartbeat) → remove it.
- Server shutdown → remove it.
- `POST /speak` with zero sessions → drop, log, respond `{"queued":false}`.

This one flag is what makes every existing producer (Claude hooks, the
OpenCode plugin, `ignis-job.sh`, reminders) page-gated without touching them:
`agentspeak:68` already checks it.

> **Settled state (2026-08-07): the web server owns this flag.** `~/.config/voicemode/enabled`
> predates the web server and used to also gate the desktop hands-free listener; now that
> `ignis-handsfree.service` is retired (`disable`d and stopped), the web server is the
> flag's sole owner. It creates the flag on first tab connect and removes it
> **`IGNIS_WEB_PRESENCE_LINGER` seconds after the last disconnect** (default 20), or at
> once on server shutdown — nothing speaks (Claude hooks, the OpenCode plugin, jobs,
> reminders — every producer gated by this flag) while no tab is open. The linger exists
> because a refresh, a dropped wifi frame and actually leaving are indistinguishable at
> the moment the socket closes, and for every second it guesses wrong the whole machine
> goes quiet and the words are never recovered. Any new connection cancels a pending
> clear. This is deliberately **not** applied to the GPU release, which stays immediate:
> handing the card back early costs a re-warm, going quiet early loses speech.
>
> The flag now contains the server's pid (its *existence* is still the value — every
> consumer tests `[ -f ]` and is unaffected). A `SIGKILL`ed server cannot run its own
> cleanup, and a flag that outlives its server tells the machine to talk to an empty room
> forever; the server reclaims a flag whose pid is dead at startup, and the unit carries
> `ExecStopPost=/bin/rm -f` for the exits systemd does observe. `voicemode on` is
> still there as a manual override for the rare case you want speech to go out with no tab
> connected (it falls back to local `paplay`, per the three-outcome contract below).
>
> **Still true and still a hazard: anything that toggles the flag for testing must
> snapshot and restore it.** This bit for real on 2026-08-07 — a test run cleared the flag
> and did not restore it, which silently muted every spoken reply (hooks, jobs, reminders,
> everything) until it was noticed and restored by hand. There is no longer a second stack
> to blame the silence on; a missing flag now means exactly one thing, so check it first.

**Callers of `/speak` must distinguish three outcomes, not two.** `_speak_raw`
returns `0` when the server queued the text, `2` when the server is up but no
tab is connected (drop on purpose — page-gating), and `1` when the server is
unreachable (fall back to local speakers). Only `1` may fall back. A caller
that treats any successful HTTP response as "delivered" will collapse `2` into
`0`; because `curl -sf` counts `200 {"queued":false}` as success, that mistake
silently makes the local fallback unreachable as soon as the service is
installed, and every producer on the machine goes quiet for the wrong reason.
`--force` callers (`ignis-ctl.py:852` speaks with `--force`, so it bypasses the
presence flag entirely) depend on this distinction for their gating.

## 7. Barge-in

1. Segmenter emits `speech_start` while `speaking` is true.
2. Server cancels the active TTS task, closes the SNAC connection, drains the
   speech queue, bumps `.voice/speak-epoch` (CLI producers still read it).
3. Server sends `{"t":"flush"}`; client clears its ring buffer that render quantum.

No `pkill`. The `scripts/hush.sh` path stays for the CLI entry points.

## 8. Known gaps

- **Multi-tab observer state.** The server implements newest-tab-wins and
  tells the demoted tab via `{"t":"log","level":"warn",…}`, but §3 has no
  field for "you are an observer", so a demoted tab cannot render itself as
  read-only — it just silently stops capturing. If this proves confusing in
  use, add `"observer":bool` to `state` and have the page grey out its
  controls.
- **Announcements with no tab open** are dropped (§6). The migration doc
  (`docs/web-migration.md` §4) argues for queue-and-speak-later plus an ntfy
  push for anything time-critical; that is deliberately not built yet, and
  reminders firing into a closed tab are currently lost.
- **Model unload on last disconnect** (`ollama stop`) is not implemented, so
  closing the tab does not yet free the ~14 GB of VRAM the migration doc
  describes.
