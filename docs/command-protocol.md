# The command layer — interface contract

Single source of truth for `scripts/ignis_ops.py`: every op, its arguments, its
result shape, its confirm class, who may call it, and the guards it enforces.
Sibling of `docs/web-protocol.md`, and it inherits that document's house rule
(`docs/web-protocol.md:5`) verbatim: **change it here first, never in one
component only.** Rationale and the five-phase plan are in
`docs/command-layer.md`; this is the thing Phase 1 implements and Phases 2–4
consume.

Status: **Phases 1–5 complete, 2026-08-08.** All twenty ops in §2 are
implemented in `scripts/ignis_ops.py` and the `do_*` functions are wrappers
over them; the `file:line` references describe the code each op was extracted
from, at the commit this was written against (`eab5b3d`), and are history
rather than navigation wherever a phase has since moved the body. Phase 2
added the CLI transport — `op`, `ops` and `plan` on `ignis-ctl.py` (§4.1) —
so `confirm.redeem` now has a caller, and `ignis-ctl.py`'s help is generated
from the registry rather than written down (§6). Phase 3a added the
WebSocket transport (§4.2): `{"t":"op"}` / `{"t":"op-result"}` on
`ignis-web.py`, the board's five row actions migrated onto ops behind a
one-release `{"t":"agent-op"}` alias (deleted in Phase 5), and the in-memory
row confirm store deleted in favour of this document's.

**Phase 3b made the page a caller.** Every control in `web/app.js` — the row
actions, a dispatch form, reminders, a voicemode toggle, a project list —
sends `{"t":"op"}` with arguments the click already held, built from the
catalogue rather than from a copy of the schema (`docs/web-protocol.md` §3.4).
The composer prefill that this whole layer exists to delete
(`docs/command-layer.md` §1.1) is gone. And with the page redeeming through
the op transport, **the legacy `pending.json` singleton is gone too**:
`set_pending`, `pending_token`, `do_confirm_id`, `_confirm_undo`,
`read_pending`, the `confirm-id` and `pending-id` verbs and the
`{"t":"confirm"}` message were deleted together, because the store held the
untracked list the undo redeem deletes from and a partial removal would have
left an armed confirmation unredeemable (§2.20, `docs/web-protocol.md` §3.5).
There is one confirm store, one derivation, and one redeem route.

**Phase 4 put the voice path on the same commands.** `route()` now emits an op
and a set of *spoken* descriptions against a schema **generated** from
`catalog("voice")` (§4.4); `bind()` is the one layer left that may guess and
the only home of every fuzzy resolver; `phrase()` composes the reply from the
op's envelope; and `handle()`'s fifteen-way `if/elif` over `INTENTS` is a
table lookup. `plan` is no longer partial (§4.1). The two decisions this
document deferred are taken: the read early-return (§2.5) and `set_focus`
gating (§2.4).

**Phase 5 spent the release the aliases were given.** `{"t":"agent-op"}` and
`{"t":"agent-confirm"}` are gone with the five-nickname table (`AGENT_OPS`),
its translator (`_agent_op_args`) and its phrasers; so are three CLI verbs —
`stop-job-id`, `focus-job` and `reminders` — chosen because they were the only
ones with no caller anywhere on this machine, and asserted **gone** rather
than merely unlisted (`cli-verbs-and-help`), because a verb quietly re-added
is a second route into an op with its own arguments and its own guesses. The
docstring, `docs/scripts-reference.md`'s table and `AGENTS.md`'s voice-command
table are rendered from the registry or pinned against it by
`docs-name-every-verb-and-op`. The prose assertions their op-level successors
superseded are deleted, each naming the assertion that replaced it. The
known duplication in `ignis-web.py` (§4.4) is gone, but not the way this
document predicted — see that section.

---

## 0. Placement & scope

| Thing | Where |
| --- | --- |
| The module | `scripts/ignis_ops.py`, **stdlib only** — it is imported by the controller, which runs on the system python (`docs/web-protocol.md:310`) |
| Registry | one decorated function per op, in that file, no plugin loading, no dynamic import |
| Op state | `IGNIS_AGENTS_DIR` (default `.voice/agents/`), same root `ignis-ctl.py:54` resolves. Confirm records: `<agents-dir>/confirm/<id>.json` |
| Imported by | `scripts/ignis-ctl.py` (voice + CLI), `scripts/ignis-web.py` (WS + row actions), the validation suites |
| Shells out to | `ignis-job.sh`, `agent-registry.sh`, `ignis-remind.sh`, `voicemode`, `hush.sh`, `git`, `systemd-run`/`systemctl` — the same processes the `do_*` bodies already spawn |
| Reads through | `scripts/ignis_agents.py` for every registry/job read. Ops never re-implement a reader; that is the rule that module exists to enforce (`ignis_agents.py:2-8`) |

`ignis_ops.py` is to **mutation** what `ignis_agents.py` is to **reading**: the
single home, imported by everyone, copied by no one. It must stay stdlib-only
for the same reason `ignis-ctl.py` is — `ignis-web.py` runs on the venv python
and the controller does not, so the boundary between them is a subprocess and
will remain one until that is revisited deliberately
(`docs/command-layer.md:349-355`).

### 0.1 In scope

Anything that (a) a click already knows the arguments for, or (b) changes state
on disk, or (c) is asserted on by a test. Twenty ops, §2.

### 0.2 Deliberately NOT ops

| Not an op | Lives at | Why |
| --- | --- | --- |
| `chat` | `do_chat` | It *is* the absence of a verb. It has no arguments to be exact about, no result to render, and its whole value is that it is stochastic and in character. **Phase 4 note:** this row used to say "what happens when the router selects nothing", and a generated schema has no way to express that — `op` is required, so the model must name *something*. `chat` and `confirm` are therefore values in the generated enum (`NON_OPS` in `ignis-ctl.py`) that reach no op, which is the same behaviour and a better prompt: a model with no word for "the user just said hello" reaches for the nearest op instead. §4.4. |
| the status **prose** | `do_status`, `ignis-ctl.py:1946` | `status.facts` is the op; the three-sentence report is `phrase()`. Keeping the LLM composition out of the op is what lets the digit guard (`:1994-2014`) stay where it is — a guard on *composition*, not on facts. |
| `clarify()` | `ignis-ctl.py:813` | Upstream of the boundary by definition: it repairs STT damage and asks questions. It guesses on purpose. |
| the `agentspeak` summarizer | `agentspeak`, reached via `speak(..., summarize=True)` | Speech, not execution. Ops return facts; the caller decides whether any of it is spoken (§1.3). |
| `bind()` — the fuzzy resolvers | `bind()` and the `_bind_*` table in `ignis-ctl.py`, over `resolve_job_target`, `_match_session`, `resolve_project`, `parse_when`, `get_focus` | These turn speech into exact identities and **must** keep guessing. **Phase 4 gave them their home** and it is in front of `execute()`, never inside it. `bind()` is pure and returns a bound `{op, args}`, a question, or a refusal *code* — see §4.4. |
| `do_confirm()` | `ignis-ctl.py:1234` | A refusal, not an action. It stays exactly where it is and keeps returning prose that points at the button (§3.4). |
| the noise gates, the murmur watchdog, barge-in, `--ttl` | `handle()` `:2108-2205`, `hush.sh`, `speak_epoch` `:895` | Speech-path concerns that sit *after* `phrase()`. `speech.cancel` is the one op that touches this and it is a special case — see §2.16 and §4.3. |

---

## 1. The result shape

### 1.1 Envelope

Every op returns exactly this, and nothing else ever crosses the boundary:

```jsonc
{"ok": true,  "op": "job.stop", "data": {"job_id": 42, "name": "Locke",
                                         "was": "running", "now": "stopped"}}

{"ok": false, "op": "job.stop", "error": {"code": "no_such_job",
                                          "job_id": 99,
                                          "message": "no job 99 on record"}}
```

- `op` is always present and always the canonical name, on success and failure
  alike. A result that cannot say which op produced it is unloggable and
  untestable.
- `data` is present iff `ok`; `error` is present iff `!ok`. Never both, never
  neither.
- `error.code` is from the closed vocabulary in §1.2. `error.message` is a
  short English *diagnostic* for the log and the CLI — not for the speakers.
  It is the one place prose is tolerated, and `phrase()` must not read it: a
  spoken reply is composed from `code` and the structured fields, so that
  changing a diagnostic never changes what Ignis says.
- Every other key of `error` is a structured detail (`job_id`, `session`,
  `expires`, …). Put the fact in a field, not in the sentence.
- One extra top-level key exists, only on the arming path:
  `confirm: {"id": …, "summary": …, "ttl": …, "expires": …}` alongside
  `ok:false, error.code == "needs_confirm"` (§3).

### 1.2 Error vocabulary

Closed set. Adding a code is a change to this document first.

| Code | Means | Raised by |
| --- | --- | --- |
| `bad_args` | Schema violation: missing required arg, wrong type, value outside an enum or range | every op, before its body runs |
| `no_such_job` | No `job-<id>.json` on record. **Never** a fallback to a plausible job | every `job.*` |
| `no_such_session` | No registry record for `{kind, id}` | every `session.*` |
| `no_such_project` | `project_dir` is not a directory | `job.dispatch` |
| `project_required` | A dispatch named no project and no `IGNIS_DISPATCH_DEFAULT` is set (`ignis-ctl.py:1420-1440`) | `job.dispatch` |
| `private_session` | The target carries the hands-off mark, or cannot be named (`is_private` fails closed, `ignis_agents.py:153-171`) | every `session.*`, `status.facts` filters silently instead |
| `needs_confirm` | The op is `confirm="token"` and no valid token was supplied. Nothing has happened; a token is armed (§3) | any `confirm="token"` op |
| `not_running` | The job has no live process to act on (`ignis-ctl.py:1805`) | `job.stop` |
| `job_running` | The job *is* running and the op refuses to act on a moving target (`:1353`, `:1499`) | `job.send`, `job.undo` |
| `missing_dir` | The job's project directory is gone (`:1317`, `:1351`, `:1724`) | `job.diff`, `job.undo` |
| `not_git` | The directory is not a git worktree (`:1366`, `:1736`) | `job.diff`, `job.undo` |
| `has_commits` | The job committed; reverting commits needs hands, not a voice (`:1368-1377`) | `job.undo` |
| `too_broad` | More than 50 files would be discarded (`:1386-1388`) | `job.undo` |
| `nothing_to_do` | Well-formed, correct target, no work: nothing to undo (`:1384`), nothing recorded to read (`:1545`), no reminders to cancel (`:1692`) | several |
| `expired` | The confirm token was valid and its window closed (`:1287`) | `confirm.redeem` |
| `mismatch` | The token does not name this op/args pair. **Refused without consuming** (`:1274-1282`, `ignis-web.py:1388-1392`) | `confirm.redeem` |
| `nothing_pending` | No armed confirmation at all (`:1268-1272`) | `confirm.redeem` |
| `subprocess_failed` | A shelled-out helper exited non-zero or produced nothing usable | `session.*`, `voicemode.set`, `reminder.*` |
| `timeout` | A shelled-out helper exceeded its timeout (`ignis-web.py:1332-1334`) | as above |
| `io_error` | A mutation failed at the system boundary with nothing shelled out: a state write (`atomic_write_json` logs and degrades, `ignis-ctl.py:263-286`) **or** a failed signal delivery (`killpg` raising anything but `ProcessLookupError`, `:1816`). Carries a structured `detail`; the phrase layer is what turns it into "I could not stop task 4: …" | any mutating op |

### 1.3 What an op must not do

