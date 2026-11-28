# The command layer — interface contract

Single source of truth for `scripts/ignis_ops.py`: every op, its arguments, its
result shape, its confirm class, who may call it, and the guards it enforces.
Sibling of `docs/web-protocol.md`, same house rule: **change it here first,
never in one component only.** Architecture: `docs/architecture.md`.

Every caller goes through the twenty-four ops in §2: the voice path
(`ignis-ctl.py handle`: route → bind → execute → phrase, §4.4), the CLI
(`ignis-ctl.py op|ops|plan`, §4.1) and the browser (`{"t":"op"}`, §4.2). A page
control sends an op with the exact arguments the click already held; nothing
composes a sentence for the server to re-parse. One confirm store, one token
derivation, one redeem route (§3).

---

## 0. Placement & scope

| Thing | Where |
| --- | --- |
| The module | `scripts/ignis_ops.py`, **stdlib only** — imported by the controller (system python) and by `ignis-web.py` (venv python) |
| Registry | one decorated function per op, in that file; no plugin loading, no dynamic import |
| Op state | `IGNIS_AGENTS_DIR` (default `.voice/agents/`). Confirm records: `<agents-dir>/confirm/<id>.json` |
| Imported by | `ignis-ctl.py` (voice + CLI), `ignis-web.py` (WebSocket), the validation suites |
| Shells out to | `ignis-job.sh`, `agent-registry.sh`, `voicemode`, `hush.sh`, `git`, `systemd-run --user --collect`, `systemctl --user` |
| Reads through | `scripts/ignis_agents.py` for every registry/job read; ops never re-implement a reader |

### 0.1 In scope

Anything that (a) a click already knows the arguments for, (b) changes state on
disk, or (c) is asserted on by a test. Twenty ops, §2.

### 0.2 Deliberately NOT ops

| Not an op | Lives at | Why |
| --- | --- | --- |
| `chat` | `do_chat` | The absence of a verb: no exact arguments, stochastic and in character. `chat` and `confirm` are values in the router enum (`NON_OPS`) that reach no op — a model with no word for "hello" reaches for the nearest op instead (§4.4) |
| status **prose** | `do_status` | `status.facts` is the op; the report and its digit guard are `phrase()` |
| `clarify()` | `ignis-ctl.py` | Upstream of the boundary: repairs STT damage, asks questions, guesses on purpose |
| `agentspeak` summarizer | `agentspeak` | Speech, not execution (§1.3) |
| `bind()` and its fuzzy resolvers | `_bind_*`, `resolve_job_target`, `_match_session`, `resolve_project`, `parse_when`, `get_focus` | Turn speech into exact identities and **must** guess — in front of `execute()`, never inside it (§4.4) |
| `do_confirm()` | `ignis-ctl.py` | A spoken refusal pointing at the button (§3.4) |
| noise gates, barge-in, `--ttl` | `handle()`, `hush.sh`, `speak_epoch` | Speech-path concerns after `phrase()`; `speech.cancel` is the one op near them (§2.16) |

---

## 1. The result shape

### 1.1 Envelope

Every op returns exactly this, and nothing else crosses the boundary:

```jsonc
{"ok": true,  "op": "job.stop", "data": {"job_id": 42, "name": "Locke",
                                         "was": "running", "now": "stopped"}}

{"ok": false, "op": "job.stop", "error": {"code": "no_such_job",
                                          "job_id": 99,
                                          "message": "no job 99 on record"}}
```

- `op` is always present, the canonical name, on success and failure.
- `data` present iff `ok`; `error` present iff `!ok`. Never both, never neither.
- `error.code` is from §1.2. `error.message` is an English *diagnostic* for
  logs and the CLI; `phrase()` must not read it, so rewording a diagnostic never
  changes what Ignis says.
- Every other `error` key is a structured detail (`job_id`, `session`,
  `expires`, …). Put the fact in a field, not in the sentence.
- Only on the arming path: a top-level `confirm: {"id", "summary", "ttl",
  "expires"}` beside `ok:false, error.code == "needs_confirm"` (§3).

### 1.2 Error vocabulary

Closed set (`ERROR_CODES`). Adding a code is a change to this document first.

| Code | Means | Raised by |
| --- | --- | --- |
| `bad_args` | Schema violation (missing/unknown arg, wrong type, outside enum or range), unknown op, or a caller the op does not allow | every op, before its body |
| `no_such_job` | No `job-<id>.json`. **Never** a fallback to a plausible job | every `job.*` |
| `no_such_session` | No registry record for `{kind, id}` | `session.read`, `session.send` |
| `no_such_project` | `project_dir` is not a directory | `job.dispatch` |
| `project_required` | A dispatch named no project | `job.dispatch` |
| `private_session` | Target carries the hands-off mark, or cannot be named (`is_private` fails closed) | `session.read`, `session.send` |
| `needs_confirm` | Gated op, no valid token. Nothing happened; a token is armed (§3) | any gated op |
| `not_running` | No live process to act on | `job.stop` |
| `job_running` | The job is running; the op refuses a moving target | `job.send`, `job.undo` |
| `missing_dir` | The job's directory is gone | `job.diff`, `job.undo` |
| `not_git` | Not a git worktree | `job.diff`, `job.undo` |
| `has_commits` | The job committed; reverting commits needs hands | `job.undo` |
| `too_broad` | More than 50 files would be discarded | `job.undo` |
| `nothing_to_do` | Correct target, no work: nothing to undo, nothing to read, no reminders | several |
| `expired` | Valid token, window closed | redeem |
| `mismatch` | Token does not name this op/args pair. **Refused without consuming** | redeem |
| `nothing_pending` | No armed confirmation under that id | redeem |
| `subprocess_failed` | A helper exited non-zero or produced nothing usable | `session.*`, `voicemode.set`, `reminder.*` |
| `timeout` | A helper exceeded its timeout | as above |
| `io_error` | A state write or signal delivery failed, or the body raised. Carries `detail` | any op |
| `needs_approval` | A brain request beyond Ignis's learned authority. Nothing happened; an approval card is armed (§8.2). Carries `kind`, `label` | any mutating op, caller `brain` |
| `limit_reached` | The brain has given this task its `IGNIS_BRAIN_ROUNDS` follow-ups, or started its per-run quota of tasks | `job.send` (brain), `ignis-mcp.py` |

