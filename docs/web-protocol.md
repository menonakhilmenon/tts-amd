# Ignis web front-end — interface contract

Single source of truth for the browser ↔ server ↔ daemon interfaces of the
browser front-end (design rationale: `docs/architecture.md`). Change it here
first, never in one component only.

## 0. Placement

| Thing | Where |
| --- | --- |
| Server | `scripts/ignis-web.py`, runs **on the host** under `/home/akhil/tts-amd/.venv/bin/python` |
| Front-end | `web/index.html`, `web/app.js`, `web/worklet-capture.js`, `web/worklet-playback.js` — no build step, no dependencies |
| Segmenter | `scripts/ignis_segment.py` (host, needs `.venv` for numpy + silero) |
| Bind | `127.0.0.1:8787` — **never** `0.0.0.0` |
| Token | `~/.config/voicemode/web-token`, mode 0600, 32 hex chars, created on first start |
| Presence flag | `~/.config/voicemode/enabled` — created on first session, removed `IGNIS_WEB_PRESENCE_LINGER` seconds (default 20) after the last (§6) |
| STT scratch | `/dev/shm/ignis-web/` (tmpfs, shared with the container — **never** `.voice/`) |

Server env vars (`IGNIS_WEB_PORT/HOST/ORIGINS/HOSTS/LOG/LEAD/SLICE/DUCK/IDLE_DEAD/
RELEASE_GPU/WARM/AGENTS_POLL/PRESENCE_LINGER`) are listed in `docs/reference.md`.

## 1. Audio formats

| Direction | Format |
| --- | --- |
| Browser → server (mic) | PCM **s16le, mono, 16000 Hz**, binary WS frames, 512 samples (1024 bytes) per frame |
| Server → browser (TTS) | PCM **s16le, mono, 24000 Hz**, binary WS frames, arbitrary length |