1. **No prose.** No sentence intended for a human ever appears in `data`.
   `do_dispatch` returns `"Very well. Locke takes it — task 4, claude on
   tts-amd."` today (`ignis-ctl.py:1464`); `job.dispatch` returns
   `{"job_id":4,"name":"Locke","agent":"claude","project":"tts-amd"}` and the
   sentence is composed downstream from those four fields.
2. **No speech.** No `speak()`, no `speak_bg()`, no `agentspeak`. This kills
   the one existing special case: `do_read` speaks from inside itself
   (`ignis-ctl.py:1549`) and `handle()` has a bespoke early-return for it
   (`:2242-2248`). After Phase 1, `job.read`/`session.read` return the message
   and the *caller* decides — voice speaks it summarized, the page renders it,
   the CLI prints it.
3. **No LLM.** No `llm_local`, `llm_smart`, `llm_cloud`, `route`, `clarify`.
   An op that calls a model is a `do_*` that has not finished moving.
4. **No guessing.** See §5.3. Every identity that enters an op is exact; an
   unknown one is an `Err`, never the nearest match.
5. **No exceptions across the boundary.** An op that raises is a bug; the
   dispatcher catches, logs, and returns `Err("io_error")` so a caller never
   has to choose between a crash and a hang.

### 1.4 Registry declaration

The registry is what makes the router catalogue, the page's capability list,
the CLI's `--help` and §2 of this document *generated* rather than maintained —
the drift in §6 is the argument for it.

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

- **`confirm` is a class, `confirm_if` is when it applies.** Three ops in §2 are
  conditionally gated — `session.private` (token only when turning privacy
  *off*), `job.dispatch` and `job.send` (token only when `elevated`) — so the
  class cannot be a static string alone. `confirm_if(args) -> bool` is evaluated
  **after** schema validation, so the predicate can trust its argument types.
  Absent, a `confirm="token"` op is gated unconditionally.

- `args` is JSON Schema, restricted to the types in §5.3. It is validated by
  the dispatcher **before** the body runs, so no op body checks its own types.
- `ctx` carries the caller (`"cli"|"ui"|"voice"`), the invocation id, and the
  logger. It is how an op knows who is asking without taking it as an argument.
- `ignis_ops.execute(op, args, ctx)` is the only entry point. It: validates
  against the schema → checks `ctx.caller` against the `cli`/`ui`/`voice`
  flags (`Err("bad_args")` if the caller may not invoke it) → **logs the
  invocation before running it** → applies the confirm rule (§3) → runs the
  body → returns the envelope.
- `ignis_ops.catalog()` renders the registry to JSON. It **omits every op
  whose `voice` flag is false** when asked for the router's view — that is
  §3.3's guarantee, and it is a filter in one function rather than a habit
  spread over a prompt.
- **`voice_args` is what the router's schema is generated from**, and its slot
  names come from `SPOKEN_SLOTS`, a closed vocabulary of *descriptions*. A
  slot may share a name with a describable argument (`instruction`, `agent`,
  `elevated`, `text`) and may **never** share one with an argument of an
  `EXACT_TYPES` type — `op()` raises at import if it does, which is what makes
  "the router cannot name an identity" a check rather than a habit. `op()`
  also raises if a speakable op has a required argument nothing binds. §4.4.

---

## 2. The op catalogue

Twenty ops. Each subsection gives the argument schema, the `data` fields, the
confirm class, the caller flags, the guards, and — the entry that makes Phase 1
mechanical — **the exact code it is extracted from**.

`voice=True` is set **exactly where an intent exists today** (`INTENTS`,
`ignis-ctl.py:176-178`). Widening it is a deliberate later decision, not a side
effect of the refactor; Phase 1's acceptance criterion is zero behaviour
change, and making `session.dismiss` speakable would be a behaviour change.

| Op | confirm | cli | ui | voice | mutates |
| --- | --- | --- | --- | --- | --- |
| `status.facts` | none | ✓ | ✓ | ✓ | no |
| `agents.snapshot` | none | ✓ | ✓ | ✗ | no |
| `projects.list` | none | ✓ | ✓ | ✓ | no |
| `job.diff` | none | ✓ | ✓ | ✓ | no¹ |
| `job.read` | none | ✓ | ✓ | ✓ | no¹ |
| `session.read` | none | ✓ | ✓ | ✓ | no |
| `job.dispatch` | none / **token** if `elevated` | ✓ | ✓ | ✓ | yes |
| `job.send` | none / **token** if `elevated` | ✓ | ✓ | ✓ | yes |
| `job.stop` | none | ✓ | ✓ | ✓ | yes |
| `job.focus` | none | ✓ | ✓ | ✗ | yes |
| `job.undo` | **token** | ✓ | ✓ | ✓ | yes |
| `session.send` | none | ✓ | ✓ | ✓ | yes |
| `session.private` | none if `on`, **token** if `off` | ✓ | ✓ | ✗ | yes |
| `session.dismiss` | **token** | ✓ | ✓ | ✗ | yes |
| `voicemode.set` | none | ✓ | ✓ | ✓ | yes |
| `speech.cancel` | none | ✓ | ✓ | ✓ | yes |
| `reminder.create` | none | ✓ | ✓ | ✓ | yes |
| `reminder.list` | none | ✓ | ✓ | ✓ | no |
| `reminder.cancel` | none | ✓ | ✓ | ✓ | yes |
| `confirm.redeem` | none | ✓ | ✓ | **✗** | yes |

¹ `job.diff` and `job.read` are read-only *by intent* but today both call
`set_focus` (`:1726`, `:1523`). See §2.4.

---

### 2.1 `status.facts`

The facts a spoken status report is composed from — never the report.

| | |
| --- | --- |
| **args** | `project_dir` (path, optional) — **narrow the report to one project**; absent means the whole board |
| **data** | `{"facts": [str], "count": int}` — one plain sentence per fact, exactly the strings the report prompt is fed |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | Private sessions are **omitted silently**, not refused: being told about them is the noise the mark exists to escape (`ignis-ctl.py:1904-1908`). This is the one place `private_session` is not an error. |
| **extracted from** | `gather_status_facts()` `ignis-ctl.py:1879-1925` — verbatim, including `fuzzy_age`/`fuzzy_span` (`:1851`, `:1866`) and the session aggregation (`:1899-1924`). CLI verb `status-facts` `:2358-2362` becomes `op status.facts`. |

`do_status()` (`:1946-2026`) is **not** part of this op: it stays as `phrase()`,
keeping the delta-awareness (`last_status`, `:1936`) and the digit guard
(`:1994-2014`) on the composition side where they belong.

**`project_dir` (2026-08-15).** "How is the live-animation work going?" is a
status request that has already named its subject, and until this argument
existed there was nowhere to put the subject: the whole board was the only
answer available, so the clarifier turned a clear question into "which task or
session are you referring to?" It is a **directory**, never a name — the name
is speech and resolving it is `bind()`'s (§5.3) — and records are matched on
`realpath`, because `/home/akhil` is a symlink to `/var/home/akhil` on this
machine and both spellings are on disk in live records.

Three consequences for `phrase()`, which owns them all:

* A scoped report that finds nothing says **which** board is quiet. "All is
  quiet" in answer to a question about one project is a claim about the whole
  machine that was never checked.
* The composed report is told its boundary, alongside the instruction never to
  invent a task number: the facts it holds are complete for one project, not
  for the machine.
* A scoped report neither reads `last_status` nor becomes it. The delta is
  between comparable reports — otherwise one project's quiet answers "anything
  new?" for the board, and the next full report is measured against it.

An unknown project name is **refused** (`unknown_project`), not widened to the
whole board: "nothing in florb" and "nothing anywhere" are different answers,
and quietly giving the second to someone who asked the first is how a status
report stops being worth listening to.

### 2.2 `agents.snapshot`

| | |
| --- | --- |
| **args** | none |
| **data** | the snapshot payload of `docs/web-protocol.md` §3.1, unchanged: `{ts, jobs[], sessions[], counts{}, hidden{}, invalid}` |
| **confirm** | none |
| **callers** | cli, ui — **not voice** (there is no intent for it; `status.facts` is the spoken door) |
| **guards** | Everything `ignis_agents.snapshot()` already enforces: privacy tagging, folding rules, windows, caps, `invalid` counting. |
| **extracted from** | `ignis_agents.py:308-452`. The op is a **thin wrapper only** — it must not re-implement, re-filter or re-sort anything. |

`ignis-web.py` keeps calling `ignis_agents.snapshot()` in-process
(`ignis-web.py:1238`) rather than going through the op. Routing a 4 s poll
through a subprocess would be a pointless regression; the op exists so the CLI
and the tests can see the same bytes. This is the one op where the transport
deliberately bypasses the layer, and it is safe precisely because the op is a
pass-through with no guards of its own.

### 2.3 `projects.list`

| | |
| --- | --- |
| **args** | none |
| **data** | `{"projects": [{"name": str, "dir": str}], "count": int}` |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | `skip_private` is **false** here, deliberately. Filtering it would mean marking a session private silently broke "dispatch to that project" — the reasoning is written out at `ignis-ctl.py:969-981` and must survive the move verbatim. The `skip_private=True` view belongs to `clarify_parts()` (`:708-709`), which is not an op. |
| **extracted from** | `do_projects()` `:2029-2033`, over `load_projects()` `:969-1014`. The prose (`"I know these projects: …"`) does not move. |

### 2.4 `job.diff`

| | |
| --- | --- |
| **args** | `job_id: integer` (required) |
| **data** | `{"job_id", "name", "dir", "files": [str], "new": [str], "added": int, "removed": int, "commits": [str], "since": int}` |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | `no_such_job` · `missing_dir` (`:1724`) · `not_git` (`:1736`). Every number comes from `git`; nothing is inferred. |
| **extracted from** | `do_diff()` `:1714-1758` (the `git()` helper `:1728-1734`, numstat `:1740-1746`, untracked `:1749-1752`, commits `:1753-1758`). Lines `:1759-1776` are the prose assembly and become `phrase()` — which stays **templated, no LLM** (`docs/command-layer.md:227`). |

**Side effect: SETTLED IN PHASE 4, and the answer is "no gate".** `job.diff`
calls `set_focus` and so do `job.read`, `job.stop`, `job.send`, `job.undo`,
`job.dispatch` and `job.focus` — seven of the eight job ops. This section
proposed gating the call on `ctx.caller == "voice"` as soon as that value
became honest, on the reasoning that focus is a *conversational* notion and a
page rendering a diff panel has not started a conversation. `ctx.caller`
became honest in Phase 3a. The reasoning did not survive it:

- **A click is the user acting on a task, exactly as an utterance is.** Every
  page op that moves focus is a press on a named row (focus / stop / read /
  diff / undo / send) or the dispatch form. Gating them would mean clicking
  **read** on task 7 and then saying "stop it" stops something else — the two
  surfaces would disagree about which task is under discussion, which is the
  opposite of what one command layer is for.
- **The passive render the objection was really about is not an op.**
  `agents.snapshot` bypasses the layer by design (§2.2) and touches nothing.
  There is no path by which the board moves focus without the user pressing
  something.
- **It is not a diff/read question.** `job.dispatch` moves focus too, and
  AGENTS.md states the rule outright: *the task most recently
  dispatched/read/stopped/completed becomes the focus*. Gating "the ops that
  feel read-only" and not the rest would be a rule nobody could state.
- Gating would also *remove* a side effect the CLI has today:
  `ignis-ctl.py diff` and `ignis-ctl.py read` both move focus, and
  `validate-ignis.sh` deletes `focus.json` after its diff block precisely
  because they do.