`bind()`'s refusal codes (`no_job`, `nothing_to_read`, `none_pending`,
`bad_setting`, `unknown_project`) are a separate voice-side vocabulary (§4.4)
and never appear in an envelope.

### 1.3 What an op must not do

1. **No prose** in `data`. `job.dispatch` returns
   `{"job_id":4,"name":"Locke","agent":"claude","project":"tts-amd",…}`; the
   sentence is composed downstream.
2. **No speech** — no `speak()`, `speak_bg()`, `agentspeak`. `job.read` returns
   the message; voice speaks it, the page renders it, the CLI prints it.
3. **No LLM**, no `route`, no `clarify`.
4. **No guessing** (§5.3): an unknown identity is an `Err`, never the nearest
   match.
5. **No exceptions across the boundary**: the dispatcher catches, logs, and
   returns `Err("io_error")`.

### 1.4 Registry declaration

The registry is what makes the router schema, the page's capability list, the
CLI help and §2 *generated* rather than maintained.

```python
@op("job.stop",
    args={"job_id": {"type": "integer", "required": True}},
    mutates=True,
    confirm="none",                 # "none" | "token"
    ttl=None,                       # seconds; required iff confirm == "token"
    confirm_if=None,                # predicate(args) -> bool; see below
    confirm_when=None,              # a label for the catalogue, e.g.
                                    # "when turning privacy off"
    private_guard=False,            # §5.1 — session-touching ops only
    prepare=None,                   # arm-time capture; see §3.2
    speech="Stop a running task.",  # what the router's catalogue tells Ignis
    voice_args={"target": "job_id"},  # spoken slot -> the arg bind() resolves
                                      # it into; §4.4
    cli=True, ui=True, voice=True)  # who may invoke it
def job_stop(ctx, job_id):
    ...
```

- **`confirm` is a class, `confirm_if` is when it applies.** `session.private`
  is gated only when turning privacy off; `job.dispatch`/`job.send` only when
  `elevated`. `confirm_if(args)` runs **after** validation. Absent, a
  `confirm="token"` op is always gated.
- `args` is JSON Schema restricted to the types in §5.3, validated **before**
  the body runs; no body checks its own types.
- `ctx` carries the caller (`"cli"|"ui"|"voice"`), the invocation id, the
  logger.
- `ignis_ops.execute(op, args, ctx, confirm=None)` is the only entry point, in
  fixed order: validate → check `ctx.caller` against the flags
  (`Err("bad_args")`) → **log** → privacy guard (§5.1) → confirm rule (§3) →
  body → envelope.
- `ignis_ops.catalog(for_caller)` renders the registry. For `"voice"` it
  **omits every `voice=False` op** — §3.4's guarantee, as one filter.
- **`voice_args` generates the router schema.** Slot names come from
  `SPOKEN_SLOTS`, a closed vocabulary of *descriptions*; `op()` raises at import
  if a slot shares a name with an `EXACT_TYPES` argument, or if a speakable op
  has a required argument nothing binds (§4.4).

---

## 2. The op catalogue

| Op | confirm (ttl) | cli | ui | voice | brain | mutates |
| --- | --- | --- | --- | --- | --- | --- |
| `status.facts` | none | ✓ | ✓ | ✓ | ✓ | no |
| `agents.snapshot` | none | ✓ | ✓ | ✗ | ✓ | no |
| `projects.list` | none | ✓ | ✓ | ✓ | ✓ | no |
| `job.diff` | none | ✓ | ✓ | ✓ | ✓ | no¹ |
| `job.read` | none | ✓ | ✓ | ✓ | ✓ | no¹ |
| `session.read` | none | ✓ | ✓ | ✓ | ✓ | no |
| `job.dispatch` | none / **token** (120 s) if `elevated` | ✓ | ✓ | ✓ | ✓ (gated, §8) | yes |
| `job.send` | none / **token** (120 s) if `elevated` | ✓ | ✓ | ✓ | ✓ (gated, §8) | yes |
| `job.stop` | none (UI arms its own, §2.9) | ✓ | ✓ | ✓ | ✓ (gated, §8) | yes |
| `job.focus` | none | ✓ | ✓ | ✗ | ✗ | yes |
| `job.undo` | **token** (120 s) | ✓ | ✓ | ✓ (arm only) | ✓ (arm only) | yes |
| `session.send` | none | ✓ | ✓ | ✓ | ✓ (gated, §8) | yes |
| `session.private` | none if `on`, **token** (20 s) if `off` | ✓ | ✓ | ✗ | ✗ | yes |
| `session.dismiss` | **token** (20 s) | ✓ | ✓ | ✗ | ✗ | yes |
| `voicemode.set` | none | ✓ | ✓ | ✓ | ✗ | yes |
| `speech.cancel` | none | ✓ | ✓ | ✓ | ✗ | yes |
| `reminder.create` | none | ✓ | ✓ | ✓ | ✓ (gated, §8) | yes |
| `reminder.list` | none | ✓ | ✓ | ✓ | ✓ | no |
| `reminder.cancel` | none | ✓ | ✓ | ✓ | ✓ (gated, §8) | yes |
| `confirm.redeem` | none | ✓ | ✓ | **✗** | **✗** | yes |
| `brain.ask` | none | ✓ | ✓ | ✓ | ✗ | yes |
| `authority.list` | none | ✓ | ✓ | ✓ | ✓ | no |
| `authority.revoke` | none | ✓ | ✓ | ✗ | **✗** | yes |
| `confirm.decline` | none | ✓ | ✓ | ✗ | **✗** | yes |

