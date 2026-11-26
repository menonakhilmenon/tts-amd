# Ignis web front-end — interface contract

Single source of truth for the browser ↔ server ↔ daemon interfaces introduced
by the migration in `docs/web-migration.md`. Every component is built against
this document; change it here first, never in one component only.

## 0. Placement

| Thing | Where |
| --- | --- |
| Server | `scripts/ignis-web.py`, runs **on the host** under `/home/akhil/tts-amd/.venv/bin/python` |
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
| `{"t":"text","body":"…"}` | Typed command — skips STT, goes straight to the controller. **The one message on this page that is deliberately prose** |
| `{"t":"agents"}` | Refresh the agent overview now (§3.1). Answered from the last snapshot immediately; a changed one follows if the re-read finds anything |
| `{"t":"op","rid":"…","op":"…","args":{…},"confirm":"…"}` | Execute one op of the command layer (§3.3). `rid` is required; `confirm` is omitted on the first click. **This is how every control on the page acts** (§3.4) |
| `{"t":"ops"}` | Ask for the capability list — every op this page may invoke, generated from the registry (§3.3). Sent once per connect; §3.4's controls are built from the answer |
| `{"t":"cancel"}` | Barge-in / "be quiet" — stop speaking now |
| `{"t":"ping"}` | Heartbeat |

### Server → client