So the rule, stated once: **focus is "the task the user last acted on", not a
property of the transport.** `ctx.caller` gates who may *invoke* an op (§1.4);
it does not gate what an op does. Reopening this needs new evidence — a
caller that acts on a task without the user naming one — and there is none
today.

### 2.5 `job.read`

| | |
| --- | --- |
| **args** | `job_id: integer` (required) |
| **data** | `{"job_id", "name", "message": str, "updated": int}` |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | `no_such_job` · `nothing_to_do` when the job has no `last_message` (`:1545`) |
| **extracted from** | `do_read()`'s job branch, `:1518-1523` and `:1545-1550` |

**The `speak()` at `:1549` does not move into the op.** It is the single
clearest violation of §1.3 in the codebase and the reason `handle()` needs a
bespoke branch for `read` (`:2242-2248`). The voice caller does
`speak("%s reports the following. %s" % (label, msg), summarize=True)` in
`phrase()`, the page renders the string, and the CLI prints it.

**`handle()`'s early return is gone in Phase 4, and both halves moved
together** — which is what 1b-i said had to happen, because deleting the
branch before the speaking moved would double-speak every read and deleting
it after would silence one. The speaking now lives in `phrase()`, and the
speech decision is a **column in the phrase table** rather than a branch:
`job.read` and `session.read` are declared `spoken` (the phraser has already
said it, through the `agentspeak` condenser), `speech.cancel` is declared
`silent`, everything else is `speak` and `handle()` speaks it. One `elif`
fewer and one property more.

One wart carried across deliberately rather than fixed in passing: a read that
finds nothing returns *"There is nothing on record to read back yet."* and
that sentence has **never** been spoken — `handle()`'s early return printed it
and returned. The mode is per-op, so the refusal inherits `spoken` and the
behaviour is bit-for-bit what it was. Making it audible is a real improvement
and a real behaviour change; it belongs to whoever decides it, not to a
refactor.

### 2.6 `session.read`

| | |
| --- | --- |
| **args** | `session: {"kind": "claude"\|"opencode", "id": str}` (required, exact) |
| **data** | `{"session": {...}, "project", "dir", "status", "message", "updated"}` |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | `no_such_session` · **`private_session`** — the mark means "I have kept no record of what it said" (`:1528-1530`). The message is `last_reply` first, `last_message` second: the Stop hook writes the full reply to `last_reply` and notifications clobber `last_message` (`:1531-1533`, `ignis_agents.py:385-392`). |
| **extracted from** | `do_read()`'s session branch, `:1524-1544` |

The "no target → newest session that said anything" fallback (`:1535-1541`) is
**bind()**, not the op. An op given no session id is `bad_args`.

### 2.7 `job.dispatch`

| | |
| --- | --- |
| **args** | `agent: "claude"\|"opencode"` (optional, default `"claude"`) · `project_dir: path` (**required in effect**, see below) · `instruction: string` (required, non-empty) · `elevated: boolean` (optional, default `false`) |
| **data** | `{"job_id", "name", "agent", "project", "dir", "perm": "edits"\|"full", "status"}` |
| **confirm** | `none` when `elevated` is false; **`token`, ttl 120 s** when true |
| **callers** | cli, ui, voice |
| **guards** | `bad_args` on an empty instruction (`:1412`) · **`project_required`** when `project_dir` is absent, see §5.2 · `no_such_project` when it is not a directory · permission policy: `perm` is always `"edits"` unless the elevation was confirmed by a click (§5.4) |
| **extracted from** | `do_dispatch()` `:1410-1465`; `assign_name()` `:462`; `next_job_id()` `:959`; `save_job()` `:944`; `spawn_job()` `:1398-1405`; the elevated arming at `:1453-1460` via `set_pending()` `:1186`; **and the elevated execution half, which today lives in `do_confirm_id()` `:1302-1308`** |

Note that the op takes `project_dir`, a path — not a project *name*.
`resolve_project()` (`:1017`) is fuzzy and belongs to `bind()`. The name in
`data["project"]` is derived from the directory, for display only.

`project_dir` is declared **optional on the schema** and answered with
`project_required` in the body, which looks like a contradiction and is not:
`required: True` would answer a missing project with `bad_args`, the same
refusal a malformed argument gets, and §5.2's whole point is that "you did not
say where" is a *distinct* and recoverable answer — it is what `bind()` turns
into the clarifying question. A code in the closed vocabulary that no code
path can produce is worse than no code at all.

Two things Phase 1 must carry across without "improving" them:

- **Arming already writes the job record.** `:1454-1455` sets
  `status:"pending"` and calls `save_job` *before* the confirmation, so an
  unconfirmed elevation leaves a real `job-N.json` on disk and on the board
  (`ignis_agents.py:332` counts `pending` as active, `docs/web-protocol.md`
  §3.1 renders it). That is deliberate — the board shows what is waiting on
  you — but it means arming is not side-effect-free, which §3.1's "arming
  changes nothing" phrasing does not cover. Keep the behaviour; the
  reservation is the point.
- The elevated path **never** grants `bypassPermissions` from the routed
  utterance itself (`:1443-1446`). Two utterances cannot do it either. Only
  §3's redeem can.

### 2.8 `job.send`

| | |
| --- | --- |
| **args** | `job_id: integer` (required) · `instruction: string` (required, non-empty) · `elevated: boolean` (default `false`) |
| **data** | `{"job_id", "name", "status": "starting", "continued": true, "perm": "edits"\|"full"}` |
| **confirm** | `none`; **`token`, ttl 120 s** when `elevated` |
| **callers** | cli, ui, voice |
| **guards** | `bad_args` on empty instruction (`:1470`) · `no_such_job` · **`job_running`** — a running task is not interruptible; stop it first (`:1499-1501`) |
| **extracted from** | `do_send()` `:1494-1512`; elevated arming `:1503-1509`; execution of the elevated case again in `do_confirm_id` `:1302-1308` (it re-spawns with `continue_text`) |

`do_send`'s first half (`:1472-1493`) is the job-or-session decision — the
`"session" in target` heuristic, the private-name check, the fuzzy session
fallback. **All of it is `bind()`.** The op layer has two ops, `job.send` and
`session.send`, and the caller has already decided which.

### 2.9 `job.stop`

| | |
| --- | --- |
| **args** | `job_id: integer` (required) |
| **data** | `{"job_id", "name", "was": str, "now": "stopped"}` |
| **confirm** | none at the op layer — see below |
| **callers** | cli, ui, voice |
| **guards** | `no_such_job` (exact, `load_job_exact` `:1779`) · `not_running` when the record is not `running` or carries no pid (`:1805-1806`) |
| **extracted from** | `stop_job_record()` `:1801-1821` (SIGTERM → 1 s → SIGKILL on the **process group**) and `do_stop_id()` `:1824-1830`. **Done in Phase 1a**: `stop_job_record` no longer exists — the body is `ignis_ops.job_stop`, the sentence is `phrase_stop(envelope, asked)` |

`confirm="none"` looks like a regression against `docs/web-protocol.md` §3.2,
where the board's `stop` is gated. It is not: that gate is a **UI** property
("the row leaves the board either way"), and the row keeps it — Phase 3a has
the server arm the token itself (`UI_CONFIRM_OPS` in `ignis-web.py`), in this
document's store, with the row's own 20 s TTL. Making it an op-level `token` would mean a spoken
"stop task three" also needed a click, which is a behaviour change nobody
asked for. **Where a confirm class differs between callers, the op holds the
weaker one and the UI arms explicitly.** `session.dismiss` and
`session.private off` are the opposite case — they have no voice caller at
all, so the gate lives on the op.

### 2.10 `job.focus`

| | |
| --- | --- |
| **args** | `job_id: integer` (required) |
| **data** | `{"job_id", "name"}` |
| **confirm** | none |
| **callers** | cli, ui — not voice (no intent today) |
| **guards** | `no_such_job` |
| **extracted from** | `do_focus_id()` `:1833-1839` over `set_focus()` `:670-676` |

`set_focus` writes through `atomic_write_json` (`:263`) — tmp + `os.replace`,
never `open("w")`. `focus.json` had two racing truncate-writers until
2026-07-21 and this disk is ntfs3 (§5.5).

### 2.11 `job.undo`

| | |
| --- | --- |
| **args** | `job_id: integer` (required) |
| **confirm** | **`token`, ttl 120 s** — always |
| **callers** | cli, ui, voice (voice may **arm**; only a click redeems) |
| **arming data** (inside `confirm.summary` fields) | `{"job_id", "name", "modified": [str], "untracked": [str], "total": int}` |
| **redeem data** | `{"job_id", "name", "restored": int, "removed": int, "now": "undone"}` |
| **guards** | `no_such_job` · `missing_dir` (`:1351`) · **`job_running`** (`:1353`) · `not_git` (`:1366`) · **`has_commits`** — committed work needs hands (`:1368-1377`) · **`too_broad`** at >50 files (`:1386-1388`) · `nothing_to_do` at 0 files (`:1384`) |
| **extracted from** | arming: `do_undo()` `:1340-1395`. Execution: `_confirm_undo()` `:1311-1337`, reached from `do_confirm_id` `:1300-1301` |

**The hard part, and it is not mechanical.** `_confirm_undo` deletes exactly
the untracked paths **recorded at arm time** (`:1322-1326`), never a blind
`git clean` — a file the user created in the two-minute window must survive.
So the confirm record has to carry *captured state*, not just `(op, args)`.
See §3.2: the record's `captured` blob is what makes this expressible, and
`job.undo` is the op that forces its existence.