¹ Read-only on the project, but they move the conversation focus (§2.4).

### 2.1 `status.facts`

- **args**: `project_dir` (path, optional) — narrow to one project; absent = whole board
- **data**: `{"facts": [str], "count": int}` — one plain sentence per fact, exactly what the report prompt is fed
- **guards**: Private sessions are **omitted silently** — the one place `private_session` is not an error

`project_dir` is a **directory**, never a name (that is `bind()`'s), matched
on `realpath` (`/home/akhil` → `/var/home/akhil`). A scoped report says *which*
board is quiet and neither reads nor writes `last_status`; an unknown project
is refused by `bind()` (`unknown_project`), never widened to the whole board.

### 2.2 `agents.snapshot`

- **args**: none
- **data**: the payload of `docs/web-protocol.md` §3.1, unchanged: `{ts, jobs[], sessions[], counts{}, hidden{}, invalid}`
- **guards**: whatever `ignis_agents.snapshot()` enforces (privacy tagging, folding, windows, caps)

A thin wrapper — no re-filtering or re-sorting. `ignis-web.py` calls
`ignis_agents.snapshot()` in-process on its 4 s poll, bypassing the op; safe
because the op has no guards of its own.

### 2.3 `projects.list`

- **args**: none
- **data**: `{"projects": [{"name": str, "dir": str}], "count": int}`
- **guards**: `skip_private` is **false**, deliberately: filtering would make marking a session private silently break dispatching to its project. `skip_private=True` belongs to `clarify_parts()` only

### 2.4 `job.diff`

- **args**: `job_id: integer` (required)
- **data**: `{"job_id", "name", "dir", "files": [str], "new": [str], "added": int, "removed": int, "commits": [str], "since": int}`
- **guards**: `no_such_job` · `missing_dir` · `not_git`. Every number comes from `git`; the phrase is a template, no LLM

**Focus is "the task the user last acted on", not a property of the
transport.** `job.diff`, `job.read`, `job.stop`, `job.send`, `job.undo`,
`job.dispatch` and `job.focus` all call `set_focus`, from every caller: a click
on a named row is the user acting on a task exactly as an utterance is. The
passive board render is not an op and moves nothing. `ctx.caller` gates who may
*invoke* an op, never what it does.

### 2.5 `job.read`

- **args**: `job_id: integer` (required)
- **data**: `{"job_id", "name", "message": str, "updated": int}`
- **guards**: `no_such_job` · `nothing_to_do` when the job has no `last_message`

The speech decision is a column in the phrase table: `job.read`/`session.read`
are `spoken` (the phraser already said it via the `agentspeak` condenser),
`speech.cancel` is `silent`, everything else is `speak`. A read that finds
nothing inherits `spoken`, so its refusal is printed, not spoken.

### 2.6 `session.read`

- **args**: `session: {"kind": str, "id": str}` (required, exact)
- **data**: `{"session": {...}, "project", "dir", "status", "message", "updated"}`
- **guards**: `no_such_session` · **`private_session`**. Message is `last_reply` first (full Stop-hook reply), `last_message` second (notifications clobber it)

"No target → newest session that said anything" is `bind()`; the op with no
session is `bad_args`.

### 2.7 `job.dispatch`

- **args**: `agent: "claude"|"opencode"` (default `"claude"`) · `project_dir: path` (optional on the schema, **required in effect**) · `instruction: string` (required, non-empty) · `elevated: boolean` (default `false`)
- **data**: `{"job_id", "name", "agent", "project", "dir", "perm": "edits"|"full", "status"}`
- **guards**: `bad_args` on empty instruction · **`project_required`** (§5.2) · `no_such_project` · `perm` is `"edits"` unless the elevation was redeemed (§5.4)

Takes a path, not a project *name*; `data["project"]` is derived for display.
`project_dir` is schema-optional on purpose: a missing project must answer
`project_required` — distinct and recoverable, the thing `bind()` turns into a
question — not `bad_args`.

- **Arming writes the job record.** An elevated dispatch saves `job-N.json`
  with `status:"pending"` *before* confirmation, so the board shows what is
  waiting on you. The one documented side effect of arming.
- The elevated path never grants `bypassPermissions` from one routed utterance,
  nor two. Only §3's redeem can.

### 2.8 `job.send`

- **args**: `job_id: integer` (required) · `instruction: string` (required, non-empty) · `elevated: boolean` (default `false`)
- **data**: `{"job_id", "name", "status": "starting", "continued": true, "perm": "edits"|"full"}`
- **guards**: `bad_args` on empty instruction · `no_such_job` · **`job_running`** — stop it first

Job-or-session is decided in `bind()` (§4.4); the caller picks `job.send` or
`session.send`.

### 2.9 `job.stop`

- **args**: `job_id: integer` (required)
- **data**: `{"job_id", "name", "was": str, "now": "stopped"}`
- **guards**: `no_such_job` (exact) · `not_running` when not `running` or no pid. Signals the **process group**: SIGTERM → 1 s → SIGKILL

The board's stop button is gated as a **UI** property: `ignis-web.py` arms the
token itself (`UI_CONFIRM_OPS`) in the same store, 20 s TTL. An op-level token
would make a spoken "stop task three" need a click. **Where a confirm class
differs between callers, the op holds the weaker one and the UI arms
explicitly.** `session.dismiss`/`session.private off` have no voice caller, so
their gate lives on the op.

### 2.10 `job.focus`

- **args**: `job_id: integer` (required)
- **data**: `{"job_id", "name"}`
- **guards**: `no_such_job`

Writes `focus.json` via `atomic_write_json` (§5.5).

### 2.11 `job.undo`

- **args**: `job_id: integer` (required)
- **arming summary**: `{"job_id", "name", "modified": [str], "untracked": [str], "total": int}`
- **redeem data**: `{"job_id", "name", "restored": int, "removed": int, "now": "undone"}`
- **guards**: `no_such_job` · `missing_dir` · **`job_running`** · `not_git` · **`has_commits`** · **`too_broad`** (>50 files) · `nothing_to_do` (0 files)

The redeem deletes exactly the untracked paths **recorded at arm time**, never
a blind `git clean` — a file created during the two-minute window survives. So
the record carries `captured` (§3.2), and each path must `realpath`-resolve
inside the job's directory. All guards run in `prepare()`, **before a token is
armed**, so no button is ever offered for something that cannot happen. Only
the redeem branch hands the body `captured`; without it the untracked half is a
no-op.

### 2.12 `session.send`

- **args**: `session: {"kind", "id"}` (required, exact) · `instruction: string` (required)
- **data**: `{"session", "queued": true, "status": str, "coalesced": bool}`
- **guards**: `no_such_session` · **`private_session`**, refused *before* writing anything. One of three locks on that door (caller filters, Stop hook drops, this refuses); all stay

Writes `.voice/agents/inbox/claude-<id>.json` (that name regardless of `kind`:
the Claude Stop hook consumes it) tmp + rename. A second message before
delivery coalesces as `"<prev>; also: <new>"`. `phrase()` turns `status` into
"now" vs "when it next runs".

### 2.13 `session.private`

- **args**: `session: {"kind", "id"}` (required) · `on: boolean` (required)
- **data**: `{"session", "private": bool}`
- **guards**: `kind` and `id` must match `^[A-Za-z0-9._:-]{1,128}$`. **No** privacy guard — it must work *on* a marked session

Runs `agent-registry.sh private <kind> <id> on|off`. **On** only removes
Ignis's reach, so it happens on the first click; **off** removes a protection
the user placed, so it asks. Idempotent both ways.

### 2.14 `session.dismiss`

- **args**: `session: {"kind", "id"}` (required)
- **data**: `{"session", "retired": true}`
- **guards**: id validation as §2.13. A missing record is **not** an error — `agent-registry.sh retire` exits 0 and the postcondition holds

Gated though reversible (the record moves to `.voice/agents/retired/`), because
the row leaves the board. The session's next hook writes it back.

### 2.15 `voicemode.set`

- **args**: `on: boolean` (required)
- **data**: `{"on": bool}`
- **guards**: `bad_args` on a non-boolean · `subprocess_failed` on a non-zero exit of `<repo>/voicemode on|off`. The router's `setting` slot is the enum `on`/`off`; `_bind_voicemode` refuses (`bad_setting`) rather than folding an unknown value into `off`

**Known collision:** `voicemode` toggles `~/.config/voicemode/enabled`, which
is also the web server's presence flag (`docs/web-protocol.md` §6). Turning it
off with a tab open silences every producer until the next connect re-creates
it.

### 2.16 `speech.cancel`

- **args**: none
- **data**: `{"epoch": str}` — the new barge-in epoch
- **guards**: none

Runs `hush.sh`: bumps `.voice/speak-epoch`, kills `speak.py --text` and
`paplay`, never the SNAC daemon. **Local path only.** The web server's speech
queue is cancelled in-process by `{"t":"cancel"}` → `cancel_speech()`, which
bumps the epoch itself. The page uses `{"t":"cancel"}`; this op is for the CLI
and voice. Do not "unify" them without re-reading `docs/web-protocol.md` §7.

### 2.17 `reminder.create`

- **args**: `seconds: integer` (required; **clamped** to 10–86400) · `text: string|null` (null = bare timer)
- **data**: `{"unit": str, "due": int, "seconds": int, "text": str}`
- **guards**: `bad_args` when `seconds` is not an integer · `subprocess_failed` when `systemd-run` declines

A transient `systemd-run --user --collect --unit … --on-active=…` timer (argv
direct, no shell) plus an append to `.voice/agents/reminders.jsonl`, which is
**append-only**. `parse_when()` is `bind()`'s: it returns `None` — a question,
not a guess — when it cannot parse; `ignis-ctl.py parse-when` tests it.

### 2.18 `reminder.list`

- **args**: none
- **data**: `{"reminders": [{"unit", "text", "due"}], "count": int}`, soonest first
- **guards**: none; records whose timer is no longer `active`/`activating` are skipped

### 2.19 `reminder.cancel`

- **args**: `units: [string]` (required, exact unit names; `[]` is `bad_args`)
- **data**: `{"cancelled": [{"unit", "text"}], "count": int}`
- **guards**: `nothing_to_do` when nothing is pending; a non-pending unit is silently absent from `cancelled`. Stops both `.timer` and `.service`

Word matching ("cancel the stretch reminder", "cancel all") is `bind()`'s.
List and cancel stay separate ops: a `setting: "cancel"|null` argument is the
string-typed shape this layer exists to avoid.

### 2.20 `confirm.redeem`

- **args**: `id: string` (required) · `op: string` (optional) · `args: object` (optional)
- **data**: the inner op's `data`, plus `{"op": "<the op that ran>"}`
- **guards**: `nothing_pending` · `expired` · **`mismatch`, refused without consuming**. **`voice=False` is load-bearing** (§3.4)

Supplied `op`/`args` must match the armed record exactly. It **delegates**:
reads the record, checks the match, then calls `execute(rec.op, rec.args, ctx,
confirm=id)` — the same route as `{"t":"op", …, "confirm": …}` and
`op … --confirm`, so there is one consume, one expiry check, one place
`captured` reaches a body. The page and CLI redeem by re-sending the op; this
op is for a caller holding only an id. A redeem that skipped `execute()` would
run every confirmed elevation with `edits` (§5.4).

### 2.21 `brain.ask`

- **args**: `request: string` (required) — the user's whole utterance; route()
  overwrites the router's copy with the words themselves
- **data**: `{queued: true, busy: bool}` (`busy`: the brain is mid-request; this
  one is next)
- **guards**: `subprocess_failed` when `IGNIS_BRAIN=0`

Queues the request for `scripts/ignis-brain.py` and returns at once; the reply
is only the acknowledgement. The brain speaks its own answer when done (§8).
Never `brain=True`: the brain does not consult itself.

### 2.22 `authority.list`

- **data**: `{kinds: [{kind, label, granted, streak, needed, approved,
  rejected, granted_at, updated}], grant_after}`

What Ignis may do without asking, and how close he is to the rest (§8.3).

### 2.23 `authority.revoke`

- **args**: `kind: string` (required), e.g. `"job.dispatch@tts-amd"`
- **guards**: `nothing_to_do` when the kind has no grant and no streak

Page and CLI only. Resets the streak too, so the grant must be re-earned.

### 2.24 `confirm.decline`

- **args**: `id: string` (required)
- **data**: `{id, op, approval: bool, authority?}`
- **guards**: `nothing_pending`

The page's **Decline**: removes the record now instead of letting it lapse. On
an approval card it is a rejection of that kind (§8.3); on an elevated
dispatch the reserved task becomes `declined`. Never redeems anything, so it
is safe from any transport, but it is `voice=False` like the other card
controls.

---

## 3. Confirmation, unified

One store (`<agents-dir>/confirm/`, §3.2), one derivation (§3.3), one redeem
route (`execute(…, confirm=<id>)`, reached by `{"t":"op", …, "confirm": …}`
or `op … --confirm <id>`). Elevation/undo tokens live 120 s, UI-armed row
confirmations 20 s; both survive a server restart.

### 3.1 Arming

A gated op with no valid token **does not run the body**. `execute()` writes a
record and returns:

```jsonc
{"ok": false, "op": "job.undo",
 "error": {"code": "needs_confirm", "message": "job.undo needs a click"},
 "confirm": {"id": "…", "summary": {…}, "ttl": 120, "expires": 1786106429}}
```

`summary` is **structured** (`{"job_id":3,"name":"Rydia","total":7,
"modified":[…],"untracked":[…]}`), never a sentence, so the page phrases it in
English and the voice path in Ignis's voice. Arming is side-effect free except
§2.7's reserved job record.

### 3.2 The record

`<agents-dir>/confirm/<id>.json`, tmp + `os.replace` (§5.5), expired records
swept opportunistically. The **filename** replaces the id's `:` (the ntfs3
alternate-data-stream separator); the token itself stays exactly as derived.