Two AudioContexts (16000 capture, 24000 playback — SNAC's native rate), so
nothing resamples by hand. The server re-chunks mic audio to 512 samples, so
batched or split frames are tolerated. Mic constraints are fixed:
```js
getUserMedia({audio: {echoCancellation: true, noiseSuppression: true,
                      autoGainControl: false, channelCount: 1}})
```
`autoGainControl` must stay **false** — the fixed-gain Blue mic pumps the AEC
residual otherwise.

## 2. HTTP endpoints

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/` | Origin/Host check | Serves `web/index.html` with the token injected as `window.IGNIS_TOKEN` (503 if the file is missing) |
| GET | `/app.js`, `/worklet-*.js` | Origin/Host check | Static assets from `web/` only (404 otherwise) |
| GET | `/healthz` | none | `{"ok":true,"sessions":N,"speaking":bool}` — cheap probe for `_speak_raw` |
| POST | `/speak` | `X-Ignis-Token` | `{"text":str,"ttl":int|null,"source":str}` → `202 {"queued":true}` when queued, or `200 {"queued":false,"reason":…}` when not (`no-session`, `empty`, `queue-full`). `403 {"error":"bad token"}`, `400 {"error":"bad json"}`. **Returns immediately** — never blocks on synthesis |
| WS | `/ws?token=…` | token + Origin/Host | The session. A bad Host/Origin/token is closed with code **1008** before accept |

**Security rules (all mandatory, even on loopback):**
- Reject any request whose `Host` is not `localhost:8787` or `127.0.0.1:8787` (DNS-rebinding defence) → `403 {"error":"bad host"}`.
- Reject any WS upgrade or request whose `Origin` is present and is not `http://localhost:8787` or `http://127.0.0.1:8787` → `403 {"error":"bad origin"}`.
- Constant-time token compare (`hmac.compare_digest`).
- Extra allowed values only via `IGNIS_WEB_HOSTS` / `IGNIS_WEB_ORIGINS`.

## 3. WebSocket messages

Text frames are JSON with a `"t"` discriminator. Binary frames are audio (§1).
A frame that is not JSON is answered `{"t":"error","msg":"malformed message"}`;
an unknown `t` with `{"t":"error","msg":"unknown message …"}`.

### Client → server

| Message | Meaning |
| --- | --- |
| `{"t":"hello","mode":"ptt"\|"openmic"}` | First message after connect |
| `{"t":"mode","mode":"ptt"\|"openmic"}` | Switch input mode (anything else → `error` "unknown mode") |
| `{"t":"ptt","on":true\|false}` | Push-to-talk edge. Audio frames outside an `on` window are **ignored** in ptt mode |
| `{"t":"text","body":"…"}` | Typed command — skips STT, goes to the controller. **The one message that is deliberately prose** |
| `{"t":"agents"}` | Refresh the agent overview (§3.1). Answered from the last snapshot immediately; a changed one follows if the re-read finds anything |
| `{"t":"op","rid":"…","op":"…","args":{…},"confirm":"…"}` | Execute one command-layer op (§3.3). `rid` required; `confirm` omitted on the first click. **How every control acts** (§3.4) |
| `{"t":"ops"}` | Ask for the capability catalogue (§3.3). Sent once per connect |
| `{"t":"cancel"}` | Barge-in / "be quiet" — stop speaking now (§7) |
| `{"t":"ping"}` | Heartbeat. A client silent for `IGNIS_WEB_IDLE_DEAD` (75 s) is reaped |

### Server → client

| Message | Meaning |
| --- | --- |
| `{"t":"hello","session":"…","mode":"…","engine":"whisper"\|"parakeet"}` | Accepted. **Sent twice**: unprompted on accept, and in reply to the client's `hello`. A client must not wait for it before sending its own `hello`, or both sides wait forever |
| `{"t":"state","listening":bool,"speaking":bool,"thinking":bool,"mode":"…"}` | Any state change |
| `{"t":"transcript","id":"h<n>","text":"…","conf":float\|null,"source":"stt"\|"typed"}` | What was heard. `id` is per-server-run and only correlates the `verdict` |
| `{"t":"verdict","id":"h<n>","verdict":"answered"\|"noise"\|"silent"\|"timeout"\|"voice","detail":"…"}` | What the controller decided about that transcript (`voice`: the server's voiceprint gate dropped it before the controller; it was transcribed only to be shown). **Exactly one per `transcript`, always sent** (`answered` included). `detail` is tooltip prose, never parse it (§5.1) |
| `{"t":"reply","text":"…","final":bool,"from"?:"brain"}` | Controller reply text. Currently always `final:true` with the complete reply; if partials are ever added, `text` is **cumulative**. `from:"brain"`: an answer from Ignis's planning mind, arriving out of band (spoken via `POST /speak` with source `ignis brain`); always its own line, never merged into a streaming reply |
| `{"t":"flush"}` | **Drop the playback buffer immediately** (barge-in) |
| `{"t":"audio_end"}` | Current utterance finished streaming |
| `{"t":"pending","cards":[{"id","op","args","kind","summary","ttl","expires"}]}` | Confirmations armed **elsewhere**, waiting for a click here (§3.5). The whole set, change-gated |
| `{"t":"agents",…}` | The agent overview (§3.1) |
| `{"t":"op-result","rid":"…","ok":bool,"op":"…","data"\|"error":{…},"confirm":{…}}` | Result of one `op` (§3.3). **Every** op refusal arrives this way, never as `error` |
| `{"t":"ops","catalog":{…}}` | Every op a UI may invoke: argument schema, confirm class, TTL (§3.3) |
| `{"t":"log","level":"info"\|"warn"\|"error","msg":"…"}` | Surface in the UI log |
| `{"t":"error","msg":"…"}` | Something failed that no request asked about |
| `{"t":"pong"}` | Heartbeat reply |

### 3.1 The agent overview

The same facts the controller reads aloud for a status report — dispatched jobs
(`.voice/agents/jobs/`) and every tracked Claude Code / OpenCode session
(`.voice/agents/registry/`) — as data. Both read them through
**`scripts/ignis_agents.py`** (the one home for those readers), so the panel
cannot disagree with what he says.

```jsonc
{"t": "agents", "ts": 1786106309,
 "jobs": [{"id": 42, "name": "Locke", "agent": "claude", "project": "tts-amd",
           "dir": "…", "status": "running", "live": true, "perm": "full",
           "session_id": "<session-id>", "prompt": "…", "last_message": "…",
           "started": 1786100000, "updated": 1786105000, "focus": true}],
 "sessions": [{"id": "<session-id>", "kind": "claude", "project": "tts-amd",
               "dir": "…", "status": "idle", "updated": 1786103148,
               "count": 4, "private": false, "job": null, "last_message": "…",
               "members": [{"id": "<session-id>", "updated": 1786103148}]}],
 "counts": {"jobs_active": 1, "jobs_pending": 0, "needs_input": 0,
            "sessions_running": 1, "sessions_idle": 4},
 "hidden": {"jobs": 0, "sessions": 3},
 "brain": {"status": "thinking", "current": "check on the other agents…",
           "since": 1786106300, "queued": 0, "last_request": "…",
           "last_reply": "…", "last_at": 1786106000, "last_error": null},
 "authority": [{"kind": "job.dispatch@tts-amd", "label": "start tasks in tts-amd",
                "granted": false, "streak": 2, "needed": 1, "approved": 2,
                "rejected": 0, "granted_at": null, "updated": 1786106000}],
 "invalid": 0}
```

- **`brain`**: Ignis's planning mind (`scripts/ignis-brain.py`). `thinking`
  is believed for 20 minutes at most (a crashed worker reads as `idle`).
- **`authority`**: what he has earned the right to do without asking, and how
  close he is (`docs/command-protocol.md` §8.3). The page's Authority panel
  lists it with a **revoke** per row (`authority.revoke {kind}`).

- **`live`**: `os.kill(pid, 0)` on an active job's runner (`false` = died
  without `ignis-job.sh` writing the ending; a hint only; `null` = n/a).
- **`session_id`** (job) ↔ **`job`** (session): **a dispatched task IS a
  session**, matched on `(kind, session id)`. `session_id` is `""` until the
  agent reports one; `job` is `null` for a user-started session, else
  `{id, name, status}`. This edge is the spine of §3.6.
- **`count`** folds sessions of the same kind, project and status into one row,
  as the spoken report does. **Never folded:** `needs_input` (each is a person
  blocked), a session with a `job`, and a `private` session. The row's
  `updated`, `id` and `last_message` are the newest member's.
- **`members`** is present on a folded row (`count` > 1): ids and timestamps
  only, capped at 8 (`MEMBERS_MAX`). The page expands a group on demand.
- **`private`**: marked `ignis private on` / `IGNIS_PRIVATE=1`. Omitted from
  the spoken report, listed on the panel with `last_message` always empty and
  rendered inert (`· private`, not clickable, out of the tab order).
- **`invalid`** counts files that would not parse this tick — a number, never
  contents; `agent-registry.sh prune` quarantines them into
  `.voice/agents/registry-bad/`, `agent-registry.sh doctor` names them.
- **Timestamps, never rendered ages.** The server hashes the payload minus `ts`
  and broadcasts only on change (idle machine = no traffic); the page ages rows
  locally.
- Polled only while a tab is open (**`IGNIS_WEB_AGENTS_POLL`**, default 4 s);
  a completed command wakes the watcher. Sent on connect (last snapshot), on
  change, and on request.
- **Windows/caps** (`ignis_agents.py`): ended jobs 1 h; sessions 4 h
  (`needs_input`) / 8 h (`running`) / 2 h (`idle`); 12 rows each; the rest is
  counted in `hidden`.

### 3.2 Row actions

Superseded by `{"t":"op"}` (§3.3) and the controls in §3.4; the old
`{"t":"agent-op"}`/`{"t":"agent-confirm"}` messages are gone. Rules that
survive, one layer down:

- **A click carries an exact identity.** `job_id` is an integer, `session` a
  `{kind, id}` pair, coerced in `scripts/ignis_ops.py` for every transport
  (`docs/command-protocol.md` §5.3). The fuzzy resolvers live in `bind()`, for
  speech only; no click reaches them.
- **Destructive directions are confirmed, bound to op AND arguments.** Privacy
  **on** is one click; privacy **off** and `session.dismiss` ask because their
  ops ask (§2.13, §2.14); `job.stop` asks because the **board** asks
  (`UI_CONFIRM_OPS`, §2.9) — a spoken "stop task three" needs no click.
- **No per-row staleness token** (a running session's `updated` changes every
  turn). Click handlers close over the row's own data, and row ops are
  idempotent or self-healing (`session.dismiss` moves the record to
  `.voice/agents/retired/`; the next hook writes it back).

### 3.3 The command layer on the wire

`{"t":"op"}` is the transport `docs/command-protocol.md` §4.2 specifies; that
document is the authority on the ops themselves (arguments, results, confirm
classes, guards). This section covers only this socket.

```jsonc
// client -> server
{"t": "op", "rid": "c17", "op": "job.stop", "args": {"job_id": 42},
 "confirm": "job.stop:1f0c…"}          // omitted on the first click

// server -> client
{"t": "op-result", "rid": "c17", "ok": true, "op": "job.stop",
 "data": {"job_id": 42, "name": "Locke", "was": "running", "now": "stopped"}}

{"t": "op-result", "rid": "c17", "ok": false, "op": "session.dismiss",
 "error": {"code": "needs_confirm", "message": "session.dismiss needs a click"},
 "confirm": {"id": "session.dismiss:8ab3…", "ttl": 20, "expires": 1786106429,
             "summary": {"session": {"kind": "claude", "id": "…"}}}}
```

- **`rid` is required**, echoed verbatim, never interpreted. Without a string
  `rid` the answer is an `op-result` with `rid: null` and `bad_args`.
- **Every refusal is an `op-result`** with §1.1's envelope (`ok`, `op`, exactly
  one of `data`/`error`) — unknown op, bad arguments, stale token, all of them.