The realpath containment check at `:1323-1325` (a path must resolve inside the
job's own directory) moves with the code and is not optional.

Phase 1c put every guard in the table above into `prepare()`, and the `Err`
return is the half worth stating: they all run **before a token is armed**, so
the user is never offered a button for something that cannot happen.
`summary` carries the two file lists as well as the counts, so the surface
that renders the question can say what is about to be discarded without
re-deriving it.

**The legacy execution path is gone (Phase 3b).** `_confirm_undo` read
`pending.json` and deleted the untracked list recorded there; it was the one
consumer that kept the singleton alive, and `do_undo` wrote both records to
feed it. Now `do_undo` arms once, the page lists the record through the server
(`docs/web-protocol.md` §3.5) and redeems it by re-sending `job.undo` with its
token — which is the branch that hands this body `captured`, and therefore the
only one that deletes anything at all. Called without a redeemed record,
`captured` is `None` and the untracked half is a no-op.

### 2.12 `session.send`

| | |
| --- | --- |
| **args** | `session: {"kind", "id"}` (required, exact) · `instruction: string` (required) |
| **data** | `{"session", "queued": true, "status": str, "coalesced": bool}` |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | `no_such_session` · **`private_session`** — refuse *before* writing anything; writing the inbox file at all is the thing to avoid (`:1153-1165`). This is the third lock on that door (the caller filters, the Stop hook drops, this refuses) and all three stay. |
| **extracted from** | `send_to_session()` `:1153-1183` — the inbox path convention `:1168-1169`, the coalescing append `:1171-1175` (`"<prev>; also: <new>"`), and the tmp+rename write `:1176-1178` |

The two different return sentences for `running` vs `idle` (`:1180-1183`) are
`phrase()`; the op returns `status` and lets the caller say what that means.

### 2.13 `session.private`

| | |
| --- | --- |
| **args** | `session: {"kind", "id"}` (required) · `on: boolean` (required) |
| **data** | `{"session", "private": bool}` |
| **confirm** | `none` when `on` is true; **`token`, ttl 20 s** when false |
| **callers** | cli, ui — not voice |
| **guards** | `bad_args` unless `kind` and `id` both match `^[A-Za-z0-9._:-]{1,128}$` (`ignis-web.py:1296-1300`) — a session id with a slash escapes the registry's naming convention, which is a correctness problem before it is a security one |
| **extracted from** | `AGENT_OPS["private-on"/"private-off"]` `ignis-web.py:1284-1290`, executed at `_run_agent_op` `:1306-1310` → `agent-registry.sh private <kind> <id> on\|off` (`scripts/agent-registry.sh:363`) |

Note which direction is gated, and why (`docs/web-protocol.md:197-201`):
turning privacy **on** only ever removes Ignis's reach, so it happens on the
first click; turning it **off** removes a protection the user deliberately
placed, so it asks. Idempotent in both directions.

### 2.14 `session.dismiss`

| | |
| --- | --- |
| **args** | `session: {"kind", "id"}` (required) |
| **data** | `{"session", "retired": true}` |
| **confirm** | **`token`, ttl 20 s** |
| **callers** | cli, ui — not voice |
| **guards** | same id validation as §2.13; `no_such_session` is **not** an error — `agent-registry.sh retire` exits 0 when the record is already gone (`agent-registry.sh:246`), and the op reports `retired:true` because the postcondition holds |
| **extracted from** | `AGENT_OPS["dismiss"]`, `_run_agent_op` `ignis-web.py:1311-1313` → `agent-registry.sh retire` (`agent-registry.sh:240-253`) |

Gated even though it is reversible — the record moves to
`.voice/agents/retired/`, it is never deleted — because the row leaves the
board either way. Self-healing: the session's next hook writes the record
straight back.

### 2.15 `voicemode.set`

| | |
| --- | --- |
| **args** | `on: boolean` (required) |
| **data** | `{"on": bool}` |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | `bad_args` on anything but a boolean. `do_voicemode` used to take a free string and pass it straight to the `voicemode` script, while `ROUTER_SCHEMA`'s `setting` enum also admitted `"cancel"` (shared with the reminders intent) — so a mis-routed `voicemode`/`cancel` ran `voicemode cancel`, which exits 1 with a usage error, and Ignis then said "Very well — the agents are muted" because the reply is chosen by `setting != "on"` and the exit status was never read. **The op fixed half of it** (a boolean arg, and `subprocess_failed` on a non-zero exit) and **Phase 4 fixed the other half at the source**: the router's `setting` slot is generated with the enum `on`/`off`, so `"cancel"` is no longer a value the model can emit for it. Drift #22, closed. `_bind_voicemode` still refuses an unrecognised setting rather than folding it into `off`, for the callers that are not the router — this flag is also the web server's presence flag (below), and clearing it silences the machine. |
| **extracted from** | `do_voicemode()` `:2036-2040` → `<repo>/voicemode on\|off` |

**Known collision, not introduced here:** `voicemode` toggles
`~/.config/voicemode/enabled`, which is the same flag the web server now owns
as its *presence* flag (`docs/web-protocol.md:326-345`). `voicemode.set
{"on":false}` with a tab open therefore removes a flag the server believes it
owns, silencing every producer until the next connect re-creates it. That is
today's behaviour and this contract does not change it; it is written down
here because the op is the first place both meanings of the flag are visible
at once, and because "the machine went quiet" has already cost an evening
(`docs/web-protocol.md:348-351`).

### 2.16 `speech.cancel`

| | |
| --- | --- |
| **args** | none |
| **data** | `{"epoch": str}` — the new barge-in epoch |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | none |
| **extracted from** | `do_silence()` `:2043-2048` → `scripts/hush.sh` (bumps `.voice/speak-epoch`, kills `speak.py --text` and `paplay`; never the SNAC daemon) |

**This op is not sufficient for the browser transport, and that is not a
defect it can fix.** `hush.sh` silences the *local* speech path; the web
server's speech lives in its own `asyncio.Queue` and SNAC connection, cancelled
in-process by `cancel_speech()` (`ignis-web.py:1109-1130`), which already bumps
the epoch itself (`:500-509`). So: `{"t":"cancel"}` keeps calling
`cancel_speech` directly and **must not** be re-routed through the op, and the
op is what the CLI and the voice path use. When a voice "be quiet" reaches the
controller as a subprocess of the server, the epoch bump is what the server's
queued producers observe — the same indirection that exists today. Do not
"unify" these in Phase 1 without re-reading `docs/web-protocol.md` §7.

### 2.17 `reminder.create`

| | |
| --- | --- |
| **args** | `seconds: integer` (required, 10–86400; values outside are **clamped**, `:1617`) · `text: string\|null` (optional; null means a bare timer) |
| **data** | `{"unit": str, "due": int, "seconds": int, "text": str}` |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | `bad_args` when `seconds` is not an integer · `subprocess_failed` when `systemd-run` declines (`:1634-1636`) |
| **extracted from** | `do_reminder()` `:1617-1647`: the transient unit name `:1621`, the `systemd-run --user --collect --unit … --on-active=…` invocation `:1627-1633` (argv straight through, no shell layer, no quoting seam), and the append-only ledger write `:1637-1642` |

`parse_when()` (`:1559-1603`) is **bind()**, not the op: it turns "in twenty
five minutes" into an integer and returns `None` — a question, not a guess —
when it cannot (`:1562`). The op takes seconds. `ignis-ctl.py parse-when`
(`:2346`) survives as the test surface for the resolver, which Phase 2's `plan`
verb generalizes.

The ledger is `reminders.jsonl`, append-only *because* this disk is ntfs3
(`:1651-1653`). Never compact it in place.

### 2.18 `reminder.list`

| | |
| --- | --- |
| **args** | none |
| **data** | `{"reminders": [{"unit", "text", "due"}], "count": int}`, soonest first |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | none. A record whose timer is no longer `active`/`activating` is skipped, not reported (`:1668-1678`) |
| **extracted from** | `active_reminders()` `:1650-1679` and `do_reminders()`'s list branch `:1685-1691` |

### 2.19 `reminder.cancel`

| | |
| --- | --- |
| **args** | `units: [string]` (required, exact unit names; `[]` is `bad_args`) |
| **data** | `{"cancelled": [{"unit", "text"}], "count": int}` |
| **confirm** | none |
| **callers** | cli, ui, voice |
| **guards** | `nothing_to_do` when nothing is pending (`:1692-1693`). A unit that is not pending is silently absent from `cancelled` — `systemctl stop` on a dead unit is a no-op and the postcondition holds either way |
| **extracted from** | `do_reminders()`'s cancel branch `:1694-1711` (stops both `.timer` and `.service`, `:1704-1707`) |

"cancel the stretch reminder" / "cancel all" — the word matching at
`:1694-1702` — is **bind()**. The op takes a list of exact unit names, which
is the same rule as `job_id`: identities are exact, resolution happens
upstream.

### 2.20 `confirm.redeem`

| | |
| --- | --- |
| **args** | `id: string` (required) · `op: string` (optional) · `args: object` (optional) |
| **data** | the **inner op's** `data`, plus `{"op": "<the op that ran>"}` |
| **confirm** | none (it *is* the redeem route) |
| **callers** | cli, ui — **`voice=False`, and this is load-bearing** (§3.3) |
| **guards** | `nothing_pending` · `expired` · **`mismatch`, refused without consuming** |
| **extracted from** | `do_confirm_id()` `:1256-1308`; `pending_token()` `:1202-1219`; `agent_confirm_take()` `ignis-web.py:1371-1394`; the stale-id refusal in `read_pending`'s caller `ignis-web.py:1889-1896` |

If `op`/`args` are supplied they must match the armed record exactly;
mismatch is `Err("mismatch")` **without consuming the token**. Supplying them
is how the board's row buttons kept the old `(op, kind, id)` binding after the
token itself became content-derived; supplying only `id` is for a caller that
holds nothing else.

**No transport reaches this op any more, and that is fine.** The page redeems
by re-sending the op (§4.2, `docs/web-protocol.md` §3.4-3.5) and so does the
CLI's `op … --confirm` (§4.1) — both for the reason below, which is that only
that route hands a body `captured`. `confirm.redeem` stays for a caller that
has an id and nothing else, and its `voice=False` flag stays load-bearing
whether or not anything calls it (§3.4).

**It does not re-implement the redeem — it delegates.** The body reads the
record to learn which op was armed, checks any supplied `op`/`args` against
it, and then calls `execute(rec.op, rec.args, ctx, confirm=id)`. That is the
same route §4.2's `{"t":"op", …, "confirm": …}` takes, so there is one
consume, one expiry check, and one place where `captured` reaches a body. Two
redeem routes with two copies of that logic is how one of them silently stops
granting what it should — see §5.4, which is the bug this phase found.

**One store, since Phase 3b.** `do_dispatch`, `do_send` and `do_undo` used to
write the legacy `pending.json` *as well as* arming an op token, because the
page's Confirm button redeemed through `do_confirm_id` and `read_pending`
rendered from that file. All of it went at once — the store, both hand-rolled
token derivations, `set_pending`, `do_confirm_id`, `_confirm_undo`, the
`confirm-id`/`pending-id` verbs and `{"t":"confirm"}` — and it had to be at
once in both directions: deleting the store while the redeem route still read
it would leave an armed undo deleting nothing, and deleting the route while
the store remained would leave an armed elevation with nothing able to redeem
it. What replaced the button is `docs/web-protocol.md` §3.5: the server lists
the armed records through `ignis_ops.pending_records()` and the page re-sends
the op with its token.

Note which redeem route the page must take when it gets there.
`{"t":"op", …, "confirm": …}` — re-executing the op with its token — is the
one that reaches an op body with `captured`, and therefore the only one that
can grant `perm: "full"` (§5.4). `confirm.redeem` is for a caller holding an
id and nothing else. A page that "simplified" its elevation button onto
`confirm.redeem` would find every confirmed elevation quietly running with
`edits`.

---

## 3. Confirmation, unified

There were **two** mechanisms and **one** refusal. Phase 3a collapsed the
second into this document's store and Phase 3b collapsed the first, once the
UI that redeemed through it was replaced:

| | Elevation / undo | Row actions |
| --- | --- | --- |
| Store | ~~`pending.json` on disk, singleton~~ → **`<agents-dir>/confirm/`, §3.2** | ~~`hub.agent_confirms`, in memory~~ → **the same store** |
| Id | ~~content-derived `kind:job_id:expires`, derived by hand in two files~~ → derived, once, §3.3 | ~~random `uuid4().hex[:12]`~~ → derived, §3.3 |
| Binding | ~~the id changes with the record~~ → covers `(op, args, captured, expires)` | ~~explicit `(op, kind, id)` tuple compare~~ → falls out of the derivation |
| TTL | 120 s | 20 s, unchanged |
| Survives a server restart | yes | ~~**no**~~ → yes |
| Redeem route | ~~`ignis-ctl.py confirm-id <id>`~~ → `{"t":"op", …, "confirm": …}` | `{"t":"op", …, "confirm": …}` — ~~and the `agent-op` alias over it~~, deleted in Phase 5 |

**Both halves are done (Phase 3b).** One store, one derivation, one redeem
route, and it is the only route that hands an op body `captured` (§5.4).

### 3.1 Arming

`execute()` on a `confirm="token"` op with no valid token **does not run the
body**. It writes a confirm record and returns:

```jsonc
{"ok": false, "op": "job.undo",
 "error": {"code": "needs_confirm", "message": "job.undo needs a click"},
 "confirm": {"id": "…", "summary": {…}, "ttl": 120, "expires": 1786106429}}
```

`summary` is **structured** — the fields the UI and `phrase()` need to say what
is about to happen (`{"job_id":3,"name":"Rydia","total":7,"modified":5,
"untracked":2}`), not a sentence. `docs/web-protocol.md`'s `agent-confirm`
still sends a rendered `summary` string, composed by `ignis-web.py` from the
row's own label so the page renders byte-identically to before; the
structured `summary` rides in the `op-result` beside it. Phase 3b drops the
rendered one, so the same record can be phrased by the page in English and by
the voice path in Ignis's voice.

Arming is otherwise side-effect free, with the one documented exception in
§2.7: an elevated `job.dispatch` reserves its job id and writes the record.

### 3.2 The record

One file per armed confirmation, `<agents-dir>/confirm/<id>.json`, written
tmp + `os.replace` (§5.5), swept opportunistically on every read. The id keeps
its colon; the **filename does not** — `:` is the alternate-data-stream
separator on ntfs3, and this disk is ntfs3, so the path is sanitised while the
token the caller quotes stays exactly as derived (§3.3):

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

- **`summary` is stored, and `armed_by` is load-bearing (Phase 3b).** Arming
  and clicking need not happen in the same process: a spoken "undo task three"
  arms inside the controller subprocess and the button that redeems it is in a
  browser talking to `ignis-web.py`, which renders the question from the
  record alone. `ignis_ops.pending_records()` is how it reads them, and
  `armed_by` is how it tells a confirmation a *control* already asked about
  from one only a card can answer (`docs/web-protocol.md` §3.5). `summary` is
  outside the token derivation on purpose — it is what the record SAYS, not
  what it DOES, and binding a redemption to a sentence would refuse it over a
  reworded label.

- **`captured` is why this is a record and not just a token.** `job.undo`
  deletes exactly the untracked files it saw at arm time (`:1322-1326`); a
  redeem that re-scanned the tree would delete files the user created while
  deciding. The token derivation covers it (below), so a tampered `captured`
  cannot be redeemed **under a token derived before the tampering** — which
  is what the derivation actually buys, and less than this line first claimed.
  `read_confirm()` compares the record's own `id` field against the id asked
  for; it does **not** re-derive the hash from the contents, so a writer who
  can edit the record can edit `captured` and recompute `id` to match — the
  derivation uses no secret, by design (below). That is not a hole worth
  closing here: anything that can write `<agents-dir>/confirm/` can arm a
  fresh record for whatever it likes, so the record's integrity is the
  directory's, not the hash's. What the derivation defends against is a
  *stale* or *substituted* token, and it does that completely.
- On disk, not in memory, so the CLI and the server agree and so a web-server
  restart does not silently disarm a confirmation the user is holding — the
  in-memory `hub.agent_confirms` this replaced lost them all, every restart.
  Row confirmations moved here in Phase 3a.
- **Many, not one.** The `set_pending()` singleton overwrote, so arming a
  second elevation silently discarded the first; the board can legitimately
  have several rows armed at once. Keyed by id, each with its own expiry.
  `pending_elevation()` is now `ignis_ops.pending_any()` — "any unexpired
  record exists" — and keeps feeding `do_confirm`'s refusal unchanged.

### 3.3 The token

```
id = "<op>:" + sha256(canonical_json([op, args, captured, expires]))[:16]
```

`canonical_json` = `json.dumps(…, sort_keys=True, separators=(",",":"))`.

The derivation is what does the security work, and none of it depends on a
secret:

1. **It is not a phrase.** STT cannot produce
   `job.undo:9f2c1a04d3b7e6f1`, so the room cannot confirm anything however
   clean the audio is. This is `pending_token()`'s first property
   (`:1204-1209`), preserved.
2. **It changes whenever the request does.** A click on a stale button — an
   expired request, or one superseded by a newer elevation — cannot confirm
   the request that replaced it. `pending_token()`'s second property
   (`:1210-1213`), preserved, and now covering `args` and `captured` too
   rather than only `job_id` and `expires`.
3. **It binds the op to the target.** A token armed for `stop`/task 7 cannot
   execute `dismiss`/task 7 — `agent_confirm_take()`'s `(op, kind, id)` tuple
   (`ignis-web.py:1388`), now falling out of the derivation for free rather
   than being a second compare in a second place.

Because the id is derived, `read_pending()`'s hand-rolled re-derivation —
which existed only so the server could label a button, and which
`validate-ignis.sh`'s `pending-id-agrees` existed to keep in step — **is gone
entirely (Phase 3b)**, along with `pending_token()`, the other copy. The
server reads the record and uses its `id` field. One derivation, in
`ignis_ops.py`, imported by both.

### 3.4 Redeeming, and why voice may arm but never redeem

`confirm.redeem` is declared `voice=False`. That flag is not decoration: the
router's catalogue is *generated* from the registry with `voice=False` ops
filtered out (§1.4), so the model is never told the op exists and cannot emit
its name. That is strictly stronger than today's guarantee, which is that
`route()` happens not to produce a verb nobody wired into `INTENTS`.

**Read `ignis-ctl.py:101-116` before touching any of this.** `CONFIRMISH` and
`CONFIRM_CONF` were a confidence floor on the subset of `FAST_PATH` that could
clear a pending elevation, and they are deliberately gone: a threshold narrows
the window in which an overheard TV "go ahead" can start a `bypassPermissions`
job, but it cannot close it, because the attack surface is *confirming by voice
at all*. Nothing in this contract may reintroduce:

- a confidence gate on confirm-shaped utterances,
- an intent, alias or fallback that reaches `confirm.redeem`,
- an op that performs its own confirmation inline instead of arming.

`do_confirm()` (`:1234-1253`) stays exactly as it is — a spoken "confirm"
reaches a dead end that *says so out loud*, and leaves the record untouched so
the utterance cannot consume the window the button still needs. It is
phrase-layer, not an op. `validate-ignis.sh` asserts the refusal at both high
and low confidence; Phase 2 adds the assertion that `ops --for=voice` does not
contain `confirm.redeem`.

### 3.5 Mismatch refuses without consuming

Popping the record first and validating afterwards is the obvious shape and it
is wrong. A single malformed message would silently disarm a confirmation the
user is holding, and their next — correct — click would come back "that
confirmation has expired", with nothing having happened and no way to tell why
(`ignis-web.py:1374-1381`, `ignis-ctl.py:1274-1282`). So:

| Outcome | Record |
| --- | --- |
| Redeemed | consumed |
| Expired | consumed (`:1287-1292` runs *after* removal, deliberately) |
| Mismatch / unknown id | **left armed** |

The TTL bounds the mismatch case either way.

**The record must be read before the store is swept.** `take()` sweeps
expired records opportunistically, and Phase 1c found it doing so *first* —
which deleted the very record the caller was asking about and then answered
`nothing_pending`, making `expired` unreachable. The two are not
interchangeable: "that lapsed, say it again" tells the person holding the
button what to do next and "nothing was armed" does not. `do_confirm_id` has
always drawn the distinction (`ignis-ctl.py:1252`) and `validate-ignis.sh`
(`confirm-lapse`) asserts it on the legacy path.

---

## 4. Transports

### 4.1 CLI — `ignis-ctl.py`

**Built in Phase 2, 2026-08-07.** Three verbs and four options, and the
options are where this section was thinner than the thing it specified.

| Verb | Behaviour |
| --- | --- |
| `op <name> --json '{…}'` | Execute. Prints the §1.1 envelope as one line of JSON on **stdout**, nothing else. Exit **0** when `ok`, **2** when `!ok`, **1** on usage/parse error. Reads `--json -` from stdin. |
| `op <name> --arg k=v …` | Convenience form for shell callers; values are coerced by the schema (integer, boolean, string), never guessed. `--arg session.kind=claude --arg session.id=…` builds the one nested shape the layer has; a key declared `array` collects every repetition, so `reminder.cancel` needs no separator to split on. Anything deeper takes `--json`. |
| `op … --confirm <id>` | Redeem by **re-executing the op with the token** — the same route §4.2's `{"t":"op", …, "confirm": …}` takes, and the branch §5.4 requires for `perm: "full"`. Without it the CLI could arm an elevation and never redeem one. |
| `op … --caller cli\|ui\|voice` | Which caller flag `execute()` checks. Defaults to `cli`, validated against `CALLERS` rather than passed through (`Ctx` silently coerces an unknown caller to `cli`, so a typo would quietly assert nothing). It can never widen anything — no op is voice-only — and it is what makes the `confirm.redeem`/voice refusal assertable from a shell. |
| `op … --speak` | Opt-in, never the default: **an op result is data**. Reuses `phrase_stop`/`phrase_diff` where they exist and otherwise says the least that is true, composed from `error.code` and never from `error.message` (§1.2). It is not a phrase layer and does not pretend to be one; that is Phase 4. |
| `ops [--for=cli\|ui\|voice]` | The catalogue as JSON: name, args schema, confirm class, `ttl`, `confirm_when`, caller flags, `speech`. `--for=voice` is what the router prompt is generated from, and it omits `confirm.redeem`. An unrecognised `--for` is exit 1, not an empty catalogue. |
| `plan "<utterance>"` | Route **and bind**, without executing — see below. |

`op` prints the envelope even on failure — a test that has to distinguish
"refused" from "crashed" needs the code, and an empty stdout with exit 2 gives
it nothing. This is the specific improvement over asserting on prose.

Note which exit an **arming** call gets: `needs_confirm` is `ok: false`, so
`op job.undo --json '{"job_id":3}'` exits **2** while having successfully
armed a token, and the `confirm` block is on stdout beside the error. That is
the envelope being consistent rather than the exit status being wrong — "the
op did not run" is exactly what happened — but a shell caller that treats
non-zero as failure will mis-read it, so read `error.code`.

**`plan` binds, since Phase 4.** Phase 2 shipped the routing half and marked
it `partial: true`, because `bind()` did not exist and a `plan` that guessed
an id would have been exactly the fake this layer exists to delete. It exists
now, the marker is gone, and the keys reserved for it are filled in:

```jsonc
{"utterance": "stop task 9993", "stage": "op",
 "intent": {"op": "job.stop", "target": "task 9993", "intent": "stop"},
 "op": "job.stop", "args": {"job_id": 9993},
 "candidate_ops": ["job.stop"], "speaks": "speak"}
```

- `stage` is how far the utterance got: `op` when it bound to an invocation,
  `ask` or `refuse` when `bind()` answered instead (with `question` /
  `refusal` beside it), `chat` or `confirm` for the two verbs that are
  deliberately not ops.
- `speaks` is the phrase layer's speech decision (§2.5), so a caller can see
  that a read speaks for itself and a `speech.cancel` speaks not at all.
- `intent` is the whole routed dict — the op the model chose, the spoken
  slots it filled, and the `intent` label derived from `INTENT_OPS`.
- `candidate_ops` stays: it is what the intent *could* have reached, which is
  worth seeing beside the one `bind()` picked. `send` and `read` each list
  two ops because the choice between the siblings is an identity question and
  therefore bind's (§4.4).

**Still pure, and now that means something.** `route()` calls a model and
writes a log line; `bind()` reads job records, the registry, the projects
file, the focus and the reminder ledger, and writes nothing. No focus moves,
nothing is armed, nothing is spawned — `plan-binds-no-side-effects` asserts
it. The clarify-pending write a question needs belongs to the caller, which is
exactly why it is not in `bind()`.

This is the test surface Phase 4 was after: an utterance's exact invocation,
asserted without dispatching a real agent.

**The help is generated.** `ignis-ctl.py` with no arguments (or `help`) renders
every verb from its own `VERBS` table, every op from `ignis_ops.catalog()` and
every intent from `INTENTS`. The hand-written list in the module docstring is
gone — it is what drift #1-#10 of §6 measured, and a list that cannot drift is
the whole argument for a registry.

Every existing verb (`handle`, `route`, `dispatch`, `stop-job`, `stop-job-id`,
`focus-job`, `send`, `read`, `diff`, `undo`,
`reminders`, `parse-when`, `status-facts`, `jobs`, `status`, `clarify`,
`clarify-prompt`, `resolve`, `ack`, `murmur`) stays as a thin alias for one
release: `agentspeak`, `ignis-job.sh`, `hush.sh`, the hooks, `ignis`, and both
validation suites shell out to them.

### 4.2 WebSocket — `ignis-web.py`

**Built in Phase 3a, 2026-08-07.** The wire contract is
`docs/web-protocol.md` §3.3, which is where a change to it goes first; this
section states the decisions the transport had to make and what they were.
Client → server:

```jsonc
{"t": "op", "rid": "c17", "op": "job.stop", "args": {"job_id": 42},
 "confirm": "job.stop:1f0c…"}          // omitted on the first click
```

Server → client:

```jsonc
{"t": "op-result", "rid": "c17", "ok": true, "op": "job.stop",
 "data": {"job_id": 42, "name": "Locke", "was": "running", "now": "stopped"}}

{"t": "op-result", "rid": "c17", "ok": false, "op": "session.dismiss",
 "error": {"code": "needs_confirm"},
 "confirm": {"id": "session.dismiss:8ab3…", "ttl": 20,
             "summary": {"kind": "claude", "id": "…", "project": "tts-amd"}}}
```

- **`rid` is new and required.** The `agent-op` alias it replaced had no
  correlation id because
  there were five ops and one at a time; with twenty ops and a page that can
  fire several, a result has to say which request it answers. The server
  echoes it verbatim and never interprets it. A message without a string
  `rid` is **answered** — an `op-result` with `rid: null` and `bad_args` —
  rather than dropped, so a page with a bug in its correlation ids finds out
  instead of waiting for a reply that is never coming.
- The result goes to the **requesting session**; the `{"t":"log"}` broadcast
  and the `wake_agents()` nudge that every row action does stay, so other
  tabs still see that the board moved. Neither happens for an op the
  confirmation gate stopped: nothing changed, so there is nothing to tell
  anyone about.
- **`{"t":"agent-op"}` is gone** (Phase 5), along with `{"t":"agent-confirm"}`
  and `docs/web-protocol.md` §3.2's table for them. Nothing had sent either
  since Phase 3b. `{"t":"confirm"}` went earlier, with the singleton it
  redeemed. The alias was a pure translation — `(op, kind, id)` to
  `(op, args)` — and the one thing worth keeping from it, the target **type**
  check, did not need keeping: `ignis_ops`' `session` coercion refuses
  `kind:"job"` for **every** transport, which is the stronger half of the
  pair the alias and the coercion used to form (§5.3, drift #23).
- **Ops run in a thread pool, never on the event loop**
  (`docs/web-protocol.md:310-313`), and in **their own** pool. Row actions ran
  in `AUX_POOL` despite the docstring claiming `CTL_POOL` (drift #21), and
  `AUX_POOL` can be sitting in a 90 s SNAC cold start — a board refresh that
  queued behind the speech daemon starting up looks like a hang. `CTL_POOL`
  is the controller's. So: `OPS_POOL`, for every op including the reads,
  because `ignis_agents`' readers walk a directory of small files on an ntfs3
  disk.
- **A mutating op takes `cmd_lock`; a read-only one does not.** This section
  left the decision to Phase 3 and it went as written: a stop must not
  execute while a dispatch is still being routed, and a board refresh must
  not queue behind a four-second model call. It closes drift #21's second
  half — row actions have never taken the lock at all.
- **`ctx.caller` is `"ui"`, and it is now true.** The ops execute in this
  process because `ignis_ops` is stdlib-only and the venv python can import
  it. Every phase until now recorded a button press as `cli`, because the
  board reached its verbs by spawning the controller (§2.4). Two process
  spawns per click go with it.
- **A `confirm` supplied for an op that nothing gates is a `mismatch`.**
  `execute()` ignores the argument in that case, which is right for the CLI
  (`--confirm` on an ungated op is a typo) and wrong on a wire where the
  sender believes it is redeeming something: the op would run, answer `ok`,
  and leave the token it named still armed. It grants nothing — the op was
  reachable without a token — so this is about the answer being true.
  Refused without consuming, like every other mismatch.
- **`speech.cancel` is reachable here and is not barge-in.** It runs
  `hush.sh`, the local path; the server's own queue and SNAC connection are
  cancelled in-process by `{"t":"cancel"}`. §2.16 is the long version. The
  page must not reach for the op, and the op is not filtered out of the
  catalogue either — narrowing the generated list by hand is the drift the
  registry exists to delete.

One message beyond the two above: **`{"t":"ops"}`** → `{"t":"ops","catalog":
{…}}`, the `catalog("ui")` view. §1.4 already names "the page's capability
list" as a consumer of the registry and this is the route it takes; without
it Phase 3b would have to hard-code twenty argument schemas into `app.js`,
which is the maintained-not-generated failure this whole layer exists to
avoid.

### 4.3 `POST /op` — deferred

Recommended in `docs/command-layer.md:200-201` and declined there: nothing
needs it, and every new authenticated mutation route is surface area. When it
lands it takes the existing `X-Ignis-Token` and the same Host/Origin rules
(`docs/web-protocol.md:48-52`), and it must be documented **here first**.

### 4.4 Voice — `ignis-ctl.py handle`

**Built in Phase 4, 2026-08-07.** The transport with a model in it, and the
one this whole layer was hardest to get right for. Everything upstream of the
boundary is unchanged and stays unchanged — the noise/hallucination gate
(`ignis_noise`), the STT confidence floor, `FAST_PATH`, the greeting reflex,
the murmur watchdog, the barge-in epoch checks, and the clarifier's
ask-one-question behaviour with its 3-minute pending state. Below it:

```
gates → clarify → route(op, spoken) → bind(args) → execute() → phrase() → speak
```

**The router's schema is generated.** `ignis_ops.voice_schema()` renders it
from `catalog("voice")` and from each op's `voice_args`, and
`ignis-ctl.py`'s `ROUTER_PROMPT` is generated from `speech=` and the same
declarations. Adding a `voice=True` op makes it speakable without touching an
enum, a prompt and an if-chain into agreement — that is the "same commands"
half of the goal.

**The router is never asked to produce an identity, and cannot.** This is the
trap the whole design turns on: a model does not know that "the clock task" is
job 42, and one asked for a `job_id` will *invent* one. `do_status`'s digit
guard exists because the smart model once padded a single vague fact into
three invented task numbers. So the separation is structural:

| | |
| --- | --- |
| The schema's properties | come from `SPOKEN_SLOTS` — a closed vocabulary of **descriptions** (`target`, `project`, `instruction`, `text`, `when`, `agent`, `setting`, `elevated`) — and never from an op's `args` |
| `EXACT_TYPES` | `integer`, `session`, `path`, `array`, `object`: the types that *name* a thing. `op()` **raises at import** if a spoken slot shares a name with an argument of one, so `job_id`, `session`, `project_dir`, `seconds`, `units` and `id` cannot reach the schema at all |
| Coverage | `op()` also raises if a speakable op has a **required** argument nothing binds — otherwise `bind()` would have to invent it |
| The enum | is `catalog("voice")`, so `confirm.redeem` is absent by construction and the model is never told the op exists (§3.4) |
| Assertion | `router-schema-generated` derives the exact-typed argument names from the registry and asserts none is a property of the schema `route()` actually sends |

`route()` reports an `intent` label beside the op, derived from `INTENT_OPS`.
Every existing reader of a routed dict keys on it (`ignis-ctl.py route`, the
`handle` log line, the suite). **Nothing dispatches on it.**

**`bind()`'s contract.** Pure — it reads job records, the registry, the
projects file, the focus, the reminder ledger and the environment, and writes
nothing. It returns exactly one of:

```jsonc
{"kind": "op",      "op": "job.stop", "args": {"job_id": 42}}
{"kind": "ask",     "question": "Which project is that for — …",
                    "remember": "have claude …"}
{"kind": "refuse",  "op": "job.undo", "code": "no_job"}
{"kind": "chat"}   |   {"kind": "confirm"}
```

A refusal carries a **code**, never a sentence, for the same reason an op's
`Err` does: rewording the spoken line must not be able to change what `bind`
decided. The `ask` shape carries what to *remember* rather than writing the
clarify-pending record itself; the caller writes it, which is what keeps
`plan` honest — and `plan` reports the `remember` string beside the question,
so a question that forgets is visible without speaking a word.

**A MISSING SLOT IS A QUESTION, AND EVERY QUESTION REMEMBERS (2026-08-15).**
This was half-true for a year and the other half cost the user a
four-utterance loop at 09:26 that morning: `job.dispatch` missing its
*project* asked and armed the clarify-pending merge, while `job.dispatch`
missing its *instruction* **refused** — "I need to know what the task is. Do
say it again with the instruction." — and remembered nothing at all. So the
next utterance was routed from scratch, the project the user had already named
went with it, and asking a second time earned the same sentence a second time.
`job.send` without an instruction dropped its target the same way; so did
`reminder.create` without a time, which forgot what the reminder was *for*.

All four now take one route: **ask, and carry what is already known into the
`remember` string** so the answer completes the command instead of restarting
it.

| Miss | Question | Remembers |
| --- | --- | --- |
| `job.dispatch`, no instruction | "What should the task do in *X*? Say the instruction." | `have <agent> start a task in <project>[ with full permissions]` |
| `job.dispatch`, no project | "Which project is that for — tts-amd, or another?" | `have <agent> <instruction>[ with full permissions]` |
| `job.send`, no instruction | "What shall I tell it? Do repeat the instruction." | `tell <target>` |
| `reminder.create`, no time | "When shall I remind you? …" | `remind me to <text>` |

The three refusal codes those paths used to raise — `job.dispatch`
/`no_instruction`, `job.send`/`no_instruction`, `reminder.create`/`no_when` —
are **retired**, along with their sentences. A refusal that a question answers
better is not a refusal.

**An instruction that only asks for a task is the same hole with words in
it.** "Spin up a new task in live-animation" came back from the live router as
`instruction: "spin up a new task"`, which binds, dispatches, and starts a
real agent on a real repo whose entire brief is its own summons. Two guards,
because the words come from a model and the consequence is a spawned process:

* The router prompt says `instruction` is the *work*, never the request for
  it, and to leave the field out when the user did not say what the task
  should do — with an example that does exactly that.
* `bind()` treats a **vacuous** instruction as a missing one: if *every* word
  is a task-creation filler (`spin`, `up`, `new`, `task`, `one`, `please`, …)
  it describes no work. The test is *all* words and never *any*, so one real
  word makes it an instruction — "add a new task runner" and "start the
  server" bind and dispatch untouched.

`job.dispatch`'s `unknown_project` refusal is checked **before** either
question: asking what a task in a nonexistent project should do spends the
user's turn on an answer that cannot be used.

What still guesses inside it, and deliberately: `resolve_job_target` (falls
through to the most plausible task), `_match_session`, `resolve_project`,
`parse_when` (returns `None` rather than guess — the one resolver that
refuses), the conversation focus, the reminder word-match, and
`IGNIS_DISPATCH_DEFAULT`, which is a resolution *policy* and not a fact.

**Where the router names one of two siblings, `bind()` overrides it.**
`job.send`/`session.send` and `job.read`/`session.read` differ by the *kind*
of identity, which the model cannot know, so the rule stays exactly
`do_send`'s: `"session"` in the target prefers a live session, anything else
prefers Ignis's own tasks, with sessions as the fallback. Trusting a
mis-picked `session.send` would relay an instruction into whichever session is
newest — the one failure this layer exists to prevent.

**`phrase()` and the speech decision.** One table, op → (phraser, mode).
Truthful templates stay templates — `job.diff`'s numbers all came from `git` a
moment ago and a model rephrasing them could not be caught by anyone
listening. Composed prose keeps the smart model: the status report keeps its
delta-awareness and its digit guard, `chat` keeps its streaming, the stock
error lines stay varied. `mode` is `speak` | `spoken` | `silent` (§2.5), and
it is what let `handle()`'s `read` and `silence` branches go.

**Confirmation stays click-only.** Voice arms and never redeems.
`confirm.redeem` is `voice=False`, so it is absent from the generated
catalogue — which is now the *actual* router schema, making the guarantee
stronger than it was, not weaker. `do_confirm()` remains a dead end that says
so out loud, and the `CONFIRMISH` note at the head of `ignis-ctl.py` stands.

**`chat` remains the fallback**, and is named in the enum rather than left to
one: a model with no word for "the user just said hello" reaches for the
nearest op instead.

**The known duplication is gone, and not the way this section expected.**
`_phrase_job_op` and `_phrase_session_op` in `ignis-web.py` were a hand copy of
`phrase_stop` and `do_focus_id`, kept because the two files run on different
pythons. The planned fix was a third stdlib-only module holding the truthful
templates, shared by both. Phase 5 did not build it, because on inspection the
copies had exactly one caller between them — `phrase_agent_op`, reached only
from `run_agent_op`, i.e. **only the retired `{"t":"agent-op"}` alias**. The
page has rendered its own sentences from the structured envelope since Phase
3b, so the alias took the duplication with it and the server has no phrase
layer left to share. What remains in `ignis-web.py` is `_op_log_line`, four
lines composing `error.code` into a line for *other* tabs' logs — deliberately
not prose, deliberately not shared, and nothing a controller template could
supply.

The general point is worth keeping: **a shared phrase module is still the
right answer if the server ever needs to speak.** It does not today. The two
processes are still separated by the venv/system-python boundary (§0), so if
that day comes, the module is the fix and importing `ignis-ctl.py` is not.

---

## 5. Guards, stated once

The whole point of the layer. Each of these is currently enforced in several
places; after Phase 1 each is enforced in exactly one.

### 5.1 Privacy fails closed — and applies to sessions only

`ignis_agents.is_private(kind, session_id)` (`ignis_agents.py:153-171`) returns
**True** for a record it cannot name, because everything gated on the answer is
an act *on* that session: quote it, read it aloud, put its project name in a
cloud prompt, relay an instruction into it.

The guard is **opt-in per op** (`private_guard=True` in the registry) rather
than a blanket check, but it is **applied by `execute()`**, not by the body:
declared in one line at the registration, enforced in one place, and
therefore impossible to forget in a body or to read back out of one. It runs
after the schema validation (so the `session` argument is already the exact
`{kind, id}` pair) and **before the confirm rule**, so a refused session never
arms a token the user would then be offered a button for. Registering
`private_guard=True` on an op with no `session` argument raises at import:
`is_private()` fails closed on anything it cannot name, so such an op would
refuse every call it ever received.

Phase 1a found that "every `session.*` op checks it" — what this section said
first — is wrong in both directions:

| Op | Guard | Why |
| --- | --- | --- |
| `session.read`, `session.send` | **yes** — `Err("private_session")` | These are the acts the mark exists to prevent |
| `session.private` | **no** | It is the op that must work *on* a marked session. Guarding it would make a mark permanent — you could turn privacy on and never off |
| `session.dismiss` | **no** | The board has never made one (`ignis-web.py`'s row actions, before and after Phase 3a), and adding one is a behaviour change, not a refactor. A private session is still the user's own row to clear off their own board |

`status.facts` filters silently instead (§2.1). It is checked in seven places
today — `do_send` `:1484`, `do_read` `:1528`, `send_to_session` `:1161`,
`gather_status_facts` `:1907`, `clarify_parts` `:709`+`:732`, `load_projects`
`:1005`, plus the registry writer and the Stop hook — and 2026-08-07 found two
leaks in exactly the places nobody was looking. One guard on one boundary is
auditable; seven are not. The three that stay outside the op layer stay for
stated reasons: `clarify_parts` and `load_projects(skip_private=True)` guard
what leaves the machine for a *cloud model*, and the writer/hook guards are
belt-and-braces on a different process.

**A job is not a session.** Job records carry no `kind`, so asking `is_private`
about one answers "yes" for every job (`ignis-ctl.py:993-996` documents exactly
this trap, which already emptied the project list once). No `job.*` op calls
`is_private`. Do not add a blanket privacy check to `execute()`.

### 5.2 Never silently default the dispatch project

`job.dispatch` without `project_dir` is `Err("project_required")`. Full stop.

On 2026-07-20 three dispatches about work living in *other* repos landed in the
main repo, all failed, and one agent invented an entire feature in the repo
root rather than admit the mismatch (`ignis-ctl.py:1420-1427`). `bind()` turns
the error into the clarifying question the voice path asks today, via the
clarify-pending merge flow (`:1432-1440`) — and since 2026-08-15 a missing
*instruction* takes the same route rather than a dead-end refusal, which is
§4.4's slot-filling rule. `IGNIS_DISPATCH_DEFAULT` still
restores the old behaviour, and it is resolved in **bind**, not in the op — the
op's contract is "a path or nothing", and an environment variable is a
resolution policy.

### 5.3 Exact identities, no guessing

Generalizing `load_job_exact()` (`ignis-ctl.py:1779-1798`) to every op:

| Identity | Type at the boundary |
| --- | --- |
| a job | `job_id: integer` |
| a session | `session: {"kind": str, "id": str}`, both matching `AGENT_ID_RE` |
| a project | `project_dir: path` (a directory that exists) |
| a reminder | `unit: string` (the transient systemd unit name) |
| an armed confirmation | `id: string` (the derived token, §3.3) |

No free-text target ever crosses the boundary. An unknown identity is an
`Err`, never the nearest match — `resolve_job_target("99")` with no task 99 on
record returns whichever job scores highest (`:1076`), which is right for a
voice command and catastrophic for a button labelled "stop task 99".

**`kind` is a regex, not an enum, and that is deliberate for now.** This section
first specified `"claude"|"opencode"`. Today `_agent_target_ok`
(`ignis-web.py:1299`) accepts any `kind` matching `^[A-Za-z0-9._:-]{1,128}$`
(drift #23), so narrowing it to an enum would newly *refuse* things the board
can currently send — a behaviour change wearing a refactor's clothes. Phase 1a
implemented the regex on both halves. Closing it to an enum is a deliberate
later decision, taken on its own evidence.

This also closes a real gap in today's row actions: `on_text` validates the op
name and the *shape* of `kind`/`id`, but never that the op matches the target
**type** (`ignis-web.py:1913-1923`), so `{"op":"private-on","kind":"job",
"id":"42"}` cheerfully writes a privacy mark named `job-42`. Typed args make
that `bad_args` before anything runs.

### 5.4 Permission policy

akhil's policy, unchanged (`ignis-ctl.py:1443-1446`, `AGENTS.md:388-392`):

- A dispatched job runs `--permission-mode acceptEdits` — edits autonomous,
  commands denied. That is the default and the only thing an unconfirmed path
  can produce.
- `perm: "full"` requires **both** `elevated: true` in the args **and** a
  redeemed token (§3). Never one routed utterance; never two.
- The window is 120 s, and it lapses rather than persisting.
- `perm: "full"` is written by **`job.dispatch` and `job.send`, and only on
  the branch `execute()` reaches by redeeming a token** — the branch where
  the body is handed the record's `captured` blob.

That last bullet said "only `confirm.redeem` may set `perm: "full"`
(`:1302-1303`); no op writes it directly", describing `do_confirm_id`, and
Phase 1c found it wrong in a way that had already cost the elevation:

- **`confirm.redeem` is not the only redeem route, by this document's own
  design.** §4.2 has the page redeem by re-sending the op with
  `confirm: "<token>"`, which reaches `execute()` and the op body without
  passing through `confirm.redeem` at all. A grant that lived in
  `confirm.redeem` would silently downgrade that route to `edits` — which is
  exactly what Phase 1b-ii shipped: `job.send` armed an elevation that
  nothing ever granted.
- **`confirm.redeem` cannot write it without knowing about jobs.** It would
  need `if rec["op"] in ("job.dispatch", "job.send")` hard-coded into the
  generic redeem route — the cross-op knowledge this layer exists to delete.
- **`captured` is the stronger gate anyway.** `elevated: true` in the args is
  *not* sufficient to reach the branch: `captured` is populated only from a
  record `take()` has just redeemed, so an elevated call arriving by any
  other route spawns with `edits`. It fails safe, and safe is down. This was
  written when `Ctx` carried a `confirmed` escape hatch that skipped the
  confirm rule outright; Phase 3a deleted the flag along with the in-memory
  store that needed it, and the invariant is unchanged — it never depended on
  the flag being absent, only on `captured` being unforgeable.

The invariant is unchanged and is now enforced structurally rather than by
where the line happens to sit: **no `perm: "full"` without a redeemed
record.**

### 5.5 ntfs3 write discipline

Non-negotiable on this disk. Concurrent `O_TRUNC` wedges the inode in
unkillable D-state (2026-07-17/-18; `focus.json` had two racing truncate
writers until 2026-07-21; two all-NUL files still sit in the registry from
July).

- Every state write is tmp + `os.replace`, with a **per-process** tmp name
  (`"%s.%d.tmp" % (path, os.getpid())`) — a fixed `<path>.tmp` is the exact
  hazard (`ignis-ctl.py:263-286`, `:947-955`).
- Never strand a tmp file: unlink it on failure, or the next `open("x")` fails
  forever (the 2026-07-20 `stt-last.json` lesson, `:277-283`).
- Append-only ledgers (`reminders.jsonl`, `context.jsonl`, `ignis.log`) are
  appended to and rotated **by rename**, never truncated (`:251-260`,
  `:1651-1653`).
- Lock files are opened in append mode, and the lock goes on a sidecar in
  `locks/`, never on the record — flock binds to the inode and every write
  replaces it (`ignis_agents.py:266-303`).

### 5.6 Logging

`execute()` logs the invocation **before** running the body: caller, op, args
(with `instruction`/`text` clipped), and the confirm id if any. A model's
entire output is an op name and an argument dict; that dict is the audit trail,
and it has to exist even when the op then crashes.

---

## 6. Drift ledger

Every disagreement found, at Phase 0, between the module docstring
(`ignis-ctl.py:1-32`), `main()`'s real verbs (`:2283-2372`), `INTENTS`
(`:176`), `AGENT_OPS` (`ignis-web.py:1284`), and the docs. Those `file:line`
references are where each was found and are **not** navigation any more: three
of the four sources named have since been deleted or generated away, which is
the point. The generated catalogue (§1.4) is what stops them recurring — `ops`
renders from the registry, and the help, `docs/scripts-reference.md`'s
subcommand table and this file's §2 all answer to it.

Kept after closure because a ledger that is emptied when it is settled teaches
nothing: this is the record of what one hand-maintained interface cost, and
the argument for every generated one that replaced it.

| # | Drift | Where (at Phase 0) | Closed by |
| --- | --- | --- | --- |
| 1 | Docstring advertises `stop-job <id>`; the verb is real but takes a **fuzzy target**, not an id. `ignis-ctl.py stop-job 7` with no task 7 stops whichever job scores highest (`:1076`, `:2320-2321`) | `:12` vs `:1842-1848` | **closed (Phase 2)** — `op job.stop` answers `no_such_job`; `stop-job-fuzzy-still-guesses` pins that the spoken verb is unchanged |
| 2 | Docstring omits `stop-job-id` | `:8-19` vs `:2322` | **closed (Phase 2)** — the docstring no longer lists verbs; `usage()` renders `VERBS` |
| 3 | Docstring omits `focus-job` | vs `:2326` | **closed (Phase 2)** |
| 4 | Docstring omits `diff` | vs `:2328` | **closed (Phase 2)** |
| 5 | Docstring omits `undo` | vs `:2330` | **closed (Phase 2)** |
| 6 | Docstring omits `pending-id` | vs `:2340` | **closed (Phase 2)** |
| 7 | Docstring omits `reminders` | vs `:2349` | **closed (Phase 2)** |
| 8 | Docstring omits `parse-when` | vs `:2346` | **closed (Phase 2)** |
| 9 | Docstring omits `clarify`, `clarify-prompt`, `resolve`, `ack`, `murmur` — five debug/internal verbs with no listing anywhere in the file | vs `:2292`, `:2294`, `:2300`, `:2303`, `:2309` | **closed (Phase 2)** — they are bind/phrase helpers, not ops, so they got exactly what this row predicted: a `group="debug"` section in the generated help, not a catalogue entry |
| 10 | Docstring's intent list names 9 of the 14 in `INTENTS`: `diff`, `reminder`, `reminders`, `undo`, `confirm` are missing | `:21` vs `:176-178` | **closed (Phase 2)** — `usage()` renders `INTENTS`, and `INTENT_OPS` is pinned against it by `plan-intent-map` |
| 11 | `ignis-ctl.py dispatch` accepts `--elevated` into `opts` and **never reads it** (`:2311-2319`), so the CLI cannot arm an elevation at all — the one path a test would want for the confirm flow | `:2317-2319` | **closed (Phase 2)** — `op job.dispatch --json '{"elevated":true}'` arms; `op-dispatch-elevated-arms` asserts the reservation and that nothing spawned. The `dispatch` verb keeps ignoring `--elevated` for one release, which its help line now says out loud |
| 12 | `docs/scripts-reference.md`'s subcommand table omits `stop-job-id`, `focus-job`, `confirm-id`, `pending-id`, `send`, `read`, `status-facts`, `clarify-prompt` — 8 of 22 verbs | `docs/scripts-reference.md:101-116` | **closed (Phase 5)** — the table names every verb, and `docs-name-every-verb-and-op` fails the suite if a verb, an op or a *retired* verb is ever out of step with it again |
| 13 | `docs/scripts-reference.md` documents `IGNIS_CONFIRM_CONF` (default −0.6) as live. It was **deleted** on 2026-08-07 with `CONFIRMISH`, and re-adding it is explicitly forbidden | `docs/scripts-reference.md:126` vs `ignis-ctl.py:101-116` | **closed (Phase 5)** — struck through in place, with why the knob will not come back rather than a silent deletion. `docs/configuration.md` says the same |
| 14 | `docs/scripts-reference.md` describes `stop-job <id>` as "Stop a running job", repeating drift #1's id/target confusion | `docs/scripts-reference.md:110` | **closed (Phase 5)** — the table says "stop a task by FUZZY target — the spoken path, and it guesses", and the note under it spells out what `stop-job 7` does with no task 7 |
| 15 | `docs/scripts-reference.md`'s env table omits `IGNIS_REGISTRY_ROOT`, and its note says the registry "is deliberately not redirected by `IGNIS_AGENTS_DIR`" without mentioning the variable that *does* redirect it — the one the validation suite needs | `docs/scripts-reference.md:118-132`, `:152-156` vs `ignis-ctl.py:55-62` | **closed (Phase 5)** — `IGNIS_REGISTRY_ROOT` is in the env table with the reason it is separate, and the note names it as the variable that *does* move the registry |
| 16 | `docs/scripts-reference.md` lists what the controller shells out to and omits `git`, `systemd-run` and `systemctl` — the three that `job.diff`, `job.undo` and `reminder.*` are built on | `docs/scripts-reference.md:142-144` | **closed (Phase 5)** — `git`, `systemd-run --user --collect` and `systemctl --user` are listed, each against the op built on it |
| 17 | `AGENTS.md` contradicts itself on confirmation: `:127-136` says button-only (correct), `:388-392` still says "answering a **spoken** confirmation within two minutes" | `AGENTS.md:390-392` | **closed (Phase 5)** — one statement, in both places: voice arms, a click clears, and a spoken confirmation is refused at any confidence |
| 18 | `AGENTS.md` says of the board "Clicking a row addresses it in the composer … the panel never acts on its own" — five row actions shipped the same day (`AGENT_OPS`) | `AGENTS.md:171-172` vs `ignis-web.py:1284-1290` | **closed (Phase 5)** — the sentence is gone; the board acts, and §3.4 says what it may not do without a click |
| 19 | `AGENTS.md`'s voice-command table has no row for `confirm`, `focus`, or the board's private/dismiss actions | `AGENTS.md:107-121` | **closed (Phase 5)** — the table has `focus` and `confirm`, and names the two ops that are deliberately **not** spoken (`session.private`, `session.dismiss`) rather than leaving them absent and unexplained |
| 20 | `docs/web-protocol.md` cites `ignis-ctl.py:852` as the `--force` speaker; `speak()` is at `:904-921` (`--force` at `:912`) and `speak_bg()` at `:615-627`. Stale line reference | `docs/web-protocol.md:361` | **closed (Phase 5)** — and the paragraph now says why it will not recur: name the function, not the line, in a file refactored weekly |
| 21 | `_run_agent_op`'s docstring says "Runs in CTL_POOL"; it is submitted to `AUX_POOL`, and unlike `run_command`/`run_confirm` it takes no `cmd_lock` — so a row action can execute while a command is still routing | `ignis-web.py:1304` vs `:1339`, `:1405`, `:1437` | **closed (Phase 3a)** — `OPS_POOL` (neither of the two it was confused between, and for a stated reason), and `cmd_lock` iff the op mutates. `_run_agent_op` is gone |
| 22 | `ROUTER_SCHEMA`'s `setting` enum admits `"cancel"`, which `do_voicemode` will happily pass to the `voicemode` script; the exit status is never checked and the reply is chosen by `setting != "on"`, so a failed call reports "the agents are muted" | `ignis-ctl.py:190-191`, `:2036-2040` | **closed (Phases 1b-ii + 4)** — the op takes a boolean and reports `subprocess_failed`, and the router's `setting` slot is now GENERATED with the enum `on`/`off`, so the mis-route is unexpressible rather than merely mis-reported |
| 23 | `on_text` validates the op name and the shape of `kind`/`id` but never that the op suits the target **type**: `private-on` on `kind:"job"` writes a mark named `job-42` | `ignis-web.py:1913-1923` | **closed (Phase 3a)** — twice: the alias declared each row action's target type, and `ignis_ops`' `session` coercion refuses `kind == "job"` for every transport. `ops-job-is-not-a-session` pins the second, which is the one that survives — Phase 5 deleted the alias and the check did not need moving |
| 24 | The confirm-token derivation exists twice, by hand: `pending_token()` and `read_pending()`. `validate-ignis.sh` (`pending-id-agrees`) exists solely to catch them drifting | `ignis-ctl.py:1202-1219` vs `ignis-web.py:1183-1184` | **closed (Phase 3b)** — both hand-rolled copies are deleted with the singleton they served, and `pending-id-agrees` went with them: there is nothing left for it to compare. `ignis_ops.confirm_id` is the one derivation |

**24 items, all closed as of Phase 5 (2026-08-08).** Which phase closed what:

| Phase | Rows | How |
| --- | --- | --- |
| 2 | #1–#11 | the help stopped being written by hand. `usage()` renders `VERBS` and `INTENTS`; `cli-verbs-and-help` asserts it names every verb, every op and every intent, and that the drifting line is not back |
| 3a | #21, #23 | the two the row actions carried — `OPS_POOL` with `cmd_lock` iff the op mutates, and a `session` coercion that refuses `kind:"job"` for every transport |
| 3b | #24 | one derivation, because the store that justified the second is deleted |
| 4 | #22 | the `setting` enum is generated from `SPOKEN_SLOTS`, so the mis-route is unexpressible rather than merely mis-reported |
| 5 | #12–#20 | the nine documentation rows |

The distinction the ledger was built to draw still holds and is worth keeping
in mind when the next row is added: seventeen of these were fixed **by
construction** — the catalogue, the generated schema, the single derivation —
and cannot recur, while the nine Phase 5 rows were fixed by *editing prose*
and can. That is why `docs-name-every-verb-and-op` exists: it is the only
mechanical guard over the documentation half, and it asserts presence rather
than wording, so a doc may be reworded but not silently emptied.

Two rows are worth remembering past their closure. **#13** documented a
confidence gate for spoken confirmation whose deliberate absence is the whole
of §3.4 — it is struck through rather than deleted, so that the next reader
finds out it was removed on purpose. **#19** is now generatable in the strong
sense: `speech=` is what the router prompt is built from, so `AGENTS.md`'s
table and that prompt could be rendered from one source. They are not, yet.

---

## 7. Where this contract disagrees with the strategy

`docs/command-layer.md` was written from a read of the same code. Five things
in it do not survive contact, and Phase 1 needs them settled first.

1. **"Guards live here … privacy, failing closed" as a blanket op guard is
   wrong for jobs.** `is_private` returns True for any record without a
   `kind`, and job records have none, so a blanket check in `execute()` would
   refuse every `job.*` op. §5.1. This is the single most likely Phase 1 bug.

2. **`confirm="token"` cannot be expressed as `(op, args, expires)` alone.**
   `job.undo` must delete exactly the untracked files it saw at arm time; a
   redeem that re-derives them from the tree deletes files created during the
   two-minute window. The record needs a `captured` blob and the token must
   cover it. §3.2.

3. **Arming is not side-effect free.** An elevated `job.dispatch` already
   writes `job-N.json` with `status:"pending"` before the confirmation, and
   the board renders it. §2.7. The strategy's "arms and returns" phrasing
   implies otherwise.

4. **`speech.cancel` cannot be a plain op for the browser.** The server's
   speech queue and SNAC connection are cancelled in-process
   (`ignis-web.py:1109`); `hush.sh` only bumps the epoch and kills the local
   `paplay` path. The strategy says barge-in "belongs to the speech path …
   never inside an op", which is right, and then §2.2 lists `speech.cancel` as
   an op, which is also right — but only if §2.16's split is respected.

5. **`agents.snapshot` must not become a subprocess for the page.** The
   server already calls `ignis_agents.snapshot()` in-process on a 4 s poll;
   routing that through the op layer would add a process spawn per tick for no
   gain. §2.2 states the exception explicitly so it is not "fixed" later.

Two smaller ones. `docs/command-layer.md:86` says the docstring "omits
`stop-job-id`, `focus-job`, `diff`, `undo`, `pending-id`, `reminders`" — it
also omits `parse-when`, and it *advertises* `stop-job` in a way that is worse
than an omission (drift #1). And §2.2's op count of "~20" is exactly 20 only if
`reminder.list` and `reminder.cancel` stay separate ops, which they should:
they share `do_reminders` today (`:1682`) but nothing else, and one op with a
`setting: "cancel"|null` argument is precisely the string-typed shape this
layer exists to delete.