```jsonc
{"id": "job.undo:9f2c1a04d3b7e6f1",
 "op": "job.undo",
 "args": {"job_id": 3},
 "captured": {"untracked": ["notes.md", "tmp/x.py"], "modified": 5},
 "summary": {"job_id": 3, "name": "Rydia", "total": 7,
             "modified": [...], "untracked": [...]},
 "ttl": 120,
 "expires": 1786106429,
 "armed_by": "voice",
 "ts": 1786106309}
```

- **`summary` and `armed_by` are load-bearing.** A spoken "undo task three"
  arms in the controller subprocess; the button is in a browser talking to
  `ignis-web.py`, which renders the question from the record alone
  (`ignis_ops.pending_records()`). `armed_by` tells a confirmation a page
  control already asked about from one only a card can answer
  (`docs/web-protocol.md` §3.5). `summary` is outside the derivation: it is what
  the record *says*, not what it *does*.
- **`captured` is why this is a record, not just a token.** The derivation
  covers it, so a stale or substituted token cannot redeem changed state.
  `read_confirm()` compares the stored `id` field and does not re-derive; the
  derivation uses no secret, since anything that can write the directory can
  arm its own record anyway.
- **On disk** and **many** (keyed by id), so CLI and server agree and a
  restart disarms nothing. `ignis_ops.pending_any()` feeds `do_confirm`.