- **The result goes to the requesting session.** A mutating op that ran also
  broadcasts a `{"t":"log"}` line and wakes the overview watcher; one stopped
  by the confirmation gate broadcasts nothing.
- **Ops run in-process in a thread pool, never on the event loop** (§5). A
  **mutating** op takes `cmd_lock` (cannot run while a command is being
  routed); a **read-only** op does not. `ctx.caller` is `"ui"`.

**Confirmations.** A `confirm:"token"` op sent without one changes nothing: the
server arms a record and answers `needs_confirm` with a `confirm` block;
re-sending the same op and args plus `confirm: "<id>"` executes it. **One**
store, on disk under `<agents-dir>/confirm/`, shared with the CLI, survives a
restart.

- The token is derived from the request (`docs/command-protocol.md` §3.3), so
  it binds op and arguments.
- A mismatch is refused **without consuming the record**. Redeeming consumes;
  expiry consumes and answers `expired` (not `nothing_pending`). A `confirm` on
  an op nothing gates is a `mismatch`.
- Redeem by **re-executing the op with its token**, never `confirm.redeem`:
  only re-execution hands the op body the record's captured state, the only
  thing that can grant `perm:"full"` (`docs/command-protocol.md` §5.4).
- `job.stop` is `confirm:"none"` at the op layer and gated **by this server**
  (`UI_CONFIRM_OPS = {"job.stop": 20}`), arming a real record in the same store.