| Message | Meaning |
| --- | --- |
| `{"t":"hello","session":"…","mode":"…","engine":"whisper"}` | Accepted. **Sent twice**: once unprompted on accept, once in response to the client's `hello` (carrying the mode the client asked for). A client must not wait for it before sending its own `hello`, or both sides wait forever. |
| `{"t":"state","listening":bool,"speaking":bool,"thinking":bool,"mode":"…"}` | Any state change |
| `{"t":"transcript","id":"h<n>","text":"…","conf":float\|null,"source":"stt"\|"typed"}` | What was heard. `id` is per-server-run and exists only to correlate the `verdict` below |
| `{"t":"verdict","id":"h<n>","verdict":"answered"\|"noise"\|"silent"\|"timeout","detail":"…"}` | **What the controller decided about that transcript.** Exactly one per `transcript`, always sent — `answered` included, so a client can tell "not yet judged" from "judged fine". `detail` is prose for a tooltip, never parse it (§5.1) |
| `{"t":"reply","text":"…","final":bool}` | Controller reply text (for the log). The server currently only ever sends `final:true` with the complete reply — the controller returns its text in one piece. If partial replies are ever added, `text` is **cumulative**, not a delta. |
| `{"t":"flush"}` | **Drop the playback buffer immediately** (barge-in) |
| `{"t":"audio_end"}` | Current utterance finished streaming |
| `{"t":"pending","cards":[{"id","op","args","kind","summary","ttl","expires"}]}` | The confirmations armed **elsewhere** that are waiting for a click here (§3.5). The whole set, change-gated |
| `{"t":"agents",…}` | The agent overview — what is running on this machine (§3.1) |
| `{"t":"op-result","rid":"…","ok":bool,"op":"…","data"\|"error":{…},"confirm":{…}}` | The result of one `op` (§3.3). **Every** refusal arrives this way, never as `error` |
| `{"t":"ops","catalog":{…}}` | The capability list: every op, its argument schema, confirm class and TTL (§3.3) |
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
           "session_id": "<session-id>", "prompt": "…", "last_message": "…",
           "started": 1786100000, "updated": 1786105000, "focus": true}],
 "sessions": [{"id": "<session-id>", "kind": "claude", "project": "tts-amd",
               "dir": "…", "status": "idle", "updated": 1786103148,
               "count": 4, "private": false, "job": null, "last_message": "…",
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
- **`session_id`** on a job and **`job`** on a session are the two ends of one
  edge: **a dispatched task IS a session.** `ignis-job.sh` records the id its
  agent came up with, and that same agent registers itself through the Claude
  hooks or the OpenCode plugin, so it appears in the registry as well. Until
  2026-08-14 the snapshot carried both halves and named neither, and one
  process showed up on the board as two unrelated rows — "task 42 · working"
  near the top, and "a claude session in tts-amd · idle" further down. The
  match is on `(kind, session id)`, which is exactly how the registry names a
  record; `session_id` is `""` for a task whose agent has not reported one yet
  (anything still `starting`), and `job` is `null` for a session the user
  started himself. `job` carries `{id, name, status}` — enough for a row to
  name its task without a second lookup, and the task may legitimately be off
  the board (aged out, or past `JOB_MAX`) while its session is still live.
  **This is the spine of the hierarchy §3.6 draws:** Ignis dispatched the one
  kind and did not dispatch the other.
- **`count`** folds sessions of the same kind, project and status into one row,
  exactly as the spoken report does ("2 claude sessions in tts-amd are active").
  `needs_input` is **never** folded: each one is a separate person blocked. A
  session with a `job` is never folded either — it has a name, a prompt and a
  row of its own one level up, and folding it into "3 claude sessions in
  tts-amd" would hide the one edge on this board that explains why any of them
  are there. The row's `updated`, `id` and `last_message` belong to the newest
  of the group.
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

**What a row does today is in §3.4.** A control sends `{"t":"op"}` (§3.3)
with the arguments the click already held. This section is what is left of the
`{"t":"agent-op"}` message that stood between them for two phases, and it is
kept because the reasoning is load-bearing and outlived the code.

**The message is gone (Phase 5, 2026-08-07.)** `{"t":"agent-op"}`,
`{"t":"agent-confirm"}`, the five-nickname table (`AGENT_OPS`), its translator
(`_agent_op_args`) and its two phrasers were deleted together. Phase 3a had
already made the message an alias over `{"t":"op"}`; Phase 3b stopped the page
sending it. A server that still accepts it answers a `{"t":"error"}` naming it
an unknown message, which is what it is. The five nicknames mapped like this,
and the mapping is recorded because the *names* survive in `web/app.js`'s click
handlers and in the log of every run before this one:

| Retired `op` | Target | Confirmed | Now sent as |
| --- | --- | --- | --- |
| `private-on` | session | no | `session.private {"on": true}` |
| `private-off` | session | **yes** (the op) | `session.private {"on": false}` |
| `dismiss` | session | **yes** (the op) | `session.dismiss` |
| `focus` | job | no | `job.focus {"job_id": N}` |
| `stop` | job | **yes** (the board) | `job.stop {"job_id": N}` |

Two rules shaped the design and both survive, one layer down.

**A click carries an exact identity.** The alias enforced this by translation:
a job nickname demanded `kind:"job"` and a numeric id, and a session nickname
refused `kind:"job"` outright. Both checks are now properties of the argument
*types* — `job_id` is an integer and `session` is a `{kind, id}` pair, coerced
in `scripts/ignis_ops.py` for every transport, where a job is refused as a
session (`docs/command-protocol.md` §5.3). This is strictly stronger than the
table was: the CLI and the voice path get the same refusal, and an op added
next year gets it without anyone remembering. The fuzzy resolvers
(`resolve_job_target`, `_match_session`) exist to interpret *speech* and
deliberately guess when unsure — `resolve_job_target("99")` with no task 99 on
record returns whichever job scores highest, which is right for a voice command
and catastrophic for a button labelled "stop task 99". They live in `bind()`
now, in front of `execute()`, and no click reaches them.

**The destructive direction is confirmed, and the confirmation is bound to the
op AND its arguments.** A gated op sent without `confirm` changes nothing; the
`op-result` carries `{"confirm": {"id", "summary", "ttl"}}` (§3.3) and the row
asks the question in place. Sending the op again with that id executes it. A
token armed for `job.stop`/task 7 cannot execute `session.dismiss` — that
binding, not the timing, is what makes a second click safe on a board that
redraws every four seconds. A mismatch is refused **without consuming the
token**, so a malformed message cannot silently disarm a confirmation the user
is holding. The store is on disk under `<agents-dir>/confirm/`, so a server
restart no longer disarms one, and the CLI and the server agree about what is
armed.

Note which direction is gated, and where the gate lives. Turning privacy **on**
only ever removes Ignis's reach, so it happens on the first click; turning it
**off** removes a protection the user deliberately placed, so it asks. Those
two, and `dismiss`, ask because their **ops** ask
(`docs/command-protocol.md` §2.13, §2.14) — `dismiss` even though it is
reversible (the record moves to `.voice/agents/retired/`, it is never deleted)
because the row leaves the board either way. `job.stop` asks because the
**board** asks: it is `confirm:"none"` at the op layer so that a spoken "stop
task three" still needs no click, and the server arms the token for the row
itself (`UI_CONFIRM_OPS`, `docs/command-protocol.md` §2.9).

There is deliberately **no per-row staleness token**. The obvious design — hash
each row's identity and `updated` into the snapshot and refuse on mismatch —
refuses far more often than it protects: a running session's `updated` changes
every turn, so "make this private" would fail precisely on the sessions most
worth marking. The page's click handler closes over the row's own data, so a
redraw cannot retarget it, and every op is either idempotent (`session.private`,
`job.focus`) or self-healing (`session.dismiss` — the session's next hook writes
the record straight back).

A folded row (`count` > 1) offers **no** actions: "make this private" on a
summary would mark exactly one of the four sessions it claims to stand for.
Expand it first (`members`), and act on the individual rows.

Every op runs in a thread pool (nothing blocking on the event loop — and since
Phase 3a in *this* process rather than as a subprocess, because `ignis_ops` is
stdlib-only), broadcasts its outcome as a `log` message to every open page, and
wakes the overview watcher so the board reflects it immediately rather than up
to a poll tick later.

### 3.3 The command layer on the wire

`{"t":"op"}` is how the page executes anything. It is the transport
`docs/command-protocol.md` §4.2 specifies; that document is the authority on
the ops themselves — their arguments, their result fields, their confirm
classes and their guards — and this section covers only what happens on this
socket.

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

**This message is the point of the whole refactor.** Clicking a job row used
to compose the English sentence `tell Locke to ` and ship it back through the
clarifier and the router so the server could recover an integer the page
already had (`web/app.js:727`). A click carries an exact identity; an op is
how it stays one.

- **`rid` is required**, is echoed verbatim, and is never interpreted. With
  twenty ops and a page that can fire several, a result has to say which
  request it answers. A message without a string `rid` is answered with an
  `op-result` carrying `rid: null` and `bad_args` — answered rather than
  dropped, so a page with a bug in its correlation ids finds out from the
  server instead of waiting for a reply that is never coming.
- **Every refusal is an `op-result`,** carrying `docs/command-protocol.md`
  §1.1's envelope: `ok`, `op`, and exactly one of `data`/`error`. Unknown op,
  malformed arguments, a stale token — all of them. A page that has to parse
  two shapes to learn what happened will eventually parse only one of them,
  and `{"t":"error"}` stays what it was: something went wrong that no request
  asked about.
- **The result goes to the requesting session.** A mutating op that actually
  ran also broadcasts a `{"t":"log"}` line to every open page and wakes the
  overview watcher, so another tab sees that the board moved rather than
  waiting out a poll tick. An op stopped by the confirmation gate broadcasts
  nothing, because nothing happened.
- **Ops execute in this process, in a thread pool, never on the event loop.**
  Ops shell out (`agent-registry.sh`, `git`, `systemd-run`, `hush.sh`) and ops
  write files; §5's critical note is why nothing blocking may sit on that
  thread. A **mutating** op takes `cmd_lock`, so a stop cannot execute while a
  dispatch is still being routed by the model; a **read-only** op does not, or
  the board's refresh would queue behind a four-second LLM call.
- **`ctx.caller` is `"ui"` and is now true.** Until this transport existed the
  board reached its verbs by spawning `ignis-ctl.py`, so every row action was
  recorded as `cli` however it had arrived.

**Confirmations.** A `confirm:"token"` op sent without one changes nothing:
the server arms a record and answers `needs_confirm` with a `confirm` block.
Sending the op again — same op, same args, plus `confirm: "<id>"` — is what
executes it. There is **one** store, on disk under `<agents-dir>/confirm/`,
shared with the CLI and surviving a server restart.

- The token is derived from the request (`docs/command-protocol.md` §3.3), so
  it binds the op to its arguments for free. A token armed for task 7 cannot
  stop task 4 and cannot execute a different op at all.
- A mismatch is refused **without consuming the record**, so a stale click
  cannot disarm a confirmation the user is still holding. Redeeming consumes;
  expiry consumes and says `expired`, which is not the same answer as
  `nothing_pending`.
- Redeeming is **re-executing the op with its token**. `confirm.redeem` exists
  for a caller holding only an id, but the page must not reach for it to
  redeem an op it can name: the re-execute branch is the only one that hands
  an op body the record's captured state, which is the only thing that can
  grant `perm:"full"` (`docs/command-protocol.md` §5.4).
- `job.stop` is `confirm:"none"` at the op layer and gated **by this server**
  for the board's benefit (§2.9), with a 20 s TTL. It arms a real record in
  the same store — not a private one.
- A `confirm` supplied for an op that nothing gates is a `mismatch`, not a
  silently ignored field. It grants nothing either way; the point is that the
  answer is true.

**`{"t":"ops"}`** answers with the catalogue — every op a UI caller may
invoke, with its argument schema, confirm class, TTL, `confirm_when` label and
one-line description, generated from the registry rather than maintained here.
That is what the page's controls are built from; it is the same filter that
keeps `confirm.redeem` out of the router's view.

**One gap, stated rather than papered over.** `speech.cancel` is in the
catalogue and invoking it as an op runs `hush.sh` — the **local** speech path.
It does not cancel this server's speech queue or its SNAC connection, which
are cancelled in-process by `{"t":"cancel"}` (§7). For barge-in the page must
send `{"t":"cancel"}`; `docs/command-protocol.md` §2.16 is the long version of
why these are not the same thing and must not be unified without re-reading §7.

### 3.4 The page's controls

**Built in Phase 3b, 2026-08-07 — the phase this whole refactor was for.**
Every control below sends `{"t":"op"}` with arguments the page already held.
Nothing on this page composes an English sentence for the server to re-parse
except the composer itself, which is *supposed* to be prose: `{"t":"text"}` is
the front door to the stochastic path and stays exactly what it was.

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

Four rules the page enforces, because the server cannot.

- **A folded row (`count` > 1) offers no actions and cannot be selected**
  (§3.1, and the reasoning at line 212). It stands for several sessions and
  can name none of them, so there is no exact identity for a click to carry.
  Expand it and act on the individual rows.
- **A private session's row is inert and out of the tab order, and its only
  control is its own `private` off.** It offers neither `read` nor `send`:
  those are the two acts the mark exists to prevent, `session.read` and
  `session.send` refuse them anyway (`docs/command-protocol.md` §5.1), and a
  button that exists only to be refused is a worse answer than no button.
  `last_message` is always empty for these rows.
- **The click handler closes over the row's own data.** The board redraws
  every `IGNIS_WEB_AGENTS_POLL` seconds and again on every age tick; an
  action that read its target back out of the current snapshot could be
  retargeted between the render and the click. There is deliberately no
  per-row staleness token — line 232 is why.
- **`speech.cancel` is in the catalogue and is not wired to anything.** It
  runs `hush.sh`, the local path; "be quiet" on this page is `{"t":"cancel"}`
  and must stay so (§3.3's last note, §7).

**Where a control puts its question.** A gated op answers `op-result` with
`ok:false`, `needs_confirm` and a `confirm` block, and the control renders the
question *in place* — a row asks inside the row, the dispatch form under the
form, a follow-up under the send box. The second click **re-sends the same op
with `confirm: "<id>"`** and the same arguments, byte for byte, because the
token is derived from them. The page never calls `confirm.redeem`: only the
re-execute branch hands an op body the record's captured state, and that is the
only thing that can grant `perm:"full"` (`docs/command-protocol.md` §5.4).
Several controls may hold their own armed question at once; each keeps it in a
slot keyed by (row identity, op), and the server's store is keyed by the token,
so they cannot be confused for one another.

**The controls are built from the catalogue, not from a copy of the schema.**
`{"t":"ops"}` on connect is what tells the page which controls to render at
all, what the agent picker's choices are (`job.dispatch`'s `agent` enum), what
range the reminder field accepts (`reminder.create`'s `seconds`, including its
`clamp`), and what to title a gated button with (`confirm_when`). A control
whose op is absent from the catalogue is not drawn. Twenty argument schemas
hard-coded in `app.js` is the maintained-not-generated failure the registry
exists to delete, and it would drift the same week.

**The project list is never free text.** `job.dispatch` takes `project_dir`, a
path, and the picker is populated from `projects.list`. A dispatch that names
no project is `project_required` and the page says so — it never guesses one,
for the reason written out at `docs/command-protocol.md` §5.2.

### 3.5 Confirmations armed elsewhere

**Phase 3b, 2026-08-07 — and this is where the legacy elevation path went.**

A control on this page asks its own question where it stands (§3.4). A
confirmation armed by **voice** cannot: the thing that armed it was a sentence
spoken at the room, and the only surface that can answer it is a button. Same
for one armed from a terminal. So the server lists them:

```jsonc
{"t": "pending", "cards": [
  {"id": "job.dispatch:1f0c…", "op": "job.dispatch",
   "args": {"agent": "claude", "project_dir": "/…", "instruction": "…",
            "elevated": true},
   "kind": "elevation", "summary": {"job_id": 4, "name": "Locke",
                                    "agent": "claude", "project": "tts-amd"},
   "ttl": 120, "expires": 1786106429}]}
```

- **The whole set, change-gated**, exactly like the agent overview. The page
  renders what it is given, so a redeemed or lapsed confirmation *disappears*
  without the protocol needing a second message meaning "that one is gone".
  The singleton this replaced had no such message, so a superseded Confirm
  button sat on screen looking live.
- **Cards armed by the ui are absent.** They are already being asked about by
  the control that armed them; a card as well would give one single-use token
  two buttons, and the second one would always lose.
- **Redeeming is `{"t":"op"}` with the card's own `op`, `args` and
  `confirm: id`** — the same re-send a row does, for the same reason: it is
  the only route that hands an op body the record's captured state, and
  therefore the only one that can grant `perm:"full"` or delete the exact
  untracked files an undo captured. `args` rides in the card because the token
  is derived from them and only a byte-identical re-send redeems it.
- The set is refreshed on the agent-overview tick as well as after every
  command and every redeem, so a lapse and a `ignis-ctl.py op … ` from a
  terminal both show up without a message to prompt them.

**What this replaced, and why all of it had to go together.** Until Phase 3b
there were two confirmation stores. The op layer's, under `<agents-dir>/confirm/`,
and a legacy `pending.json` singleton written by `set_pending()`, keyed on a
token `ignis-ctl.py:pending_token()` derived by hand and `ignis-web.py:read_pending()`
derived by hand *again* — a duplication `validate-ignis.sh`'s `pending-id-agrees`
existed purely to catch (`docs/command-protocol.md` §6, drift #24). The page's
Confirm button redeemed the singleton through `{"t":"confirm"}` →
`ignis-ctl.py confirm-id` → `do_confirm_id` → `_confirm_undo`, so
`do_dispatch`, `do_send` and `do_undo` each wrote **both** records and had to
keep them consistent. The singleton was also the one that carried the untracked
list an undo deletes from, which is why a partial removal was never an option:
delete the store and keep the redeem route and an armed undo deletes nothing;
delete the route and keep the store and an armed elevation becomes unredeemable
from anywhere. They are gone together, and `set_pending`, `pending_token`,
`do_confirm_id`, `_confirm_undo`, `read_pending`, the `confirm-id` and
`pending-id` verbs and the `{"t":"confirm"}` message went with them.

**Two things did not change and must not.** `do_confirm()` — the spoken
refusal — stays exactly as it is: a confirm-shaped utterance reaches a dead
end that *says so out loud* and leaves the record untouched, so the utterance
cannot consume the window the button still needs. And nothing may reintroduce
a confidence gate on confirm-shaped speech; `ignis-ctl.py:101-116` and
`docs/command-protocol.md` §3.4 are why, and the deleted `CONFIRMISH` /
`IGNIS_CONFIRM_CONF` are not coming back.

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

### 3.6 The hierarchy, and the map

**2026-08-14.** No new messages: this section is entirely about what the page
does with the snapshot it already receives. It is here because the two views
below must not be allowed to disagree, and the rule that keeps them honest is
a protocol-level one.

Until now the board was **two flat lists** — every task, then every session —
which is the one shape that cannot answer the question you actually have in
front of it: *which of those sessions is the task above it?* One dispatched
agent appeared twice, as "task 42 · working" near the top and "a claude
session in tts-amd · idle" further down, with nothing anywhere saying they
were the same process. §3.1's `session_id`/`job` pair is that missing edge,
and both views are built from it.

**One model, two renderings.** `web/app.js`'s `agentModel()` turns the
snapshot into projects, each holding its tasks (with the session each task
runs as hanging off it) and the sessions the user started himself. The board
and the map both render *that*; neither derives anything of its own from the
payload. A change to how the hierarchy is decided therefore lands in both, or
in neither — which is the same rule `ignis_agents.py` enforces one layer
down for the panel and the spoken report.

- **Projects are keyed by name, not by directory.** The same project reaches
  the page under two paths — `/home/akhil/tts-amd` from a job record,
  `/var/home/akhil/tts-amd` from a session record, because `/home` is a
  symlink on this machine — and one project split into two groups is a worse
  lie than two same-named projects sharing one. Every distinct dir is kept and
  shown in the group's tooltip.
- **Ordering is urgency, then recency, and the sort is stable**, so a tie
  keeps the server's own ordering rather than inventing a second one.
- **A folded group is still a dead end with an exit** (§3.1, §3.4): it is one
  row (or one node), it offers no actions, and it expands into its `members`.
  The expansion is one piece of state shared by both views — expand it on the
  board and the map shows the same three nodes.

**The map is a tab, not an overlay.** It shares the left column with the
transcript. That is deliberate: the talk bar, the composer and **Be quiet**
stay reachable while it is up, so <kbd>Esc</kbd> keeps meaning "shut him up"
rather than "close the dialog". It draws:

```
IGNIS ──▶ project ──▶ task ⇢ the session it runs as
                 └──▶ session (one the user started)
```

Colour is status, exactly as the board's dots are. A left bar marks a task
**Ignis dispatched** — the distinction between work he started and work that
was already there is the point of the graph, and the meta line is the line you
read last. A dashed accent edge is `runs as`; an accent box is the focus task;
a dashed red box is a record claiming to run whose process is gone (§3.1's
`live`). Nodes carry `<title>` for the detail, and the strip under the graph
shows the selected node with **the board's own action descriptors** — the same
ops, the same arguments, the same confirmation gates (§3.3). It is drawn by
hand into SVG because `web/` has no build step and no dependencies (§0), and a
graph library would be both.

A node click carries an exact identity, exactly as a row click does (§3.2).
The map introduces no way to act on anything the board could not act on, and
no way to act on a folded group, a private session, or a row without an id.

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

### 5.1 The verdict line

**Empty stdout is an answer, not a failure.** Three gates in `handle()` return
`""` on purpose: the shape/model-signal heuristic, the confidence floor, and
the clarifier's overheard-media judgement. Which one fired is knowledge only
the controller has, so it writes one line to **stderr**:

```
IGNIS-VERDICT: <kind> <free prose>
```

`kind` is a single token (`noise`, and `timeout` if the server gives up first);
everything after it is for a human and must never be parsed. `ignis-web.py`
takes the line out of stderr before logging the remainder, and forwards it as
`{"t":"verdict"}` against the transcript's `id`.

Three things about this are deliberate:

- **stderr, not stdout** — stdout is what gets **spoken**.
- **Only when `IGNIS_WEB=1`** — it is a wire message for the one transport
  that can render it. A CLI user reads the reason in `.voice/ignis.log`.
- **The server does not decide it.** Re-running the noise heuristic
  server-side to label the silence would be a second copy of the gate, which
  is exactly the drift `ignis_noise.py` exists to prevent (`ignis-web.py`'s
  `on_segment` says the same thing about the wake word).

`VERDICT_PREFIX` is spelled out in both files because they are different
processes on different pythons — a wire constant, like the segmenter's, not a
shared symbol. `verdict-prefix-agrees` in `validate-web.sh` fails if they
drift. Without this line the page could not tell a discarded hallucination
from a sentence Ignis was still thinking about, and rendered both identically
(akhil, 2026-08-08: two Whisper hallucinations at conf −1.23/−1.37 sitting in
the transcript looking exactly like the real utterance above them).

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
`--force` callers depend on this distinction for their gating: the controller's
`speak()` and `speak_bg()` both pass `--force`, so a reply or an ack
bypasses the presence flag entirely. (This paragraph used to cite
`ignis-ctl.py:852`, which has not been `speak()` for some time — drift #20 in
`docs/command-protocol.md` §6. Line numbers in a file that is refactored every
week are a liability; name the function.)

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