### 3.3 The token

```
id = "<op>:" + sha256(canonical_json([op, args, captured, expires]))[:16]
```

`canonical_json` = `json.dumps(…, sort_keys=True, separators=(",",":"))`.
`ignis_ops.confirm_id` is the only derivation.

1. **It is not a phrase.** STT cannot produce `job.undo:9f2c1a04d3b7e6f1`.
2. **It changes whenever the request does.** A stale button — expired, or
   superseded — cannot confirm the replacement.
3. **It binds op to target.** A token for `job.stop`/task 7 cannot run
   `session.dismiss` or `job.stop`/task 8.

### 3.4 Redeeming, and why voice may arm but never redeem

`confirm.redeem` is `voice=False`, and the router schema is generated with
`voice=False` ops filtered out (§1.4), so the model cannot name it. Read the
"deliberately NO confidence gate" note under `FAST_PATH` in `ignis-ctl.py`
before touching this: a confidence floor narrows the window in which an
overheard TV "go ahead" starts a `bypassPermissions` job but cannot close it —
the attack surface is *confirming by voice at all*. Never reintroduce:

- a confidence gate on confirm-shaped utterances (e.g. `IGNIS_CONFIRM_CONF`,
  deleted on purpose),
- an intent, alias or fallback that reaches `confirm.redeem`,
- an op that confirms inline instead of arming.

`do_confirm()` says so out loud and leaves the record untouched, so the
utterance cannot consume the window the button needs. `validate-ignis.sh`
asserts the refusal at high and low confidence, and that `ops --for=voice`
lacks `confirm.redeem`.

### 3.5 Mismatch refuses without consuming

| Outcome | Record |
| --- | --- |
| Redeemed | consumed |
| Expired | consumed (expiry checked *after* removal) |
| Mismatch / unknown id | **left armed** |