**`{"t":"ops"}`** answers `ignis_ops.catalog("ui")` — every op a UI may invoke,
with argument schema, confirm class, TTL, `confirm_when` label and description,
generated from the registry (the filter that also hides `confirm.redeem` from
the router).

**Known gap:** `speech.cancel` runs `hush.sh` — the **local** speech path — and
does not cancel this server's queue; barge-in is `{"t":"cancel"}` (§7,
`docs/command-protocol.md` §2.16).

### 3.4 The page's controls

Every control sends `{"t":"op"}` with arguments the page already held. Only the
composer (`{"t":"text"}`) sends prose.

| Control | Op | Arguments the click already knows |
| --- | --- | --- |
| job row · `focus` | `job.focus` | `{job_id}` |
| job row · `stop` | `job.stop` | `{job_id}` — gated by the server (§3.3) |
| job row · `read` | `job.read` | `{job_id}` → rendered into the transcript |
| job row · `diff` | `job.diff` | `{job_id}` → rendered into the transcript |
| job row · `undo` | `job.undo` | `{job_id}` — gated by the op |
| job row · `send` | `job.send` | `{job_id, instruction, elevated}` |
| session row · `private` / `un-private` | `session.private` | `{session:{kind,id}, on}` |
| session row · `read` | `session.read` | `{session:{kind,id}}` |
| session row · `send` | `session.send` | `{session:{kind,id}, instruction}` |
| session row · `dismiss` | `session.dismiss` | `{session:{kind,id}}` |
| Dispatch form | `job.dispatch` | `{agent, project_dir, instruction, elevated}` |
| Reminders panel | `reminder.list` / `reminder.create` / `reminder.cancel` | `{}` · `{seconds, text}` · `{units:[…]}` |
| Machine panel | `voicemode.set` · `projects.list` | `{on}` · `{}` |