Popping first would let one malformed message disarm a held confirmation; the
TTL bounds the mismatch case. `take()` reads the record **before** sweeping
expired ones, or `expired` would be unreachable (`confirm-lapse`).

---

## 4. Transports

### 4.1 CLI — `ignis-ctl.py`

| Verb | Behaviour |
| --- | --- |
| `op <name> --json '{…}'` | Execute; print the §1.1 envelope as one JSON line on stdout. Exit **0** `ok`, **2** `!ok`, **1** usage/parse error. `--json -` reads stdin |
| `op <name> --arg k=v …` | Values coerced by the schema, never guessed. `--arg session.kind=claude --arg session.id=…` builds the nested shape; an `array` key collects repetitions |
| `op … --confirm <id>` | Redeem by **re-executing the op with the token** (the route §5.4 requires) |
| `op … --caller cli\|ui\|voice` | Caller flag to check; default `cli`, validated against `CALLERS`. Cannot widen anything; makes the voice refusal of `confirm.redeem` assertable |
| `op … --speak` | Opt-in; speaks the least that is true, from `error.code`, never `error.message` |
| `ops [--for=cli\|ui\|voice]` | Catalogue JSON: name, args schema, confirm class, `ttl`, `confirm_when`, caller flags, `speech`. `--for=voice` omits `confirm.redeem`. Unknown `--for` → exit 1 |
| `plan "<utterance>"` | Route **and bind**, without executing |

`op` prints the envelope even on failure. An arming call is `ok:false` and
exits **2** while having armed a token — read `error.code`.

```jsonc
{"utterance": "stop task 9993", "stage": "op",
 "intent": {"op": "job.stop", "target": "task 9993", "intent": "stop"},
 "op": "job.stop", "args": {"job_id": 9993},
 "candidate_ops": ["job.stop"], "speaks": "speak"}
```

`stage` is `op`, `ask` (with `question` + `remember`), `refuse` (with
`refusal`), `chat` or `confirm`. `speaks` is the phrase mode (§2.5).
`candidate_ops` is what the `INTENT_OPS` intent could reach; `send`/`read` list
two because the sibling choice is bind's. **`plan` is pure**: no focus moves,
nothing armed, nothing spawned (`plan-binds-no-side-effects`).

**The help is generated** from `VERBS`, `ignis_ops.catalog()` and `INTENTS`.
Other verbs: `handle`, `route`, `dispatch`, `stop-job` (a **fuzzy** target — it
guesses; `op job.stop` does not), `diff`, `undo`, `parse-when`, `send`, `read`,
`status-facts`, `jobs`, `status`, and debug `clarify`, `clarify-prompt`,
`resolve`, `ack`. `stop-job-id`, `focus-job`, `reminders`, `confirm-id` and
`pending-id` are asserted **gone** (`cli-verbs-and-help`).

### 4.2 WebSocket — `ignis-web.py`

Wire contract: `docs/web-protocol.md` §3.3 (changes go there first).

```jsonc
// client → server
{"t": "op", "rid": "c17", "op": "job.stop", "args": {"job_id": 42},
 "confirm": "job.stop:1f0c…"}          // omitted on the first click

// server → client
{"t": "op-result", "rid": "c17", "ok": true, "op": "job.stop",
 "data": {"job_id": 42, "name": "Locke", "was": "running", "now": "stopped"}}

{"t": "op-result", "rid": "c17", "ok": false, "op": "session.dismiss",
 "error": {"code": "needs_confirm"},
 "confirm": {"id": "session.dismiss:8ab3…", "ttl": 20,
             "summary": {"kind": "claude", "id": "…", "project": "tts-amd"}}}
```

- **`rid` is required**, echoed verbatim. A message without a string `rid` is
  answered with `rid: null` and `bad_args`, not dropped.
- The result goes to the requesting session; a `{"t":"log"}` broadcast and
  `wake_agents()` tell other tabs — but not for an op the gate stopped.
- **Ops run in `OPS_POOL`**, never on the event loop, reads included.
- **A mutating op takes `cmd_lock`; a read-only one does not.**
- `ctx.caller` is `"ui"`; ops execute in-process.
- **A `confirm` on an ungated op is a `mismatch`**, not consumed — otherwise
  the op would answer `ok` and leave the named token armed.
- `session` coercion refuses `kind:"job"` for every transport (§5.3).
- `speech.cancel` is reachable but is not barge-in (§2.16).

**`{"t":"ops"}`** → `{"t":"ops","catalog":{…}}`, the `catalog("ui")` view; the
page builds its controls from it. `{"t":"agent-op"}`, `{"t":"agent-confirm"}`
and `{"t":"confirm"}` no longer exist.

### 4.3 `POST /op` — deferred

Not built: nothing needs it, and every authenticated mutation route is surface
area. If it lands it takes `X-Ignis-Token` and the Host/Origin rules of
`docs/web-protocol.md` §2, and is documented **here first**.

### 4.4 Voice — `ignis-ctl.py handle`

```
gates → clarify → route(op, spoken) → bind(args) → execute() → phrase() → speak
```

Upstream: the noise gate (`ignis_noise`), STT confidence floor, `FAST_PATH`
(skips the clarifier), greeting reflex, barge-in epoch checks, and the
clarifier's one-question 3-minute pending state. Every model step runs on the
resident local model (`IGNIS_SMART_MODEL`, Qwen3-30B-A3B) with no other model
fallback: when it is down clarify fails open, `route()` falls back to `chat`
with the user's words, and composed replies use templates.

**The router schema is generated** by `ignis_ops.voice_schema()` from
`catalog("voice")` and each op's `voice_args`; `ROUTER_PROMPT` from `speech=`.
A new `voice=True` op is speakable with no other edit.

**The router never produces an identity, and cannot** — a model asked for a
`job_id` invents one:

| | |
| --- | --- |
| Properties | from `SPOKEN_SLOTS`, a closed vocabulary of **descriptions** (`agent`, `project`, `target`, `instruction`, `elevated`, `when`, `text`, `setting`), never from `args` |
| `EXACT_TYPES` | `integer`, `session`, `path`, `array`, `object`. `op()` raises at import if a slot shares a name with one, so `job_id`, `session`, `project_dir`, `seconds`, `units`, `id` cannot reach the schema |
| Coverage | `op()` raises if a speakable op has a required argument nothing binds |
| The enum | `catalog("voice")` + `NON_OPS` (`chat`, `confirm`); `confirm.redeem` absent by construction |
| Assertion | `router-schema-generated` |

`route()` adds an `intent` label (from `INTENT_OPS`) for logs; **nothing
dispatches on it.**

**`bind()`** is pure (reads jobs, registry, projects, focus, reminder ledger,
environment; writes nothing) and returns exactly one of:

```jsonc
{"kind": "op",      "op": "job.stop", "args": {"job_id": 42}}
{"kind": "ask",     "question": "Which project is that for — …",
                    "remember": "have claude …"}
{"kind": "refuse",  "op": "job.undo", "code": "no_job"}
{"kind": "chat"}   |   {"kind": "confirm"}
```

A refusal carries a **code**, never a sentence. `ask` carries what to
*remember*; the caller writes the clarify-pending record.

**A missing slot is a question, and every question remembers**, so the answer
completes the command:

| Miss | Question | Remembers |
| --- | --- | --- |
| `job.dispatch`, no instruction | "What should the task do in *X*? Say the instruction." | `have <agent> start a task in <project>[ with full permissions]` |
| `job.dispatch`, no project | "Which project is that for — tts-amd, or another?" | `have <agent> <instruction>[ with full permissions]` |
| `job.send`, no instruction | "What shall I tell it? Do repeat the instruction." | `tell <target>` |
| `reminder.create`, no time | "When shall I remind you? …" | `remind me to <text>` |

`unknown_project` is checked **before** either dispatch question. A **vacuous
instruction** is a missing one: the router prompt says `instruction` is the
*work*, never the request for a task, and `bind()` treats an instruction whose
*every* word is task-creation filler (`spin`, `up`, `new`, `task`, `one`,
`please`, …) as absent — *all* words, never *any*, so "add a new task runner"
binds untouched.

What still guesses in `bind()`, deliberately: `resolve_job_target` (most
plausible task), `_match_session`, `resolve_project`, `parse_when` (returns
`None` rather than guess), the focus, the reminder word-match, and
`IGNIS_DISPATCH_DEFAULT` (a policy).

**Sibling override.** `job.send`/`session.send` and `job.read`/`session.read`
differ by identity *kind*, which the model cannot know: `"session"` in the
target prefers a live session; otherwise Ignis's own tasks, sessions as
fallback. A trusted mis-pick would relay into whichever session is newest.

**`phrase()`**: one table, op → (phraser, mode). Truthful templates stay
templates (`job.diff`'s numbers come from `git`). Composed prose (status,
chat) uses the local model with the digit guard and delta-awareness, degrading
to templates. `mode` is `speak` | `spoken` | `silent` (§2.5). Confirmation stays
click-only (§3.4).

`ignis-web.py` has no phrase layer (the page phrases from the envelope;
`_op_log_line` logs `error.code` for other tabs). If it ever needs one, share a
stdlib-only module; never import `ignis-ctl.py` across the python boundary.

---

## 5. Guards, stated once

### 5.1 Privacy fails closed — and applies to sessions only

`ignis_agents.is_private(kind, session_id)` returns **True** for a record it
cannot name: everything gated on it is an act *on* that session (quote it, read
it aloud, put its project in a model prompt, relay into it). The guard is
opt-in per op (`private_guard=True`) and applied by `execute()` after
validation and **before the confirm rule**, so a refused session never arms a
token. `private_guard=True` on an op with no `session` argument raises at
import.

| Op | Guard | Why |
| --- | --- | --- |
| `session.read`, `session.send` | **yes** — `Err("private_session")` | the acts the mark exists to prevent |
| `session.private` | no | must work *on* a marked session |
| `session.dismiss` | no | still the user's own row to clear |

`status.facts` filters silently. Outside the op layer: `clarify_parts` and
`load_projects(skip_private=True)` guard what enters a model prompt, and the
registry writer's allowlist and the Stop hook guard other processes.

**A job is not a session.** Job records have no `kind`, so `is_private` says
"yes" for every job. No `job.*` op calls it; never add a blanket privacy check
to `execute()`.

### 5.2 Never silently default the dispatch project

`job.dispatch` without `project_dir` is `Err("project_required")`. Defaulting
once sent other-repo work into the main repo, where an agent invented a feature
rather than admit the mismatch. `bind()` turns the error into a question
(§4.4). `IGNIS_DISPATCH_DEFAULT` restores a default, resolved in `bind()`, not
the op.

### 5.3 Exact identities, no guessing

| Identity | Type at the boundary |
| --- | --- |
| a job | `job_id: integer` |
| a session | `session: {"kind": str, "id": str}`, both `^[A-Za-z0-9._:-]{1,128}$`; `kind:"job"` is `bad_args` |
| a project | `project_dir: path` (an existing directory) |
| a reminder | `unit: string` (transient systemd unit name) |
| an armed confirmation | `id: string` (§3.3) |

No free-text target crosses the boundary. `resolve_job_target("99")` with no
task 99 returns the best-scoring job — right for voice, catastrophic for a
button labelled "stop task 99". `kind` is a regex, not an enum, deliberately;
narrowing it would newly refuse things the board can send.

### 5.4 Permission policy

- A dispatched job runs `--permission-mode acceptEdits` (edits autonomous,
  commands denied) — the only thing an unconfirmed path can produce.