Page-side rules: a folded row offers no actions and cannot be selected; a
private row's only control is its own privacy off (no `read`/`send`, which the
ops refuse anyway, `docs/command-protocol.md` §5.1); click handlers close over
the row's own data; `speech.cancel` is wired to nothing — "be quiet" is
`{"t":"cancel"}`.

A `needs_confirm` result is asked *in place* (row, dispatch form, send box);
the second click re-sends the **same op and byte-identical arguments** with
`confirm: "<id>"`. Armed questions live in slots keyed by (row identity, op).

**Controls are built from the catalogue**: which exist (absent op = not drawn),
the agent picker (`job.dispatch`'s `agent` enum), the reminder range
(`reminder.create`'s `seconds` incl. `clamp`), gated button titles
(`confirm_when`). **The project list is never free text** — `project_dir` comes
from `projects.list`; no project is `project_required`, never guessed
(`docs/command-protocol.md` §5.2).

### 3.5 Confirmations armed elsewhere

A confirmation armed by **voice** or a terminal has no control on the page to
ask it, so the server lists them:

```jsonc
{"t": "pending", "cards": [
  {"id": "job.dispatch:1f0c…", "op": "job.dispatch",
   "args": {"agent": "claude", "project_dir": "/…", "instruction": "…",
            "elevated": true},
   "kind": "elevation", "summary": {"job_id": 4, "name": "Locke",
                                    "agent": "claude", "project": "tts-amd"},
   "ttl": 120, "expires": 1786106429}]}
```

- **The whole set, change-gated**; a redeemed or lapsed card just disappears.
  Sent on connect, refreshed on the overview tick and after every command.
- **Cards armed by the ui are absent** (the arming control already asks).
- **Redeem with `{"t":"op"}` using the card's own `op`, `args` and
  `confirm: id`** — the only route that can grant `perm:"full"` or delete the
  exact untracked files an undo captured.
- **`kind: "approval"`**: Ignis's brain asking for something beyond its
  learned authority. `summary` is `{question, reason, kind, label, needed}`;
  the page shows the question, the brain's reason and how many more approvals
  would make it trusted. **Approve** redeems as above (and counts toward the
  kind); TTL 30 min.
- **Decline** sends `{"t":"op","op":"confirm.decline","args":{"id":…}}`: the
  record goes at once. On an approval card it is a rejection: the kind's
  streak resets and a grant is revoked.

**Must not change:** spoken confirmation (`do_confirm()`) is refused aloud and
leaves the record armed; no confidence gate on confirm-shaped speech
(`docs/command-protocol.md` §3.4).

**Playback buffer depth** = `IGNIS_WEB_LEAD` (`SPEAK_LEAD_S`, default 0.25 s):
the server paces *before* each send in `IGNIS_WEB_SLICE` (40 ms) slices, never
whole SNAC chunks (up to 853 ms each), so peak buffer ≈ lead. Keep
`ORPHEUS_FIRST_FRAMES=3`'s small first chunk — time-to-first-audio wins.

### 3.6 The hierarchy, and the map

No new messages. `web/app.js`'s `agentModel()` turns §3.1's snapshot into
projects → tasks (each with the session it runs as, via the
`session_id`/`job` edge) → sessions the user started. **The board and the map
both render that one model**; neither derives anything of its own, so they
cannot disagree.

- Projects are keyed by **name**, not directory (`/home/akhil/…` and
  `/var/home/akhil/…` are one project; distinct dirs go in the tooltip).
- Ordering is urgency, then recency; the sort is stable.
- A folded group is one row/node, offers no actions, expands into `members`;
  expansion state is shared by both views.

The **map is a tab beside the transcript, not an overlay** (talk bar, composer,
**Be quiet** and <kbd>Esc</kbd> stay live), hand-drawn SVG:

```
IGNIS ──▶ project ──▶ task ⇢ the session it runs as
                 └──▶ session (one the user started)
```

Colour is status; a left bar marks a task Ignis dispatched; dashed accent edge
= `runs as`; accent box = focus task; dashed red box = `live:false`. The strip
under the graph offers the selected node **the board's own action
descriptors** — a node click carries an exact identity, and the map can act on
nothing the board cannot (no folded group, private session, or id-less row).

## 4. Segmenter API — `scripts/ignis_segment.py`

The hands-free listener's VAD state machine (hysteresis, 512 ms preroll,
min-segment retry that keeps the tail as fresh preroll), with chunks *pushed*
instead of pulled from `parecord`.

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

`speech_start` drives barge-in: it fires on the **onset** frame. Silero comes
from `faster_whisper.vad.get_vad_model()`; pass it in `vad=` to load it once.

## 5. Daemon calls the server makes

**STT** — `orpheus/.stt.sock`, protocol `orpheus/ipc.py`:
```python
{"cmd": "transcribe", "path": "/dev/shm/ignis-web/<uuid>.wav",
 "source": "web", "vad": False}
```
`vad: False` is required (segments are already VAD-bounded; whisper's re-trim
clips soft onsets). Response: `text`, `avg_logprob`, `compression_ratio`,
`no_speech_prob`. Socket missing → `REPO/transcribe <path>`, retry once.

**TTS** — `orpheus/.snac.sock`:
```python
{"cmd": "speak", "text": …, "voice": "ignis", "frames_per_chunk": 10}
```
Read until `type == "done"`, forwarding each
`{"type":"audio","data":<base64 pcm16@24k>}` as a binary frame (same exchange
as `orpheus/speak.py`'s `_try_daemon_speak`). Socket missing → start it as
`_speak_raw` does (`scripts/dbox.sh run … speak.py serve`); if that fails,
broadcast `{"t":"error","msg":"the speech daemon is not running"}`.

**Controller** — `python3 scripts/ignis-ctl.py handle <text>`, with env
`IGNIS_STT_CONF`, `IGNIS_STT_COMP`, `IGNIS_STT_NO_SPEECH` from the STT response,
plus `IGNIS_WEB=1`. stdout is the reply text.

**GPU lifecycle.** First tab connects → warm `IGNIS_SMART_MODEL` (num_ctx
8192, `IGNIS_SMART_NUM_GPU` — must match `ignis-ctl.py` or ollama reloads;
`IGNIS_WEB_WARM=0` disables). Last tab closes → release immediately:
`scripts/ollama.sh unload` + stop the SNAC daemon, aborted if a page
reconnects (`IGNIS_WEB_RELEASE_GPU=0` keeps models resident).

### 5.1 The verdict line

**Empty stdout is an answer, not a failure.** Three gates in `handle()` return
`""` on purpose: the shape/model-signal noise heuristic, the confidence floor,
and the clarifier's overheard-media judgement. Only the controller knows which
fired, so it writes one line to **stderr**:

```
IGNIS-VERDICT: <kind> <free prose>
```

`kind` is one token (`noise`; `timeout` if the server gives up first); the
rest is human prose, never parsed. `ignis-web.py` strips the line from stderr
and forwards it as `{"t":"verdict"}` for the transcript's `id`. **stderr,
because stdout is spoken**; written **only when `IGNIS_WEB=1`** (CLI users read
`.voice/ignis.log`); **the server never re-derives it** (`scripts/ignis_noise.py`
is the one copy of the gate). `VERDICT_PREFIX` is duplicated in both files as a
wire constant; `verdict-prefix-agrees` in `validate-web.sh` catches drift.

> **Critical:** the controller speaks by shelling out to `agentspeak` →
> `_speak_raw` → `POST /speak` on this very server. The controller subprocess
> must therefore **never** be awaited on the event loop thread — run it in a
> thread/executor, or the server deadlocks against its own child.

## 6. Presence semantics

The web server is the sole owner of `~/.config/voicemode/enabled`:

- First live session → create it (holds the server's pid; consumers only test
  `[ -f ]`).
- Last session gone (close, drop, failed heartbeat) → remove it
  **`IGNIS_WEB_PRESENCE_LINGER`** (20) s later; a new connection cancels the
  clear. (GPU release, §5, is not lingered.)
- Server shutdown → remove at once; a dead-pid flag is reclaimed at startup,
  and the unit has `ExecStopPost=/bin/rm -f`.
- `POST /speak` with zero sessions → drop, log, `{"queued":false}`.

This flag page-gates every producer (Claude hooks, OpenCode plugin,
`ignis-job.sh`, reminders) unchanged: `agentspeak` checks it unless `--force`.
`voicemode on` is the manual override (speech then falls back to `paplay`).
**Tests that toggle the flag must snapshot and restore it** — a missing flag
silently mutes everything (`docs/reference.md`, "Nothing is spoken at all").

**Callers of `/speak` must distinguish three outcomes, not two.** `_speak_raw`
returns `0` when the server queued the text, `2` when the server is up but no
tab is connected (drop on purpose — page-gating), and `1` when the server is
unreachable (fall back to local speakers). Only `1` may fall back — `curl -sf`
counts `200 {"queued":false}` as success, so collapsing `2` into `0` makes the
fallback unreachable. The controller's `speak()` and `speak_bg()` pass `--force` to
`agentspeak`, so replies and acks bypass the presence flag.

## 7. Barge-in

1. Segmenter emits `speech_start` while `speaking` is true (or the client sends
   `{"t":"cancel"}`).
2. Server cancels the active TTS task, closes the SNAC connection, drains the
   speech queue, bumps `.voice/speak-epoch` (CLI producers still read it).
3. Server sends `{"t":"flush"}`; client clears its ring buffer that render
   quantum.

No `pkill`; `scripts/hush.sh` is for the CLI paths. While he speaks the server
ducks other audio (`IGNIS_WEB_DUCK=0` disables); `scripts/duck.sh` never ducks
a browser (`DUCK_EXCLUDE_RE`) — the tab is his voice.

## 8. Known gaps

- **Multi-tab observer state.** Newest tab wins; the demoted tab gets a
  `{"t":"log","level":"warn",…}` but §3 has no "you are an observer" field, so
  it cannot render itself read-only — it just stops capturing. If needed, add
  `"observer":bool` to `state`.
- **Announcements with no tab open** are dropped (§6), not queued; reminders
  firing into a closed tab are lost.
- ~~Model unload on last disconnect~~ — implemented; see §5 "GPU lifecycle".