- `perm: "full"` needs **both** `elevated: true` **and** a redeemed token.
  Never one utterance; never two. Window 120 s; it lapses.
- `perm: "full"` is written by `job.dispatch`/`job.send` **only on the branch
  `execute()` reaches by redeeming a token**, where the body receives
  `captured`.

The grant lives in the op body, not `confirm.redeem`, because the page and CLI
redeem by re-sending the op and never pass through `confirm.redeem`, and a
generic route should not know about jobs. `captured` is populated only from a
record `take()` just redeemed, so an elevated call by any other route spawns
with `edits` — it fails safe. **Invariant: no `perm: "full"` without a
redeemed record.**

### 5.5 ntfs3 write discipline

The repo is on ext4 (`/home/akhil/tts-amd`), but `/var/mnt/hdd` is still
ntfs3, where concurrent `O_TRUNC` wedges an inode in D-state. The rules stay
for all shared state:

- State writes are tmp + `os.replace` with a **per-process** tmp name
  (`"%s.%d.tmp" % (path, os.getpid())`); unlink the tmp on failure.
- Ledgers (`reminders.jsonl`, `context.jsonl`, `ignis.log`) are appended and
  rotated **by rename**, never truncated.
- Lock files open in append mode; the lock is a sidecar in `locks/`, never the
  record (flock binds to the inode, and every write replaces it).

### 5.6 Logging

`execute()` logs before the body: caller, op, args (`instruction`/`text`
clipped), confirm id. The op name and argument dict are a model's entire
output — the audit trail — and must exist even if the op crashes.

---

## 6. Drift ledger

Closed: all 24 drifts between the old hand-written docstring, CLI verbs,
`INTENTS`, row-action table and docs are fixed, most **by construction**
(generated catalogue, generated router schema, single token derivation).
`docs-name-every-verb-and-op` in `validate-ignis.sh` guards the documentation
half. Keep: `IGNIS_CONFIRM_CONF` was removed on purpose (§3.4).

---

## 7. Where this contract disagrees with the strategy

Settled, each in its own section: no blanket privacy guard (§5.1); a confirm
record carries `captured` (§3.2); arming an elevated dispatch writes the job
record (§2.7); `speech.cancel` is not the browser's barge-in (§2.16);
`agents.snapshot` stays in-process for the page (§2.2); `reminder.list` and
`reminder.cancel` stay separate (§2.19).

---

## 8. The brain: a caller with learned authority

Qwen is the interface; **the brain** (`scripts/ignis-brain.py`) is a headless
Claude that the router hands anything needing thought (`brain.ask`), and that
a finished task it is following wakes. It acts on the machine **only through
ops**: `claude -p --tools "" --strict-mcp-config --mcp-config <ignis only>
--allowedTools mcp__ignis`, hooks disabled, run from a directory outside the
repo. `scripts/ignis-mcp.py` serves `catalog("brain")` as MCP tools and runs
each with `Ctx(caller="brain", reason=…)`.

### 8.1 What the brain may call

The `brain` column of §2. Reads are free. Mutations are gated (§8.2). Never
callable: `confirm.redeem`, `confirm.decline`, `authority.revoke`,
`session.private`, `session.dismiss`, `voicemode.set`, `speech.cancel`,
`job.focus`, `brain.ask`. The MCP server also caps new tasks per brain run
(`IGNIS_BRAIN_DISPATCH_MAX`, 3) and strips tokens from what it returns.

### 8.2 The gate, in `execute()`

For `caller == "brain"` and a mutating op whose confirm class is `none`:

1. `authority_kind(op, args)` names the kind (`job.dispatch@<project>`,
   `job.send@<project>`, `job.stop@<project>`, `session.send@<project>`,
   `reminder.create`, `reminder.cancel`), a spoken label and a card question.
   A request that cannot run anyway (no such task/session/project) is refused
   with its own code and arms nothing.
2. A granted kind runs at once.
3. Otherwise an **approval record** is armed in the ordinary store (§3.2) with
   `captured: {"approval": {kind, label}}`, summary `{question, reason, kind,
   label, needed}`, TTL `IGNIS_APPROVAL_TTL` (1800 s), and the op returns
   `needs_approval`.

Token-gated invocations (elevated dispatch/send, undo) skip the gate and arm
their usual token: **elevation and undo are never learnable**. A brain caller
passing `confirm` is refused (`bad_args`): the brain arms, it never redeems.

**Redeeming an approval** is the ordinary route — `{"t":"op"}` / `op …
--confirm` with the card's op, args and id. `execute()` takes the record,
counts the approval, sets `ctx.origin = "brain"` (so the task is stamped `by:
"brain"`, `brain_watch: true`) and runs the body **without** `captured`:
approval can never grant `perm:"full"` or an undo's deletions. ignis-web
checks for an approval record before the board's own `job.stop` gate, which
would redeem without counting.

### 8.3 Learning

`scripts/ignis_authority.py`, store `<agents-dir>/authority.json` (tmp +
replace under `locks/authority.lock`). Per kind: `IGNIS_AUTHORITY_AFTER` (3)
approvals in a row grant it, and Ignis says so; one `confirm.decline` resets
the streak and revokes a grant; `authority.revoke` does the same by hand.
Decisions are also noted for the brain's next run (`brain/notes.jsonl`) and in
working memory. The user's own commands never consult the store.

### 8.4 Follow-through

A task with `brain_watch` (started or followed up by the brain) runs with
`IGNIS_QUIET=1`/`OPENCODE_TTS_DISABLE=1`, so its own narration is silent, and
`ignis-job.sh` runs `ignis-brain.py wake --job N` when it ends. The brain
reviews (`job_diff`, `job_read`) and either follows up (`job.send`, at most
`IGNIS_BRAIN_ROUNDS` per task, then `limit_reached`) or reports. A follow-up
from the user clears `brain_watch`: the task is theirs again.

